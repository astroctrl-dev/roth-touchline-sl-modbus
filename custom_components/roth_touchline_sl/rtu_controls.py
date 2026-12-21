"""Roth room and floor register transport for an explicitly approved Master."""

import asyncio
import struct
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from itertools import count

from .commissioning import FLOOR_SCOPE, peer_matches_grant
from .const import DOMAIN, OWNER_RTU_PROFILE, MeasurementKind
from .control_identity import ControlIdentityCache, IdentityScope, observation_is_current
from .controls import (ApprovedMaster, ChannelIdentity, ControlTarget, Endpoint, FloorCallerCheck, FloorObservation, MasterResolver,
                       ModelIdentity, RoomObservation, commissioned_floor_profile)
from .floor_change import FloorModeCapability, FloorSnapshot, SINGLE_FLOOR_TYPES, single_floor_dependencies
from .master_status import MasterWord
from .owner_rtu import UNIT_ID, _read_frame, _read_response
from .physical_rtu import modbus_crc16

_WRITE_SINGLE_REGISTER = 6
_FLOOR_KINDS = {'mode': MeasurementKind.FLOOR_MODE, 'upper': MeasurementKind.FLOOR_UPPER_LIMIT,
                'lower': MeasurementKind.FLOOR_LOWER_LIMIT}


def control_resolver_for_entry(hass, coordinator) -> MasterResolver:
    authority = coordinator._authority
    grant = authority.reviewed_grant(coordinator) if authority is not None else None
    if grant is None:
        return MasterResolver({})
    model = ModelIdentity('Roth', grant.model, grant.firmware)
    profile = commissioned_floor_profile(model, grant)
    if profile is None:
        return MasterResolver({})
    endpoint = Endpoint(grant.connection.host, grant.connection.port)
    identity = ChannelIdentity(endpoint, grant.issuance, grant.serial, model)
    from homeassistant.helpers.storage import Store

    store = Store(hass, 1, f'{DOMAIN}.{grant.entry_id}.control_identity', atomic_writes=True)

    def scoped_current(zone):
        return (coordinator.local_read_offset(zone, MeasurementKind.FLOOR_MEASURED) is not None
                and authority.current(coordinator, zone, FLOOR_SCOPE) is grant)

    async def authorize(zone):
        await authority.require_current(coordinator, zone, FLOOR_SCOPE, grant)

    master = approved_rtu_master(endpoint, OWNER_RTU_PROFILE, identity, profile.evidence,
                                 entry_id=grant.entry_id, cache=ControlIdentityCache(store),
                                 scoped_current=scoped_current, authorize=authorize,
                                 check_grant_file=authority.require_unchanged_grant_file,
                                 read_offset=coordinator.local_read_offset,
                                 peer_is_current=lambda writer: peer_matches_grant(writer, grant))
    return MasterResolver({grant.entry_id: master}, {model: profile}, floor_scope_is_current=scoped_current)


@dataclass(frozen=True, slots=True)
class ZoneRegisters:
    """Assign one zone's documented registers without a caller-supplied address."""

    room: int
    mode: int
    upper: int
    lower: int

    @classmethod
    def for_zone(cls, zone: str) -> 'ZoneRegisters':
        if len(zone) != 3 or not zone.startswith('S') or not zone[1:].isascii() or not zone[1:].isdigit():
            raise ValueError('Expected a Roth zone S01–S48')
        index = int(zone[1:]) - 1
        if not 0 <= index < 48:
            raise ValueError('Expected a Roth zone S01–S48')
        return cls(221 + index, 1657 + index, 1705 + index, 1753 + index)


class _ControlStream:
    def __init__(self, reader, writer, target: ControlTarget, identity: ChannelIdentity,
                 registers: ZoneRegisters, next_observation: Callable[[], int], single_floor=None,
                 route_is_current: Callable[[], bool] | None = None,
                 authorize: Callable[[], Awaitable[None]] | None = None):
        self._reader = reader
        self._writer = writer
        self.target = target
        self.identity = identity
        self._registers = registers
        self._pending_echo: bytes | None = None
        self._next_observation = next_observation
        self._identity_observed_at: float | None = None
        self._single_floor = single_floor
        self._route_is_current = route_is_current
        self._authorize = authorize

    async def async_check_authority(self) -> None:
        if self._authorize is not None:
            await self._authorize()
        if self._route_is_current is not None and not self._route_is_current():
            raise PermissionError('Roth control route is no longer commissioned')

    def _send(self, address: int, raw: int) -> None:
        if self._route_is_current is not None and not self._route_is_current():
            raise PermissionError('Roth control route is no longer commissioned')
        if not observation_is_current(self._identity_observed_at):
            raise PermissionError('Roth control identity is no longer current')
        if self._pending_echo is not None:
            raise OSError('Previous Roth write has no readback')
        if type(raw) is not int or not 0 <= raw <= 65535:
            raise ValueError('Expected an unsigned Roth register value')
        request = struct.pack('>BBHH', UNIT_ID, _WRITE_SINGLE_REGISTER, address, raw)
        frame = request + struct.pack('<H', modbus_crc16(request))
        # Mark the stream uncertain even if the transport fails during the send.
        self._pending_echo = frame
        self._writer.write(frame)

    async def _read(self, address: int) -> int | None:
        try:
            async with asyncio.timeout(5):
                if self._pending_echo is not None:
                    await self._writer.drain()
                    # FC06 echoes the exact request. A partial or garbled reply
                    # cannot establish framing for a subsequent read.
                    header = await self._reader.readexactly(2)
                    length = 3 if header == bytes((UNIT_ID, _WRITE_SINGLE_REGISTER | 0x80)) else 6
                    if header + await self._reader.readexactly(length) != self._pending_echo:
                        raise OSError('Roth controller did not echo the requested write')
                    self._pending_echo = None
                await self.async_check_authority()
                self._writer.write(_read_frame(address))
                await self._writer.drain()
                return (await _read_response(self._reader)).value
        except (ValueError, asyncio.IncompleteReadError) as err:
            raise OSError('No valid Roth register response') from err

    async def verify_master(self) -> tuple[str, str]:
        high = await self._read(MasterWord.SERIAL_HIGH)
        low = await self._read(MasterWord.SERIAL_LOW)
        if high is None or low is None:
            raise PermissionError('Roth Master serial was not confirmed')
        serial = str((high << 16) | low)
        if serial != self.identity.master_serial:
            raise PermissionError('Roth Master serial does not match the approved connection')
        firmware = [await self._read(word) for word in (
            MasterWord.FW_MAJOR, MasterWord.FW_MINOR, MasterWord.FW_REVISION,
        )]
        if None in firmware:
            raise PermissionError('Roth Master firmware was not confirmed')
        version = '.'.join(map(str, firmware))
        if version != self.identity.model.firmware:
            raise PermissionError('Roth Master firmware does not match the approved profile')
        return serial, version

    async def read_target(self, generation: str) -> RoomObservation:
        value = await self._read(self._registers.room)
        return RoomObservation(self.target, generation, self._next_observation(), value, value is not None)

    def send_target(self, tenths_c: int) -> None:
        if self._single_floor is not None:
            raise PermissionError('A single-field floor channel cannot write a room target')
        self._send(self._registers.room, tenths_c)

    async def read_floor(self, generation: str) -> FloorObservation:
        mode = await self._read(self._registers.mode)
        fields = (single_floor_dependencies(self._single_floor, mode) if self._single_floor is not None
                  else ('upper', 'lower'))
        values = {field: await self._read(getattr(self._registers, field)) for field in fields}
        return FloorObservation(self.target, generation, FloorSnapshot(
            mode, values.get('upper'), values.get('lower'), self._next_observation(), mode is not None))

    def send_field(self, field: str, value: int) -> None:
        if self._single_floor is not None and field != self._single_floor.field.value:
            raise PermissionError('This floor channel does not allow that field')
        if field not in _FLOOR_KINDS:
            raise ValueError('Unsupported Roth floor field')
        if field == 'mode' and (type(value) is not int or value not in (0, 1, 2)):
            raise ValueError('Unsupported Roth floor mode')
        if isinstance(self._single_floor, FloorModeCapability) and not any(
                target == value for _, target in self._single_floor.transitions):
            raise PermissionError('This floor channel does not allow that mode')
        self._send(getattr(self._registers, field), value)


def approved_rtu_master(read_endpoint: Endpoint, read_profile: str, identity: ChannelIdentity,
                        connection_evidence: str, *, entry_id: str,
                        cache: ControlIdentityCache,
                        scoped_current: Callable[[str], bool],
                        authorize: Callable[[str], Awaitable[None]],
                        check_grant_file: Callable[[], None],
                        read_offset: Callable[[str, MeasurementKind], int | None],
                        peer_is_current: Callable[[asyncio.StreamWriter], bool]) -> ApprovedMaster:
    """Provide the RTU adapter; only an approved device and profile may register it."""
    # Snapshot and Apply open different streams, but compare order on this route.
    next_observation = count(1).__next__

    @asynccontextmanager
    async def open_control(target: ControlTarget, *, floor: bool, require_caller: FloorCallerCheck, documented=None):
        def active():
            return scoped_current(target.zone)

        async def refresh():
            await authorize(target.zone)
            await require_caller()
            # Detect local changes during the caller lookup without another await.
            check_grant_file()
            if not active():
                raise PermissionError('Roth control route is no longer commissioned')

        if (target.master_serial != identity.master_serial
                or target.entry_id != entry_id
                or not active()):
            raise PermissionError('Roth target does not belong to the approved Master')
        registers = ZoneRegisters.for_zone(target.zone)
        rules = getattr(documented, 'rules', None) if floor else None
        single = rules if isinstance(rules, SINGLE_FLOOR_TYPES) else None
        if floor:
            fields = tuple(_FLOOR_KINDS) if single is None else tuple(dict.fromkeys((
                'mode', single.field.value, *(dep for mode in single.allowed_modes
                                              for dep in single_floor_dependencies(single, mode)),
            )))
            expected = tuple(getattr(registers, field) for field in fields)
            kinds = tuple(_FLOOR_KINDS[field] for field in fields)
        else:
            expected = (registers.room,)
            kinds = (MeasurementKind.ROOM_TARGET,)
        if tuple(read_offset(target.zone, kind) for kind in kinds) != expected:
            raise PermissionError('Roth write registers do not match this zone\'s read mapping')
        await refresh()
        async with asyncio.timeout(5):
            reader, writer = await asyncio.open_connection(identity.endpoint.host, identity.endpoint.port)
        try:
            if not peer_is_current(writer):
                raise PermissionError('Roth floor control not sent: connection peer differs from commissioning')
            await refresh()
            channel = _ControlStream(reader, writer, target, identity, registers, next_observation, single,
                                     active, refresh)
            scope = IdentityScope(target.entry_id, read_endpoint.host, read_endpoint.port, read_profile,
                                  identity.endpoint.host, identity.endpoint.port, UNIT_ID, identity.route_id,
                                  identity.model.vendor, identity.model.model, identity.master_serial,
                                  identity.model.firmware)
            observed_at = await cache.async_confirm(scope, channel.verify_master)
            if not observation_is_current(observed_at):
                raise PermissionError('Roth control identity is no longer current')
            channel._identity_observed_at = observed_at
            yield channel
        finally:
            writer.close()
            try:
                async with asyncio.timeout(1):
                    await writer.wait_closed()
            except OSError:
                writer.transport.abort()

    return ApprovedMaster(read_endpoint, read_profile, identity, connection_evidence,
                          open_room=None,
                          open_floor=lambda target, documented, require_caller: open_control(
                              target, floor=True, documented=documented, require_caller=require_caller))
