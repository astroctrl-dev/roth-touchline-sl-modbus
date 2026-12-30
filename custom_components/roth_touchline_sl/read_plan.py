"""Compile explicitly reviewed telemetry into one entry's read-only allowlist."""
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from types import MappingProxyType

from .const import MeasurementKind
from .floor_details import FLOOR_DETAIL_KINDS
from .local_inputs import LocalReadMap, RoomRead
from .master_status import MasterWord
from .network_settings import ReadConnection
from .room_profile import room_profile_offset
from .system_overview import EXTENSION_REGISTERS, ExtensionRegisters

ReadKey = tuple[str, MeasurementKind | int]
_AUTO_KINDS = frozenset({MeasurementKind.ROOM_MEASURED, MeasurementKind.ROOM_TARGET,
                         MeasurementKind.ROOM_HUMIDITY, MeasurementKind.FLOOR_MEASURED,
                         MeasurementKind.ZONE_HEAT_DEMAND, MeasurementKind.ROOM_RF_SIGNAL,
                         MeasurementKind.ROOM_BATTERY, MeasurementKind.WINDOW_STATE,
                         *FLOOR_DETAIL_KINDS})


@dataclass(frozen=True, slots=True)
class ApplicableReadProfile:
    """An internal profile already resolved for one entry and its read route."""
    entry_id: str
    connection: ReadConnection
    channels: tuple[RoomRead, ...]


def resolve_applicable_read_profile(entry_id: str, connection: ReadConnection) -> ApplicableReadProfile | None:
    """Build the documented read families for the owner-confirmed profile."""
    # Room: Roth UK 2024-07-15 p. 2 and Finland 2024-07-12. The first
    # measured-room PDU offset is 23. The other PDU offsets follow the
    # documented families and are not wire-verified for every zone.
    channels = []
    for zone in range(1, 49):
        name = f'S{zone:02d}'
        channels.append(RoomRead(name, MeasurementKind.ROOM_MEASURED, 22 + zone))
        if (target := room_profile_offset(name)) is not None:
            channels.append(RoomRead(name, MeasurementKind.ROOM_TARGET, target))
        channels.append(RoomRead(name, MeasurementKind.ROOM_HUMIDITY, 121 + zone))
        channels.append(RoomRead(name, MeasurementKind.FLOOR_MEASURED, 73 + zone))
        # Verified room-thermostat diagnostics, separate FC03 holding words.
        channels.append(RoomRead(name, MeasurementKind.ROOM_BATTERY, 269 + zone))
        channels.append(RoomRead(name, MeasurementKind.ROOM_RF_SIGNAL, 317 + zone))
        # Existing local-map profile: one shared demand word per 16 zones.
        channels.append(RoomRead(name, MeasurementKind.ZONE_HEAT_DEMAND, 71 + (zone - 1) // 16))
        # Norway 2024-07-12 p. 2-3: one window-state word per 16 zones.
        channels.append(RoomRead(name, MeasurementKind.WINDOW_STATE, 218 + (zone - 1) // 16))
        # Roth July 2024, p. 3; same logical-zone convention as the local read map.
        # These are FC03 reads, not evidence of sensor type or control authority.
        channels.append(RoomRead(name, MeasurementKind.FLOOR_MODE, 1656 + zone))
        channels.append(RoomRead(name, MeasurementKind.FLOOR_UPPER_LIMIT, 1704 + zone))
        channels.append(RoomRead(name, MeasurementKind.FLOOR_LOWER_LIMIT, 1752 + zone))
    return ApplicableReadProfile(entry_id, connection, tuple(channels))


def _profile_zone_offsets(profile: ApplicableReadProfile, selected_zones: frozenset[str],
                          thermostat_zones: Collection[str], master_offsets: Collection[int]) -> dict[ReadKey, int]:
    candidates = {}
    used = set(master_offsets)
    shared_kinds = {}
    for row in profile.channels:
        if (row.zone not in selected_zones or row.kind not in _AUTO_KINDS
                or (row.kind is MeasurementKind.ROOM_HUMIDITY and row.zone not in thermostat_zones)):
            continue
        key = (row.zone, row.kind)
        if key in candidates or type(row.address) is not int or not 0 <= row.address <= 65535:
            return {}  # Ambiguous or invalid supported rows fail closed.
        if row.kind in (MeasurementKind.ZONE_HEAT_DEMAND, MeasurementKind.WINDOW_STATE):
            # Shared addresses are valid only within one telemetry semantic.
            if row.address in used:
                return {}
            prior_kind = shared_kinds.get(row.address)
            if prior_kind is not None and prior_kind is not row.kind:
                return {}
            shared_kinds[row.address] = row.kind
        else:
            if row.address in used or row.address in shared_kinds:
                return {}
            used.add(row.address)
        candidates[key] = row.address
    return {(zone, kind): offset for (zone, kind), offset in candidates.items()
            if (zone, MeasurementKind.ROOM_MEASURED) in candidates
            and (kind not in FLOOR_DETAIL_KINDS or (zone, MeasurementKind.FLOOR_MEASURED) in candidates)}


@dataclass(frozen=True, slots=True)
class ReadPlan:
    entry_id: str
    connection: ReadConnection
    offsets: Mapping[ReadKey, int]
    demand: Mapping[str, tuple[int, int]]
    extensions: Mapping[int, ExtensionRegisters]
    selected_zones: frozenset[str] = frozenset()
    local_zone_keys: frozenset[ReadKey] = frozenset()
    profile_zone_keys: frozenset[ReadKey] = frozenset()
    window: Mapping[str, tuple[int, int]] | None = None

    def profile_zone_offset(self, key: ReadKey) -> int | None:
        """Identify generated telemetry separately; this is not control authority."""
        return self.offset(key) if key in self.profile_zone_keys else None

    def local_zone_offset(self, key: ReadKey) -> int | None:
        """Return explicit zone coverage only; neither selection nor a read grants control."""
        return self.offset(key) if key in self.local_zone_keys else None

    def offset(self, key: ReadKey) -> int | None:
        return self.offsets.get(key)

    @property
    def legacy_sweep_keys(self) -> tuple[ReadKey, ...]:
        """Exclude new generated projections from legacy identity-age budgeting."""
        return tuple(key for key in self.offsets
                     if key[1] is not MeasurementKind.WINDOW_STATE
                     and key[1] not in (MeasurementKind.ROOM_RF_SIGNAL, MeasurementKind.ROOM_BATTERY)
                     and not (key[1] is MeasurementKind.ZONE_HEAT_DEMAND
                              and key in self.profile_zone_keys))


def compile_read_plan(entry_id: str, connection: ReadConnection, local_map: LocalReadMap | None, *,
                      selected_rooms: Collection[str], excluded: Collection[str],
                      applicable_profile: ApplicableReadProfile | None = None,
                      thermostat_zones: Collection[str] | None = None,
                      extension_probe_allowed: bool = False) -> ReadPlan:
    """Bind selection separately from the wire keys admitted for this entry."""
    # The entry already parsed canonical zone tokens. Selection is not a map,
    # presence evidence, or permission to read a new register family.
    selected_zones = frozenset(selected_rooms).difference(excluded)
    local_zone_keys: set[ReadKey] = set()
    profile_zone_keys: frozenset[ReadKey] = frozenset()
    offsets: dict[ReadKey, int] = {('master', word): int(word) for word in MasterWord}
    demand: dict[str, tuple[int, int]] = {}
    window: dict[str, tuple[int, int]] = {}
    # The unconfigured Master-only path probes only the three supported RF
    # addresses. Explicit read maps retain only their declared, known slots;
    # generated zone profiles and restricted commissioned routes get none.
    if local_map is not None and local_map.matches(entry_id, connection):
        slots = set(local_map.extension_slots) & set(EXTENSION_REGISTERS)
    elif (local_map is None and extension_probe_allowed
          and applicable_profile is not None
          and (applicable_profile.entry_id, applicable_profile.connection) == (entry_id, connection)):
        slots = set(EXTENSION_REGISTERS)
    else:
        slots = set()
    extensions = {slot: EXTENSION_REGISTERS[slot] for slot in slots}
    for slot, registers in extensions.items():
        for word in (registers.rf, registers.configured, registers.actual, registers.pump):
            offsets[(f'8ch:{slot}', word)] = word
    if local_map is not None and local_map.matches(entry_id, connection):
        for channel in local_map.channels:
            if channel.zone not in selected_zones:
                continue
            key = (channel.zone, channel.kind)
            local_zone_keys.add(key)
            offsets[key] = channel.address
            if channel.kind is MeasurementKind.ZONE_HEAT_DEMAND:
                demand[channel.zone] = (channel.address, (int(channel.zone[1:]) - 1) % 16)
            elif channel.kind is MeasurementKind.WINDOW_STATE:
                window[channel.zone] = (channel.address, (int(channel.zone[1:]) - 1) % 16)
    elif (local_map is None and applicable_profile is not None
          and (applicable_profile.entry_id, applicable_profile.connection) == (entry_id, connection)):
        primary = selected_zones if thermostat_zones is None else frozenset(thermostat_zones)
        generated = _profile_zone_offsets(applicable_profile, selected_zones, primary, offsets.values())
        profile_zone_keys = frozenset(generated)
        offsets.update(generated)
        for (zone, kind), address in generated.items():
            if kind is MeasurementKind.ZONE_HEAT_DEMAND:
                demand[zone] = (address, (int(zone[1:]) - 1) % 16)
            elif kind is MeasurementKind.WINDOW_STATE:
                window[zone] = (address, (int(zone[1:]) - 1) % 16)
    return ReadPlan(entry_id, connection, MappingProxyType(offsets), MappingProxyType(demand),
                    MappingProxyType(extensions), selected_zones, frozenset(local_zone_keys),
                    profile_zone_keys, MappingProxyType(window))
