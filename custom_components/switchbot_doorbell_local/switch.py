"""Time-limited, listen-only Monitor control."""

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import DoorbellConfigEntry
from .entity import DoorbellEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: DoorbellConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    async_add_entities([MonitorSwitch(entry.runtime_data, "monitor")])


class MonitorSwitch(DoorbellEntity, SwitchEntity):
    """Request live viewing. The camera itself reports whether frames are arriving."""

    _attr_icon = "mdi:monitor-eye"

    @property
    def is_on(self) -> bool:
        return self.hub.bridge.monitoring

    async def async_turn_on(self, **kwargs) -> None:
        self.hub.bridge.set_monitor(True)

    async def async_turn_off(self, **kwargs) -> None:
        self.hub.bridge.set_monitor(False)
