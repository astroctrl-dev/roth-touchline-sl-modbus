"""Decode the approved Roth Master words without transport or HA dependencies."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import IntEnum

from .floor_details import valid_uint16
from .model import Reading


class MasterWord(IntEnum):
    # Roth Touchline SL RTU specification, July 2024, pp. 2–3.
    FW_DATE = 1
    FW_TIME = 2
    FW_MAJOR = 3
    FW_MINOR = 4
    FW_REVISION = 5
    PCB = 6
    SERIAL_HIGH = 7
    SERIAL_LOW = 8
    BOOT_MAJOR = 9
    BOOT_MINOR = 10
    BOOT_REVISION = 11
    CLOCK_DAY = 12
    CLOCK_MONTH = 13
    CLOCK_YEAR = 14
    CLOCK_HOUR = 15
    CLOCK_MINUTE = 16
    CLOCK_SECOND = 17
    QUICK_ACTION = 18
    CONFIGURED_MODE = 19
    ACTUAL_DIRECTION = 366
    PUMP = 374


FIELDS = {
    "configured_mode": "Configured mode", "actual_direction": "Actual direction", "pump": "Pump",
    "quick_action": "QuickActions", "clock": "Controller clock", "firmware_build": "Firmware build date and time",
    "firmware_version": "Firmware version", "pcb_version": "PCB version",
    "technical_serial": "Technical serial number", "bootloader_version": "Bootloader version",
}
_W = MasterWord
_CONFIGURED_MODES = {0: "Heat", 1: "Cool", 2: "Auto"}
_SINGLE = {
    _W.CONFIGURED_MODE: ("configured_mode", _CONFIGURED_MODES),
    _W.ACTUAL_DIRECTION: ("actual_direction", {0: "Heating", 1: "Cooling"}),
    _W.PUMP: ("pump", {0: "Off", 1: "On"}),
    _W.QUICK_ACTION: ("quick_action", {0: "Normal", 1: "Holiday", 2: "Eco", 3: "Comfort"}),
    _W.PCB: ("pcb_version", None),
}
_COMPOSITES = {
    "firmware_build": (_W.FW_DATE, _W.FW_TIME),
    "firmware_version": (_W.FW_MAJOR, _W.FW_MINOR, _W.FW_REVISION),
    "technical_serial": (_W.SERIAL_HIGH, _W.SERIAL_LOW),
    "bootloader_version": (_W.BOOT_MAJOR, _W.BOOT_MINOR, _W.BOOT_REVISION),
    "clock": (_W.CLOCK_DAY, _W.CLOCK_MONTH, _W.CLOCK_YEAR, _W.CLOCK_HOUR, _W.CLOCK_MINUTE, _W.CLOCK_SECOND),
}
_GROUP = {word: field for field, words in _COMPOSITES.items() for word in words}
_CACHED_SINGLES = {field: labels for word, (field, labels) in _SINGLE.items() if word is not _W.PUMP}
_CACHED_GROUPS = ('firmware_build', 'firmware_version', 'technical_serial')


def valid_configured_mode(reading: Reading) -> bool:
    """A well-formed reply alone does not establish a valid Master mode."""
    return valid_uint16(reading) in _CONFIGURED_MODES


def _clock_text(year: int, month: int, day: int, hour: int, minute: int, second: int | None = None) -> str | None:
    if not (0 <= year <= 99 or 1000 <= year <= 9999):
        return None
    try:
        datetime(2000 + year if year < 100 else year, month, day, hour, minute, second or 0)
    except ValueError:
        return None
    year_text = f"{year:02d}" if year < 100 else f"{year:04d}"
    value = f"{year_text}-{month:02d}-{day:02d} {hour:02d}:{minute:02d}"
    return value if second is None else f"{value}:{second:02d}"


def _decode_group(field: str, values: tuple[int, ...]) -> str | None:
    if field == "firmware_build":
        date_word, time_word = values
        month_day, year = divmod(date_word, 100)
        month, day = divmod(month_day, 40)
        hour, minute = divmod(time_word, 100)
        return _clock_text(year, month, day, hour, minute)
    if field == "clock":
        day, month, year, hour, minute, second = values
        return _clock_text(year, month, day, hour, minute, second)
    if field == "technical_serial":
        high, low = values
        return str((high << 16) | low)
    return ".".join(map(str, values))


def _observed_at() -> str:
    return datetime.now(UTC).isoformat()


@dataclass(frozen=True, slots=True)
class _Verified:
    value: str
    words: tuple[int, ...]
    observed_at: str


def _restore_field(field: str, record: object) -> _Verified | None:
    if not isinstance(record, dict):
        return None
    words, observed_at = record.get('words'), record.get('observed_at')
    if (not isinstance(words, list) or not words or any(type(word) is not int or not 0 <= word <= 65535
                                                       for word in words)
            or not isinstance(observed_at, str)):
        return None
    try:
        if datetime.fromisoformat(observed_at).utcoffset() != timedelta(0):
            return None
    except ValueError:
        return None
    values = tuple(words)
    if field in _CACHED_SINGLES and len(values) == 1:
        labels = _CACHED_SINGLES[field]
        value = str(values[0]) if labels is None else labels.get(values[0])
    elif field in _CACHED_GROUPS and len(values) == len(_COMPOSITES[field]):
        value = _decode_group(field, values)
    else:
        return None
    return _Verified(value, values, observed_at) if value is not None else None


class MasterStatus:
    def __init__(self, cache: dict | None = None) -> None:
        self._values: dict[str, str] = {}
        self._pending: dict[MasterWord, int] = {}
        self._verified = {}
        for field, record in (cache or {}).items():
            if (verified := _restore_field(field, record)) is not None:
                self._verified[field] = verified
        self.admitted = bool(self._verified)

    def value(self, field: str) -> str | None:
        """Return only a current-generation value for existing consumers."""
        return self._values.get(field)

    def has_current_field_for(self, word: MasterWord) -> bool:
        """A valid current decode, not an individual word or restored value."""
        field = _SINGLE[word][0] if word in _SINGLE else _GROUP[word]
        return self.value(field) is not None

    def current_control_identity(self, max_age: float) -> tuple[str, str] | None:
        """Require current, independently observed words inside the polling window."""
        now = datetime.now(UTC)
        identity = []
        for field in ('technical_serial', 'firmware_version'):
            observation = self._verified.get(field)
            if observation is None or self.value(field) != observation.value:
                return None
            age = (now - datetime.fromisoformat(observation.observed_at)).total_seconds()
            if not 0 <= age <= max_age:
                return None
            identity.append(observation.value)
        return identity[0], identity[1]

    def display_value(self, field: str) -> str | None:
        if field in self._verified:
            return self._verified[field].value
        return self.value(field)

    def display_attributes(self, field: str) -> dict[str, str] | None:
        verified = self._verified.get(field)
        if verified is None:
            return None
        return {'observed_at': verified.observed_at,
                'observation_status': 'current' if field in self._values else 'last_verified'}

    def snapshot(self) -> dict:
        return {field: {'words': list(record.words), 'observed_at': record.observed_at}
                for field, record in self._verified.items()}

    def clear_current(self) -> None:
        self._values.clear()
        self._pending.clear()

    def observe(self, word: MasterWord, reading: Reading) -> bool:
        """Return true only when a complete verified field updates the durable cache."""
        raw = valid_uint16(reading)
        if word in _SINGLE:
            field, labels = _SINGLE[word]
            value = None if raw is None else str(raw) if labels is None else labels.get(raw)
            return self._publish(field, value, () if raw is None else (raw,))
        field = _GROUP[word]
        batch = _COMPOSITES[field]
        if word == batch[0]:
            for part in batch:
                self._pending.pop(part, None)
        if raw is None:
            self._pending.pop(word, None)
            self._publish(field, None, ())
        else:
            self._pending[word] = raw
        if word == batch[-1]:
            values = tuple(self._pending.pop(part) for part in batch if part in self._pending)
            return self._publish(field, _decode_group(field, values) if len(values) == len(batch) else None, values)
        return False

    def _publish(self, field: str, value: str | None, words: tuple[int, ...]) -> bool:
        if value is None:
            self._values.pop(field, None)
            return False
        self.admitted = True
        self._values[field] = value
        if field not in _CACHED_SINGLES and field not in _CACHED_GROUPS:
            return False
        record = _Verified(value, words, _observed_at())
        if self._verified.get(field) == record:
            return False
        self._verified[field] = record
        return True
