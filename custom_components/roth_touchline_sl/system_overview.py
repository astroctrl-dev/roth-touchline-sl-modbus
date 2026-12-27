"""Read-only projections from one coordinator-owned register cache."""
from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from time import monotonic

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


# Roth UK/DK Gen 2, pp. 2–3. These are the printed FC03 PDU addresses,
# passed unchanged to the existing single-word read path. Confirmed by Research
# for slots 1–3; no missing-value sentinel is documented.
EXTENSION_REGISTERS = MappingProxyType({
    1: ExtensionRegisters(configured=20, actual=367, pump=375, rf=1654),
    2: ExtensionRegisters(configured=21, actual=368, pump=376, rf=1655),
    3: ExtensionRegisters(configured=22, actual=369, pump=377, rf=1656),
})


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


class SystemSampleExpiry:
    """Own one cancellable expiry callback without retaining a stale timer."""

    def __init__(self) -> None:
        self.handle = None
        self.closed = False

    def schedule(self, loop, delay: float, callback) -> None:
        if self.closed:
            return
        self.cancel_pending()
        self.handle = loop.call_later(max(0.0, delay), self._run, callback)

    def cancel_pending(self) -> None:
        if self.handle is not None:
            self.handle.cancel()
            self.handle = None

    def close(self) -> None:
        self.closed = True
        self.cancel_pending()

    def _run(self, callback) -> None:
        self.handle = None
        if not self.closed:
            callback()


class SystemOverview:
    """Accept finished reads only and expose only samples within their age limit."""

    _MAX_AGE = {"rf": 600.0, "configured": 60.0, "actual": 60.0, "pump": 120.0}

    def __init__(
        self, extension_registers: Mapping[int, ExtensionRegisters] = EXTENSION_REGISTERS,
        *, confirmed: Collection[int] = (), master_cache: dict | None = None,
        clock=monotonic, on_expire=None,
    ) -> None:
        self.master = MasterStatus(master_cache)
        self._master_offsets = {int(word): word for word in MasterWord}
        self._extensions = dict(extension_registers)
        self._rf_slots = {binding.rf: slot for slot, binding in self._extensions.items()}
        self._offsets: set[int] = set()
        for binding in self._extensions.values():
            self._offsets.update((binding.configured, binding.actual, binding.pump, binding.rf))
        self._words: dict[int, int] = {}
        self._observed_at: dict[int, float] = {}
        self._clock = clock
        self._on_expire = on_expire
        self._confirmed_8ch = set(confirmed) & self._extensions.keys()
        self._fresh_8ch: set[int] = set()

    @property
    def confirmed_slots(self) -> tuple[int, ...]:
        return tuple(sorted(self._confirmed_8ch))

    @property
    def fresh_slots(self) -> tuple[int, ...]:
        self._expire()
        return tuple(sorted(self._fresh_8ch))

    def _expire(self) -> tuple[int, ...]:
        now = self._clock()
        expired = []
        changed = set()
        for slot, binding in self._extensions.items():
            for field in ("rf", "configured", "actual", "pump"):
                offset = getattr(binding, field)
                sampled = self._observed_at.get(offset)
                if sampled is not None and now - sampled >= self._MAX_AGE[field]:
                    self._observed_at.pop(offset, None)
                    self._words.pop(offset, None)
                    changed.add(slot)
                    if field == "rf":
                        self._fresh_8ch.discard(slot)
                        expired.append(slot)
        if changed and self._on_expire is not None:
            self._on_expire(tuple(sorted(changed)))
        return tuple(expired)

    def expire(self) -> tuple[int, ...]:
        return self._expire()

    def freshness_deadline(self) -> float | None:
        self._expire()
        deadlines = []
        for binding in self._extensions.values():
            for field in ("rf", "configured", "actual", "pump"):
                sampled = self._observed_at.get(getattr(binding, field))
                if sampled is not None:
                    deadlines.append(sampled + self._MAX_AGE[field])
        return min(deadlines, default=None)

    def observe(self, offset: int, reading: Reading) -> bool:
        """Return whether this response updated the persistent Master snapshot."""
        if offset in self._master_offsets:
            return self.master.observe(self._master_offsets[offset], reading)
        if offset not in self._offsets:
            return False
        self._expire()
        raw = valid_uint16(reading)
        if raw is None:
            self._words.pop(offset, None)
            self._observed_at.pop(offset, None)
            if offset in self._rf_slots:
                self._fresh_8ch.discard(self._rf_slots[offset])
            return False
        if offset in self._rf_slots and not 1 <= raw <= 100:
            # Zero and out-of-domain RF are neither discovery evidence nor a
            # display value. Do not retain them as a current sample.
            self._words.pop(offset, None)
            self._observed_at.pop(offset, None)
            self._fresh_8ch.discard(self._rf_slots[offset])
            return False
        self._words[offset] = raw
        self._observed_at[offset] = self._clock()
        if offset in self._rf_slots:
            slot = self._rf_slots[offset]
            self._confirmed_8ch.add(slot)
            self._fresh_8ch.add(slot)
        return False

    def clear_current(self) -> None:
        """Clear current words without substituting stale data or retracting proof."""
        self.master.clear_current()
        self._words.clear()
        self._observed_at.clear()
        self._fresh_8ch.clear()

    def _label(self, offset: int, labels: Mapping[int, str]) -> str | None:
        self._expire()
        raw = self._words.get(offset)
        return labels.get(raw) if raw is not None else None

    @property
    def master_configured_mode(self) -> str | None:
        return self.master.value("configured_mode")

    def _comparison(self, slot: int) -> ExtensionComparison:
        self._expire()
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
