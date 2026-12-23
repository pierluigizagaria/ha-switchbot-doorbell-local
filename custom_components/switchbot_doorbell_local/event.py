"""Doorbell ring and the monitor's unlock key as event entities."""

from __future__ import annotations

from homeassistant.components.event import EventDeviceClass, EventEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import DoorbellConfigEntry
from .const import ACTION_LOCK, ACTION_UNLOCK, signal_ring, signal_unlock_key
from .entity import DoorbellEntity

try:  # Home Assistant 2026.4+
    from homeassistant.components.event import DoorbellEventType

    RING = DoorbellEventType.RING
except ImportError:  # pragma: no cover
    RING = "ring"


async def async_setup_entry(
    hass: HomeAssistant, entry: DoorbellConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    hub = entry.runtime_data
    entities: list[EventEntity] = [DoorbellRingEvent(hub)]
    if hub.unlock_key:
        entities.append(UnlockKeyEvent(hub))
    async_add_entities(entities)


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


class UnlockKeyEvent(DoorbellEntity, EventEntity):
    """The monitor's unlock and lock keys, when Home Assistant stands in for the lock."""

    _attr_event_types = [ACTION_UNLOCK, ACTION_LOCK]
    _always_available = True

    def __init__(self, hub) -> None:
        super().__init__(hub, "unlock_key")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(self.hass, signal_unlock_key(self.hub.entry.entry_id), self._pressed)
        )

    @callback
    def _pressed(self, action: str) -> None:
        self._trigger_event(action)
        self.async_write_ha_state()
