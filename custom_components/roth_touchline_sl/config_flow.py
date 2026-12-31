"""Native HA setup, network reconfiguration and integration options."""
from __future__ import annotations

import asyncio

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.helpers import selector

from .const import (CONF_ALLOW_FLOOR_CHANGES, CONF_CONFIRMED_BMS_EPOCH, CONF_CONFIRM_BMS_FIRMWARE,
                    CONF_FLOOR_ZONES, CONF_HOST, CONF_NAME_LANGUAGE, CONF_PORT,
                    CONF_ROOM_ZONE_RANGE, CONF_ROOM_ZONE_SELECTION, CONF_SOURCE_PROFILE, CONF_UNIT, CONF_ZONES,
                    DEFAULT_NAME_LANGUAGE, DOMAIN, OWNER_RTU_PROFILE, SUPPORTED_NAME_LANGUAGES)
from .floor_change import floor_changes_allowed
from .network_settings import DEFAULT_READ_UNIT, ROUTE_EPOCH, ReadConnection, route_updates
from .owner_rtu import async_validate_read_connection
from .zone_selection import (ROOM_ZONE_THERMOSTAT_SELECTION, migrate_legacy_selections,
                             parse_room_selection, saved_thermostat_selection)


def _selection(user_input, *, previous_floors=()):
    try:
        primary = parse_room_selection(user_input.get(CONF_ZONES, ""))
        legacy_text = user_input.get(CONF_ROOM_ZONE_RANGE, "")
        legacy = parse_room_selection(legacy_text) if legacy_text else None
    except ValueError as err:
        raise vol.Invalid(str(err)) from err
    zones = tuple(dict.fromkeys((*primary.zones, *(legacy.zones if legacy else ()))))
    merged = parse_room_selection(", ".join(zones))
    return {CONF_ROOM_ZONE_SELECTION: merged.text,
            ROOM_ZONE_THERMOSTAT_SELECTION: primary.text,
            CONF_FLOOR_ZONES: list(previous_floors),
            CONF_NAME_LANGUAGE: user_input.get(CONF_NAME_LANGUAGE, DEFAULT_NAME_LANGUAGE)}


_NETWORK_FIELD_TYPES = {CONF_HOST: str, CONF_PORT: int, CONF_UNIT: int}


def _network_fields(values):
    supplied = {CONF_UNIT: DEFAULT_READ_UNIT, **values}
    return {vol.Required(key, default=supplied[key]) if key in supplied else vol.Required(key): field_type
            for key, field_type in _NETWORK_FIELD_TYPES.items()}


def _confirmation_field(values):
    return {vol.Optional(CONF_CONFIRM_BMS_FIRMWARE, default=values.get(CONF_CONFIRM_BMS_FIRMWARE) is True): bool}


def _schema(*, setup, zones, room_range, language, allow_floor_changes=False, network=None):
    fields = _network_fields(network or {}) if setup else {
        vol.Optional(CONF_ALLOW_FLOOR_CHANGES, default=allow_floor_changes): bool,
    }
    if setup:
        fields.update(_confirmation_field(network or {}))
    fields[vol.Optional(CONF_ZONES, default=zones)] = str
    fields[vol.Required(CONF_NAME_LANGUAGE, default=language)] = selector.SelectSelector(
        selector.SelectSelectorConfig(options=[DEFAULT_NAME_LANGUAGE, *SUPPORTED_NAME_LANGUAGES],
                                      mode=selector.SelectSelectorMode.DROPDOWN,
                                      translation_key="name_language"))
    return vol.Schema(fields)


class RothConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def _validate_connection(self, connection: ReadConnection) -> bool:
        # Share the normal poll lock. Some gateways accept only one RTU client.
        domain_data = self.hass.data.setdefault(DOMAIN, {})
        lock = domain_data.setdefault("_owner_rtu_lock", asyncio.Lock())
        return await async_validate_read_connection(connection, lock)

    async def async_step_user(self, user_input=None):
        # Stable sensor IDs are single-gateway IDs. Change that gateway through Reconfigure.
        if self._async_current_entries(include_ignore=False):
            return self.async_abort(reason="already_configured")
        errors = {}
        if user_input is not None:
            try:
                connection = ReadConnection.from_data(user_input)
                settings = _selection(user_input)
            except (ValueError, vol.Invalid) as err:
                errors["base"] = str(err)
            else:
                if user_input.get(CONF_CONFIRM_BMS_FIRMWARE) is not True:
                    errors["base"] = "confirm_bms_firmware"
                elif await self._validate_connection(connection):
                    await self.async_set_unique_id(OWNER_RTU_PROFILE)
                    self._abort_if_unique_id_configured()
                    route = route_updates({}, connection)
                    return self.async_create_entry(title="Roth Touchline SL", data={
                        CONF_SOURCE_PROFILE: OWNER_RTU_PROFILE, **route, **settings,
                        CONF_CONFIRMED_BMS_EPOCH: route[ROUTE_EPOCH],
                    })
                else:
                    errors["base"] = "cannot_connect"
        values = user_input or {}
        return self.async_show_form(step_id="user", data_schema=_schema(
            setup=True, zones=values.get(CONF_ZONES, ""),
            room_range=values.get(CONF_ROOM_ZONE_RANGE, ""),
            language=values.get(CONF_NAME_LANGUAGE, DEFAULT_NAME_LANGUAGE), network=values), errors=errors)

    async def async_step_reconfigure(self, user_input=None):
        entry = self._get_reconfigure_entry()
        saved = {key: entry.data[key] for key in _NETWORK_FIELD_TYPES if key in entry.data}
        errors = {}
        if user_input is not None:
            try:
                connection = ReadConnection.from_data(user_input)
            except ValueError as err:
                errors["base"] = str(err)
            else:
                if await self._validate_connection(connection):
                    updates = route_updates(entry.data, connection)
                    if user_input.get(CONF_CONFIRM_BMS_FIRMWARE) is True:
                        updates[CONF_CONFIRMED_BMS_EPOCH] = updates.get(ROUTE_EPOCH, entry.data.get(ROUTE_EPOCH))
                    return self.async_update_reload_and_abort(
                        entry, data_updates=updates, reload_even_if_entry_is_unchanged=False,
                    )
                errors["base"] = "cannot_connect"
        values = user_input or saved
        return self.async_show_form(step_id="reconfigure", errors=errors,
                                    data_schema=vol.Schema({**_network_fields(values), **_confirmation_field(values)}))

    class OptionsFlow(config_entries.OptionsFlow):
        async def async_step_init(self, user_input=None):
            errors = {}
            current = {**self.config_entry.data, **self.config_entry.options}
            try:
                zones = migrate_legacy_selections(
                    self.config_entry.data, self.config_entry.options).text
            except ValueError as err:
                zones = ""
                if user_input is None:
                    errors["base"] = str(err)
            values = {
                CONF_ZONES: zones,
                CONF_ROOM_ZONE_RANGE: "",
                CONF_NAME_LANGUAGE: current.get(CONF_NAME_LANGUAGE, DEFAULT_NAME_LANGUAGE),
                CONF_ALLOW_FLOOR_CHANGES: floor_changes_allowed(self.config_entry),
            }
            if user_input is not None:
                values.update(user_input)
                try:
                    zone_settings = _selection(values, previous_floors=current.get(CONF_FLOOR_ZONES) or ())
                    if parse_room_selection(values.get(CONF_ZONES, "")).text == zones:
                        preserved = saved_thermostat_selection(
                            self.config_entry.data, self.config_entry.options)
                        zone_settings[ROOM_ZONE_THERMOSTAT_SELECTION] = (
                            parse_room_selection(", ".join(preserved)).text if preserved else "")
                    data = {**self.config_entry.data, **zone_settings}
                    settings = {**self.config_entry.options, **zone_settings}
                    for retired_key in (CONF_ZONES, CONF_ROOM_ZONE_RANGE):
                        data.pop(retired_key, None)
                        settings.pop(retired_key, None)
                    self.hass.config_entries.async_update_entry(self.config_entry, data=data)
                    settings[CONF_ALLOW_FLOOR_CHANGES] = values[CONF_ALLOW_FLOOR_CHANGES] is True
                    return self.async_create_entry(title="", data=settings)
                except vol.Invalid as err:
                    errors["base"] = str(err)
            return self.async_show_form(step_id="init", data_schema=_schema(
                setup=False, zones=values[CONF_ZONES], room_range=values[CONF_ROOM_ZONE_RANGE],
                language=values[CONF_NAME_LANGUAGE],
                allow_floor_changes=values[CONF_ALLOW_FLOOR_CHANGES] is True), errors=errors)

    @staticmethod
    def async_get_options_flow(config_entry):
        return RothConfigFlow.OptionsFlow()
