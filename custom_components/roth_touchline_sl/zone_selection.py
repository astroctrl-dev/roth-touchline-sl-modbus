"""Parse the integration's software-supported room-selection domain.

The domain is S01-S48 because this integration's existing profile and stable
entity model implement those slots; this is not a claim of vendor bounds.
"""
from __future__ import annotations

from dataclasses import dataclass
import re

from .const import CONF_ROOM_ZONE_SELECTION, CONF_ZONES

SOFTWARE_ZONE_DOMAIN = tuple(f"S{number:02d}" for number in range(1, 49))
ROOM_ZONE_THERMOSTAT_SELECTION = "room_zone_thermostat_selection"
_ROOM_TERM = re.compile(r"\s*S([0-9]{1,2})(?:\s*[-\u2013]\s*S([0-9]{1,2}))?\s*", re.IGNORECASE)


@dataclass(frozen=True)
class RoomSelection:
    text: str
    zones: tuple[str, ...]
    singles: tuple[str, ...]


def _canonical(zones):
    selected = set(zones)
    terms = []
    index = 1
    while index <= len(SOFTWARE_ZONE_DOMAIN):
        zone = SOFTWARE_ZONE_DOMAIN[index - 1]
        if zone not in selected:
            index += 1
            continue
        first = index
        while index < len(SOFTWARE_ZONE_DOMAIN) and SOFTWARE_ZONE_DOMAIN[index] in selected:
            index += 1
        last = index
        terms.append(zone if first == last else f"{zone}-S{last:02d}")
        index += 1
    return ", ".join(terms)


def saved_primary_selection(data, options) -> str:
    """Read unified or legacy primary selection, preferring options per key."""
    for values in (options, data):
        if (text := values.get(CONF_ROOM_ZONE_SELECTION)) is not None:
            if not isinstance(text, str):
                raise ValueError("invalid_room_zone_range")
            return text
        if CONF_ZONES in values:
            legacy = values[CONF_ZONES]
            if isinstance(legacy, str):
                return legacy
            if not isinstance(legacy, (list, tuple)) or any(not isinstance(zone, str) for zone in legacy):
                raise ValueError("invalid_room_zone_range")
            return ", ".join(legacy)
    return ""


def merge_room_selections(*values: str) -> RoomSelection:
    """Union legacy selection fields and return one sorted, deduplicated value."""
    zones = set()
    for value in values:
        if value:
            zones.update(parse_room_selection(value).zones)
    if not zones:
        return parse_room_selection("")
    return parse_room_selection(", ".join(zone for zone in SOFTWARE_ZONE_DOMAIN if zone in zones))


def migrate_legacy_selections(data, options) -> RoomSelection:
    """Resolve old primary/range fields with options-over-data precedence.

    A present blank primary is the new full-domain selection. A missing or blank
    legacy extra range contributes no zones; it must never expand to full domain.
    """
    primary_present = any(
        CONF_ROOM_ZONE_SELECTION in values or CONF_ZONES in values
        for values in (options, data)
    )
    primary_text = saved_primary_selection(data, options)
    range_text = options.get("room_zone_range", data.get("room_zone_range"))
    if range_text is None or (isinstance(range_text, str) and not range_text.strip()):
        extra = ()
    else:
        extra = parse_room_selection(range_text).zones
    if primary_present and (primary_text.strip() or not extra):
        primary = parse_room_selection(primary_text).zones
    else:
        # A blank legacy primary with an extra range is the old extra-only
        # shape, not the new UI's blank=all choice. New saves persist S01-S48.
        primary = ()
    combined = tuple(zone for zone in SOFTWARE_ZONE_DOMAIN if zone in set(primary) | set(extra))
    return parse_room_selection(", ".join(combined)) if combined else parse_room_selection("")


def saved_thermostat_selection(data, options) -> tuple[str, ...]:
    """Return only primary thermostat zones, keeping legacy extras read-only."""
    for values in (options, data):
        if ROOM_ZONE_THERMOSTAT_SELECTION in values:
            text = values[ROOM_ZONE_THERMOSTAT_SELECTION]
            if not isinstance(text, str):
                raise ValueError("invalid_room_zone_range")
            return () if not text.strip() else parse_room_selection(text).zones
    primary_text = saved_primary_selection(data, options)
    range_text = options.get("room_zone_range", data.get("room_zone_range"))
    if range_text is not None and isinstance(range_text, str) and range_text.strip() and not primary_text.strip():
        return ()
    if primary_text.strip():
        return parse_room_selection(primary_text).zones
    return SOFTWARE_ZONE_DOMAIN


def parse_room_selection(value: str) -> RoomSelection:
    """Parse comma-separated singles/ranges; blank selects software domain."""
    if not isinstance(value, str) or len(value) > 1024:
        raise ValueError("invalid_room_zone_range")
    if not value.strip():
        return RoomSelection("S01-S48", SOFTWARE_ZONE_DOMAIN, ())
    zones = set()
    singles = set()
    for term in value.split(","):
        match = _ROOM_TERM.fullmatch(term)
        if match is None:
            raise ValueError("invalid_room_zone_range")
        lower, upper = match.groups()
        first, last = int(lower), int(upper or lower)
        if not 1 <= first <= last <= 48:
            raise ValueError("invalid_room_zone_range")
        if upper is None:
            singles.add(f"S{first:02d}")
        zones.update(f"S{number:02d}" for number in range(first, last + 1))
    ordered = tuple(zone for zone in SOFTWARE_ZONE_DOMAIN if zone in zones)
    return RoomSelection(_canonical(ordered), ordered, tuple(zone for zone in ordered if zone in singles))
