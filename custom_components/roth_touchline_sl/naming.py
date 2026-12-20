"""Locale resolution and stable semantic identity helpers."""
from .const import DEFAULT_NAME_LANGUAGE, SUPPORTED_NAME_LANGUAGES


def resolve_language(preference: str, installation_language: str | None) -> str:
    """Use HA language for Default; explicit supported locale is exact."""
    if preference in SUPPORTED_NAME_LANGUAGES:
        return preference
    if installation_language in SUPPORTED_NAME_LANGUAGES:
        return installation_language
    if installation_language:
        base = installation_language.replace("_", "-").split("-")[0]
        if base in SUPPORTED_NAME_LANGUAGES:
            return base
    return "en-GB"


def stable_sensor_id(zone: str, measurement_kind: str) -> str:
    """ID intentionally excludes translated display names."""
    return f"{zone.strip().casefold()}_{measurement_kind.casefold()}"


def display_name(language: str, zone: str, measurement_kind: str) -> str:
    """Suggested HA name: localized measurement kind plus canonical zone label."""
    import re
    zone_label = zone.strip().upper()
    match = re.fullmatch(r"S0*(\d+)", zone_label)
    if match:
        zone_label = f"S{int(match.group(1)):02d}"
    labels = {
        "floor_measured": {"nb": "Gulvtemperatur", "nn": "Golvtemperatur", "en-GB": "Floor temperature", "de": "Bodentemperatur"},
        "room_measured": {"nb": "Romtemperatur", "nn": "Romtemperatur", "en-GB": "Room temperature", "de": "Raumtemperatur"},
        "room_target": {"nb": "Ønsket romtemperatur", "nn": "Ønskt romtemperatur", "en-GB": "Room target", "de": "Raumsolltemperatur"},
    }
    label = labels.get(measurement_kind, {}).get(language, measurement_kind.replace("_", " ").title())
    return f"{label} {zone_label}"
