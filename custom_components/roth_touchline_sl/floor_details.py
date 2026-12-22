"""Current-generation settings, independent of measured floor temperature."""
from dataclasses import dataclass

from .const import MeasurementKind, Quality
from .model import Reading

_MODE = MeasurementKind.FLOOR_MODE
_UPPER = MeasurementKind.FLOOR_UPPER_LIMIT
_LOWER = MeasurementKind.FLOOR_LOWER_LIMIT
FLOOR_DETAIL_KINDS = (_MODE, _UPPER, _LOWER)
_MODE_LABELS = {0: "off", 1: "protection", 2: "comfort"}


def valid_uint16(reading: Reading) -> int | None:
    raw = reading.value
    return raw if reading.quality is Quality.VALID and type(raw) is int and 0 <= raw <= 65535 else None


@dataclass
class FloorDetails:
    mode: int | None = None
    upper_c: float | None = None
    lower_c: float | None = None

    def observe(self, kind: MeasurementKind, reading: Reading) -> None:
        """Replace only the observed field, clearing it on a failed read."""
        raw = valid_uint16(reading)
        if kind is _MODE:
            self.mode = raw if raw in _MODE_LABELS else None
        elif kind is _UPPER:
            self.upper_c = raw / 10 if raw is not None else None
        elif kind is _LOWER:
            self.lower_c = raw / 10 if raw is not None else None

    def attributes(self) -> dict:
        return {
            "floor_mode": _MODE_LABELS.get(self.mode, "unknown"),
            "floor_upper_limit": self.upper_c,
            "floor_lower_limit": self.lower_c,
        }
