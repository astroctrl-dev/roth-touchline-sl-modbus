"""Native floor mode projection; an observed setting is not a write grant."""
from homeassistant.components.select import SelectEntity
from homeassistant.exceptions import ServiceValidationError

from .const import DOMAIN
from .zone_device import zone_device_info, zone_device_key

_MODE_OPTIONS = ('off', 'protection', 'comfort')


async def async_setup_entry(hass, entry, async_add_entities):
    coordinator = hass.data[DOMAIN][entry.entry_id]
    registered = set()

    def add_observed_floors():
        zones = [zone for zone in sorted(coordinator.room_zones - registered)
                 if coordinator.floor_mode_is_mapped(zone)]
        if zones:
            registered.update(zones)
            async_add_entities([RothFloorModeSelect(coordinator, zone) for zone in zones])

    entry.async_on_unload(coordinator.async_add_listener(add_observed_floors))
    add_observed_floors()


class RothFloorModeSelect(SelectEntity):
    _attr_has_entity_name = True
    _attr_name = 'Floor mode'
    _attr_should_poll = False

    def __init__(self, coordinator, zone: str):
        super().__init__()
        self._coordinator = coordinator
        self._zone = zone
        self._unsubscribe = None
        self._attr_options = list(_MODE_OPTIONS)
        entry_id = coordinator.config_entry_id
        self._attr_unique_id = f'{zone_device_key(entry_id, zone)}:floor_mode'
        self._attr_device_info = zone_device_info(entry_id, zone)

    @property
    def available(self) -> bool:
        return self._coordinator.floor_mode_is_mapped(self._zone)

    @property
    def current_option(self) -> str | None:
        if not self.available:
            return None
        mode = self._coordinator.floor_detail_attributes(self._zone)['floor_mode']
        return mode if mode in _MODE_OPTIONS else None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if self._coordinator._is_active():
            self._unsubscribe = self._coordinator.async_add_listener(self._handle_update)

    def _handle_update(self) -> None:
        if self._coordinator._is_active():
            self.async_write_ha_state()

    async def async_will_remove_from_hass(self) -> None:
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        await super().async_will_remove_from_hass()

    async def async_select_option(self, option: str) -> None:
        """Refuse the native action until its own write binding is verified."""
        if type(option) is not str or option not in _MODE_OPTIONS:
            raise ServiceValidationError('Roth floor mode not sent: unsupported option')
        if not self.available:
            raise ServiceValidationError('Roth floor mode not sent: selected floor is no longer current')
        raise ServiceValidationError('Roth floor mode not sent: no verified floor-mode write binding')
