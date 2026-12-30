"""Strict local commissioning inputs. This module neither provisions nor transmits."""
from dataclasses import dataclass
from ipaddress import ip_address
import json
import os
from pathlib import Path
import re
import stat

from .const import CONF_HOST, CONF_PORT, CONF_UNIT, MeasurementKind
from .network_settings import DEFAULT_READ_UNIT, ReadConnection, valid_route_epoch

_MAX_BYTES = 32_768
_ENTRY = re.compile(r"[a-zA-Z0-9_-]{1,80}")
_ZONE = re.compile(r"S(?:0[1-9]|[1-3][0-9]|4[0-8])")
_SERIAL = re.compile(r"[1-9][0-9]{0,9}")
_FIRMWARE = re.compile(r"[0-9]{1,5}\.[0-9]{1,5}\.[0-9]{1,5}")
_ROOM = MeasurementKind.ROOM_MEASURED
_FLOOR = MeasurementKind.FLOOR_MEASURED
_ROOM_TARGET = MeasurementKind.ROOM_TARGET
_FLOOR_DETAILS = frozenset({MeasurementKind.FLOOR_MODE, MeasurementKind.FLOOR_UPPER_LIMIT,
                            MeasurementKind.FLOOR_LOWER_LIMIT})
_ROOM_DIAGNOSTICS = frozenset({MeasurementKind.ROOM_RF_SIGNAL, MeasurementKind.ROOM_BATTERY})
_ZONE_READS = frozenset({_ROOM, _FLOOR, _ROOM_TARGET, MeasurementKind.ROOM_HUMIDITY,
                         MeasurementKind.ZONE_HEAT_DEMAND, MeasurementKind.WINDOW_STATE}) | _FLOOR_DETAILS | _ROOM_DIAGNOSTICS


def _fields(value, required):
    if type(value) is not dict or value.keys() != required:
        raise ValueError('Unexpected local Roth input fields')
    return value


def _unique_object(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError('Duplicate local Roth input field')
        result[key] = value
    return result


def _bounded_text(value):
    if type(value) is not str or not 1 <= len(value) <= 240 or not value.isprintable() or value != value.strip():
        raise ValueError('Invalid local Roth text')
    return value


def _matches(pattern, value):
    return type(value) is str and pattern.fullmatch(value) is not None


def _entry_id(value):
    if not _matches(_ENTRY, value):
        raise ValueError('Invalid Roth entry ID')
    return value


def _zone(value):
    if not _matches(_ZONE, value):
        raise ValueError('Invalid Roth zone')
    return value


def _integer(value, minimum, maximum):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError('Invalid local Roth number')
    return value


def _connection(value):
    return ReadConnection.from_data(_fields(value, {CONF_HOST, CONF_PORT, CONF_UNIT}))


def _stamp(info):
    return (info.st_dev, info.st_ino, info.st_uid, info.st_mode, info.st_nlink, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns)


@dataclass(frozen=True, slots=True)
class LocalSnapshot:
    stamp: tuple[int, ...]
    contents: bytes


def _local_path(config_dir: Path, entry_id: str, *, grant: bool) -> Path:
    suffix = 'control_grant' if grant else 'read_map'
    return config_dir / f'roth_touchline_sl_{suffix}_{_entry_id(entry_id)}.json'


def local_read_map_is_absent(config_dir: Path, entry_id: str) -> bool:
    """Do not treat a rejected file, including a symlink, as an absent map."""
    try:
        _local_path(config_dir, entry_id, grant=False).lstat()
    except FileNotFoundError:
        return True
    except OSError:
        pass
    return False


def grant_stamp_matches(config_dir: Path, entry_id: str, snapshot: LocalSnapshot) -> bool:
    """One local metadata check against a validated snapshot, without following symlinks."""
    try:
        return _stamp(_local_path(config_dir, entry_id, grant=True).stat(follow_symlinks=False)) == snapshot.stamp
    except OSError:
        return False


def read_local_snapshot(config_dir: Path, entry_id: str, *, grant: bool) -> LocalSnapshot | None:
    """Blocking local I/O for an executor. Return absence, not a permissive input, on error."""
    path = _local_path(config_dir, entry_id, grant=grant)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            before = os.fstat(stream.fileno())
            if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1
                    or not 0 < before.st_size <= _MAX_BYTES
                    or before.st_uid != os.geteuid() or before.st_mode & 0o022
                    or (grant and stat.S_IMODE(before.st_mode) not in (0o400, 0o600))):
                return None
            contents = stream.read(_MAX_BYTES + 1)
            key = _stamp(before)
            if (len(contents) != before.st_size or key != _stamp(os.fstat(stream.fileno()))
                    or key != _stamp(path.stat(follow_symlinks=False))):
                return None
            return LocalSnapshot(key, contents)
    except OSError:
        return None


def _document(snapshot, keys):
    value = _fields(json.loads(snapshot.contents.decode('utf-8'), object_pairs_hook=_unique_object), keys)
    if type(value['version']) is not int or value['version'] != 1:
        raise ValueError('Unsupported local Roth input version')
    return value


@dataclass(frozen=True, slots=True)
class RoomRead:
    zone: str
    kind: MeasurementKind
    address: int


@dataclass(frozen=True, slots=True)
class LocalReadMap:
    entry_id: str
    connection: ReadConnection
    channels: tuple[RoomRead, ...]
    extension_slots: tuple[int, ...]

    def matches(self, entry_id: str, connection: ReadConnection) -> bool:
        return self.entry_id == entry_id and self.connection == connection


def _channel(value):
    row = _fields(value, {'zone', 'kind', 'address'})
    kind, zone = MeasurementKind(row['kind']), _zone(row['zone'])
    if kind not in _ZONE_READS:
        raise ValueError('Unsupported local Roth read signal')
    index = int(zone[1:]) - 1
    first = {_ROOM: 23, _ROOM_TARGET: 221, _FLOOR: 74, MeasurementKind.ROOM_HUMIDITY: 122,
             MeasurementKind.ROOM_BATTERY: 270, MeasurementKind.ROOM_RF_SIGNAL: 318,
             MeasurementKind.FLOOR_MODE: 1657, MeasurementKind.FLOOR_UPPER_LIMIT: 1705,
             MeasurementKind.FLOOR_LOWER_LIMIT: 1753}.get(kind)
    if kind is MeasurementKind.ZONE_HEAT_DEMAND:
        expected = 71 + index // 16
    elif kind is MeasurementKind.WINDOW_STATE:
        expected = 218 + index // 16
    else:
        expected = first + index
    # The file explicitly lists reviewed channels. A number in range alone never
    # adds one to the map or confirms a sensor type or control grant.
    if type(row['address']) is not int or row['address'] != expected:
        raise ValueError('Roth channel does not match the supported wire profile')
    return RoomRead(zone, kind, expected)


def parse_read_map(snapshot: LocalSnapshot) -> LocalReadMap:
    value = _document(snapshot, {'version', 'entry_id', 'connection', 'channels', 'extension_slots'})
    rows = value['channels']
    slots = value['extension_slots']
    if (type(slots) is not list or len(slots) > 3
            or any(type(slot) is not int or not 1 <= slot <= 3 for slot in slots)
            or len(set(slots)) != len(slots)):
        raise ValueError('Invalid local Roth Extension selection')
    if type(rows) is not list or len(rows) > 48 * len(_ZONE_READS):
        raise ValueError('Invalid local Roth read map')
    channels = tuple(_channel(row) for row in rows)
    keys = {(channel.zone, channel.kind) for channel in channels}
    if len(keys) != len(channels):
        raise ValueError('Duplicate local Roth channel')
    if any((row.zone, _ROOM) not in keys or (row.kind in _FLOOR_DETAILS and (row.zone, _FLOOR) not in keys)
           for row in channels):
        raise ValueError('Roth read map lacks an applicable measured input')
    return LocalReadMap(_entry_id(value['entry_id']), _connection(value['connection']), channels, tuple(slots))


@dataclass(frozen=True, slots=True)
class ZoneGrant:
    zone: str
    operation: str
    evidence: str


@dataclass(frozen=True, slots=True)
class LocalGrant:
    entry_id: str
    connection: ReadConnection
    epoch: str
    issuance: str
    peer_address: str
    valid_from: int
    expires_at: int
    serial: str
    model: str
    model_evidence: str
    firmware: str
    zones: tuple[ZoneGrant, ...]

    def permits(self, *, entry_id, connection, epoch, now, serial, model, firmware, zone, operation) -> bool:
        """Caller supplies current observations and an independently reviewed model."""
        return (self.entry_id == entry_id and self.connection == connection and self.epoch == epoch
                and self.valid_from <= now < self.expires_at
                and (self.serial, self.model, self.firmware) == (serial, model, firmware)
                and any((item.zone, item.operation) == (zone, operation) for item in self.zones))


def parse_grant(snapshot: LocalSnapshot) -> LocalGrant:
    value = _document(snapshot, {'version', 'entry_id', 'connection', 'epoch', 'issuance',
                                 'peer_address', 'valid_from', 'expires_at', 'serial', 'model',
                                 'model_source', 'model_evidence', 'firmware', 'scopes'})
    if value['model_source'] not in ('controller_label', 'commissioned_inventory'):
        raise ValueError('Roth grant lacks authoritative local model evidence')
    model_evidence = _bounded_text(value['model_evidence'])
    connection = _connection(value['connection'])
    if connection.unit != DEFAULT_READ_UNIT or not valid_route_epoch(value['epoch']) or not valid_route_epoch(value['issuance']):
        raise ValueError('Invalid Roth control route or version')
    if not _matches(_SERIAL, value['serial']) or int(value['serial']) > 0xFFFFFFFF or not _matches(_FIRMWARE, value['firmware']):
        raise ValueError('Invalid Roth Master identity')
    peer = value['peer_address']
    if type(peer) is not str or '%' in peer:
        raise ValueError('Invalid commissioned Roth peer')
    peer_address = str(ip_address(peer))
    start = _integer(value['valid_from'], 1, 253402300799)
    end = _integer(value['expires_at'], start + 1, 253402300799)
    rows = value['scopes']
    if type(rows) is not list or not 1 <= len(rows) <= 96:
        raise ValueError('Invalid Roth control scopes')
    scopes = []
    for row in rows:
        operation = row.get('operation') if type(row) is dict else None
        fields = {'zone', 'operation', 'evidence'}
        if operation == 'cabled_floor_protection_to_off':
            _fields(row, fields | {'sensor_type', 'sensor_source'})
            if (row['sensor_type'], row['sensor_source']) != ('cabled', 'controller_zone_information'):
                raise ValueError('Roth floor scope lacks reviewed controller attribution')
        elif operation == 'room_target':
            _fields(row, fields)
        else:
            raise ValueError('Unsupported Roth control scope')
        scopes.append(ZoneGrant(_zone(row['zone']), operation, _bounded_text(row['evidence'])))
    if len({(item.zone, item.operation) for item in scopes}) != len(scopes):
        raise ValueError('Duplicate Roth control scope')
    return LocalGrant(_entry_id(value['entry_id']), connection, value['epoch'], value['issuance'], peer_address, start, end,
                      value['serial'], _bounded_text(value['model']), model_evidence, value['firmware'], tuple(scopes))


class LoadedGrant:
    """No hot enabling or reuse of a grant after a detected change."""
    def __init__(self, snapshot: LocalSnapshot):
        self._initial = snapshot
        self._grant = parse_grant(snapshot)
        self._revoked = False

    def revoke(self) -> None:
        self._revoked = True

    def peek(self, snapshot: LocalSnapshot | None, *, now: float) -> LocalGrant | None:
        """Read loaded eligibility without latching revocation or checking disk."""
        if self._revoked or snapshot != self._initial or not self._grant.valid_from <= now < self._grant.expires_at:
            return None
        return self._grant

    def current(self, snapshot: LocalSnapshot | None, *, now: float) -> LocalGrant | None:
        grant = self.peek(snapshot, now=now)
        if grant is None:
            self._revoked = True
        return grant
