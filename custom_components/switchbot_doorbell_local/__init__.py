"""SwitchBot Video Doorbell (Local): act as a secondary monitor of the kit.

Ring events, live video, listen and talk, without the SwitchBot cloud.
"""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .const import DOMAIN
from .hub import DoorbellHub

PLATFORMS = [Platform.BINARY_SENSOR, Platform.CAMERA, Platform.EVENT, Platform.SENSOR]

type DoorbellConfigEntry = ConfigEntry[DoorbellHub]


async def async_setup_entry(hass: HomeAssistant, entry: DoorbellConfigEntry) -> bool:
    hub = DoorbellHub(hass, entry)
    await hub.async_start()
    entry.runtime_data = hub
    try:
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except BaseException:
        await hub.async_stop()
        raise
    # Remove only this entry's obsolete 0.2.0 Monitor entity, including renamed switches.
    registry = er.async_get(hass)
    old_id = registry.async_get_entity_id(Platform.SWITCH, DOMAIN, f"{hub.ble_address}_monitor")
    if old_id and (old := registry.async_get(old_id)) and old.config_entry_id == entry.entry_id:
        registry.async_remove(old_id)
    # The raw lock state sensor (up to 0.3.6) is now only in diagnostics.
    old_id = registry.async_get_entity_id(Platform.SENSOR, DOMAIN, f"{hub.ble_address}_lock_state")
    if old_id and (old := registry.async_get(old_id)) and old.config_entry_id == entry.entry_id:
        registry.async_remove(old_id)
    entry.async_on_unload(entry.add_update_listener(_reload))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: DoorbellConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.async_stop()
    return unloaded


async def _reload(hass: HomeAssistant, entry: DoorbellConfigEntry) -> None:
    # Storing the unlock-key binding in entry.data must not restart the session.
    if dict(entry.options) != entry.runtime_data.options:
        await hass.config_entries.async_reload(entry.entry_id)
