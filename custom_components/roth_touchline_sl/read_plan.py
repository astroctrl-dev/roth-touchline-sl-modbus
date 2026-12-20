"""Compile explicitly reviewed telemetry into one entry's read-only allowlist."""
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from types import MappingProxyType

from .const import MeasurementKind
from .local_inputs import LocalReadMap
from .master_status import MasterWord
from .network_settings import ReadConnection
from .system_overview import ExtensionRegisters

ReadKey = tuple[str, MeasurementKind | int]


@dataclass(frozen=True, slots=True)
class ReadPlan:
    entry_id: str
    connection: ReadConnection
    offsets: Mapping[ReadKey, int]
    demand: Mapping[str, tuple[int, int]]
    extensions: Mapping[int, ExtensionRegisters]

    def offset(self, key: ReadKey) -> int | None:
        return self.offsets.get(key)


def compile_read_plan(entry_id: str, connection: ReadConnection, local_map: LocalReadMap | None, *,
                      selected_rooms: Collection[str], excluded: Collection[str]) -> ReadPlan:
    """Master telemetry is generic. Do not infer a zone or Extension from an absent map."""
    offsets: dict[ReadKey, int] = {('master', word): int(word) for word in MasterWord}
    demand: dict[str, tuple[int, int]] = {}
    extensions: dict[int, ExtensionRegisters] = {}
    if local_map is not None and local_map.matches(entry_id, connection):
        for slot in local_map.extension_slots:
            registers = ExtensionRegisters(19 + slot, 366 + slot, 374 + slot, 1653 + slot)
            extensions[slot] = registers
            for word in (registers.rf, registers.configured, registers.actual, registers.pump):
                offsets[(f'8ch:{slot}', word)] = word
        rooms = set(selected_rooms) - set(excluded)
        for channel in local_map.channels:
            if channel.zone not in rooms:
                continue
            offsets[(channel.zone, channel.kind)] = channel.address
            if channel.kind is MeasurementKind.ZONE_HEAT_DEMAND:
                demand[channel.zone] = (channel.address, (int(channel.zone[1:]) - 1) % 16)
    return ReadPlan(entry_id, connection, MappingProxyType(offsets), MappingProxyType(demand),
                    MappingProxyType(extensions))
