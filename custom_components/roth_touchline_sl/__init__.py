"""Roth Touchline SL telemetry and separately commissioned controls."""
from __future__ import annotations

import asyncio
from functools import partial
import logging
from pathlib import Path

from .const import (DOMAIN, OWNER_RTU_PROFILE, CONF_CONFIRMED_BMS_EPOCH, CONF_SOURCE_PROFILE,
                    CONF_ROOM_ZONE_RANGE)
from .network_settings import ROUTE_EPOCH, ReadConnection, valid_route_epoch

PLATFORMS = ["sensor", "climate", "select"]
_LOGGER = logging.getLogger(__name__)

async def async_setup(hass, _config):
    """Register bounded control handlers; configuration cannot activate a wire route."""
    from .control_services import async_register_controls

    async_register_controls(hass)
    return True


async def async_setup_entry(hass, entry):
    """Start polling only an explicitly configured owner RTU entry."""
    from .commissioning import LocalAuthority
    from .coordinator import RothCoordinator
    from .discovery_file import DiscoveryWriter, discovery_filename, load_or_create
    from .local_inputs import local_read_map_is_absent, parse_read_map, read_local_snapshot
    from .persistence import InclusionPersistence
    from .read_plan import compile_read_plan, resolve_applicable_read_profile
    from .zone_selection import migrate_legacy_selections, saved_thermostat_selection

    if entry.data.get(CONF_SOURCE_PROFILE) != OWNER_RTU_PROFILE:
        return False
    try:
        read_connection = ReadConnection.from_data(entry.data)
    except ValueError:
        return False
    try:
        # Resolve data/options legacy fields once using the same precedence as
        # the options form. Empty extra ranges are not blank unified selections.
        effective_selection = migrate_legacy_selections(entry.data, entry.options)
        thermostat_zones = saved_thermostat_selection(entry.data, entry.options)
    except (TypeError, ValueError):
        return False
    room_zones = effective_selection.zones
    if not room_zones:
        return False
    persistence_map = hass.data.setdefault(DOMAIN, {}).setdefault("_inclusion_persistence", {})
    persistence = persistence_map.get(entry.entry_id)
    if persistence is None:
        persistence = InclusionPersistence(hass, entry.entry_id)
        await persistence.async_load()
        persistence = persistence_map.setdefault(entry.entry_id, persistence)
    domain_data = hass.data[DOMAIN]
    previous = domain_data.get(entry.entry_id)
    if previous is not None:
        # Never take over a live or not-yet-drained generation.
        _LOGGER.error("Roth setup stopped: prior entry generation has not unloaded")
        return False
    filename = "entry discovery YAML"
    try:
        filename = discovery_filename(entry.entry_id)
        path = hass.config.path(filename)
        document = await hass.async_add_executor_job(
            load_or_create, path, persistence.discovery_initialized or not persistence.writes_enabled)
    except (OSError, ValueError) as err:
        _LOGGER.error("Roth setup stopped: cannot apply %s (%s). No existing file or registry row was replaced.",
                      filename, err)
        return False
    snapshot = await hass.async_add_executor_job(
        partial(read_local_snapshot, Path(path).parent, entry.entry_id, grant=False))
    local_map = None
    if snapshot is not None:
        try:
            local_map = parse_read_map(snapshot)
        except (ValueError, RecursionError):
            _LOGGER.warning("Roth local read map is invalid; polling Master telemetry only")
    applicable_profile = None
    extension_probe_allowed = False
    epoch = entry.data.get(ROUTE_EPOCH)
    map_absent = (snapshot is None and await hass.async_add_executor_job(
        local_read_map_is_absent, Path(path).parent, entry.entry_id))
    if (map_absent and valid_route_epoch(epoch)
            and entry.data.get(CONF_CONFIRMED_BMS_EPOCH) == epoch):
        applicable_profile = resolve_applicable_read_profile(entry.entry_id, read_connection)
        extension_probe_allowed = True
    read_plan = compile_read_plan(entry.entry_id, read_connection, local_map,
                                  selected_rooms=room_zones, excluded=document.excluded,
                                  applicable_profile=applicable_profile, thermostat_zones=thermostat_zones,
                                  extension_probe_allowed=extension_probe_allowed)
    grant_snapshot = await hass.async_add_executor_job(
        partial(read_local_snapshot, Path(path).parent, entry.entry_id, grant=True))
    authority = None
    if grant_snapshot is not None:
        try:
            authority = LocalAuthority(grant_snapshot, Path(path).parent, entry.entry_id, hass.async_add_executor_job)
        except (ValueError, RecursionError):
            _LOGGER.warning("Roth control grant is invalid; controls remain unavailable")
    if domain_data.get(entry.entry_id) is not None:
        return False
    persistence.prepare_reload()
    if not persistence.discovery_initialized:
        persistence.discovery_initialized = True
        persistence.schedule_save_if_changed()
    transport_lock = domain_data.setdefault("_owner_rtu_lock", asyncio.Lock())
    writer = DiscoveryWriter(path, document, hass.async_add_executor_job)
    coordinator = RothCoordinator(hass, room_zones=room_zones,
                                  discovery=writer, persistence=persistence,
                                  entry_id=entry.entry_id, transport_lock=transport_lock, control_entry=entry,
                                  read_connection=read_connection, read_plan=read_plan, authority=authority)
    domain_data[entry.entry_id] = coordinator
    domain_data.setdefault("_active_generations", {})[entry.entry_id] = coordinator.generation
    forwarded = False
    try:
        if coordinator.system_overview.master.admitted:
            # Restored Master sensors must be set up before any refresh can poll.
            # A listener may schedule an update while the platforms are loading.
            coordinator.set_startup_poll_deferred(True)
            await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
            forwarded = True
            coordinator.set_startup_poll_deferred(False)
        await coordinator.async_config_entry_first_refresh()
        applied_options = dict(entry.options)

        async def reload_on_options_change(hass, updated_entry):
            # Reconfigure's Core helper schedules its own reload for data updates.
            if updated_entry.options != applied_options:
                await async_reload_entry(hass, updated_entry)

        entry.async_on_unload(entry.add_update_listener(reload_on_options_change))
        if not forwarded:
            await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        coordinator.start_polling()
    except BaseException:
        if domain_data.get(entry.entry_id) is coordinator:
            if forwarded:
                # The cached startup path may fail its first refresh after publishing.
                await async_unload_entry(hass, entry)
            else:
                domain_data["_active_generations"].pop(entry.entry_id, None)
                await coordinator.async_drain()
                domain_data.pop(entry.entry_id, None)
        raise
    return True

async def async_unload_entry(hass, entry):
    domain_data = hass.data.get(DOMAIN, {})
    coordinator = domain_data.get(entry.entry_id)
    active = domain_data.get("_active_generations", {})
    active.pop(entry.entry_id, None)
    entities = domain_data.get("_entry_entities", {}).get(entry.entry_id, set())
    for entity in tuple(entities):
        entity.deactivate()
    try:
        unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    finally:
        # Platform unload can partially succeed. Once revoked, never resume this
        # generation. Even on failure drain transport and both writers.
        if coordinator is not None:
            await coordinator.async_drain()
    if unloaded and coordinator is not None and domain_data.get(entry.entry_id) is coordinator:
        domain_data.pop(entry.entry_id, None)
    if not unloaded:
        _LOGGER.error("Roth unload did not complete; do not edit discovery YAML until a successful unload")
    # Registry identities are inclusion-only: unload, deselection, missing data,
    # or a vanished signal/module never trigger registry removal.
    return unloaded

async def async_reload_entry(hass, entry):
    await hass.config_entries.async_reload(entry.entry_id)
