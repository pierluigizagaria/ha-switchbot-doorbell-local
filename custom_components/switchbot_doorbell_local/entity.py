"""Base entity: one device per doorbell kit."""

from __future__ import annotations

from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity

from .const import DOMAIN, signal_state
from .hub import DoorbellHub


class DoorbellEntity(Entity):
    """Shared device info and state updates."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _always_available = False

    def __init__(self, hub: DoorbellHub, key: str) -> None:
        self.hub = hub
        self._attr_unique_id = f"{hub.ble_address}_{key}"
        self._attr_translation_key = key
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, hub.ble_address)},
            connections={(dr.CONNECTION_BLUETOOTH, hub.ble_address)},
            manufacturer="SwitchBot",
            model="Smart Video Doorbell",
            name=f"Video Doorbell ({hub.ble_address[-5:]})",
        )

    @property
    def available(self) -> bool:
        return self._always_available or self.hub.state.connected

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, signal_state(self.hub.entry.entry_id), self.async_write_ha_state
            )
        )
