"""Camera served from the local RTSP bridge (video + audio + talk backchannel)."""

from __future__ import annotations

from homeassistant.components import camera
from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import DoorbellConfigEntry
from .entity import DoorbellEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: DoorbellConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    async_add_entities([DoorbellCamera(entry.runtime_data)])


class DoorbellCamera(DoorbellEntity, Camera):
    _attr_supported_features = CameraEntityFeature.STREAM
    if hasattr(camera, "CameraEntityCapabilities"):
        _attr_camera_entity_capabilities = camera.CameraEntityCapabilities(two_way_audio=True)
    _attr_name = None  # the camera is the device itself

    def __init__(self, hub) -> None:
        DoorbellEntity.__init__(self, hub, "camera")
        Camera.__init__(self)
        self._attr_translation_key = None

    @property
    def is_streaming(self) -> bool:
        return self.hub.state.streaming

    async def stream_source(self) -> str | None:
        return self.hub.stream_url

    async def async_camera_image(self, width: int | None = None, height: int | None = None) -> bytes | None:
        return await self.hub.async_snapshot()
