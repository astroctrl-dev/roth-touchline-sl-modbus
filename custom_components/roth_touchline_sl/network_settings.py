"""Saved RTU read connection. These settings never authorize a write."""
from collections.abc import Mapping
from dataclasses import dataclass
from ipaddress import ip_address
import re
from uuid import uuid4

from .const import CONF_HOST, CONF_PORT, CONF_UNIT

DEFAULT_READ_UNIT = 1
ROUTE_EPOCH = "route_epoch"
_EPOCH = re.compile(r"[0-9a-f]{32}")


def valid_route_epoch(value: object) -> bool:
    return type(value) is str and _EPOCH.fullmatch(value) is not None


def route_updates(data: Mapping[str, object], connection: 'ReadConnection') -> dict[str, str | int]:
    """Record explicit read edits without ever issuing or moving authority."""
    try:
        previous = ReadConnection.from_data(data)
    except ValueError:
        previous = None
    updates = connection.as_data()
    if previous != connection or not valid_route_epoch(data.get(ROUTE_EPOCH)):
        updates[ROUTE_EPOCH] = uuid4().hex
    return updates


_HOST_LABEL = re.compile(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?")


def _validate_host(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("invalid_host")
    host = value.strip()
    if not host or len(host) > 254 or '%' in host:
        raise ValueError("invalid_host")
    try:
        ip_address(host)
    except ValueError:
        name = host.removesuffix('.')
        if (len(name) > 253 or re.fullmatch(r"[0-9.]+", name)
                or not all(_HOST_LABEL.fullmatch(label) for label in name.split('.'))):
            raise ValueError("invalid_host") from None
    return host


@dataclass(frozen=True, slots=True)
class ReadConnection:
    host: str
    port: int
    unit: int

    @classmethod
    def from_data(cls, data: Mapping[str, object]) -> 'ReadConnection':
        """Read the effective entry data; only an absent legacy unit defaults."""
        host = _validate_host(data.get(CONF_HOST))
        port = data.get(CONF_PORT)
        unit = data.get(CONF_UNIT, DEFAULT_READ_UNIT)
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("invalid_port")
        if type(unit) is not int or not 1 <= unit <= 247:
            raise ValueError("invalid_unit")
        return cls(host, port, unit)

    def as_data(self) -> dict[str, str | int]:
        return {CONF_HOST: self.host, CONF_PORT: self.port, CONF_UNIT: self.unit}
