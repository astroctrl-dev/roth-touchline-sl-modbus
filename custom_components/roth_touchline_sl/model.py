"""Transport-independent quality and temperature model."""
from dataclasses import dataclass
from .const import MeasurementKind, Quality, SCALE

@dataclass(frozen=True)
class Reading:
    value: int | float | None
    quality: Quality

    @property
    def temperature_c(self) -> float | None:
        if self.quality is not Quality.VALID or self.value is None:
            return None
        return float(self.value) * SCALE[self.kind]

    kind: MeasurementKind = MeasurementKind.FLOOR_MEASURED


def decode_temperature(kind: MeasurementKind, reading: Reading) -> float | None:
    """Convert a valid printed tenths-Celsius value; never substitute another kind."""
    if reading.quality is not Quality.VALID or reading.value is None:
        return None
    return float(reading.value) * SCALE[kind]


def decode_boolean(reading: Reading, *, active_value: int, inactive_value: int) -> bool | None:
    """Decode documented binary telemetry without inferring a setting or output."""
    if reading.quality is not Quality.VALID or reading.value not in (inactive_value, active_value):
        return None
    return reading.value == active_value


def decode_percentage(reading: Reading) -> float | None:
    """Decode a reported 0..100 percent telemetry sample; do not estimate opening."""
    if reading.quality is not Quality.VALID or reading.value is None:
        return None
    value = float(reading.value)
    return value if 0 <= value <= 100 else None
