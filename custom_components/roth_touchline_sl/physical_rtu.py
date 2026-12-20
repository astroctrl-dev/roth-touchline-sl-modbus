"""Shared Modbus RTU framing constants and checksum."""
from __future__ import annotations

import asyncio
from typing import Awaitable, Callable

UNIT_ID = 1
FUNCTION_READ_HOLDING_REGISTERS = 3

StreamConnect = Callable[[], Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]]]


def modbus_crc16(frame: bytes) -> int:
    """Return Modbus RTU CRC-16 (wire order is low byte then high byte)."""
    crc = 0xFFFF
    for byte in frame:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ (0xA001 if crc & 1 else 0)
    return crc
