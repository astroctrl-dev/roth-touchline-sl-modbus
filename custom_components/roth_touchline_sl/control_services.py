"""Resolve floor control calls to this integration's active HA sensor only."""
import asyncio
from functools import partial

from homeassistant.core import SupportsResponse
from homeassistant.exceptions import ServiceValidationError

from .const import DOMAIN, OWNER_RTU_PROFILE, MeasurementKind
from .controls import floor_proposal
from .sensor import RothTemperatureSensor


def _resolve(hass, entity_id):
    if type(entity_id) is not str or not entity_id.startswith('sensor.'):
        raise ServiceValidationError('Select one Roth floor sensor')
    resolved = None
    for entities in hass.data.get(DOMAIN, {}).get('_entry_entities', {}).values():
        for entity in entities:
            if (isinstance(entity, RothTemperatureSensor) and entity.entity_id == entity_id
                    and entity._kind == MeasurementKind.FLOOR_MEASURED.value
                    and entity.coordinator.profile == OWNER_RTU_PROFILE and entity._is_current()):
                if resolved is not None:
                    raise ServiceValidationError('Roth floor change not applied: ambiguous floor sensor')
                resolved = entity.coordinator.bound_controls, entity._zone.upper()
    if resolved is None:
        raise ServiceValidationError('Roth floor change not applied: no active floor sensor')
    return resolved


def async_register_controls(hass):
    async def require_admin(user_id):
        try:
            async with asyncio.timeout(2):
                user = await hass.auth.async_get_user(user_id) if user_id is not None else None
                allowed = user is not None and user.is_active is True and user.is_admin is True
        except Exception:
            raise PermissionError('Roth floor control cannot verify Home Assistant administrator authority') from None
        if not allowed:
            raise PermissionError('Roth floor controls require an active Home Assistant administrator')

    async def snapshot(call):
        require_caller = partial(require_admin, call.context.user_id)
        try:
            await require_caller()
            if set(call.data) != {'entity_id'}:
                raise ServiceValidationError('Select one Roth floor sensor')
            controls, zone = _resolve(hass, call.data['entity_id'])
            return await controls.async_floor_snapshot(zone, require_caller=require_caller)
        except (PermissionError, ValueError, OSError) as err:
            raise ServiceValidationError(str(err)) from err

    async def apply(call):
        require_caller = partial(require_admin, call.context.user_id)
        try:
            await require_caller()
            fields = dict(call.data)
            entity_id, token = fields.pop('entity_id', None), fields.pop('token', None)
            if type(token) is not str or not token:
                raise ServiceValidationError('Roth floor change not applied: open a new floor draft')
            controls, zone = _resolve(hass, entity_id)
            return await controls.async_apply_floor(zone, token, floor_proposal(fields), require_caller=require_caller)
        except (PermissionError, ValueError, OSError) as err:
            raise ServiceValidationError(str(err)) from err

    hass.services.async_register(DOMAIN, 'floor_snapshot', snapshot, supports_response=SupportsResponse.ONLY)
    hass.services.async_register(DOMAIN, 'apply_floor', apply, supports_response=SupportsResponse.ONLY)
