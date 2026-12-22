"""Bounded RTU polling and a separate, locally commissioned room action."""
from __future__ import annotations

import asyncio
import struct
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from math import isfinite
from types import MappingProxyType

from .const import MeasurementKind, Quality
from .floor_change import LimitRule, floor_changes_allowed
from .master_status import MasterWord, valid_configured_mode
from .model import Reading
from .network_settings import ReadConnection
from .physical_rtu import modbus_crc16, StreamConnect, UNIT_ID, FUNCTION_READ_HOLDING_REGISTERS
from .read_plan import ReadKey, ReadPlan
from .room_profile import room_profile_offset

_TARGET = MeasurementKind.ROOM_TARGET
MASTER_CONFIGURED_KEY: ReadKey = ('master', MasterWord.CONFIGURED_MODE)
# Setup validation uses generic Master telemetry only, never a zone fallback.
_MASTER_REGISTERS = MappingProxyType({('master', word): int(word) for word in MasterWord})


def _read_frame(offset: int, *, unit: int = UNIT_ID) -> bytes:
    payload = struct.pack(">BBHH", unit, FUNCTION_READ_HOLDING_REGISTERS, offset, 1)
    return payload + struct.pack("<H", modbus_crc16(payload))


@dataclass(frozen=True, slots=True)
class RoomSetpoint:
    entry_id: str
    zone: str
    temperature_c: float


@dataclass(frozen=True, slots=True)
class RoomTargetBinding:
    """One mapped room register and a narrow connector supplied by its caller."""

    entry_id: str
    zone: str
    register: int
    limits: LimitRule
    connect: StreamConnect
    read_plan: ReadPlan
    automatic_profile: bool = False

    def matches(self, entry_id: str, zone: str) -> bool:
        if self.entry_id != entry_id or self.read_plan.entry_id != entry_id or self.zone != zone:
            return False
        key = (zone, _TARGET)
        if self.automatic_profile is True:
            unit = self.read_plan.connection.unit
            return (type(unit) is int and 1 <= unit <= 247 and type(self.register) is int
                    and self.register == room_profile_offset(zone) == self.read_plan.profile_zone_offset(key))
        return (self.read_plan.connection.unit == UNIT_ID
                and self.register == self.read_plan.local_zone_offset(key))


# Owner-accepted room protocol; normal polling still uses FC03 only.
_WRITE_ROOM_SINGLE_REGISTER = 6


def _room_target_frame(request: RoomSetpoint, binding: RoomTargetBinding) -> tuple[int, bytes]:
    if not binding.matches(request.entry_id, request.zone):
        raise PermissionError("Roth room setpoint not applied: this build is read-only")
    scaled = request.temperature_c * 10
    if not isfinite(scaled) or not 0 <= scaled <= 65535:
        raise ValueError("Roth room setpoint not applied: temperature outside the approved range")
    raw = round(scaled)
    # Allow floating-point noise without rounding to a different step.
    if abs(scaled - raw) > 1e-8 or not binding.limits.accepts(raw):
        raise ValueError("Roth room setpoint not applied: temperature outside the approved range or step")
    payload = struct.pack(">BBHH", binding.read_plan.connection.unit, _WRITE_ROOM_SINGLE_REGISTER, binding.register, raw)
    return raw, payload + struct.pack("<H", modbus_crc16(payload))


def refuse_room_setpoint(request: RoomSetpoint) -> None:
    """Take the final gate without a stream or any encoded write."""
    _guard_send(None, request, None, lambda: False)
    raise PermissionError("Roth room setpoint not applied: this build is read-only")


@dataclass(frozen=True, slots=True)
class FloorChangeIntent:
    entry_id: str
    zone: str


def _guard_send(writer, key: ReadKey | RoomSetpoint | FloorChangeIntent, frame: bytes | None,
                is_active: Callable[[], bool], *, master_entry=None, unit: int = UNIT_ID,
                read_plan: ReadPlan | None = None) -> None:
    """Deny all writes; only an active, exact allowlisted FC03 read can send."""
    if isinstance(key, FloorChangeIntent):
        if (not is_active() or master_entry is None or master_entry.entry_id != key.entry_id
                or not floor_changes_allowed(master_entry)):
            raise PermissionError("Roth floor change not applied: this Master is inactive or has not allowed changes")
        raise PermissionError("Roth floor change not applied: no verified write binding")
    if isinstance(key, RoomSetpoint):
        raise PermissionError("Roth room setpoint not applied: this build is read-only")
    offset = _MASTER_REGISTERS.get(key) if read_plan is None else read_plan.offset(key)
    if (writer is None or type(offset) is not int or not 0 <= offset <= 65535
            or type(unit) is not int or not 1 <= unit <= 247
            or (read_plan is not None and unit != read_plan.connection.unit)
            or frame != _read_frame(offset, unit=unit) or not is_active()):
        raise PermissionError("Roth outbound frame is not an active mapped read")
    writer.write(frame)


async def _read_response(reader, *, unit: int = UNIT_ID) -> Reading:
    header = await reader.readexactly(3)
    response_unit, function, length_or_exception = header
    if response_unit != unit:
        raise ValueError("unexpected RTU unit")
    is_exception = function == (FUNCTION_READ_HOLDING_REGISTERS | 0x80)
    if not is_exception and (function != FUNCTION_READ_HOLDING_REGISTERS or length_or_exception != 2):
        raise ValueError("unexpected RTU function or byte count")
    response = header + await reader.readexactly(2 if is_exception else 4)
    if modbus_crc16(response[:-2]) != int.from_bytes(response[-2:], "little"):
        raise ValueError("invalid RTU CRC")
    if is_exception:
        # A protocol exception is not a temperature or a Roth fault sentinel.
        return Reading(None, Quality.INVALID)
    return Reading(int.from_bytes(response[3:5], "big"), Quality.VALID)


async def async_write_room_target(
    request: RoomSetpoint, binding: RoomTargetBinding,
    lock: asyncio.Lock, is_active: Callable[[], bool], *,
    reported_target: Callable[[], int | None] | None = None,
    accept_effective_readback: bool = False,
    authorize: Callable[[], Awaitable[None]],
) -> Reading:
    """Confirm one explicit request on the mapped register, writing only a change."""
    wanted, frame = _room_target_frame(request, binding)
    unit = binding.read_plan.connection.unit

    async def read_target(reader, writer):
        key = (request.zone, _TARGET)
        _guard_send(writer, key, _read_frame(binding.register, unit=unit), is_active, unit=unit,
                    read_plan=binding.read_plan)
        await writer.drain()
        return await _read_response(reader, unit=unit)

    async def check():
        await authorize()
        if not is_active():
            raise PermissionError('Roth room setpoint not sent: room is inactive')

    async with lock:
        await check()
        # The last report can avoid a redundant write, but cannot confirm the request.
        send_change = reported_target is None or reported_target() != wanted
        try:
            async with asyncio.timeout(5):
                reader, writer = await binding.connect()
        except PermissionError:
            raise
        except (OSError, TimeoutError) as err:
            if not send_change:
                raise ValueError("Roth room setpoint result unknown: cannot confirm the unchanged target") from err
            raise ValueError("Roth room setpoint not sent: controller connection failed") from err

        try:
            await check()
            if binding.automatic_profile is True:
                try:
                    async with asyncio.timeout(6):
                        before = await read_target(reader, writer)
                except (OSError, asyncio.IncompleteReadError, ValueError) as err:
                    raise ValueError('Roth room setpoint not sent: no valid fresh target') from err
                if before.quality is not Quality.VALID or not binding.limits.accepts(before.value):
                    raise ValueError('Roth room setpoint not sent: no valid fresh target')
                send_change = before.value != wanted
                await check()
            try:
                async with asyncio.timeout(10):
                    if send_change:
                        # Do not add a write exception to the physical FC03 guard.
                        writer.write(frame)
                        await writer.drain()
                        header = await reader.readexactly(2)
                        remainder = 3 if header == bytes((unit, _WRITE_ROOM_SINGLE_REGISTER | 0x80)) else 6
                        if header + await reader.readexactly(remainder) != frame:
                            raise ValueError("unexpected RTU write response")
                    if send_change:
                        await check()
                    if binding.automatic_profile is True and not send_change:
                        reading = before
                    else:
                        reading = await read_target(reader, writer)
                    await check()
            except (OSError, asyncio.IncompleteReadError, ValueError) as err:
                raise ValueError("Roth room setpoint result unknown: no valid controller readback") from err
        finally:
            writer.close()
            try:
                async with asyncio.timeout(1):
                    await writer.wait_closed()
            except (OSError, TimeoutError):
                writer.transport.abort()
        if reading.quality is not Quality.VALID:
            raise ValueError("Roth room setpoint result unknown: no valid controller readback")
        if reading.value != wanted and not accept_effective_readback:
            raise ValueError("Roth room setpoint not confirmed: controller reported a different target")
        return reading


async def async_validate_read_connection(connection: ReadConnection, lock: asyncio.Lock) -> bool:
    """Accept one valid Master register response, not just a TCP connection."""
    try:
        async with asyncio.timeout(6):  # Includes waiting for existing polling to let go.
            readings = await async_read_mapped((MASTER_CONFIGURED_KEY,), lock, lambda: True, connection=connection)
    except TimeoutError:
        return False
    return valid_configured_mode(readings[MASTER_CONFIGURED_KEY])


async def async_read_mapped(
    keys: Sequence[ReadKey], lock: asyncio.Lock, is_active: Callable[[], bool], *, connection: ReadConnection,
    read_plan: ReadPlan | None = None, on_first_send: Callable[[], None] | None = None,
) -> dict[ReadKey, Reading]:
    """One connection per poll, one response per request, no retries or scan."""
    result = {key: Reading(None, Quality.MISSING) for key in keys}
    offsets = _MASTER_REGISTERS if read_plan is None else read_plan.offsets
    if (not keys or (read_plan is not None and read_plan.connection != connection)
            or any(key not in offsets for key in keys)):
        return result
    async with lock:
        if not is_active():
            return result
        writer = None
        try:
            async with asyncio.timeout(25):
                async with asyncio.timeout(5):
                    reader, writer = await asyncio.open_connection(connection.host, connection.port)
                for key in keys:
                    async with asyncio.timeout(5):
                        frame = _read_frame(offsets[key], unit=connection.unit)
                        _guard_send(writer, key, frame, is_active, unit=connection.unit, read_plan=read_plan)
                        if on_first_send is not None:
                            on_first_send()
                            on_first_send = None
                        await writer.drain()
                        result[key] = await _read_response(reader, unit=connection.unit)
        except (OSError, TimeoutError, asyncio.IncompleteReadError, ValueError):
            # Stop the batch if framing or connection is uncertain. Never reuse
            # a previous value or raw word for any uncompleted read.
            pass
        finally:
            if writer is not None:
                writer.close()
                try:
                    async with asyncio.timeout(1):
                        await writer.wait_closed()
                except (OSError, TimeoutError):
                    writer.transport.abort()
        return result
