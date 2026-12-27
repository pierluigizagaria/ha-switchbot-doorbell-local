"""Camera served from the local RTSP bridge (video + audio + talk backchannel)."""

from __future__ import annotations

from collections.abc import Mapping

from homeassistant.components import camera
from homeassistant.components.camera import Camera, CameraEntityFeature, WebRTCError
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import DoorbellConfigEntry
from .entity import DoorbellEntity
from .protocol.bridge import DoorbellBridge
from .protocol.views import looks_like_ha_view


class _SessionProvider:
    """Track HA session lifetimes while delegating negotiation and media to go2rtc."""

    def __init__(self, provider, bridge: DoorbellBridge) -> None:
        self.provider = provider
        self.bridge = bridge
        self._sessions: set[str] = set()

    def __getattr__(self, name):
        return getattr(self.provider, name)

    async def async_handle_async_webrtc_offer(self, camera, offer_sdp, session_id, send_message):
        @callback
        def receive(message):
            if isinstance(message, WebRTCError):
                self._forget(session_id)
            send_message(message)

        self._sessions.add(session_id)
        try:
            self.bridge.open_view(session_id, ha_view=looks_like_ha_view(offer_sdp))
            await self.provider.async_handle_async_webrtc_offer(camera, offer_sdp, session_id, receive)
        except BaseException:
            self._forget(session_id)
            raise

    @callback
    def _forget(self, session_id: str) -> None:
        self._sessions.discard(session_id)
        self.bridge.close_view(session_id)

    @callback
    def async_close_session(self, session_id: str) -> None:
        self._forget(session_id)
        self.provider.async_close_session(session_id)

    async def async_unregister_camera(self, camera) -> None:
        for session_id in tuple(self._sessions):
            self._forget(session_id)
        await self.provider.async_unregister_camera(camera)


async def async_setup_entry(
    hass: HomeAssistant, entry: DoorbellConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    hub = entry.runtime_data
    entities: list[Camera] = [DoorbellCamera(hub)]
    if hub.camera_account is not None:
        entities.append(CameraAccountCamera(hub))
    async_add_entities(entities)


class _TalkCamera(DoorbellEntity, Camera):
    """Video, the doorbell's audio and talk-back, served by the integration's RTSP bridge."""

    _attr_supported_features = CameraEntityFeature.STREAM
    if hasattr(camera, "CameraEntityCapabilities"):
        _attr_camera_entity_capabilities = camera.CameraEntityCapabilities(two_way_audio=True)

    def __init__(self, hub, key: str) -> None:
        DoorbellEntity.__init__(self, hub, key)
        Camera.__init__(self)
        self._session_provider: _SessionProvider | None = None

    async def _async_get_supported_webrtc_provider(self, fn):
        # Overriding Camera.async_handle_async_webrtc_offer would disable HA's provider
        # discovery. Wrap only the provider HA selected for this camera.
        provider = await super()._async_get_supported_webrtc_provider(fn)
        if provider is None:
            self._session_provider = None
        elif self._session_provider is None or self._session_provider.provider is not provider:
            self._session_provider = _SessionProvider(provider, self.hub.bridge)
        return self._session_provider

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self.hass.bus.async_listen("doorbell_companion_send_call", self._incoming))
        self.async_on_remove(self.hass.bus.async_listen("doorbell_companion_call", self._call))

    @callback
    def _incoming(self, event: Event) -> None:
        doorbell = event.data.get("doorbell")
        ring = event.data.get("ring_id")
        if (
            isinstance(doorbell, Mapping) and doorbell.get("camera_entity_id") == self.entity_id
            and isinstance(ring, str) and ring
        ):
            self.hub.bridge.companion_incoming(ring)

    @callback
    def _call(self, event: Event) -> None:
        data = event.data
        if data.get("camera_entity_id") != self.entity_id:
            return
        ring, call = data.get("ring_id"), data.get("call_id")
        if isinstance(ring, str) and ring and isinstance(call, str) and call:
            self.hub.bridge.companion_call(data.get("action"), ring, call)

    @property
    def is_streaming(self) -> bool:
        return self.hub.state.video_ready

    async def async_camera_image(self, width: int | None = None, height: int | None = None) -> bytes | None:
        # Both cameras share the SD still: thumbnails never wake the doorbell for HD.
        return await self.hub.async_snapshot()


class DoorbellCamera(_TalkCamera):
    """640x360 from the secondary-monitor link: light, always available."""

    _attr_name = None  # the camera is the device itself

    def __init__(self, hub) -> None:
        super().__init__(hub, "camera")
        self._attr_translation_key = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.hub.bridge.hls_active = self._hls_active
        self.async_on_remove(self._unregister_hls)

    @callback
    def _hls_active(self) -> bool:
        """HA creates a playback endpoint for a player, but not for preload."""
        stream = self.stream
        if not getattr(stream, "access_token", None) or not hasattr(stream, "outputs"):
            return False
        output = stream.outputs().get("hls")
        return output is not None and not getattr(output, "idle", True)

    @callback
    def _unregister_hls(self) -> None:
        self.hub.bridge.hls_active = None

    async def stream_source(self) -> str | None:
        return self.hub.stream_url


class CameraAccountCamera(_TalkCamera):
    """2K video from the monitor's RTSP stream (Camera Account with the microSD mod),
    with the doorbell's audio and talk-back from the secondary-monitor link.

    Shows the SD video until the HD stream flows, and whenever it stops.
    """

    def __init__(self, hub) -> None:
        super().__init__(hub, "camera_hd")

    async def stream_source(self) -> str | None:
        return self.hub.bridge.hd_stream_url
