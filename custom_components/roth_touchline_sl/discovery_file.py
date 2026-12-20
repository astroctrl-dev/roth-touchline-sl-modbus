"""Per-entry discovery YAML with one writer while the entry is enabled.

Owner edits are supported only after successful unload drains the writer.
Version checks while enabled detect unexpected edits but are not filesystem CAS.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import re
import stat
import tempfile

from .const import MeasurementKind

_LOGGER = logging.getLogger(__name__)
_MAX_BYTES = 8192
_ENTRY_ID = re.compile(r"[a-zA-Z0-9_-]{1,80}")
_ZONE_TOKEN = r'"S(?:0[1-9]|[1-3][0-9]|4[0-8])"'
_ZONE_LIST = re.compile(rf"\[\s*(?:{_ZONE_TOKEN}(?:\s*,\s*{_ZONE_TOKEN})*\s*)?\]")
_REQUIRED_KEYS = {"version", "proven_rooms", "exclude_rooms"}
_KEYS = _REQUIRED_KEYS | {"proven_floors"}
_SEED = b"# Disable the entry and wait for successful unload before editing.\nversion: 1\nproven_rooms: []\nproven_floors: []\nexclude_rooms: []\n"


def discovery_filename(entry_id: str) -> str:
    if _ENTRY_ID.fullmatch(entry_id) is None:
        raise ValueError("invalid discovery entry identifier")
    return f"roth_touchline_sl_discovery_{entry_id}.yaml"


@dataclass(frozen=True)
class DiscoveryDocument:
    contents: bytes
    rooms: frozenset[str]
    floors: frozenset[str]
    excluded: frozenset[str]

    def contains(self, kind: str, zone: str) -> bool:
        if zone in self.excluded:
            return False
        if kind == MeasurementKind.ROOM_MEASURED.value:
            return zone in self.rooms
        return kind == MeasurementKind.FLOOR_MEASURED.value and zone in self.rooms and zone in self.floors


def parse_document(document: bytes) -> DiscoveryDocument:
    if len(document) > _MAX_BYTES:
        raise ValueError("discovery YAML is too large")
    fields = {}
    for line in document.decode("utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, sep, value = line.partition(":")
        if not sep or key not in _KEYS or key in fields:
            raise ValueError("discovery YAML has an unknown, duplicate or malformed field")
        fields[key] = value.strip()
    if not _REQUIRED_KEYS <= fields.keys() or fields["version"] != "1":
        raise ValueError("discovery YAML requires version 1, proven_rooms and exclude_rooms")
    zones = {}
    for key in ("proven_rooms", "proven_floors", "exclude_rooms"):
        text = fields.get(key, "[]")
        if _ZONE_LIST.fullmatch(text) is None:
            raise ValueError(f"{key} must be a list of quoted zones S01–S48")
        value = json.loads(text)
        if len(value) != len(set(value)):
            raise ValueError(f"{key} contains duplicate zones")
        zones[key] = frozenset(value)
    return DiscoveryDocument(document, zones["proven_rooms"], zones["proven_floors"], zones["exclude_rooms"])


def _file_version(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _read(path: Path) -> bytes | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise ValueError("discovery YAML must be a regular file")
        data = stream.read(_MAX_BYTES + 1)
        version = _file_version(before)
        if (version != _file_version(os.fstat(stream.fileno()))
                or version != _file_version(path.stat(follow_symlinks=False))):
            raise ValueError("discovery YAML changed during read; disable before editing")
    return data


def _publish(path: Path, contents: bytes, expected: bytes | None) -> None:
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as temp:
            temp_path = temp.name
            temp.write(contents)
            temp.flush()
            os.fsync(temp.fileno())
        if expected is None:
            try:
                os.link(temp_path, path)
            except FileExistsError:
                pass  # First creation never replaces an owner file.
        else:
            if _read(path) != expected:
                raise ValueError("discovery YAML changed while enabled; disable, review and enable again")
            # The supported owner protocol guarantees one writer at this point.
            # The byte comparison above is best effort with an unsupported editor.
            os.replace(temp_path, path)
            temp_path = None
    finally:
        if temp_path is not None:
            os.unlink(temp_path)


def load_or_create(path_text: str, initialized: bool) -> DiscoveryDocument:
    """Load the owner's exact lists before any polling or entity restoration."""
    path = Path(path_text)
    contents = _read(path)
    if contents is None:
        if initialized:
            raise ValueError("discovery YAML is missing; restore it from backup before enabling")
        _publish(path, _SEED, None)
        contents = _read(path)
        if contents is None:
            raise ValueError("discovery YAML was removed during creation")
    return parse_document(contents)


def mirror_discoveries(path_text: str, current: DiscoveryDocument,
                       rooms: frozenset[str], floors: frozenset[str]) -> DiscoveryDocument:
    """Add only this generation's admitted proofs; never merge a Store snapshot."""
    next_rooms = current.rooms | (rooms - current.excluded)
    next_floors = current.floors | ((floors & next_rooms) - current.excluded)
    updates = {}
    if next_rooms != current.rooms:
        updates["proven_rooms"] = json.dumps(sorted(next_rooms))
    if next_floors != current.floors:
        updates["proven_floors"] = json.dumps(sorted(next_floors))
    if not updates:
        return current
    replacement = []
    for line in current.contents.decode("utf-8").splitlines():
        key = line.partition(":")[0]
        replacement.append(f"{key}: {updates.pop(key)}" if key in updates else line)
    replacement.extend(f"{key}: {value}" for key, value in updates.items())
    updated = parse_document(("\n".join(replacement) + "\n").encode())
    _publish(Path(path_text), updated.contents, current.contents)
    return updated


class DiscoveryWriter:
    """Single writer for one enabled generation. Drain before yielding to editor."""

    def __init__(self, path: str, document: DiscoveryDocument, executor):
        self.path = path
        self.document = document
        self._executor = executor
        self._rooms: set[str] = set()
        self._floors: set[str] = set()
        self._task: asyncio.Task | None = None
        self._closed = False
        self.failed = False

    def queue_admitted(self, kind: str, zone: str) -> None:
        if (self._closed or self.failed or zone in self.document.excluded
                or self.document.contains(kind, zone)):
            return
        if kind == MeasurementKind.ROOM_MEASURED.value:
            self._rooms.add(zone)
        elif kind == MeasurementKind.FLOOR_MEASURED.value and zone in self.document.rooms:
            self._floors.add(zone)
        else:
            return
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._write_pending())

    async def _write_pending(self) -> None:
        while self._rooms or self._floors:
            rooms, floors = frozenset(self._rooms), frozenset(self._floors)
            self._rooms.clear()
            self._floors.clear()
            try:
                self.document = await self._executor(mirror_discoveries, self.path, self.document, rooms, floors)
            except (OSError, ValueError) as err:
                self.failed = True
                self._rooms.clear()
                self._floors.clear()
                _LOGGER.error("Roth discovery mirror paused for %s: %s. Disable, review YAML and enable again.",
                              Path(self.path).name, err)
                return

    async def async_close(self) -> None:
        self._closed = True
        if self._task is not None:
            await asyncio.shield(self._task)
