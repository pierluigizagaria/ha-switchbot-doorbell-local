"""SwitchBot Video Doorbell (Local): act as a secondary monitor of the kit.

Ring events, live video, listen and talk, without the SwitchBot cloud.
"""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from .hub import DoorbellHub

PLATFORMS = [Platform.BINARY_SENSOR, Platform.CAMERA, Platform.EVENT, Platform.SENSOR, Platform.SWITCH]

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
    entry.async_on_unload(entry.add_update_listener(_reload))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: DoorbellConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.async_stop()
    return unloaded


async def _reload(hass: HomeAssistant, entry: DoorbellConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)
