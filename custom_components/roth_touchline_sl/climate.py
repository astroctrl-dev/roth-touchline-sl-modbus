"""Native room climate projections with a guarded target-only control path."""
from math import isfinite

from homeassistant.components.climate import ClimateEntity, ClimateEntityFeature, HVACAction, HVACMode
from homeassistant.const import UnitOfTemperature
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.temperature import display_temp

from .const import DOMAIN, MeasurementKind
from .naming import stable_sensor_id
from .owner_rtu import RoomSetpoint, refuse_room_setpoint
from .zone_device import zone_device_info, zone_device_key

_ROOM = MeasurementKind.ROOM_MEASURED
_TARGET = MeasurementKind.ROOM_TARGET
# MasterStatus accepts only valid configured register 19 values 0, 1 and 2.
_MASTER_HVAC_MODES = {"Heat": HVACMode.HEAT, "Cool": HVACMode.COOL, "Auto": HVACMode.HEAT_COOL}
_DISPLAY_MODES = (HVACMode.HEAT_COOL, HVACMode.HEAT, HVACMode.COOL)
_MODE_REFUSED = "Roth HVAC mode not applied: configured Master mode is read-only"


async def async_setup_entry(hass, entry, async_add_entities):
    """Attach one projection per admitted room without consuming observations."""
    coordinator = hass.data[DOMAIN][entry.entry_id]
    projections = {}

    def sync_rooms():
        if not coordinator._is_active():
            return
        pending = []
        for zone in sorted(coordinator.room_zones):
            if zone in projections:
                projections[zone].publish_projection()
            elif coordinator.room_present(zone):
                # Reserve synchronously; HA's add callback schedules work.
                projection = projections[zone] = RothRoomClimate(coordinator, zone)
                pending.append(projection)
        if pending:
            async_add_entities(pending)

    entry.async_on_unload(coordinator.async_add_room_projection_listener(sync_rooms))
    sync_rooms()


class RothRoomClimate(ClimateEntity):
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_name = None

    def __init__(self, coordinator, zone: str):
        super().__init__()
        self._coordinator = coordinator
        self._entry_id = coordinator.config_entry_id
        self._zone = zone
        self._attached = False
        zone_key = zone_device_key(self._entry_id, zone)
        self._attr_unique_id = f"{zone_key}:room_climate"
        self._attr_device_info = zone_device_info(self._entry_id, zone)
        self._target_supported = zone in coordinator.target_zones
        self._report_only_target = (self._target_supported
                                    and coordinator.local_read_offset(zone, _TARGET) is None
                                    and coordinator.read_offset(zone, _TARGET) is not None)
        # Keep legacy feature advertisement outside the commissioned S01 change.
        self._attr_supported_features = (
            ClimateEntityFeature.TARGET_TEMPERATURE
            if zone != "S01" and self._target_supported and coordinator._is_active() and coordinator.room_present(zone)
            and coordinator.local_read_offset(zone, _TARGET) is not None
            else ClimateEntityFeature(0)
        )

    @property
    def supported_features(self) -> ClimateEntityFeature:
        if (self._zone == "S01" or self._report_only_target) and self._room_limits() is not None:
            return ClimateEntityFeature.TARGET_TEMPERATURE
        return self._attr_supported_features

    def _room_limits(self):
        display_checked = self._zone == 'S01' or self._report_only_target
        name = 'room_target_display_limits' if display_checked else 'room_target_limits'
        limits = getattr(self._coordinator, name, None)
        return limits(self._zone) if limits is not None else None

    @property
    def min_temp(self) -> float:
        rules = self._room_limits()
        return rules.minimum / 10 if rules is not None else super().min_temp

    @property
    def max_temp(self) -> float:
        rules = self._room_limits()
        return rules.maximum / 10 if rules is not None else super().max_temp

    @property
    def target_temperature_step(self) -> float | None:
        rules = self._room_limits()
        return rules.step / 10 if rules is not None else super().target_temperature_step

    @property
    def hvac_mode(self) -> HVACMode | None:
        """Project configured Master context, not a per-room setting or demand."""
        return _MASTER_HVAC_MODES.get(self._coordinator.room_master_mode(self._zone))

    @property
    def hvac_modes(self) -> list[HVACMode]:
        # These are display choices only; every service request is refused.
        if not self._coordinator._is_active() or not self._coordinator.room_present(self._zone):
            return []
        return list(_DISPLAY_MODES)

    def set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Refuse every intent, including the displayed mode accepted by HA validation."""
        raise ServiceValidationError(_MODE_REFUSED)

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        self.set_hvac_mode(hvac_mode)

    def _reported_temperature(self, kind: MeasurementKind):
        coordinator = self._coordinator
        if not coordinator._is_active() or not coordinator.room_present(self._zone):
            return None
        identity = "site_" + stable_sensor_id(self._zone, kind.value)
        model = coordinator.model
        state = model.inventory.get(identity)
        if state is None or not state.available or not model.has_owner_proof(identity):
            return None
        return state.value

    @property
    def native_current_temperature(self):
        return self._reported_temperature(_ROOM)

    @property
    def native_target_temperature(self):
        return self._reported_temperature(_TARGET) if self._target_supported else None

    @property
    def current_humidity(self) -> float | None:
        return self._coordinator.room_humidity(self._zone)

    @property
    def hvac_action(self) -> HVACAction | None:
        """Show reported heat demand, not configured mode or actuator position."""
        demand = self._coordinator.room_climate_heat_demand(self._zone)
        if demand is None:
            return None
        return HVACAction.HEATING if demand else HVACAction.IDLE

    @property
    def extra_state_attributes(self) -> dict[str, str | float | None]:
        target = self.native_target_temperature
        attributes = {
            "reported_room_target_c": target,
            "master_mode": self._coordinator.room_master_mode(self._zone),
            "master_mode_source": "Configured Roth Master (FC03 register 19); read-only context",
        }
        if ((self._report_only_target or (self._zone == "S01" and self._target_supported
                and self._coordinator.local_read_offset(self._zone, _TARGET) is not None))
                and not self.supported_features & ClimateEntityFeature.TARGET_TEMPERATURE):
            # Core omits target state and step without the write feature. Add
            # just the state fields; keep Core's display-unit conversion.
            attributes["temperature"] = display_temp(self.hass, target, UnitOfTemperature.CELSIUS, 0.1)
            attributes["target_temp_step"] = 0.1
        return attributes

    @property
    def available(self) -> bool:
        return any(value is not None for value in (
            self.native_current_temperature, self.native_target_temperature, self.current_humidity,
            self.hvac_action, self.hvac_mode,
        ))

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._attached = self._coordinator._is_active()

    async def async_will_remove_from_hass(self) -> None:
        self._attached = False
        await super().async_will_remove_from_hass()

    def publish_projection(self) -> None:
        if self._attached and self._coordinator._is_active():
            self.async_write_ha_state()

    def async_write_ha_state(self) -> None:
        # Fence HA's initial write as well as integration callbacks. Within the
        # active generation, still publish unavailable if a proof is invalidated.
        if self._coordinator._is_active():
            super().async_write_ha_state()

    async def async_set_temperature(self, **kwargs) -> None:
        # Validate the selector echo, but never use it to choose a transport or zone.
        selector = kwargs.get("entity_id")
        request = self._room_setpoint(kwargs)
        # _room_setpoint has already rejected anything but this one entity.
        selected_id = selector[0] if type(selector) is list else selector

        def selector_is_current() -> bool:
            return (self._attached and selected_id is not None and selected_id == self.entity_id
                    and request.entry_id == self._entry_id and request.zone == self._zone)

        try:
            if not self._coordinator.room_target_is_bound(self._zone):
                refuse_room_setpoint(request)
            await self._coordinator.async_set_room_target(request, single_entity_selected=selected_id is not None,
                                                          selector_is_current=selector_is_current)
        except (ValueError, OSError) as err:
            raise ServiceValidationError(str(err)) from err

    def set_temperature(self, **kwargs) -> None:
        """Refuse direct synchronous requests without transport or state changes."""
        request = self._room_setpoint(kwargs)
        try:
            refuse_room_setpoint(request)
        except PermissionError as err:
            raise ServiceValidationError(str(err)) from err

    def _room_setpoint(self, kwargs: dict) -> RoomSetpoint:
        if "hvac_mode" in kwargs:
            raise ServiceValidationError(_MODE_REFUSED)
        if "entity_id" in kwargs:
            # Core has already resolved this entity. Check forwarded metadata,
            # but never use it to choose an entry, zone, or transport.
            entity_id = kwargs.pop("entity_id")
            if type(entity_id) is list and len(entity_id) == 1:
                entity_id = entity_id[0]
            if type(entity_id) is not str or entity_id != getattr(self, "entity_id", None):
                raise ServiceValidationError("Roth room setpoint not applied: entity ID does not match this room")
        invalid = "Roth room setpoint not applied: supply one finite temperature only"
        if kwargs.keys() != {"temperature"} or type(kwargs["temperature"]) not in (int, float):
            raise ServiceValidationError(invalid)
        try:
            temperature_c = float(kwargs["temperature"])
        except OverflowError as err:
            raise ServiceValidationError(invalid) from err
        if not isfinite(temperature_c):
            raise ServiceValidationError(invalid)
        coordinator = self._coordinator
        if not self._target_supported or not coordinator._is_active() or not coordinator.room_present(self._zone):
            raise ServiceValidationError("Roth room setpoint not applied: no active mapped target for this room")
        return RoomSetpoint(self._entry_id, self._zone, temperature_c)
