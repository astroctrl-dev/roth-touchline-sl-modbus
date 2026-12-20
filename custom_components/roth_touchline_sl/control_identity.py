"""Persist only a successful control-route Modbus observation, not an approval."""
from dataclasses import asdict, dataclass
from math import isfinite
from time import time

_MAX_AGE_SECONDS = 24 * 60 * 60


@dataclass(frozen=True, slots=True)
class IdentityScope:
    entry_id: str
    read_host: str
    read_port: int
    read_profile: str
    host: str
    port: int
    unit: int
    route_id: str
    vendor: str
    model: str
    serial: str
    firmware: str


def observation_is_current(observed_at: object) -> bool:
    # Only accept finite UTC epoch seconds; do not extend on restart or use.
    return (type(observed_at) in (int, float) and 0 <= observed_at <= time()
            and isfinite(observed_at) and 0 <= time() - observed_at <= _MAX_AGE_SECONDS)


class ControlIdentityCache:
    def __init__(self, store):
        self._store = store

    async def async_confirm(self, scope: IdentityScope, read_match) -> float:
        key = asdict(scope)
        try:
            record = await self._store.async_load()
            if type(record) is dict:
                saved_key = record.get('connection')
                observed_at = record.get('observed_at')
                if (type(saved_key) is dict and saved_key.keys() == key.keys()
                        and all(type(saved_key[k]) is type(v) and saved_key[k] == v for k, v in key.items())
                        and record.get('serial') == scope.serial and record.get('firmware') == scope.firmware
                        and observation_is_current(observed_at)):
                    return observed_at
            # A rejected record must not reappear after a failed verification or
            # a clock rollback. Never promote display data or an expected value.
            if record is not None and record != {}:
                await self._store.async_save({})
        except Exception as err:
            raise OSError('Roth control identity storage is not available') from err
        serial, firmware = await read_match()
        if serial != scope.serial or firmware != scope.firmware:
            raise PermissionError('Roth control identity did not match')
        observed_at = time()
        try:
            await self._store.async_save({'connection': key, 'observed_at': observed_at,
                                          'serial': serial, 'firmware': firmware})
        except Exception as err:
            raise OSError('Roth control identity observation could not be saved') from err
        return observed_at
