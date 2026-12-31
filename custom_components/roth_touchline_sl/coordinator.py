"""Home Assistant coordinator for one Roth RTU entry."""
from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from time import monotonic
from uuid import uuid4

from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .const import CONF_CONFIRMED_BMS_EPOCH, CONF_SOURCE_PROFILE, DOMAIN, MeasurementKind, OWNER_RTU_PROFILE, Quality
from .commissioning import LocalAuthority, ROOM_REQUESTS, ROOM_SCOPE, peer_matches_grant
from .controls import BoundControls, _tenths
from .floor_details import FLOOR_DETAIL_KINDS, FloorDetails, valid_uint16
from .inclusion import Attribution, CandidateAddress, Observation, classify_owner_measured_word
from .master_status import MasterWord
from .model import Reading
from .naming import stable_sensor_id
from .network_settings import ROUTE_EPOCH, ReadConnection, valid_route_epoch
from .owner_rtu import RoomSetpoint, RoomTargetBinding, async_read_mapped, async_write_room_target
from .poll_schedule import Poll, PollSchedule, compile_polls, extension_poll_is_eligible
from .read_plan import ReadPlan, compile_read_plan
from .room_profile import room_profile_offset
from .rtu_controls import ZoneRegisters, control_resolver_for_entry
from .system_overview import SystemOverview, SystemSampleExpiry

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class DemandReport:
    raw: int
    rooms: frozenset[str]
    floors: frozenset[str]
    expires: float


@dataclass(frozen=True, slots=True)
class RoomDiagnosticSample:
    percent: int
    expires: float


ROOM_DIAGNOSTIC_MAX_AGE = 600.0
ROOM_DIAGNOSTIC_KINDS = frozenset({MeasurementKind.ROOM_RF_SIGNAL, MeasurementKind.ROOM_BATTERY})


class RothCoordinator(DataUpdateCoordinator):
    def __init__(self, hass, *, room_zones, discovery,
                 persistence, entry_id, transport_lock: asyncio.Lock,
                 room_target_binding: RoomTargetBinding | None = None, control_entry=None,
                 read_connection: ReadConnection | None = None, read_plan: ReadPlan | None = None, authority: LocalAuthority | None = None):
        self.discovery = discovery
        self.excluded_rooms = discovery.document.excluded
        self.room_zones = frozenset(room_zones)
        target = MeasurementKind.ROOM_TARGET
        demand = MeasurementKind.ZONE_HEAT_DEMAND
        floor = MeasurementKind.FLOOR_MEASURED
        if read_plan is not None and (read_plan.entry_id != entry_id or read_plan.connection != read_connection):
            raise ValueError("Roth read plan does not belong to this entry")
        self._read_plan = read_plan if read_plan is not None else compile_read_plan(
            entry_id, read_connection, None, selected_rooms=self.room_zones, excluded=self.excluded_rooms)
        self._demand_zones: dict[int, list[str]] = {}
        for zone, (word, _) in self._read_plan.demand.items():
            self._demand_zones.setdefault(word, []).append(zone)
        demand_slots = {zones[0] for zones in self._demand_zones.values()}
        self._window_zones: dict[int, list[str]] = {}
        for zone, (word, _) in (self._read_plan.window or {}).items():
            self._window_zones.setdefault(word, []).append(zone)
        keys = tuple(key for key in self._read_plan.legacy_sweep_keys
                     if not key[0].startswith("8ch:")
                     and (key[1] is not demand or key[0] in demand_slots))
        self.target_zones = frozenset(zone for zone in self.room_zones - self.excluded_rooms
                                      if self.read_offset(zone, target) is not None
                                      or persistence.model.has_owner_proof("site_" + stable_sensor_id(zone, target.value)))
        # Current-generation readback, never inclusion or Store.
        self._room_humidity = {}
        self._demand_reports: dict[int, DemandReport] = {}
        self._demand_timers: dict[int, asyncio.TimerHandle] = {}
        self._window_reports: dict[int, tuple[int, frozenset[str]]] = {}
        self._room_diagnostic_samples: dict[tuple[str, MeasurementKind], RoomDiagnosticSample] = {}
        self._system_expiry_timer = SystemSampleExpiry()
        self.system_overview = SystemOverview(self._read_plan.extensions,
                                              confirmed=persistence.confirmed_8ch, master_cache=persistence.master_cache,
                                              on_expire=self._system_samples_expired)
        self._floor_details = {zone: FloorDetails() for zone in self.room_zones
                               if self.read_offset(zone, floor) is not None}
        # Keep the old freshness ceilings independent of the new cadence.
        # Commissioned controls also use this age limit for Master identity.
        legacy_sweep = max(60.0, 5.0 * len(keys))
        self._demand_max_age = legacy_sweep + 26.0
        self._poll_schedule = PollSchedule(compile_polls(
            self._read_plan, identity_interval=legacy_sweep if authority is not None else None,
            legacy_sweep=legacy_sweep,
        ))
        super().__init__(hass, logger=_LOGGER, name="Roth Touchline SL RTU")
        self._owner_hass = hass
        self.profile = OWNER_RTU_PROFILE
        self.generation = uuid4().hex
        self.config_entry_id = entry_id
        self.persistence = persistence
        self.model = persistence.model
        self._freshness_sequence = self.model.next_freshness() - 1
        self._observations = deque()
        self._room_projection_listeners = set()
        self._floor_demand_listeners: dict[str, set[Callable[[], None]]] = {}
        # Last attempted room/floor diagnostics only; never a second admission lane.
        self.measurement_diagnostics = {}
        self._transport_lock = transport_lock
        self._poll_task: asyncio.Task | None = None
        self._polling = False
        self._startup_poll_deferred = False
        self._control_entry = control_entry
        self._read_connection = read_connection
        self._authority = authority
        self.bound_controls = BoundControls(
            self, control_entry, floor_resolver=lambda: control_resolver_for_entry(hass, self),
            floor_route_is_current=lambda: self._authority is not None and self._read_route_is_current(),
        )

    def set_startup_poll_deferred(self, deferred: bool) -> None:
        """Fence scheduled polls until the restored platform setup completes."""
        self._startup_poll_deferred = deferred

    def start_polling(self) -> None:
        """Start the sole scheduler after the first refresh and platform setup."""
        if self._poll_task is None and self._read_route_is_current():
            self._poll_task = asyncio.create_task(self._async_poll_loop())

    async def _async_poll_loop(self) -> None:
        while self._read_route_is_current():
            now = monotonic()
            poll, deadline = self._poll_schedule.select(now, self._poll_is_eligible, self._poll_recurs)
            if poll is not None and not self._polling:
                await self.async_refresh()
                await asyncio.sleep(0)  # Let evidence and transport waiters proceed.
            else:
                # Discovery can change eligibility without waking the runner.
                # Recheck it without scheduling any wire requests.
                await asyncio.sleep(1 if self._polling else min(1.0, max(0.0, deadline - now)))

    def read_offset(self, zone: str, kind: MeasurementKind | int) -> int | None:
        return self._read_plan.offset((zone, kind))

    def local_read_offset(self, zone: str, kind: MeasurementKind) -> int | None:
        return self._read_plan.local_zone_offset((zone, kind))

    def room_present(self, zone: str) -> bool:
        zone = zone.upper()
        room = MeasurementKind.ROOM_MEASURED.value
        return (zone in self.room_zones and self.discovery.document.contains(room, zone)
                and self.model.has_owner_proof("site_" + stable_sensor_id(zone, room)))

    def _reported_room_target(self, zone: str) -> int | None:
        if (not self._is_active() or zone not in self.room_zones or zone not in self.target_zones
                or not self.room_present(zone)):
            return None
        target = (zone, MeasurementKind.ROOM_TARGET)
        if (self._read_plan.local_zone_offset(target) is None
                and self._read_plan.profile_zone_offset(target) is None):
            return None
        key = 'site_' + stable_sensor_id(zone, MeasurementKind.ROOM_TARGET.value)
        state = self.model.inventory.get(key)
        if state is None or not state.available or not self.model.has_owner_proof(key):
            return None
        try:
            value = _tenths(state.value)
        except ValueError:
            return None
        return value if ROOM_REQUESTS.accepts(value) else None

    def _read_route_is_current(self) -> bool:
        entry = self._control_entry
        if (not self._is_active() or entry is None or entry.entry_id != self.config_entry_id
                or entry.data.get(CONF_SOURCE_PROFILE) != self.profile):
            return False
        try:
            return ReadConnection.from_data(entry.data) == self._read_connection
        except ValueError:
            return False

    def _room_grant(self, zone: str):
        return self._authority.current(self, zone, ROOM_SCOPE) if self._authority is not None else None

    def _confirmed_room_offset(self, zone: str) -> int | None:
        """Bind a detected room to its confirmed route, not to cached target data."""
        if not self._read_route_is_current():
            return None
        data = self._control_entry.data
        epoch = data.get(ROUTE_EPOCH)
        offset = room_profile_offset(zone)
        if (not valid_route_epoch(epoch) or data.get(CONF_CONFIRMED_BMS_EPOCH) != epoch
                or offset is None or self._read_plan.profile_zone_offset((zone, MeasurementKind.ROOM_TARGET)) != offset
                or zone not in self._read_plan.selected_zones or not self.room_present(zone)):
            return None
        return offset

    def room_target_limits(self, zone: str):
        if self._confirmed_room_offset(zone) is not None:
            return ROOM_REQUESTS
        if self.local_read_offset(zone, MeasurementKind.ROOM_TARGET) is None:
            return None
        return ROOM_REQUESTS if self._room_grant(zone) is not None and self._reported_room_target(zone) is not None else None

    def room_target_is_bound(self, zone: str) -> bool:
        return self.room_target_limits(zone) is not None

    def room_target_display_limits(self, zone: str):
        """Show capability from loaded evidence; a service must check a fresh target before sending."""
        if self._confirmed_room_offset(zone) is not None:
            return ROOM_REQUESTS
        if (self._authority is None or self._reported_room_target(zone) is None
                or self.local_read_offset(zone, MeasurementKind.ROOM_TARGET) != ZoneRegisters.for_zone(zone).room
                or not self._authority.can_advertise(self, zone, ROOM_SCOPE)):
            return None
        return ROOM_REQUESTS

    async def async_set_room_target(self, request: RoomSetpoint, *, single_entity_selected: bool = False,
                                    selector_is_current: Callable[[], bool] | None = None) -> None:
        if single_entity_selected is not True or selector_is_current is None:
            raise PermissionError('Roth room setpoint not applied: select exactly one room entity')
        offset = self._confirmed_room_offset(request.zone)
        if offset is not None:
            await self._async_set_profile_room_target(request, selector_is_current, offset)
        else:
            await self._async_set_commissioned_room_target(request, selector_is_current)

    async def _async_set_profile_room_target(self, request: RoomSetpoint, selector_is_current, offset: int) -> None:
        wanted = _tenths(request.temperature_c)
        if not ROOM_REQUESTS.accepts(wanted):
            raise ValueError('Roth room setpoint not applied: outside approved bounds or step')
        connection = self._read_connection
        generation = self.generation
        epoch = self._control_entry.data.get(ROUTE_EPOCH)

        def active() -> bool:
            return (request.entry_id == self.config_entry_id and self.generation == generation
                    and self._control_entry.data.get(ROUTE_EPOCH) == epoch
                    and selector_is_current() is True and self._confirmed_room_offset(request.zone) == offset)

        async def authorize():
            if not active():
                raise PermissionError('Roth room setpoint not sent: selected room or equipment changed')

        async def connect():
            return await asyncio.open_connection(connection.host, connection.port)

        binding = RoomTargetBinding(self.config_entry_id, request.zone, offset, ROOM_REQUESTS, connect,
                                    self._read_plan, automatic_profile=True)
        reading = await async_write_room_target(
            request, binding, self._transport_lock, active,
            accept_effective_readback=True, authorize=authorize,
        )
        self._publish_room_result(request, reading, ROOM_REQUESTS, wanted, active)

    async def _async_set_commissioned_room_target(self, request: RoomSetpoint,
                                                  selector_is_current: Callable[[], bool]) -> None:
        grant = self._room_grant(request.zone)
        limits = self.room_target_limits(request.zone)
        if grant is None or limits is None or grant.entry_id != request.entry_id:
            raise PermissionError('Roth room setpoint not applied: no available reported target on the commissioned route')
        offset = self.local_read_offset(request.zone, MeasurementKind.ROOM_TARGET)
        if offset is None or offset != ZoneRegisters.for_zone(request.zone).room:
            raise PermissionError('Roth room setpoint not applied: unsupported target register')
        wanted = _tenths(request.temperature_c)
        if not limits.accepts(wanted):
            raise ValueError('Roth room setpoint not applied: outside approved bounds or step')

        async def connect():
            reader, writer = await asyncio.open_connection(grant.connection.host, grant.connection.port)
            if peer_matches_grant(writer, grant):
                return reader, writer
            writer.close()
            raise PermissionError('Roth room setpoint not sent: connection peer differs from commissioning')

        async def authorize():
            await self._authority.require_current(self, request.zone, ROOM_SCOPE, grant)

        binding = RoomTargetBinding(self.config_entry_id, request.zone, offset, limits, connect, self._read_plan)
        generation = self.generation

        def active() -> bool:
            return (self.generation == generation and self.config_entry_id == request.entry_id
                    and self._room_grant(request.zone) is grant and selector_is_current() is True
                    and self._reported_room_target(request.zone) is not None)

        # The shared writer takes the transport lock, then checks active again
        # after opening the exact route and before sending the single change.
        if not active():
            raise PermissionError('Roth room setpoint not applied: selected room is no longer active')
        reading = await async_write_room_target(
            request, binding, self._transport_lock, active,
            reported_target=lambda: self._reported_room_target(request.zone), accept_effective_readback=True,
            authorize=authorize,
        )
        self._publish_room_result(request, reading, limits, wanted, active)

    def _publish_room_result(self, request: RoomSetpoint, reading: Reading, limits, wanted: int, active) -> None:
        if not active():
            raise ValueError('Roth room setpoint result unknown: selected room changed before confirmation')
        if not limits.accepts(reading.value):
            raise ValueError('Roth room setpoint result unknown: readback is outside the approved room range')
        self._queue_measurement(request.zone, MeasurementKind.ROOM_TARGET, reading)
        self.async_update_listeners()
        if reading.value != wanted:
            raise ValueError(f'Roth room setpoint not confirmed: controller reported a different target '
                             f'({reading.value / 10:.1f} °C)')

    def floor_discovery_allowed(self, zone: str) -> bool:
        zone = zone.upper()
        floor = MeasurementKind.FLOOR_MEASURED
        return (self.room_present(zone) and (self.read_offset(zone, floor) is not None
                or self.model.has_owner_proof("site_" + stable_sensor_id(zone, floor.value))))

    def room_humidity(self, zone: str) -> float | None:
        if not self._is_active() or not self.room_present(zone):
            return None
        return self._room_humidity.get(zone)

    def room_master_mode(self, zone: str) -> str:
        if not self._is_active() or zone not in self.room_zones or not self.room_present(zone):
            return "unknown"
        return self.system_overview.master_configured_mode or "unknown"

    def _floor_admitted(self, zone: str) -> bool:
        floor = MeasurementKind.FLOOR_MEASURED.value
        return (zone in self._floor_details and self.floor_discovery_allowed(zone)
                and self.discovery.document.contains(floor, zone)
                and self.model.has_owner_proof("site_" + stable_sensor_id(zone, floor)))

    def _eligible_demand_zones(self, word: int) -> tuple[str, ...]:
        return tuple(zone for zone in self._demand_zones[word] if self.room_present(zone))

    def _heat_demand(self, zone: str, *, floor: bool = False) -> bool | None:
        channel = self._read_plan.demand.get(zone)
        if channel is None:
            return None
        word, bit = channel
        report = self._demand_reports.get(word)
        if report is None or monotonic() >= report.expires:
            return None
        consumers = report.floors if floor else report.rooms
        return bool(report.raw & (1 << bit)) if zone in consumers else None

    def room_heat_demand(self, zone: str) -> bool | None:
        if not self._is_active() or zone not in self.room_zones or not self.room_present(zone):
            return None
        return self._heat_demand(zone)

    def room_climate_heat_demand(self, zone: str) -> bool | None:
        """Keep the legacy climate action projection limited to explicit local maps."""
        key = (zone.upper(), MeasurementKind.ZONE_HEAT_DEMAND)
        if self._read_plan.local_zone_offset(key) is None:
            return None
        return self.room_heat_demand(zone)

    def room_window_state(self, zone: str) -> str | None:
        """Return only the latest successful controller-reported selected-zone bit."""
        zone = zone.upper()
        binding = (self._read_plan.window or {}).get(zone)
        if (not self._is_active() or binding is None or zone not in self.room_zones
                or zone in self.excluded_rooms or not self.room_present(zone)):
            return None
        word, bit = binding
        report = self._window_reports.get(word)
        if report is None or zone not in report[1]:
            return None
        return "open" if report[0] & (1 << bit) else "closed"

    def _eligible_window_zones(self, word: int) -> tuple[str, ...]:
        return tuple(zone for zone in self._window_zones[word] if self.room_present(zone))

    def _room_diagnostic_poll_eligible(self, zone: str, kind: MeasurementKind) -> bool:
        if (kind not in ROOM_DIAGNOSTIC_KINDS or zone not in self.room_zones
                or zone in self.excluded_rooms or self.read_offset(zone, kind) is None
                or not self.room_present(zone)):
            return False
        room = self.model.inventory.get("site_" + stable_sensor_id(zone, MeasurementKind.ROOM_MEASURED.value))
        return room is None or room.raw_value is None or room.raw_value <= 3000

    def _observe_room_diagnostic(self, zone: str, kind: MeasurementKind, reading: Reading) -> None:
        key = (zone, kind)
        raw = reading.value
        if (reading.quality is Quality.VALID and type(raw) is int and not isinstance(raw, bool)
                and 0 <= raw <= 100):
            self._room_diagnostic_samples[key] = RoomDiagnosticSample(raw, monotonic() + ROOM_DIAGNOSTIC_MAX_AGE)
        else:
            self._room_diagnostic_samples.pop(key, None)
        self._schedule_system_expiry()

    def room_diagnostic_percent(self, zone: str, kind: MeasurementKind) -> int | None:
        zone = zone.upper()
        if (not self._is_active() or not self._room_diagnostic_poll_eligible(zone, kind)):
            return None
        room = self.model.inventory.get("site_" + stable_sensor_id(zone, MeasurementKind.ROOM_MEASURED.value))
        if room is not None and type(room.raw_value) is int and room.raw_value > 3000:
            return None
        sample = self._room_diagnostic_samples.get((zone, kind))
        if sample is None or monotonic() >= sample.expires:
            return None
        return sample.percent

    def _expire_room_diagnostics(self) -> bool:
        now = monotonic()
        expired = [key for key, sample in self._room_diagnostic_samples.items()
                   if now >= sample.expires]
        for key in expired:
            self._room_diagnostic_samples.pop(key, None)
        return bool(expired)

    def _clear_demand_word(self, word: int) -> None:
        self._demand_reports.pop(word, None)
        timer = self._demand_timers.pop(word, None)
        if timer is not None:
            timer.cancel()

    def _expire_demand_word(self, word: int, report: DemandReport) -> None:
        if not self._is_active() or self._demand_reports.get(word) is not report:
            return
        self._clear_demand_word(word)
        self.async_notify_room_projections()
        # No coordinator refresh: only floors that used this word need to publish.
        for zone in report.floors:
            if self._floor_admitted(zone):
                for listener in tuple(self._floor_demand_listeners.get(zone, ())):
                    listener()

    def async_add_floor_demand_listener(self, zone: str, listener: Callable[[], None]) -> Callable[[], None]:
        listeners = self._floor_demand_listeners.setdefault(zone.upper(), set())
        listeners.add(listener)
        return lambda: listeners.discard(listener)

    def floor_mode_is_mapped(self, zone: str) -> bool:
        """Check the active same-zone read binding without granting write authority."""
        return (self._read_route_is_current() and self._floor_admitted(zone)
                and self.read_offset(zone, MeasurementKind.FLOOR_MODE) == ZoneRegisters.for_zone(zone).mode)

    def floor_detail_attributes(self, zone: str) -> dict:
        zone = zone.upper()
        if not self._read_route_is_current() or not self._floor_admitted(zone):
            return FloorDetails().attributes()
        return self._floor_details[zone].attributes()

    def async_add_room_projection_listener(self, listener):
        self._room_projection_listeners.add(listener)
        return lambda: self._room_projection_listeners.discard(listener)

    def async_notify_room_projections(self) -> None:
        """Publish after the sensor evidence lane has updated the shared model."""
        if self._is_active():
            for listener in tuple(self._room_projection_listeners):
                listener()

    async def async_drain(self) -> None:
        """Called after authority revocation; no new sends or mirror requests."""
        self._system_expiry_timer.close()
        if self._poll_task is not None:
            self._poll_task.cancel()
            await asyncio.gather(self._poll_task, return_exceptions=True)
            self._poll_task = None
        self._room_projection_listeners.clear()
        self._floor_demand_listeners.clear()
        self._room_humidity.clear()
        for word in tuple(self._demand_reports):
            self._clear_demand_word(word)
        self._room_diagnostic_samples.clear()
        self._window_reports.clear()
        self.system_overview.clear_current()
        self._floor_details.clear()
        await self.discovery.async_close()
        async with self._transport_lock:
            self._observations.clear()
        await self.persistence.async_flush()

    def _is_active(self) -> bool:
        domain = self._owner_hass.data.get(DOMAIN, {})
        return (domain.get(self.config_entry_id) is self
                and domain.get("_active_generations", {}).get(self.config_entry_id) == self.generation)

    def take_observations(self) -> tuple[tuple[Observation, None, None], ...]:
        observations = tuple(self._observations)
        self._observations.clear()
        return observations

    def _poll_is_eligible(self, poll: Poll) -> bool:
        zone, kind = poll.keys[0]
        if kind is MeasurementKind.ZONE_HEAT_DEMAND:
            word, _ = self._read_plan.demand[zone]
            return bool(self._eligible_demand_zones(word))
        if kind is MeasurementKind.WINDOW_STATE:
            word, _ = self._read_plan.window[zone]
            return bool(self._eligible_window_zones(word))
        if kind in ROOM_DIAGNOSTIC_KINDS:
            return self._room_diagnostic_poll_eligible(zone, kind)
        if kind in FLOOR_DETAIL_KINDS:
            return self._floor_admitted(zone)
        if zone.startswith("8ch:"):
            return extension_poll_is_eligible(poll, self._read_plan.extensions,
                                              self.system_overview.fresh_slots)
        return zone == "master" or kind is MeasurementKind.ROOM_MEASURED or self.room_present(zone)

    def _poll_recurs(self, poll: Poll) -> bool:
        return not poll.identity or (
            self._authority is not None and self._authority.reviewed_grant(self) is not None
        )

    async def _async_update_data(self):
        if self._startup_poll_deferred or self._polling or not self._read_route_is_current():
            return {}
        poll, _ = self._poll_schedule.select(monotonic(), self._poll_is_eligible, self._poll_recurs)
        if poll is None:
            return {}
        first_send = None
        resolved = False

        def sent():
            nonlocal first_send
            first_send = monotonic()

        self._polling = True
        try:
            zone, kind = poll.keys[0]
            if kind is MeasurementKind.ZONE_HEAT_DEMAND:
                word, _ = self._read_plan.demand[zone]
                return await self._async_read_demand(word, self._eligible_demand_zones(word))
            if kind is MeasurementKind.WINDOW_STATE:
                word, _ = self._read_plan.window[zone]
                return await self._async_read_window(word, self._eligible_window_zones(word))
            readings = {}
            for key in poll.keys:
                if not self._read_route_is_current():
                    return {}
                # Keep one request per lock acquisition. A control waiting for
                # transport need not wait for the rest of a composite field.
                options = ({"on_first_send": sent}
                           if first_send is None and self._poll_schedule.needs_send_time(poll) else {})
                readings.update(await async_read_mapped(
                    (key,), self._transport_lock, self._read_route_is_current,
                    connection=self._read_connection, read_plan=self._read_plan, **options,
                ))
            published = self._publish_poll_readings(readings)
            if poll.static and all(key in published for key in poll.keys):
                resolved = self.system_overview.master.has_current_field_for(MasterWord(kind))
            return published
        finally:
            self._poll_schedule.complete(poll, monotonic(), first_send=first_send, resolved=resolved)
            self._polling = False

    def _publish_poll_readings(self, readings):
        if not self._read_route_is_current():
            return {}
        for (zone, kind), reading in readings.items():
            if zone == "master" or zone.startswith("8ch:"):
                self._observe_system_word(int(kind), reading)
                new_slots = set(self.system_overview.confirmed_slots) - self.persistence.confirmed_8ch
                if new_slots:
                    self.persistence.confirmed_8ch.update(new_slots)
                    self.persistence.schedule_save_if_changed()
                continue
            if kind is MeasurementKind.ROOM_HUMIDITY:
                raw = reading.value
                if reading.quality is Quality.VALID and type(raw) is int and 0 <= raw <= 1000:
                    self._room_humidity[zone] = raw / 10
                else:
                    self._room_humidity.pop(zone, None)
                continue
            if kind in FLOOR_DETAIL_KINDS:
                if self._floor_admitted(zone):
                    self._floor_details[zone].observe(kind, reading)
                continue
            if kind in ROOM_DIAGNOSTIC_KINDS:
                self._observe_room_diagnostic(zone, kind, reading)
                continue
            self._queue_measurement(zone, kind, reading)
        return readings

    async def _async_read_window(self, word: int, zones: tuple[str, ...]):
        key = (zones[0], MeasurementKind.WINDOW_STATE)
        readings = await async_read_mapped((key,), self._transport_lock, self._read_route_is_current,
                                           connection=self._read_connection, read_plan=self._read_plan)
        self._window_reports.pop(word, None)
        if not self._read_route_is_current():
            return {}
        reading = readings.get(key)
        raw = valid_uint16(reading) if reading is not None else None
        if raw is not None:
            eligible = frozenset(zones) & frozenset(self._eligible_window_zones(word))
            if eligible:
                self._window_reports[word] = (raw, eligible)
        return readings

    def _system_samples_expired(self, _slots) -> None:
        if self._is_active():
            self.async_update_listeners()

    def _schedule_system_expiry(self) -> None:
        deadlines = [deadline for deadline in (
            self.system_overview.freshness_deadline(),
            min((sample.expires for sample in self._room_diagnostic_samples.values()), default=None),
        ) if deadline is not None]
        if deadlines and self._is_active():
            self._system_expiry_timer.schedule(
                asyncio.get_running_loop(), min(deadlines) - monotonic(), self._expire_system_samples,
            )
        else:
            self._system_expiry_timer.cancel_pending()

    def _expire_system_samples(self) -> None:
        if not self._is_active():
            return
        self.system_overview.expire()
        diagnostics_expired = self._expire_room_diagnostics()
        self._schedule_system_expiry()
        if diagnostics_expired:
            self.async_update_listeners()

    def _observe_system_word(self, offset: int, reading: Reading) -> None:
        updated = self.system_overview.observe(offset, reading)
        self._schedule_system_expiry()
        if updated:
            self.persistence.master_cache = self.system_overview.master.snapshot()
            self.persistence.schedule_save_if_changed()

    def _queue_measurement(self, zone: str, kind: MeasurementKind, reading: Reading) -> None:
        identity = "site_" + stable_sensor_id(zone, kind.value)
        self._freshness_sequence += 1
        offset = self.read_offset(zone, kind)
        confirmed_profile = (kind in (MeasurementKind.ROOM_MEASURED, MeasurementKind.FLOOR_MEASURED)
                             and offset is not None and self.local_read_offset(zone, kind) is None)
        if kind is not MeasurementKind.ROOM_TARGET:
            reason = reading.quality.value
            if reading.quality is Quality.VALID:
                reason = classify_owner_measured_word(reading.value, confirmed_profile=confirmed_profile)
            self.measurement_diagnostics[(zone, kind)] = (reading.value, reason, self._freshness_sequence)
        established = self.model.inventory.get(identity)
        if reading.quality is Quality.VALID:
            if offset is None:
                return
            parent, module = f"rtu-entry:{self.config_entry_id}", "configured-entry"
            channel = f"{zone}:{kind.value}"
            candidate = CandidateAddress("owner-rtu-holding", str(offset))
            previous = established.attribution if established is not None else None
            if (previous is not None and previous.owner_rtu and previous.identity == identity
                    and previous.channel == channel and previous.candidate == candidate
                    and previous.module_identity == "configured-unit-1"
                    and previous.parent.startswith("rtu:") and previous.parent.endswith(":unit1")):
                # A retained read identity is not a route or grant.
                parent, module = previous.parent, previous.module_identity
            attr = Attribution(
                identity=identity, parent=parent, channel=channel, candidate=candidate,
                evidence_id=f"poll-{self._freshness_sequence}", synthetic=False,
                module_identity=module, parent_present=True, channel_typed=True,
            )
        else:
            if established is None:
                return
            attr = established.attribution
        self._observations.append((Observation(attr, reading.value, reading.quality.value,
                                               reading.quality is Quality.VALID,
                                               self._freshness_sequence, confirmed_profile=confirmed_profile), None, None))

    async def _async_read_demand(self, word: int, rooms: tuple[str, ...]):
        key = (rooms[0], MeasurementKind.ZONE_HEAT_DEMAND)
        # A floor must have its own proof at request and response time; room
        # action does not depend on that floor proof.
        floors = frozenset(zone for zone in rooms if self._floor_admitted(zone))
        expires = monotonic() + self._demand_max_age
        readings = await async_read_mapped((key,), self._transport_lock, self._read_route_is_current,
                                           connection=self._read_connection, read_plan=self._read_plan)
        if not self._read_route_is_current():
            return {}
        self._clear_demand_word(word)
        reading = readings.get(key)
        raw = valid_uint16(reading) if reading is not None else None
        delay = expires - monotonic()
        if raw is not None and delay > 0:
            eligible = frozenset(rooms) & frozenset(self._eligible_demand_zones(word))
            report = DemandReport(raw, eligible, frozenset(zone for zone in floors & eligible
                                                          if self._floor_admitted(zone)), expires)
            self._demand_reports[word] = report
            self._demand_timers[word] = asyncio.get_running_loop().call_later(
                delay, self._expire_demand_word, word, report,
            )
        return readings
