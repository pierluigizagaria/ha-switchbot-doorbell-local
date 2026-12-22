"""Binary sensors from the master's status topics."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import DoorbellConfigEntry
from .entity import DoorbellEntity
from .protocol.client import DoorbellState


@dataclass(frozen=True, kw_only=True)
class DoorbellBinaryDescription(BinarySensorEntityDescription):
    value: Callable[[DoorbellState, int], bool]
    always_available: bool = False


DESCRIPTIONS = (
    DoorbellBinaryDescription(
        key="connected",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda s, _id: s.connected,
        always_available=True,
    ),
    DoorbellBinaryDescription(
        key="streaming",
        device_class=BinarySensorDeviceClass.RUNNING,
        value=lambda s, _id: s.video_ready,
    ),
    DoorbellBinaryDescription(
        key="call_answered",
        value=lambda s, _id: s.talk_owner != 0,
    ),
    DoorbellBinaryDescription(
        key="talking_from_home_assistant",
        value=lambda s, my_id: s.talk_owner == my_id,
    ),
    DoorbellBinaryDescription(
        key="motion",
        device_class=BinarySensorDeviceClass.MOTION,
        value=lambda s, _id: s.motion,
    ),
    DoorbellBinaryDescription(
        key="person",
        device_class=BinarySensorDeviceClass.OCCUPANCY,
        value=lambda s, _id: s.human,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant, entry: DoorbellConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    hub = entry.runtime_data
    async_add_entities(DoorbellBinarySensor(hub, d) for d in DESCRIPTIONS)


class DoorbellBinarySensor(DoorbellEntity, BinarySensorEntity):
    entity_description: DoorbellBinaryDescription

    def __init__(self, hub, description: DoorbellBinaryDescription) -> None:
        super().__init__(hub, description.key)
        self.entity_description = description
        self._always_available = description.always_available

    @property
    def is_on(self) -> bool:
        return self.entity_description.value(self.hub.state, self.hub.bridge.client.id)
