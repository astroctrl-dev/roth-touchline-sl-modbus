"""Per-entry durable inclusion and verified Master display data using HA Store."""
from __future__ import annotations
import asyncio
import logging
import re
from typing import Any

from homeassistant.helpers.storage import Store

from .inclusion import InclusionModel

_ZONE = re.compile(r"S(?:0[1-9]|[1-3][0-9]|4[0-8])")

_LOGGER = logging.getLogger(__name__)

class InclusionPersistence:
    """Own one Store/model/writer across reloads for a single config entry."""
    def __init__(self, hass, entry_id: str):
        self.store = Store(hass, 1, f"roth_touchline_sl.{entry_id}.owner_rtu_inclusion", atomic_writes=True)
        self.model = InclusionModel()
        self.uncertain = False
        self.discovery_initialized = False
        self.floor_lower_limit_admitted: set[str] = set()
        self.confirmed_8ch: set[int] = set()
        self.master_cache: dict = {}
        self.writes_enabled = True
        self._lock = asyncio.Lock()
        self._pending: dict[str, Any] | None = None
        self._task: asyncio.Task | None = None
        self._last_submitted: dict[str, Any] | None = None

    async def async_load(self) -> None:
        try:
            stored = await self.store.async_load()
        except Exception:
            _LOGGER.exception("Could not load Roth inclusion metadata; retaining registry rows and starting unavailable")
            self.uncertain = True
            self.writes_enabled = False
            return
        if stored is None:
            # None means no usable stored data (first use or Store corruption recovery).
            # Do not infer identities from the HA entity registry.
            self.uncertain = True
            _LOGGER.warning("No usable Roth inclusion metadata; existing registry rows remain unverified until fresh mapped readings")
            return
        try:
            initialized = stored.get("discovery_initialized", False)
            if type(initialized) is not bool:
                raise ValueError("invalid discovery initialization marker")
            self.model = InclusionModel.restore(stored)
            self.discovery_initialized = initialized
            # This cache belongs to this entry only. The projection validates each field.
            cache = stored.get("master_last_verified")
            if isinstance(cache, dict):
                self.master_cache = cache
            # Persist only the floor proof, never floor mode, demand or limits.
            proofs = stored.get("floor_lower_limit_admitted", [])
            if isinstance(proofs, list):
                self.floor_lower_limit_admitted = {
                    zone for zone in proofs if isinstance(zone, str) and _ZONE.fullmatch(zone)
                }
            for key, admitted in stored.items():
                if admitted is not True or not isinstance(key, str) or not key.endswith('_lower_limit_admitted'):
                    continue
                zone = key.removesuffix('_lower_limit_admitted').upper()
                if _ZONE.fullmatch(zone) and self.model.has_owner_proof(f'site_{zone.lower()}_floor_measured'):
                    self.floor_lower_limit_admitted.add(zone)
            slots = stored.get("confirmed_8ch", [])
            if isinstance(slots, list):
                self.confirmed_8ch = {slot for slot in slots if type(slot) is int and 1 <= slot <= 3}
        except Exception:
            _LOGGER.exception("Roth inclusion metadata is unusable; preserving existing registry rows")
            self.uncertain = True
            self.writes_enabled = False
            return
        self._last_submitted = self._snapshot()

    def _snapshot(self) -> dict[str, Any]:
        return {**self.model.snapshot(), "discovery_initialized": self.discovery_initialized,
                "floor_lower_limit_admitted": sorted(self.floor_lower_limit_admitted),
                "confirmed_8ch": sorted(self.confirmed_8ch),
                "master_last_verified": self.master_cache}

    def prepare_reload(self) -> None:
        """Discard runtime-only values and pending acknowledgements, retain identity/fences."""
        self.model.loaded.clear()
        self.model.pending.clear()
        for state in self.model.inventory.values():
            state.available = False
            state.value = None
            state.raw_value = None
            state.quality = "unavailable"

    def schedule_save_if_changed(self) -> None:
        if not self.writes_enabled:
            return
        snapshot = self._snapshot()
        if snapshot == self._last_submitted or snapshot == self._pending:
            return
        self._pending = snapshot
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._write_pending())

    async def _write_pending(self) -> None:
        async with self._lock:
            while self._pending is not None:
                snapshot = self._pending
                self._pending = None
                try:
                    # Core's Store API does not expose a per-revision disk receipt.
                    await self.store.async_save(snapshot)
                except Exception:
                    _LOGGER.exception("Roth inclusion metadata save failed; disk durability is unconfirmed")
                    continue
                self._last_submitted = snapshot

    async def async_flush(self) -> None:
        task = self._task
        if task is not None:
            await asyncio.shield(task)
