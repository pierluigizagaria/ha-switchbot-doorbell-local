"""Runs the secondary-monitor bridge inside Home Assistant."""

from __future__ import annotations

import asyncio
import logging

from homeassistant.components import bluetooth, persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .const import (
    CONF_AUTO_MONITOR,
    CONF_BLE_ADDRESS,
    CONF_CAMERA_PASSWORD,
    CONF_CAMERA_URL,
    CONF_CAMERA_USERNAME,
    CONF_DOORBELL_ID,
    CONF_ENCRYPTION_KEY,
    CONF_KEY_ID,
    CONF_MONITOR_TIMEOUT,
    CONF_REPEATER_MAC,
    CONF_TALK_VOLUME,
    DEFAULT_MONITOR_TIMEOUT,
    DEFAULT_TALK_VOLUME,
    DOMAIN,
    EVENT_RING,
    MODEL_OUTDOOR_DOORBELL,
    SWITCHBOT_SERVICE_UUID,
    signal_ring,
    signal_state,
)
from .protocol.blekey import fetch_repeater_info
from .protocol.bridge import DoorbellBridge
from .protocol.camera_account import (
    CameraAccountError,
    CannotConnect,
    DoorbellUnknown,
    InvalidAuth,
    ProbeResult,
    StreamUrl,
    discover_account,
    parse_stream_url,
    probe,
)
from .protocol.client import DoorbellState

_LOGGER = logging.getLogger(__name__)

SNAPSHOT_DELAY = 2.0
# A Camera Account check wakes the doorbell and waits this long for its stream.
CAMERA_CHECK_SECONDS = 45
CAMERA_CHECK_SESSION = "camera_account_check"
# The monitor serves the HD stream only while the doorbell is streaming to it.
HD_READY_SECONDS = 25


class DoorbellHub:
    """Owns the bridge and the latest state/snapshot."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self._key: str | None = None
        self._key_lock = asyncio.Lock()
        self.last_image: bytes | None = None
        self.options = dict(entry.options)
        self._snapshot_task: asyncio.Task | None = None
        self._warning_id = f"{DOMAIN}_battery_{entry.entry_id}"
        self._warning_active = False
        data = entry.data
        self.ble_address: str = data[CONF_BLE_ADDRESS].upper()
        self.bridge = DoorbellBridge(
            data[CONF_HOST],
            bytes.fromhex(data[CONF_REPEATER_MAC].replace(":", "")),
            self._key_provider,
            rtsp_host="127.0.0.1",
            rtsp_port=0,
            talk_volume=entry.options.get(CONF_TALK_VOLUME, DEFAULT_TALK_VOLUME),
            monitor_timeout=entry.options.get(CONF_MONITOR_TIMEOUT, DEFAULT_MONITOR_TIMEOUT),
            auto_monitor=entry.options.get(CONF_AUTO_MONITOR, True),
            track_webrtc=True,
            on_monitor_warning=self._monitor_warning,
            on_state=self._on_state,
            on_ring=self._on_ring,
        )

    @property
    def state(self) -> DoorbellState:
        return self.bridge.state

    @property
    def stream_url(self) -> str:
        return self.bridge.stream_url

    @property
    def camera_account(self) -> StreamUrl | None:
        """The monitor's own RTSP stream, when Camera Account is configured."""
        url = self.options.get(CONF_CAMERA_URL)
        if not url:
            return None
        try:
            stream = parse_stream_url(
                url, self.options.get(CONF_CAMERA_USERNAME, ""), self.options.get(CONF_CAMERA_PASSWORD, "")
            )
        except CameraAccountError:
            return None
        host = self.entry.data[CONF_HOST]
        if stream.host and stream.host != host:
            # The monitor moved: keep the stream path, follow the monitor's address.
            stream = parse_stream_url(stream.url.replace(f"//{stream.host}", f"//{host}", 1), stream.username, stream.password)
        return stream

    @property
    def doorbell_id(self) -> str:
        return self.bridge.client.doorbell_id or self.entry.data.get(CONF_DOORBELL_ID, "")

    async def async_wait_hd_ready(self) -> None:
        """Wait until the monitor serves the HD stream (only while the doorbell streams)."""
        stream = self.camera_account
        if stream is None:
            return
        loop = asyncio.get_running_loop()
        deadline = loop.time() + HD_READY_SECONDS
        while loop.time() < deadline:
            try:
                await probe(stream, timeout=5)
                return
            except CameraAccountError:
                await asyncio.sleep(1.5)
        _LOGGER.debug("HD stream not ready after %s s", HD_READY_SECONDS)

    def _doorbell_candidates(self) -> list[str]:
        """The doorbell's ID is its Bluetooth address without colons.

        Known from the monitor or from a previous check; otherwise every SwitchBot
        outdoor unit HA's Bluetooth sees, nearest first. A unit that is not paired
        with this monitor simply has no stream there.
        """
        ids = [v for v in (self.bridge.client.doorbell_id, self.entry.data.get(CONF_DOORBELL_ID, "")) if v]
        seen = []
        for info in bluetooth.async_discovered_service_info(self.hass, connectable=False):
            data = info.service_data.get(SWITCHBOT_SERVICE_UUID)
            if data and (data[0] & 0x7F) == MODEL_OUTDOOR_DOORBELL:
                seen.append((info.rssi if info.rssi is not None else -999, info.address.replace(":", "").upper()))
        for _, mac in sorted(seen, reverse=True):
            ids.append(mac)
        return list(dict.fromkeys(ids))

    async def async_check_camera_account(
        self, username: str, password: str
    ) -> list[tuple[StreamUrl, ProbeResult]]:
        """Wake the doorbell, then list the streams the monitor serves with this login."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + CAMERA_CHECK_SECONDS
        self.bridge.hold_video(CAMERA_CHECK_SESSION)
        try:
            while True:
                candidates = self._doorbell_candidates()
                for doorbell_id in candidates:
                    try:
                        found = await discover_account(
                            self.entry.data[CONF_HOST], doorbell_id, username, password, timeout=8
                        )
                    except InvalidAuth:
                        raise
                    except CameraAccountError:
                        continue
                    if doorbell_id != self.entry.data.get(CONF_DOORBELL_ID):
                        self.hass.config_entries.async_update_entry(
                            self.entry, data={**self.entry.data, CONF_DOORBELL_ID: doorbell_id}
                        )
                    return found
                if loop.time() >= deadline:
                    raise CannotConnect if candidates else DoorbellUnknown()
                await asyncio.sleep(3)
        finally:
            self.bridge.close_view(CAMERA_CHECK_SESSION)

    async def async_start(self) -> None:
        session = self.hass.data.get(DOMAIN, {}).pop(self.entry.data[CONF_REPEATER_MAC], None)
        if session is not None:
            self._key = session[0]
        await self.bridge.start(session)

    async def async_stop(self) -> None:
        if self._snapshot_task:
            self._snapshot_task.cancel()
            await asyncio.gather(self._snapshot_task, return_exceptions=True)
        await self.bridge.stop()

    async def _key_provider(self, force: bool) -> str:
        """Secondary key: cached, or requested from the monitor over Bluetooth."""
        async with self._key_lock:
            if self._key and not force:
                return self._key
            ble_device = bluetooth.async_ble_device_from_address(
                self.hass, self.ble_address, connectable=True
            )
            if ble_device is None:
                raise OSError(
                    f"monitor {self.ble_address} is not reachable by any Bluetooth adapter or proxy"
                )
            _LOGGER.info("Requesting a secondary-monitor key over Bluetooth")
            info = await fetch_repeater_info(
                ble_device, self.entry.data[CONF_KEY_ID], self.entry.data[CONF_ENCRYPTION_KEY]
            )
            if info.master_ip != self.entry.data[CONF_HOST]:
                _LOGGER.warning(
                    "The monitor reports IP %s but the integration is configured with %s",
                    info.master_ip,
                    self.entry.data[CONF_HOST],
                )
            self._key = info.key
            return self._key

    @callback
    def _monitor_warning(self) -> None:
        self._warning_active = True
        message = (
            "Tra 15 secondi Home Assistant smetterà di mantenere attiva la diretta per "
            "risparmiare la batteria. Per continuare, chiudi la camera e riaprila dopo 15 secondi."
            if self.hass.config.language == "it" else
            "Home Assistant will stop keeping the video awake in 15 seconds to save battery. "
            "To continue, close the camera and reopen it after 15 seconds."
        )
        persistent_notification.async_create(
            self.hass, message, title=self.entry.title, notification_id=self._warning_id
        )

    @callback
    def _on_state(self, state: DoorbellState) -> None:
        doorbell_id = self.bridge.client.doorbell_id
        if doorbell_id and doorbell_id != self.entry.data.get(CONF_DOORBELL_ID):
            # Remember it, so the Camera Account address is known after a restart too.
            self.hass.config_entries.async_update_entry(
                self.entry, data={**self.entry.data, CONF_DOORBELL_ID: doorbell_id}
            )
        if self._warning_active and not self.bridge.monitoring:
            persistent_notification.async_dismiss(self.hass, self._warning_id)
            self._warning_active = False
        async_dispatcher_send(self.hass, signal_state(self.entry.entry_id))

    def _event_data(self) -> dict:
        registry = dr.async_get(self.hass)
        identifier = (DOMAIN, self.ble_address)
        if hasattr(registry, "async_get_device_by_identifier"):
            device = registry.async_get_device_by_identifier(identifier, self.entry.entry_id)
        else:
            device = registry.async_get_device(identifiers={identifier})
        data = {"config_entry_id": self.entry.entry_id}
        if device is not None:
            data["device_id"] = device.id
        return data

    @callback
    def _on_ring(self) -> None:
        if self._snapshot_task is None:
            self._snapshot_task = self.hass.async_create_background_task(
                self._grab_snapshot(), "switchbot_doorbell_local snapshot"
            )
        self.hass.bus.async_fire(EVENT_RING, self._event_data())
        async_dispatcher_send(self.hass, signal_ring(self.entry.entry_id))

    async def _grab_snapshot(self) -> None:
        try:
            await asyncio.sleep(SNAPSHOT_DELAY)
            await self.async_snapshot()
        finally:
            self._snapshot_task = None

    async def async_snapshot(self) -> bytes | None:
        """One JPEG from the live stream (only while the doorbell is streaming)."""
        if not self.state.streaming:
            return self.last_image
        from haffmpeg.tools import IMAGE_JPEG, ImageFrame
        from homeassistant.components.ffmpeg import get_ffmpeg_manager

        ffmpeg = ImageFrame(get_ffmpeg_manager(self.hass).binary)
        image = await ffmpeg.get_image(
            f"-rtsp_transport tcp -i {self.stream_url}/snapshot", output_format=IMAGE_JPEG, timeout=8
        )
        if image:
            self.last_image = image
        return image or self.last_image
