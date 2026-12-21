"""Room-target wire convention for the confirmed Gen 2 profile."""
import re

# Roth p. 2 reserves 221–268; the grouped zone label disagrees with the
# count. Varibits corroborates 48 consecutive zones, not the PDU base or
# signedness. The independent Jalle19 example uses this PDU convention.
# This is not an OEM correction or proof of behavior on extensions.
_ZONE = re.compile(r'S(0[1-9]|[1-3][0-9]|4[0-8])')


def room_profile_offset(zone: str) -> int | None:
    """Return a bounded holding PDU, not detection or permission to send."""
    match = _ZONE.fullmatch(zone) if isinstance(zone, str) else None
    return 221 + int(match[1]) - 1 if match else None
