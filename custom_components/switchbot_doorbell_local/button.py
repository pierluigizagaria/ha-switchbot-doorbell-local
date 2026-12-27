"""Button that makes the indoor monitor ring."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import DoorbellConfigEntry
from .const import DOMAIN
from .entity import DoorbellEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: DoorbellConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    async_add_entities([RingMonitorButton(entry.runtime_data)])


class RingMonitorButton(DoorbellEntity, ButtonEntity):
    """Ring the monitor and open its call screen, as a doorbell press would.

    Useful to have the monitor ring for another doorbell or intercom. It does not
    fire this integration's ring event.
    """

    def __init__(self, hub) -> None:
        super().__init__(hub, "ring_monitor")

    async def async_press(self) -> None:
        if not self.hub.bridge.client.ring_display():
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="ring_failed")
