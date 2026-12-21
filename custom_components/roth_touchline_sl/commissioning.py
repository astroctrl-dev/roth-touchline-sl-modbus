"""Runtime checks for an independently provisioned local control grant."""
import asyncio
from functools import partial
from ipaddress import ip_address
from pathlib import Path
from time import time

from .floor_change import LimitRule
from .local_inputs import LoadedGrant, LocalGrant, LocalSnapshot, grant_stamp_matches, read_local_snapshot
from .network_settings import ROUTE_EPOCH

ROOM_SCOPE = 'room_target'
FLOOR_SCOPE = 'cabled_floor_protection_to_off'
ROOM_REQUESTS = LimitRule(50, 350, 1)
# Reviewed product profile, not a particular device or its observed firmware.
CONTROL_MODEL = 'touchline-sl-r2-8ch'
CONTROL_FIRMWARE = '1.0.15'


def peer_matches_grant(writer, grant: LocalGrant) -> bool:
    peer = writer.get_extra_info('peername')
    if not isinstance(peer, tuple) or len(peer) < 2 or peer[1] != grant.connection.port:
        return False
    try:
        return str(ip_address(peer[0])) == grant.peer_address
    except ValueError:
        return False


class LocalAuthority:
    def __init__(self, snapshot: LocalSnapshot, directory: Path, entry_id: str, executor):
        self._loaded = LoadedGrant(snapshot)
        self._snapshot = snapshot
        self._directory = directory
        self._entry_id = entry_id
        self._executor = executor

    def reviewed_grant(self, coordinator) -> LocalGrant | None:
        return self._reviewed_grant(coordinator, self._loaded.current(self._snapshot, now=time()))

    def _reviewed_grant(self, coordinator, grant: LocalGrant | None) -> LocalGrant | None:
        entry = coordinator._control_entry
        if (grant is None or entry is None or not coordinator._read_route_is_current()
                or (grant.model, grant.firmware) != (CONTROL_MODEL, CONTROL_FIRMWARE)
                or (grant.entry_id, grant.connection, grant.epoch) != (
                    entry.entry_id, coordinator._read_connection, entry.data.get(ROUTE_EPOCH))):
            return None
        return grant

    def current(self, coordinator, zone: str, operation: str) -> LocalGrant | None:
        return self._scoped_grant(coordinator, zone, operation, self.reviewed_grant(coordinator), revoke_mismatch=True)

    def can_advertise(self, coordinator, zone: str, operation: str) -> bool:
        """Project loaded eligibility only; this is not point-of-write authority."""
        grant = self._reviewed_grant(coordinator, self._loaded.peek(self._snapshot, now=time()))
        return self._scoped_grant(coordinator, zone, operation, grant, revoke_mismatch=False) is not None

    def _scoped_grant(self, coordinator, zone: str, operation: str, grant: LocalGrant | None, *,
                      revoke_mismatch: bool) -> LocalGrant | None:
        if grant is None:
            return None
        now = time()
        master = coordinator.system_overview.master.current_control_identity(coordinator._demand_max_age)
        if master is None:
            return None
        serial, firmware = master
        if (serial, firmware) != (grant.serial, grant.firmware):
            if revoke_mismatch:
                self._loaded.revoke()
            return None
        entry = coordinator._control_entry
        if not grant.permits(entry_id=entry.entry_id, connection=coordinator._read_connection,
                             epoch=entry.data.get(ROUTE_EPOCH), now=now, serial=serial,
                             model=CONTROL_MODEL, firmware=firmware, zone=zone, operation=operation):
            return None
        return grant

    def require_unchanged_grant_file(self) -> None:
        """Fence an already validated grant after the last caller await."""
        snapshot = self._snapshot
        if snapshot is None or not grant_stamp_matches(self._directory, self._entry_id, snapshot):
            self._snapshot = None
            self._loaded.revoke()
            raise PermissionError('Roth control not sent: local authorization changed')

    async def require_current(self, coordinator, zone: str, operation: str, expected: LocalGrant) -> None:
        if self.current(coordinator, zone, operation) is not expected:
            raise PermissionError('Roth control not sent: no current local authorization')
        try:
            async with asyncio.timeout(2):
                self._snapshot = await self._executor(partial(read_local_snapshot, self._directory,
                                                               self._entry_id, grant=True))
        except (OSError, TimeoutError):
            self._snapshot = None
        if self.current(coordinator, zone, operation) is not expected:
            raise PermissionError('Roth control not sent: local authorization changed')
