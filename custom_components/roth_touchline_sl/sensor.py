"""Sensor adapter for established mapped measurements."""
from __future__ import annotations
from homeassistant.components.sensor import SensorEntity, SensorEntityDescription
from homeassistant.const import UnitOfTemperature
from homeassistant.helpers import device_registry
from homeassistant.helpers.device_registry import DeviceInfo
from .const import (DOMAIN, CONF_NAME_LANGUAGE, DEFAULT_NAME_LANGUAGE,
                    OWNER_RTU_PROFILE, MeasurementKind)
from .inclusion import OWNER_MEASURED_PRESENCE_ONLY, classify_owner_measured_word
from .master_status import FIELDS as MASTER_FIELDS
from .naming import display_name, resolve_language
from .zone_device import zone_device_info

MEASUREMENTS = (MeasurementKind.FLOOR_MEASURED.value, MeasurementKind.ROOM_MEASURED.value,
                MeasurementKind.ROOM_TARGET.value)


def _is_active_entry_generation(hass, entry_id: str, coordinator) -> bool:
    """Check current entry owner, not the captured coordinator's own generation."""
    domain = hass.data.get(DOMAIN, {})
    return (domain.get(entry_id) is coordinator
            and domain.get("_active_generations", {}).get(entry_id) == coordinator.generation)


def _zone_channel_allowed(coordinator, zone: str, kind: str) -> bool:
    zone = zone.upper()
    if zone not in coordinator.room_zones or zone in coordinator.excluded_rooms:
        return False
    if kind == MeasurementKind.ROOM_MEASURED.value:
        return True  # Its own first response is what can prove the room.
    if kind == MeasurementKind.FLOOR_MEASURED.value:
        return coordinator.floor_discovery_allowed(zone)
    # A target cannot make the zone visible before measured-room proof.
    return zone in coordinator.target_zones and coordinator.room_present(zone)


def _listed_for_attachment(coordinator, zone: str, kind: str) -> bool:
    if kind == MeasurementKind.ROOM_TARGET.value:
        return coordinator.room_present(zone)
    return coordinator.discovery.document.contains(kind, zone.upper())


def _identity_parts(identity: str, profile: str) -> tuple[str, str] | None:
    prefix = "site_" if profile == OWNER_RTU_PROFILE else ""
    if prefix:
        if not identity.startswith(prefix): return None
        identity = identity[len(prefix):]
    elif identity.startswith("site_"):
        return None
    for kind in MEASUREMENTS:
        suffix = "_" + kind
        if identity.endswith(suffix) and identity[:-len(suffix)]:
            return identity[:-len(suffix)], kind
    return None


async def async_setup_entry(hass, entry, async_add_entities):
    coordinator = hass.data[DOMAIN][entry.entry_id]
    profile = coordinator.profile
    language = resolve_language(entry.options.get(CONF_NAME_LANGUAGE,
        entry.data.get(CONF_NAME_LANGUAGE, DEFAULT_NAME_LANGUAGE)), hass.config.language)
    model = coordinator.model
    persistence = coordinator.persistence
    generation = coordinator.generation
    system_added: set[tuple[str, int | None]] = set()
    demand_added: set[str] = set()
    window_added: set[str] = set()
    room_diagnostics_added: set[tuple[str, str]] = set()

    def process_evidence():
        if not _is_active_entry_generation(hass, entry.entry_id, coordinator):
            return
        before = model.snapshot()
        additions = []
        # Both owner YAML membership and Store proof are required for measured
        # reattachment. YAML alone and registry rows cannot establish proof.
        for identity in sorted(model.inventory):
            parts = _identity_parts(identity, profile)
            if parts is None or not _zone_channel_allowed(coordinator, *parts):
                continue
            if (not _listed_for_attachment(coordinator, *parts)
                    or not model.has_owner_proof(identity)):
                continue
            token = model.reserve_restored(identity)
            if token is not None:
                zone, kind = parts
                additions.append(RothTemperatureSensor(coordinator, model, identity, zone, kind,
                                                       language, generation, token))
        for observation, parent, channel in coordinator.take_observations():
            attr = observation.attribution
            if attr is None:
                model.observe_unattributed(observation, parent=parent, channel=channel)
                continue
            parts = _identity_parts(attr.identity, profile)
            if parts is None or not _zone_channel_allowed(coordinator, *parts):
                continue
            if (parts[1] == MeasurementKind.ROOM_TARGET.value
                    and attr.identity not in model.inventory
                    and (observation.quality != "valid" or observation.value is None)):
                continue
            zone, kind = parts
            listed = _listed_for_attachment(coordinator, *parts)
            if not listed and (not attr.owner_rtu or observation.quality != "valid"
                               or classify_owner_measured_word(observation.value,
                                                               confirmed_profile=observation.confirmed_profile)
                               not in ("valid", OWNER_MEASURED_PRESENCE_ONLY)):
                continue
            prior = model.inventory.get(attr.key)
            previous_proof = prior.presence_freshness if prior is not None else -1
            admitted = model.observe(observation, reserve=listed)
            if not listed:
                # A removed proof can return only from this generation's new
                # accepted response, never by copying the persisted inventory.
                state = model.inventory.get(attr.key)
                if (state is not None and model.has_owner_proof(attr.key)
                        and state.presence_freshness > previous_proof
                        and state.presence_freshness == observation.freshness):
                    coordinator.discovery.queue_admitted(kind, zone.upper())
                # Next refresh can attach the sensor once mirroring succeeds.
                continue
            for identity in admitted:
                token = model.pending_token(identity.key)
                if token is None:
                    continue
                zone, kind = _identity_parts(identity.key, profile)
                additions.append(RothTemperatureSensor(coordinator, model, identity.key, zone, kind,
                                                       language, generation, token))
        if not _is_active_entry_generation(hass, entry.entry_id, coordinator):
            return
        if model.snapshot() != before:
            persistence.schedule_save_if_changed()
        if profile == OWNER_RTU_PROFILE:
            for zone in sorted(coordinator.room_zones - coordinator.excluded_rooms):
                if (zone not in demand_added and coordinator.room_present(zone)
                        and coordinator.read_offset(zone, MeasurementKind.ZONE_HEAT_DEMAND) is not None):
                    demand_added.add(zone)
                    additions.append(RothZoneDemandSensor(coordinator, zone, generation))
        if profile == OWNER_RTU_PROFILE:
            for zone in sorted(coordinator.room_zones - coordinator.excluded_rooms):
                if coordinator.room_present(zone):
                    for metric in ("rf_signal", "battery"):
                        identity = (zone, metric)
                        if identity not in room_diagnostics_added:
                            room_diagnostics_added.add(identity)
                            additions.append(RothRoomDiagnosticSensor(coordinator, zone, metric, generation))
        if profile == OWNER_RTU_PROFILE:
            for zone in sorted(coordinator.room_zones - coordinator.excluded_rooms):
                if (zone not in window_added and coordinator.room_present(zone)
                        and zone in (coordinator._read_plan.window or {})):
                    window_added.add(zone)
                    additions.append(RothWindowSensor(coordinator, zone, generation))
        if profile == OWNER_RTU_PROFILE:
            overview = coordinator.system_overview
            if overview.master.admitted or overview.confirmed_slots:
                registry = device_registry.async_get(hass)
                master_identifier = (DOMAIN, f"{entry.entry_id}:system:master")
                master_device = registry.async_get_device_by_identifier(
                    master_identifier, entry.entry_id,
                )
                if master_device is None:
                    master_device = registry.async_get_or_create(
                        config_entry_id=entry.entry_id,
                        identifiers={master_identifier},
                        name="Roth Master",
                    )
                additions.extend(_new_system_sensors(
                    coordinator, system_added, master_device_id=master_device.id,
                ))
        if additions:
            # Reservations are already in model.pending before Core's synchronous
            # callback schedules its asynchronous add task. Its None return is not
            # treated as registration or state readiness.
            async_add_entities(additions)
        coordinator.async_notify_room_projections()

    remove_listener = coordinator.async_add_listener(process_evidence)
    entry.async_on_unload(remove_listener)
    process_evidence()


def _new_system_sensors(coordinator, added: set[tuple[str, int | None]], *,
                        master_device_id: str | None = None):
    """Keep Master first in the product projection, then confirmed physical slots."""
    if ("master", None) not in added:
        added.add(("master", None))
        master = coordinator.system_overview.master
        for field, name in MASTER_FIELDS.items():
            yield RothSystemSensor(coordinator, "master", field, name,
                                   lambda field=field: master.display_value(field),
                                   attributes=lambda field=field: master.display_attributes(field))
    for slot in coordinator.system_overview.confirmed_slots:
        if ("8ch", slot) in added:
            continue
        added.add(("8ch", slot))

        def page(slot=slot):
            # No exact production zone-to-module binding was supplied here.
            return coordinator.system_overview.extension_view(slot, zone_owners={}, detected_zones=())

        def comparison(slot=slot):
            row = next(row for row in coordinator.system_overview.master_view().extensions if row.slot == slot)
            if row.rf_percent is None or row.configured_mode is None or row.actual_direction is None:
                return None
            rf = "unknown" if row.rf_percent is None else f"{row.rf_percent}%"
            return (f"RF {rf} | Configured {row.configured_mode or 'unknown'}"
                    f" | Actual {row.actual_direction or 'unknown'}")

        yield RothSystemSensor(coordinator, "master", f"extension_{slot}", f"Extension {slot}", comparison)
        module = f"8ch:{slot}"
        for field, name, unit in (("rf_percent", "Signal strength", "%"),
                                  ("configured_mode", "Configured mode", None),
                                  ("actual_direction", "Actual direction", None), ("pump", "Pump", None)):
            def value(field=field, page=page):
                view = page()
                return view.pump if field == "pump" else getattr(view.comparison, field)

            yield RothSystemSensor(
                coordinator, module, field, name, value, unit,
                master_device_id=master_device_id,
            )


class RothSystemSensor(SensorEntity):
    """Expose one native read-only field of the currently selected Device."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, coordinator, module: str, field: str, name: str, value, unit: str | None = None,
                 *, attributes=None, master_device_id: str | None = None):
        super().__init__()
        self._coordinator, self._value = coordinator, value
        self._attributes = attributes
        self._unsubscribe = None
        if module == "master":
            device_key = f"{coordinator.config_entry_id}:system:master"
            device_name = "Roth Master"
        else:
            slot = module[4:]
            device_key = f"{coordinator.config_entry_id}:system:8ch:{slot}"
            device_name = f"Roth Extension {slot}"
        device_info = {"identifiers": {(DOMAIN, device_key)}, "name": device_name}
        if module != "master" and master_device_id is not None:
            device_info["via_device_id"] = master_device_id
        self._attr_device_info = DeviceInfo(**device_info)
        self._attr_unique_id = f"{device_key}:{field}"
        self._attr_name = name
        self._attr_native_unit_of_measurement = unit

    @property
    def available(self) -> bool:
        return self._coordinator._is_active() and self._value() is not None

    @property
    def native_value(self) -> str | int | None:
        return self._value() if self.available else None

    @property
    def extra_state_attributes(self) -> dict[str, str] | None:
        return self._attributes() if self.available and self._attributes is not None else None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if self._coordinator._is_active():
            self._unsubscribe = self._coordinator.async_add_listener(self.async_write_ha_state)

    def async_write_ha_state(self) -> None:
        if self._coordinator._is_active():
            super().async_write_ha_state()

    async def async_will_remove_from_hass(self) -> None:
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        await super().async_will_remove_from_hass()


class RothZoneDemandSensor(SensorEntity):
    """Read-only projection of an already-polled shared demand word."""

    _attr_should_poll = False
    _attr_has_entity_name = False

    def __init__(self, coordinator, zone: str, generation: str):
        super().__init__()
        self._coordinator = coordinator
        self._zone = zone.upper()
        self._generation = generation
        self._unsubscribe = None
        self._attr_unique_id = f"site_{zone.lower()}_zone_heat_demand"
        self._attr_suggested_object_id = f"roth_{self._attr_unique_id}"
        self._attr_name = f"Roth {zone} Heat demand"
        self._attr_device_info = zone_device_info(coordinator.config_entry_id, zone.upper())

    def _is_current(self) -> bool:
        return (self._generation == self._coordinator.generation
                and _is_active_entry_generation(self.hass, self._coordinator.config_entry_id, self._coordinator)
                and self._zone in self._coordinator.room_zones
                and self._zone not in self._coordinator.excluded_rooms
                and self._coordinator.room_present(self._zone))

    @property
    def native_value(self):
        value = self._coordinator.room_heat_demand(self._zone) if self._is_current() else None
        return None if value is None else ("active" if value else "inactive")

    @property
    def available(self):
        return self.native_value is not None

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        if self._is_current():
            self._unsubscribe = self._coordinator.async_add_room_projection_listener(self.async_write_ha_state)

    def async_write_ha_state(self):
        if self._is_current():
            super().async_write_ha_state()

    async def async_will_remove_from_hass(self):
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        await super().async_will_remove_from_hass()


class RothRoomDiagnosticSensor(SensorEntity):
    """Room RF/battery projection; absent positive wire binding stays unavailable."""

    _attr_should_poll = False
    _attr_has_entity_name = False
    _attr_native_unit_of_measurement = "%"

    def __init__(self, coordinator, zone: str, metric: str, generation: str):
        super().__init__()
        if metric not in ("rf_signal", "battery"):
            raise ValueError("Unsupported room diagnostic metric")
        self._coordinator = coordinator
        self._zone = zone.upper()
        self._metric = metric
        self._generation = generation
        self._unsubscribe = None
        self._attr_unique_id = f"site_{zone.lower()}_{metric}"
        self._attr_suggested_object_id = f"roth_{self._attr_unique_id}"
        self._attr_name = f"Roth {zone} { 'RF signal' if metric == 'rf_signal' else 'Battery' }"
        self._attr_device_info = zone_device_info(coordinator.config_entry_id, zone.upper())

    def _is_current(self) -> bool:
        return (self._generation == self._coordinator.generation
                and _is_active_entry_generation(self.hass, self._coordinator.config_entry_id, self._coordinator)
                and self._zone in self._coordinator.room_zones
                and self._zone not in self._coordinator.excluded_rooms
                and self._coordinator.room_present(self._zone))

    @property
    def native_value(self):
        if not self._is_current():
            return None
        kind = (MeasurementKind.ROOM_RF_SIGNAL if self._metric == "rf_signal"
                else MeasurementKind.ROOM_BATTERY)
        return self._coordinator.room_diagnostic_percent(self._zone, kind)

    @property
    def available(self):
        return self.native_value is not None

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        if self._is_current():
            self._unsubscribe = self._coordinator.async_add_listener(self.async_write_ha_state)

    def async_write_ha_state(self):
        if self._is_current():
            super().async_write_ha_state()

    async def async_will_remove_from_hass(self):
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        await super().async_will_remove_from_hass()


class RothWindowSensor(SensorEntity):
    """Read-only controller-reported window state on the existing zone Device."""

    _attr_should_poll = False
    _attr_has_entity_name = False

    def __init__(self, coordinator, zone: str, generation: str):
        super().__init__()
        self._coordinator = coordinator
        self._zone = zone.upper()
        self._generation = generation
        self._unsubscribe = None
        self._attr_unique_id = f"site_{zone.lower()}_window_state"
        self._attr_suggested_object_id = f"roth_{self._attr_unique_id}"
        self._attr_name = f"Roth {zone} Window state"
        self._attr_device_info = zone_device_info(coordinator.config_entry_id, zone.upper())

    def _is_current(self) -> bool:
        return (self._generation == self._coordinator.generation
                and _is_active_entry_generation(self.hass, self._coordinator.config_entry_id, self._coordinator)
                and self._zone in self._coordinator.room_zones
                and self._zone not in self._coordinator.excluded_rooms
                and self._zone in (self._coordinator._read_plan.window or {})
                and self._coordinator.room_present(self._zone))

    @property
    def native_value(self):
        return self._coordinator.room_window_state(self._zone) if self._is_current() else None

    @property
    def available(self):
        return self.native_value is not None

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        if self._is_current():
            self._unsubscribe = self._coordinator.async_add_room_projection_listener(self.async_write_ha_state)

    def async_write_ha_state(self):
        if self._is_current():
            super().async_write_ha_state()

    async def async_will_remove_from_hass(self):
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        await super().async_will_remove_from_hass()


class RothTemperatureSensor(SensorEntity):
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_should_poll = False
    _attr_has_entity_name = False
    _attr_entity_registry_enabled_default = True
    _attr_entity_registry_visible_default = True

    def __init__(self, coordinator, model, identity: str, zone: str, kind: str,
                 language: str, generation: str, token: int):
        super().__init__()
        self.coordinator = coordinator
        self._model, self._identity = model, identity
        self._generation, self._token = generation, token
        self._coordinator_unsubscribe = None
        self._floor_demand_unsubscribe = None
        self._zone, self._kind = zone, kind
        self._attr_unique_id = identity
        self._attr_suggested_object_id = "roth_" + identity
        self.entity_description = SensorEntityDescription(key=kind, name=display_name(language, zone, kind))
        if kind in (MeasurementKind.ROOM_MEASURED.value, MeasurementKind.FLOOR_MEASURED.value,
                    MeasurementKind.ROOM_TARGET.value):
            self._attr_device_info = zone_device_info(coordinator.config_entry_id, zone.upper())

    def _is_current(self) -> bool:
        entry_id = getattr(self.coordinator, "config_entry_id", None)
        return (entry_id is not None and self._generation == self.coordinator.generation
                and _is_active_entry_generation(self.hass, entry_id, self.coordinator)
                and self.coordinator.room_present(self._zone)
                and _zone_channel_allowed(self.coordinator, self._zone, self._kind)
                and _listed_for_attachment(self.coordinator, self._zone, self._kind))

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if not self._is_current():
            return
        self._coordinator_unsubscribe = self.coordinator.async_add_listener(self._handle_coordinator_update)
        if self._kind == MeasurementKind.FLOOR_MEASURED.value and self.coordinator.profile == OWNER_RTU_PROFILE:
            self._floor_demand_unsubscribe = self.coordinator.async_add_floor_demand_listener(
                self._zone, self._handle_coordinator_update,
            )
        domain = self.hass.data.setdefault(DOMAIN, {})
        domain.setdefault("_entry_entities", {}).setdefault(self.coordinator.config_entry_id, set()).add(self)
        self._model.acknowledge(self._identity, self._token, success=True)

    def _detach_coordinator_listener(self) -> None:
        if self._floor_demand_unsubscribe is not None:
            self._floor_demand_unsubscribe()
            self._floor_demand_unsubscribe = None
        if self._coordinator_unsubscribe is not None:
            self._coordinator_unsubscribe()
            self._coordinator_unsubscribe = None

    def deactivate(self) -> None:
        self._detach_coordinator_listener()

    def _handle_coordinator_update(self) -> None:
        if not self._is_current():
            self._detach_coordinator_listener()
            return
        self.async_write_ha_state()

    def async_write_ha_state(self) -> None:
        # HA can issue an initial write independently of coordinator callbacks.
        if self._is_current():
            super().async_write_ha_state()

    async def async_will_remove_from_hass(self) -> None:
        self._detach_coordinator_listener()
        domain = self.hass.data.get(DOMAIN, {})
        entities = domain.get("_entry_entities", {}).get(self.coordinator.config_entry_id)
        if entities is not None:
            entities.discard(self)
        await super().async_will_remove_from_hass()

    @property
    def native_value(self):
        state = self._model.inventory.get(self._identity)
        return state.value if state and state.available else None

    @property
    def available(self):
        state = self._model.inventory.get(self._identity)
        return bool(self._is_current() and state and state.available)

    @property
    def extra_state_attributes(self):
        state = self._model.inventory.get(self._identity)
        attributes = {"zone": self._zone, "measurement_kind": self._kind,
                      "raw_register_value": state.raw_value if state else None,
                      "freshness_sequence": max(state.freshness_floor, state.last_freshness) if state else None,
                      "source_profile": self.coordinator.profile}
        if self._kind == MeasurementKind.FLOOR_MEASURED.value:
            attributes.update(zone=self._zone.lower(), source_profile="rtu_over_tcp",
                              temperature_unit=UnitOfTemperature.CELSIUS)
            attributes.update(self.coordinator.floor_detail_attributes(self._zone))
        else:
            attributes.update(quality=state.quality if state else "unavailable",
                              presence_evidence="mapped_rtu_read" if state else "unknown")
        return attributes
