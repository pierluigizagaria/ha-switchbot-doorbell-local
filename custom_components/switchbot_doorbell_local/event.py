"""Doorbell press as an event entity (what Doorbell Companion looks for)."""

from __future__ import annotations

from homeassistant.components.event import EventDeviceClass, EventEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import DoorbellConfigEntry
from .const import signal_ring
from .entity import DoorbellEntity

try:  # Home Assistant 2026.4+
    from homeassistant.components.event import DoorbellEventType

    RING = DoorbellEventType.RING
except ImportError:  # pragma: no cover
    RING = "ring"


async def async_setup_entry(
    hass: HomeAssistant, entry: DoorbellConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    async_add_entities([DoorbellRingEvent(entry.runtime_data)])


class DoorbellRingEvent(DoorbellEntity, EventEntity):
    _attr_device_class = EventDeviceClass.DOORBELL
    _attr_event_types = [RING]
    _always_available = True

    def __init__(self, hub) -> None:
        super().__init__(hub, "doorbell")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(self.hass, signal_ring(self.hub.entry.entry_id), self._ring)
        )

    @callback
    def _ring(self) -> None:
        self._trigger_event(RING)
        self.async_write_ha_state()
