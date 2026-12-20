"""Read-only projections from one coordinator-owned register cache."""
from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from types import MappingProxyType

from .floor_details import valid_uint16
from .master_status import MasterStatus, MasterWord
from .model import Reading

MASTER_CONFIGURED_OFFSET = int(MasterWord.CONFIGURED_MODE)
_CONFIGURED = {0: "Heat", 1: "Cool", 2: "Auto"}
_ACTUAL = {0: "Heating", 1: "Cooling"}
_PUMP = {0: "Off", 1: "On"}


@dataclass(frozen=True, slots=True)
class ExtensionRegisters:
    configured: int
    actual: int
    pump: int
    rf: int


EXTENSION_REGISTERS = MappingProxyType({})


@dataclass(frozen=True, slots=True)
class ExtensionComparison:
    slot: int
    rf_percent: int | None
    configured_mode: str | None
    actual_direction: str | None


@dataclass(frozen=True, slots=True)
class MasterView:
    configured_mode: str | None
    actual_direction: str | None
    pump: str | None
    extensions: tuple[ExtensionComparison, ...]


@dataclass(frozen=True, slots=True)
class ExtensionView:
    comparison: ExtensionComparison
    pump: str | None
    zones: tuple[str, ...]


def _detected_group(module: str, zone_owners: Mapping[str, str], detected_zones: Collection[str]) -> tuple[str, ...]:
    """Intersect detected zones with explicit, independently bound ownership."""
    return tuple(sorted(zone for zone, owner in zone_owners.items() if owner == module and zone in detected_zones))


def four_channel_zones(
    module: str, *, confirmed_groups: Collection[str], zone_owners: Mapping[str, str],
    detected_zones: Collection[str],
) -> tuple[str, ...] | None:
    """An unconfirmed 4ch group is absent; a confirmed one supplies zones only."""
    if not module.startswith("4ch:") or module not in confirmed_groups:
        return None
    return _detected_group(module, zone_owners, detected_zones)


class SystemOverview:
    """Accept finished reads only. Neither projection schedules or repeats a poll."""

    def __init__(
        self, extension_registers: Mapping[int, ExtensionRegisters] = EXTENSION_REGISTERS,
        *, confirmed: Collection[int] = (), master_cache: dict | None = None,
    ) -> None:
        self.master = MasterStatus(master_cache)
        self._master_offsets = {int(word): word for word in MasterWord}
        self._extensions = dict(extension_registers)
        self._rf_slots = {binding.rf: slot for slot, binding in self._extensions.items()}
        self._offsets: set[int] = set()
        for binding in self._extensions.values():
            self._offsets.update((binding.configured, binding.actual, binding.pump, binding.rf))
        self._words: dict[int, int] = {}
        self._confirmed_8ch = set(confirmed) & self._extensions.keys()

    @property
    def confirmed_slots(self) -> tuple[int, ...]:
        return tuple(sorted(self._confirmed_8ch))

    def observe(self, offset: int, reading: Reading) -> bool:
        """Return whether this response updated the persistent Master snapshot."""
        if offset in self._master_offsets:
            return self.master.observe(self._master_offsets[offset], reading)
        if offset not in self._offsets:
            return False
        raw = valid_uint16(reading)
        if raw is None:
            self._words.pop(offset, None)
            return False
        self._words[offset] = raw
        if offset in self._rf_slots and 0 < raw <= 100:
            self._confirmed_8ch.add(self._rf_slots[offset])
        return False

    def clear_current(self) -> None:
        """Clear current words without substituting stale data or retracting proof."""
        self.master.clear_current()
        self._words.clear()

    def _label(self, offset: int, labels: Mapping[int, str]) -> str | None:
        raw = self._words.get(offset)
        return labels.get(raw) if raw is not None else None

    @property
    def master_configured_mode(self) -> str | None:
        return self.master.value("configured_mode")

    def _comparison(self, slot: int) -> ExtensionComparison:
        binding = self._extensions[slot]
        rf = self._words.get(binding.rf)
        return ExtensionComparison(
            slot, rf if rf is not None and 0 <= rf <= 100 else None,
            self._label(binding.configured, _CONFIGURED), self._label(binding.actual, _ACTUAL),
        )

    def master_view(self) -> MasterView:
        return MasterView(
            self.master_configured_mode, self.master.value("actual_direction"), self.master.value("pump"),
            tuple(self._comparison(slot) for slot in self.confirmed_slots),
        )

    def extension_view(
        self, slot: int, *, zone_owners: Mapping[str, str], detected_zones: Collection[str],
    ) -> ExtensionView | None:
        if slot not in self._confirmed_8ch:
            return None
        return ExtensionView(
            self._comparison(slot), self._label(self._extensions[slot].pump, _PUMP),
            _detected_group(f"8ch:{slot}", zone_owners, detected_zones),
        )
