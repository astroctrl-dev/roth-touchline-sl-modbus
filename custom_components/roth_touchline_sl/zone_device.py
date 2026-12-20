"""Shared Home Assistant Device metadata for a Roth gateway zone."""
from homeassistant.helpers.device_registry import DeviceInfo

from .const import DOMAIN


def zone_device_key(entry_id: str, zone: str) -> str:
    """Keep the original climate Device key for this config entry and zone."""
    return f"{entry_id}:zone:{zone}"


def zone_device_info(entry_id: str, zone: str) -> DeviceInfo:
    return DeviceInfo(identifiers={(DOMAIN, zone_device_key(entry_id, zone))}, name=f"Roth {zone}")
