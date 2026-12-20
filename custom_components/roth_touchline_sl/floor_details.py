"""Current-generation detail for one floor, separate from measured temperature."""
from dataclasses import dataclass

from .const import MeasurementKind, Quality
from .model import Reading

_MODE = MeasurementKind.FLOOR_MODE
_UPPER = MeasurementKind.FLOOR_UPPER_LIMIT
_LOWER = MeasurementKind.FLOOR_LOWER_LIMIT
FLOOR_DETAIL_KINDS = (_MODE, _UPPER, _LOWER)
_MODE_LABELS = {0: "Off", 1: "Max temperature protection", 2: "Comfort"}


def valid_uint16(reading: Reading) -> int | None:
    raw = reading.value
    return raw if reading.quality is Quality.VALID and type(raw) is int and 0 <= raw <= 65535 else None


@dataclass
class FloorDetails:
    mode: int | None = None
    upper_c: float | None = None
    lower_c: float | None = None

    def should_read(self, kind: MeasurementKind) -> bool:
        if kind is _MODE:
            return True
        if kind is _UPPER:
            return self.mode in (1, 2)
        return kind is _LOWER and self.mode == 2

    def observe(self, kind: MeasurementKind, reading: Reading) -> bool:
        """Return true only for a new valid lower-limit sample in Comfort."""
        raw = valid_uint16(reading)
        if kind is _MODE:
            mode = raw if raw in _MODE_LABELS else None
            if mode != self.mode:
                # Limits read under another mode are not current in this mode.
                self.upper_c = self.lower_c = None
            self.mode = mode
        elif kind is _UPPER:
            self.upper_c = raw / 10 if raw is not None and self.should_read(kind) else None
        elif kind is _LOWER:
            self.lower_c = raw / 10 if raw is not None and self.should_read(kind) else None
            return self.lower_c is not None
        return False

    def attributes(self, *, lower_admitted: bool, demand: bool | None) -> dict:
        attributes = {
            "floor_mode": _MODE_LABELS.get(self.mode, "unknown"),
            "floor_mode_available": self.mode is not None,
            "zone_demand": "unknown" if demand is None else "Heating" if demand else "Idle",
            "zone_demand_available": demand is not None,
        }
        limits = [("floor_upper_limit", _UPPER, self.upper_c)]
        if lower_admitted:
            limits.append(("floor_lower_limit", _LOWER, self.lower_c))
        for name, kind, value in limits:
            in_use = self.should_read(kind)
            attributes[f"{name}_applicability"] = (
                "unknown" if self.mode is None else "in_use" if in_use else "not_in_use"
            )
            attributes[f"{name}_available"] = in_use and value is not None
            attributes[f"{name}_c"] = value if in_use else None
        return attributes
