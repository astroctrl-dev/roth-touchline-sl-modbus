"""Guarded control transactions for an exact approved Master and zone."""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field, replace
from enum import Enum
from math import isfinite
from secrets import token_urlsafe
from time import monotonic
from types import MappingProxyType
from typing import Protocol

from .commissioning import CONTROL_FIRMWARE, CONTROL_MODEL, FLOOR_SCOPE
from .const import CONF_HOST, CONF_PORT, CONF_SOURCE_PROFILE, OWNER_RTU_PROFILE
from .network_settings import valid_route_epoch
from .floor_change import (FloorField, FloorModeCapability, FloorObservationRange, FloorRules, FloorSnapshot, LimitRule,
                           SINGLE_FLOOR_TYPES, SingleFloorCapability, SingleFloorProposal,
                           floor_changes_allowed, plan_floor_change, plan_single_floor_change,
                           single_floor_dependencies, validate_single_floor_state)
from .owner_rtu import RoomSetpoint
from .zone_device import zone_device_key


@dataclass(frozen=True, slots=True)
class ControlTarget:
    entry_id: str
    zone: str
    ha_device_key: str
    master_serial: str
    physical_device_id: str


@dataclass(frozen=True, slots=True)
class RoomObservation:
    target: ControlTarget
    generation: str
    sequence: int
    tenths_c: int | None
    fresh: bool


@dataclass(frozen=True, slots=True)
class FloorObservation:
    target: ControlTarget
    generation: str
    state: FloorSnapshot


@dataclass(frozen=True, slots=True)
class Endpoint:
    host: str
    port: int


@dataclass(frozen=True, slots=True)
class ModelIdentity:
    vendor: str
    model: str
    firmware: str


@dataclass(frozen=True, slots=True)
class ChannelIdentity:
    endpoint: Endpoint
    route_id: str
    master_serial: str
    model: ModelIdentity


_R2_MODEL = ModelIdentity('Roth', CONTROL_MODEL, CONTROL_FIRMWARE)


def control_route_matches_order(read_endpoint: Endpoint, read_profile: str, identity: ChannelIdentity) -> bool:
    # This is a consistency check, not the live authorization decision.
    if identity.model == _R2_MODEL:
        return (read_profile == OWNER_RTU_PROFILE and read_endpoint == identity.endpoint
                and valid_route_epoch(identity.route_id) and bool(identity.master_serial))
    return identity.endpoint != read_endpoint


class RoomChannel(Protocol):
    # An adapter must independently verify identity; copying a requested target is not proof.
    target: ControlTarget
    identity: ChannelIdentity

    async def read_target(self, generation: str) -> RoomObservation: ...

    def send_target(self, tenths_c: int) -> None:
        """The final, synchronous send on the verified channel; do not queue or await."""
        ...


FloorCallerCheck = Callable[[], Awaitable[None]]


class FloorChannel(Protocol):
    target: ControlTarget
    identity: ChannelIdentity

    async def read_floor(self, generation: str) -> FloorObservation: ...

    def send_field(self, field: str, value: int) -> None:
        """The final, synchronous send on the verified channel; do not queue or await."""
        ...


@dataclass(frozen=True, slots=True)
class RoomBinding:
    target: ControlTarget
    wire_evidence: str
    limits: LimitRule  # Canonical UI tenths, separate from wire units.
    open_channel: Callable[[], AbstractAsyncContextManager[RoomChannel]]
    identity: ChannelIdentity | None = None  # Only the offline transaction doubles omit this.


class FloorSensorType(Enum):
    CABLED = 'cabled'
    INTEGRATED_IR = 'integrated_ir'


# Roth UK L-12 8-channel manual §§2.10.3–2.10.4, and exact R2 1135010431
# rwmais160789 edition 0825 PDF §§2.10.1–2.10.3.
# These are mode capabilities for known types only, not a site binding or limit rule.
_L12_8CH_MODEL = ('Roth', 'L-12 8ch')  # Canonical profile key, not a wire string.
_VERIFIED_FLOOR_MODES = MappingProxyType({
    FloorSensorType.CABLED: frozenset({0, 1, 2}),
    FloorSensorType.INTEGRATED_IR: frozenset({0, 2}),
})


@dataclass(frozen=True, slots=True)
class FloorBinding:
    target: ControlTarget
    wire_evidence: str
    rules: FloorRules | SingleFloorCapability  # Exact rules for this floor and writable surface.
    # The resolver rebuilds the closure on each lookup. Compare the frozen target,
    # route and policy, not the identity of that closure.
    open_channel: Callable[[FloorCallerCheck], AbstractAsyncContextManager[FloorChannel]] = field(compare=False)
    identity: ChannelIdentity | None = None  # Only the offline transaction doubles omit this.
    sensor_type: FloorSensorType | None = None
    sensor_evidence: str = ''


@dataclass(frozen=True, slots=True)
class DocumentedRoom:
    physical_device_id: str
    wire_evidence: str
    limits: LimitRule


@dataclass(frozen=True, slots=True)
class DocumentedFloor:
    physical_device_id: str
    wire_evidence: str
    rules: FloorRules | SingleFloorCapability
    # Verified per physical device and zone in the reviewed profile, never
    # inferred from a measured reading, read map, or caller-provided data.
    sensor_type: FloorSensorType | None = None
    sensor_evidence: str = ''


@dataclass(frozen=True, slots=True)
class VendorProfile:
    model: ModelIdentity
    evidence: str
    # Derive exact capabilities only where this vendor profile applies.
    room_for_zone: Callable[[str], DocumentedRoom | None]
    floor_for_zone: Callable[[str], DocumentedFloor | None]


@dataclass(frozen=True, slots=True)
class ApprovedMaster:
    read_endpoint: Endpoint
    read_profile: str
    control_identity: ChannelIdentity
    connection_evidence: str
    open_room: Callable[[ControlTarget, DocumentedRoom], AbstractAsyncContextManager[RoomChannel]] | None
    open_floor: Callable[[ControlTarget, DocumentedFloor, FloorCallerCheck], AbstractAsyncContextManager[FloorChannel]] | None


def commissioned_floor_profile(model: ModelIdentity, grant) -> VendorProfile | None:
    if model != _R2_MODEL or (grant.model, grant.firmware) != (model.model, model.firmware):
        return None

    def floor_for(zone: str) -> DocumentedFloor | None:
        scope = next((scope for scope in grant.zones if (scope.zone, scope.operation) == (zone, FLOOR_SCOPE)), None)
        if scope is None:
            return None
        rules = FloorModeCapability(
            mapped_zones=frozenset({zone}), allowed_modes=_VERIFIED_FLOOR_MODES[FloorSensorType.CABLED],
            transitions=frozenset({(1, 0)}), required_source_mode=1,
            upper=FloorObservationRange(180, 500),
            evidence='Roth R2 manual: Protection uses upper; Off uses neither limit',
        )
        return DocumentedFloor(grant.serial, 'Reviewed Roth R2 floor mode', rules,
                               FloorSensorType.CABLED, scope.evidence)

    return VendorProfile(model, 'Reviewed Roth R2 cabled floor transition', lambda zone: None, floor_for)


class MasterResolver:
    def __init__(self, masters: Mapping[str, ApprovedMaster],
                 profiles: Mapping[ModelIdentity, VendorProfile] | None = None, *,
                 floor_scope_is_current: Callable[[str], bool] | None = None):
        self._masters = masters
        self._profiles = {} if profiles is None else profiles
        self._floor_scope_is_current = floor_scope_is_current

    def resolve(self, coordinator, entry, zone: str, *, floor: bool) -> RoomBinding | FloorBinding | None:
        if (entry is None or entry.entry_id != coordinator.config_entry_id or not coordinator._is_active()
                or zone not in coordinator.room_zones or not coordinator.room_present(zone)):
            return None
        if floor and self._floor_scope_is_current is not None and not self._floor_scope_is_current(zone):
            return None
        if not (coordinator._floor_admitted(zone) if floor else zone in coordinator.target_zones):
            return None
        approved = self._masters.get(entry.entry_id)
        if (approved is None or not approved.connection_evidence.strip()
                or entry.data.get(CONF_SOURCE_PROFILE) != approved.read_profile
                or Endpoint(entry.data.get(CONF_HOST), entry.data.get(CONF_PORT)) != approved.read_endpoint):
            return None
        identity = approved.control_identity
        model = identity.model
        if (not all((model.vendor, model.model, model.firmware, identity.master_serial,
                     identity.route_id, identity.endpoint.host))
                or type(identity.endpoint.port) is not int or not 1 <= identity.endpoint.port <= 65535
                or not control_route_matches_order(approved.read_endpoint, approved.read_profile, identity)):
            return None
        master = coordinator.system_overview.master
        if (master.value('technical_serial') != identity.master_serial
                or master.value('firmware_version') != model.firmware):
            return None
        profile = self._profiles.get(model)
        if profile is None or profile.model != model or not profile.evidence.strip():
            return None
        documented = profile.floor_for_zone(zone) if floor else profile.room_for_zone(zone)
        if documented is None or not documented.physical_device_id or not documented.wire_evidence.strip():
            return None
        target = ControlTarget(entry.entry_id, zone, zone_device_key(entry.entry_id, zone),
                               identity.master_serial, documented.physical_device_id)
        if floor and isinstance(documented, DocumentedFloor) and approved.open_floor is not None:
            supported_profile = ((model.vendor, model.model) == _L12_8CH_MODEL
                                 or (model == _R2_MODEL and isinstance(documented.rules, FloorModeCapability)))
            if (not supported_profile or not isinstance(documented.sensor_type, FloorSensorType)
                    or not documented.sensor_evidence.strip()
                    or zone not in documented.rules.mapped_zones):
                return None
            allowed = documented.rules.allowed_modes
            if (type(allowed) is not frozenset or any(type(mode) is not int for mode in allowed)
                    or allowed != _VERIFIED_FLOOR_MODES[documented.sensor_type]):
                return None
            return FloorBinding(target, documented.wire_evidence, documented.rules,
                                lambda require_caller: approved.open_floor(target, documented, require_caller), identity,
                                documented.sensor_type, documented.sensor_evidence)
        if not floor and isinstance(documented, DocumentedRoom) and approved.open_room is not None:
            return RoomBinding(target, documented.wire_evidence, documented.limits,
                               lambda: approved.open_room(target, documented), identity)
        return None
_ACTIVE = {0: (), 1: ('upper',), 2: ('upper', 'lower')}
_DRAFT_LIFETIME = 45  # UI snapshot lifetime, not a device value or timing assumption.


@dataclass(frozen=True, slots=True)
class _Draft:
    token: str
    expires: float
    observation: FloorObservation
    binding: FloorBinding


def _tenths(value: object) -> int:
    if type(value) not in (int, float):
        raise ValueError('supply a finite Celsius temperature')
    try:
        scaled = float(value) * 10
    except OverflowError as err:
        raise ValueError('temperature out of range') from err
    if not isfinite(scaled):
        raise ValueError('temperature out of range')
    ticks = round(scaled)
    if abs(scaled - ticks) > 1e-8:
        raise ValueError('temperature is not an exact tenth of a degree')
    return ticks


def floor_proposal(data: Mapping) -> dict[str, int] | SingleFloorProposal:
    if set(data) == {'field', 'value'}:
        field = FloorField(data['field'])
        value = data['value']
        if field is FloorField.MODE:
            if type(value) is not int or value not in _ACTIVE:
                raise ValueError('supply a supported floor mode number')
        else:
            value = _tenths(value)
        return SingleFloorProposal(field, value)
    mode = data.get('mode')
    if type(mode) is not int or mode not in _ACTIVE or set(data) != {'mode', *_ACTIVE[mode]}:
        raise ValueError('supply exactly the fields used by the selected floor mode')
    return {'mode': mode, **{field: _tenths(data[field]) for field in _ACTIVE[mode]}}


class BoundControls:
    def __init__(self, coordinator, entry, *, resolver: MasterResolver | None = None,
                 floor_resolver: Callable[[], MasterResolver] | None = None,
                 floor_route_is_current: Callable[[], bool] | None = None) -> None:
        self.coordinator = coordinator
        self.entry = entry
        self._resolver = resolver if resolver is not None else MasterResolver({})
        self._floor_resolver_factory = floor_resolver
        self._floor_resolver: MasterResolver | None = None
        self._floor_route_is_current = floor_route_is_current
        self._drafts: dict[str, _Draft] = {}

    def _active(self, target: ControlTarget, *, floor: bool = False) -> bool:
        if floor and not self._floor_route_allowed():
            return False
        c = self.coordinator
        return (self.entry is not None and self.entry.entry_id == c.config_entry_id == target.entry_id
                and target.ha_device_key == zone_device_key(c.config_entry_id, target.zone)
                and bool(target.master_serial and target.physical_device_id)
                and c._is_active() and target.zone in c.room_zones and c.room_present(target.zone)
                and (c._floor_admitted(target.zone) if floor else target.zone in c.target_zones)
                # Never authorize from startup cache or configured room membership alone.
                and c.system_overview.master.value('technical_serial') == target.master_serial)

    def _floor_route_allowed(self) -> bool:
        return self._floor_route_is_current is None or self._floor_route_is_current()

    def _lookup(self, zone: str, *, floor: bool = False) -> RoomBinding | FloorBinding | None:
        if floor and not self._floor_route_allowed():
            return None
        resolver = self._resolver
        if floor and self._floor_resolver_factory is not None:
            if self._floor_resolver is None:
                self._floor_resolver = self._floor_resolver_factory()
            resolver = self._floor_resolver
        binding = resolver.resolve(self.coordinator, self.entry, zone, floor=floor)
        if (binding is None or binding.target.zone != zone or not binding.wire_evidence.strip()
                or not self._active(binding.target, floor=floor)):
            return None
        return binding

    def room_limits(self, zone: str) -> LimitRule | None:
        binding = self._lookup(zone)
        return binding.limits if isinstance(binding, RoomBinding) else None

    def room_is_bound(self, zone: str) -> bool:
        return self.room_limits(zone) is not None

    def floor_is_available(self, zone: str) -> bool:
        return self.entry is not None and floor_changes_allowed(self.entry) and self._lookup(zone, floor=True) is not None

    def _check_channel(self, binding, channel, *, floor: bool = False, check_permission: bool = True) -> None:
        if (channel.target != binding.target or not self._active(binding.target, floor=floor)
                or (binding.identity is not None and (
                    getattr(channel, 'identity', None) != binding.identity
                    or self.coordinator.system_overview.master.value('firmware_version') != binding.identity.model.firmware))
                or (floor and check_permission and not floor_changes_allowed(self.entry))):
            raise PermissionError('Roth control blocked: target or permission is no longer valid')

    async def async_room_target(self, request: RoomSetpoint) -> int:
        binding = self._lookup(request.zone)
        if not isinstance(binding, RoomBinding) or request.entry_id != binding.target.entry_id:
            raise PermissionError('Roth room setpoint not applied: no verified write binding')
        wanted = _tenths(request.temperature_c)
        if not binding.limits.accepts(wanted):
            raise ValueError('Roth room setpoint not applied: outside approved bounds or step')
        c = self.coordinator
        async with c._transport_lock:
            if not self._active(binding.target):
                raise PermissionError('Roth room setpoint not applied: inactive target')
            async with binding.open_channel() as channel:
                self._check_channel(binding, channel)
                before = await channel.read_target(c.generation)
                if (before.target != binding.target or before.generation != c.generation
                        or before.fresh is not True or type(before.sequence) is not int
                        or not binding.limits.accepts(before.tenths_c)):
                    raise ValueError('Roth room setpoint not applied: no fresh target reading')
                self._check_channel(binding, channel)  # Synchronous final send, with no await gap.
                if before.tenths_c == wanted:
                    return before.tenths_c
                try:
                    channel.send_target(wanted)
                except OSError:
                    pass  # Attempt one authoritative readback; never send again.
                try:
                    after = await channel.read_target(c.generation)
                except OSError as err:
                    raise ValueError('Roth room setpoint result unknown: no valid readback') from err
                self._check_channel(binding, channel)
                if (after.target != binding.target or after.generation != c.generation or after.fresh is not True
                        or type(after.sequence) is not int or after.sequence <= before.sequence
                        or not binding.limits.accepts(after.tenths_c)):
                    raise ValueError('Roth room setpoint result unknown: no valid readback')
                if after.tenths_c != wanted:
                    raise ValueError('Roth room setpoint not confirmed: controller reported a different target')
                return after.tenths_c

    async def _read_floor(self, binding, channel, *, after: int = -1) -> FloorObservation:
        self._check_channel(binding, channel, floor=True, check_permission=False)
        observed = await channel.read_floor(self.coordinator.generation)
        self._check_channel(binding, channel, floor=True, check_permission=False)
        state = observed.state
        if (observed.target != binding.target or observed.generation != self.coordinator.generation
                or state.fresh is not True or type(state.sequence) is not int or state.sequence <= after
                or type(state.mode) is not int or state.mode not in _ACTIVE
                or (binding.rules.allowed_modes is not None and state.mode not in binding.rules.allowed_modes)):
            raise ValueError('Roth floor change: no fresh supported mode readback for this target')
        return observed

    def _floor_binding(self, zone: str) -> FloorBinding:
        binding = self._lookup(zone, floor=True)
        if (not isinstance(binding, FloorBinding) or zone not in binding.rules.mapped_zones
                or not floor_changes_allowed(self.entry)):
            raise PermissionError('Roth floor change not applied: permission or verified floor binding is missing')
        return binding

    def _check_floor_binding(self, binding: FloorBinding) -> None:
        if self._floor_binding(binding.target.zone) != binding:
            raise PermissionError('Roth floor change not applied: verified floor policy changed')

    def _single_snapshot(self, rules: SingleFloorCapability, state: FloorSnapshot) -> dict:
        validate_single_floor_state(rules, state, for_edit=True)
        mode_choices = [state.mode]
        if isinstance(rules, FloorModeCapability):
            for mode in sorted(rules.allowed_modes - {state.mode}):
                try:
                    plan_single_floor_change(rules, state, SingleFloorProposal(FloorField.MODE, mode))
                except ValueError:
                    continue
                mode_choices.append(mode)
        values = {rules.field.value: getattr(state, rules.field.value) / 10} if rules.field is not FloorField.MODE else {}
        return {'mode': state.mode, 'allowed_modes': sorted(mode_choices), 'editable_field': rules.field.value, **values}

    @staticmethod
    def _plan_floor(binding: FloorBinding, state: FloorSnapshot, proposed) -> tuple[tuple[str, int], ...]:
        if isinstance(binding.rules, SINGLE_FLOOR_TYPES):
            if not isinstance(proposed, SingleFloorProposal):
                raise ValueError('supply only the verified floor field')
            return plan_single_floor_change(binding.rules, state, proposed)
        if not isinstance(proposed, Mapping):
            raise ValueError('supply a complete verified floor proposal')
        return plan_floor_change(binding.target.zone, allowed=True, admitted=True, expected=state, current=state,
                                 proposed=proposed, rules=binding.rules)

    async def async_floor_snapshot(self, zone: str, *, require_caller: FloorCallerCheck) -> dict:
        async with self.coordinator._transport_lock:
            await require_caller()
            binding = self._floor_binding(zone)
            async with binding.open_channel(require_caller) as channel:
                self._check_channel(binding, channel, floor=True)
                observed = await self._read_floor(binding, channel)
                await require_caller()
                self._check_channel(binding, channel, floor=True)
                self._check_floor_binding(binding)
                state = observed.state
                if isinstance(binding.rules, SINGLE_FLOOR_TYPES):
                    view = self._single_snapshot(binding.rules, state)
                else:
                    values = {field: getattr(state, field) for field in _ACTIVE[state.mode]}
                    # Validate the actual active limits even for an unchanged draft.
                    self._plan_floor(binding, state, {'mode': state.mode, **values})
                    view = {'mode': state.mode, 'allowed_modes': [mode for mode in _ACTIVE if binding.rules.allows_mode(mode)],
                            **{key: value / 10 for key, value in values.items()}}
                token = token_urlsafe(24)
                self._drafts[zone] = _Draft(token, monotonic() + _DRAFT_LIFETIME, observed, binding)
                return {'token': token, **view}

    async def async_apply_floor(self, zone: str, token: str, proposed: Mapping[str, int] | SingleFloorProposal,
                                *, require_caller: FloorCallerCheck) -> dict:
        async with self.coordinator._transport_lock:
            await require_caller()
            binding = self._floor_binding(zone)
            draft = self._drafts.get(zone)
            if (draft is None or token != draft.token or monotonic() >= draft.expires
                    or draft.binding != binding or draft.observation.target != binding.target
                    or draft.observation.generation != self.coordinator.generation):
                raise ValueError('Roth floor change not applied: stale floor draft')
            del self._drafts[zone]  # Consume on attempt, including mismatch or partial outcome.
            previous = draft.observation.state
            # Reject malformed, out-of-range or unsafe draft before opening the channel.
            steps = self._plan_floor(binding, previous, proposed)
            if not steps:
                return {'fields': {}}
            async with binding.open_channel(require_caller) as channel:
                self._check_channel(binding, channel, floor=True)
                state = (await self._read_floor(binding, channel, after=previous.sequence)).state
                single = isinstance(binding.rules, SINGLE_FLOOR_TYPES)
                dependencies = (single_floor_dependencies(binding.rules, previous.mode) if single
                                else _ACTIVE[previous.mode])
                if (monotonic() >= draft.expires or state.mode != previous.mode
                        or any(getattr(state, field) != getattr(previous, field) for field in dependencies)):
                    raise ValueError('Roth floor change not applied: floor changed since the draft')
                # Recheck the complete transition against the newly verified state.
                steps = self._plan_floor(binding, state, proposed)
                result = {field: {'status': 'not_sent'} for field, _ in steps}
                staged = set()
                for field, value in steps:
                    try:
                        check_grant = getattr(channel, 'async_check_authority', None)
                        if check_grant is not None:
                            # The RTU channel checks both the local grant and caller here.
                            await check_grant()
                        else:
                            await require_caller()
                        if monotonic() >= draft.expires:
                            raise PermissionError('Roth floor change not applied: the draft expired')
                        self._check_floor_binding(binding)
                        self._check_channel(binding, channel, floor=True)
                        if single and self._plan_floor(binding, state, proposed) != ((field, value),):
                            raise PermissionError('Roth floor change not applied: single-field proposal is no longer valid')
                    except PermissionError:
                        if all(item['status'] == 'not_sent' for item in result.values()):
                            raise
                        break
                    intended = replace(state, **{field: value})
                    uncertain = False
                    try:
                        channel.send_field(field, value)  # Permission just checked; no await before send.
                    except OSError:
                        uncertain = True
                    try:
                        readback = (await self._read_floor(binding, channel, after=state.sequence)).state
                    except (OSError, ValueError, PermissionError):
                        result[field] = {'status': 'unknown'}
                        break
                    actual = getattr(readback, field)
                    if single:
                        # A matching value without its effective mode/pair is not confirmation.
                        try:
                            validate_single_floor_state(binding.rules, readback)
                            if actual == value and (readback.mode != intended.mode or any(
                                    getattr(readback, dep) != getattr(intended, dep)
                                    for dep in single_floor_dependencies(binding.rules, intended.mode) if dep != field)):
                                raise ValueError('floor dependencies changed after send')
                        except ValueError:
                            result[field] = {'status': 'unknown'}
                            break
                    if type(actual) is not int:
                        result[field] = {'status': 'unknown'}
                        break
                    matches = actual == value
                    result[field] = {'status': 'matches' if matches else 'differs',
                                     'observed': actual if field == 'mode' else actual / 10,
                                     'sequence': readback.sequence}
                    if field != 'mode' and field not in _ACTIVE[intended.mode]:
                        staged.add(field)
                    known = {'mode', *_ACTIVE[intended.mode], *staged}
                    if uncertain or not matches or any(type(getattr(readback, key)) is not int
                            or getattr(readback, key) != getattr(intended, key) for key in known):
                        break
                    state = readback
                return {'fields': result}
