"""Parse room-zone selections without inferring wire or device assignments."""
from __future__ import annotations

from dataclasses import dataclass
import re

from .const import CONF_ROOM_ZONE_SELECTION, CONF_ZONES

# Slot syntax is not an allowlist of wire offsets.
_ROOM_TERM = re.compile(r"\s*S([0-9]{1,2})(?:\s*[-–]\s*S([0-9]{1,2}))?\s*", re.IGNORECASE)


@dataclass(frozen=True)
class RoomSelection:
    text: str
    zones: tuple[str, ...]
    singles: tuple[str, ...]

def saved_primary_selection(data, options) -> str:
    """Read saved selections in place, including lists from older options."""
    for values in (options, data):
        if (text := values.get(CONF_ROOM_ZONE_SELECTION)) is not None:
            if not isinstance(text, str):
                raise ValueError("invalid_room_zone_range")
            return text
        if CONF_ZONES in values:
            legacy = values[CONF_ZONES]
            if not isinstance(legacy, (list, tuple)) or any(not isinstance(zone, str) for zone in legacy):
                raise ValueError("invalid_room_zone_range")
            return ", ".join(legacy)
    return ""


def parse_room_selection(value: str) -> RoomSelection:
    """Reject any malformed term; retain valid but unmapped choices as diagnostics."""
    if not isinstance(value, str) or len(value) > 1024:
        raise ValueError("invalid_room_zone_range")
    if not value.strip():
        return RoomSelection("", (), ())
    terms, zones, singles = {}, {}, {}
    for term in value.split(","):
        match = _ROOM_TERM.fullmatch(term)
        if match is None:
            raise ValueError("invalid_room_zone_range")
        lower, upper = match.groups()
        first, last = int(lower), int(upper or lower)
        if not 1 <= first <= last <= 48:
            raise ValueError("invalid_room_zone_range")
        start = f"S{first:02d}"
        if upper is None:
            singles[start] = None
            terms[start] = None
        else:
            terms[f"{start}-S{last:02d}"] = None
        zones.update(dict.fromkeys(f"S{number:02d}" for number in range(first, last + 1)))
    return RoomSelection(", ".join(terms), tuple(zones), tuple(singles))
