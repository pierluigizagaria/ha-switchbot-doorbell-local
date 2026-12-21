"""Act as a secondary monitor ("repeater") of the SwitchBot Video Doorbell master.

After the TCP handshake the secondary opens two KCP conversations on UDP
43210 of the master::

    conv = counter << 24 | channel << 16 | (MAC[4] << 8 | MAC[5])

    channel 1  SD    video + doorbell audio in, talk audio out
    channel 2  DATA  status topics in (main/..., media/stream), module messages out

and sends a heartbeat on each one every second.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
import logging
import random
import time

from . import appmsg
from .appmsg import Module, MsgType
from .handshake import HandshakeError, WrongKeyError, decrypt, handshake
from .kcp import KcpSession

_LOGGER = logging.getLogger(__name__)

KCP_PORT = 43210
CHANNEL_SD = 1
CHANNEL_DATA = 2
RX_TIMEOUT = 12.0


def mac_id(mac: bytes) -> int:
    """The id the master uses for a monitor: last two bytes of its MAC."""
    return mac[4] << 8 | mac[5]


@dataclass
class DoorbellState:
    """Latest values reported by the master."""

    connected: bool = False
    talk_owner: int = 0
    battery: int | None = None
    wifi_signal: int | None = None
    ringing: bool = False
    human: bool = False
    motion: bool = False
    lock_state: int | None = None
    streaming: bool = False
    extra: dict = field(default_factory=dict)


class _UdpChannel(asyncio.DatagramProtocol):
    def __init__(self, client: RepeaterClient, channel: int) -> None:
        self.client = client
        self.channel = channel
        self.transport: asyncio.DatagramTransport | None = None
        self.kcp: KcpSession | None = None

    def connection_made(self, transport) -> None:  # type: ignore[override]
        self.transport = transport

    def datagram_received(self, data: bytes, addr) -> None:
        if self.kcp is None:
            return
        for message in self.kcp.input(data):
            self.client._handle(self.channel, message)

    def error_received(self, exc: Exception) -> None:
        _LOGGER.debug("UDP channel %s error: %s", self.channel, exc)

    def send(self, data: bytes) -> None:
        if self.transport is not None:
            self.transport.sendto(data)


KeyProvider = Callable[[bool], Awaitable[str]]


class RepeaterClient:
    """Keeps a secondary-monitor session alive and dispatches what arrives."""

    def __init__(
        self,
        host: str,
        mac: bytes,
        key_provider: KeyProvider,
        *,
        on_state: Callable[[DoorbellState], None] | None = None,
        on_ring: Callable[[], None] | None = None,
        on_video: Callable[[appmsg.AppMessage], None] | None = None,
        on_audio: Callable[[bytes], None] | None = None,
        on_topic: Callable[[str | None, dict | None], None] | None = None,
    ) -> None:
        self.host = host
        self.mac = mac
        self.id = mac_id(mac)
        self._key_provider = key_provider
        self._on_state = on_state
        self._on_ring = on_ring
        self._on_video = on_video
        self._on_audio = on_audio
        self._on_topic = on_topic
        self.state = DoorbellState()
        self._channels: dict[int, _UdpChannel] = {}
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self._talking = False
        self._talk_requested_at = 0.0
        self._media_key: tuple[bytes, bytes] | None = None
        self._last_ring = 0.0
        self._counter = random.randrange(255)
        self.sessions_started = 0
        self.monitor_requests = 0
        self.talk_requests = 0
        self.audio_sent = 0

    # -- lifecycle ---------------------------------------------------------

    def start(self, initial_session: tuple[str, bytes] | None = None) -> None:
        self._stop.clear()
        self._task = asyncio.get_running_loop().create_task(self._run(initial_session))

    async def stop(self) -> None:
        self._stop.set()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self._close_channels()

    async def _run(self, initial_session: tuple[str, bytes] | None = None) -> None:
        backoff = 2.0
        force_new_key = False
        while not self._stop.is_set():
            try:
                if initial_session is None:
                    key = await self._key_provider(force_new_key)
                    iv = await handshake(self.host, key, self.mac)
                else:
                    key, iv = initial_session
                    initial_session = None
                self._media_key = (key.encode("latin-1"), iv)
                force_new_key = False
                backoff = 2.0
                await self._session()
            except WrongKeyError as err:
                _LOGGER.info("Handshake rejected (%s); requesting a new key", err)
                force_new_key = True
            except (HandshakeError, OSError) as err:
                _LOGGER.debug("Master unreachable: %s", err)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Unexpected error in the secondary-monitor session")
            self._close_channels()
            self._set_connected(False)
            try:
                await asyncio.wait_for(self._stop.wait(), backoff)
            except asyncio.TimeoutError:
                pass
            backoff = min(backoff * 2, 60.0)

    async def _session(self) -> None:
        loop = asyncio.get_running_loop()
        # Native secondary displays use SD and DATA with successive nonzero counters.
        for channel in (CHANNEL_SD, CHANNEL_DATA):
            _, proto = await loop.create_datagram_endpoint(
                lambda ch=channel: _UdpChannel(self, ch), remote_addr=(self.host, KCP_PORT)
            )
            self._counter = self._counter % 255 + 1
            conv = (self._counter << 24) | (channel << 16) | self.id
            proto.kcp = KcpSession(conv, proto.send)
            self._channels[channel] = proto
        self.sessions_started += 1
        opened = time.monotonic()
        beat = 0
        next_beat = 0.0
        while not self._stop.is_set():
            now = time.monotonic()
            if now >= next_beat:
                beat += 1
                next_beat = now + 1.0
                for proto in self._channels.values():
                    proto.kcp.send(appmsg.heartbeat(beat))
            for proto in self._channels.values():
                proto.kcp.update(now)
                if now - proto.kcp.last_rx > RX_TIMEOUT or proto.kcp.dead:
                    _LOGGER.info("Monitor channel %s stopped answering; reconnecting", proto.channel)
                    return
            if not self.state.connected and all(p.kcp.last_rx > opened for p in self._channels.values()):
                _LOGGER.info("Monitor confirmed the media and data channels")
                self._set_connected(True)
            await asyncio.sleep(0.02)

    def _close_channels(self) -> None:
        for proto in self._channels.values():
            proto.kcp = None
            if proto.transport:
                proto.transport.close()
        self._channels.clear()
        self._media_key = None
        self._talking = False
        self._talk_requested_at = 0.0

    def channel_status(self) -> dict:
        """Only transport counters, never media payloads or addresses."""
        now = time.monotonic()
        return {
            "sd" if ch == CHANNEL_SD else "data": {
                "last_rx_seconds": round(now - proto.kcp.last_rx, 2),
                "unacknowledged": proto.kcp.unacked,
            }
            for ch, proto in self._channels.items() if proto.kcp is not None
        }

    def set_monitor(self, active: bool) -> None:
        """Request or release video independently of the microphone."""
        if self.connected and (data := self._channels.get(CHANNEL_DATA)):
            data.kcp.send(appmsg.monitor_view(self.mac, active, time.monotonic_ns() // 1000))
            if active:
                self.monitor_requests += 1

    def _set_connected(self, value: bool) -> None:
        if self.state.connected != value or (
            not value and (self.state.streaming or self.state.talk_owner or self.state.ringing)
        ):
            self.state.connected = value
            if not value:
                self.state.streaming = False
                self.state.talk_owner = 0
                self.state.ringing = False
                self.state.motion = False
                self.state.human = False
            self._emit_state()

    def _emit_state(self) -> None:
        if self._on_state:
            self._on_state(self.state)

    # -- talk --------------------------------------------------------------

    @property
    def connected(self) -> bool:
        return self.state.connected and CHANNEL_SD in self._channels

    @property
    def talking(self) -> bool:
        return self.state.talk_owner == self.id

    @property
    def talk_requested(self) -> bool:
        return self._talking

    def may_request_talk(self) -> bool:
        """Avoid flooding the master while it answers (or refuses)."""
        return self.state.talk_owner == 0 and time.monotonic() - self._talk_requested_at > 2.0

    def set_talk(self, on: bool, volume: int = 5) -> None:
        """Press / release the talk button of this secondary monitor."""
        data = self._channels.get(CHANNEL_DATA)
        if data is None:
            return
        self._talking = on
        if on:
            self.talk_requests += 1
            self._talk_requested_at = time.monotonic()
        payload = {
            "timestamp": int(time.time()),
            "type": "lvglButtonTalk",
            "onOff": 1 if on else 0,
            "id": self.id,
            "talkingVolume": volume,
            "pidName": "lvgl",
        }
        data.kcp.send(
            appmsg.module_message(appmsg.MEDIA_TALK_BUTTON, Module.MEDIA, payload, int(time.time() * 1e6))
        )

    def send_talk_audio(self, pcm16: bytes) -> None:
        """Send 640 bytes (20 ms) of 16 kHz mono PCM to the doorbell speaker."""
        sd = self._channels.get(CHANNEL_SD)
        if sd is not None and self.talking and self._talking:
            sd.kcp.send(appmsg.audio_pcm16(pcm16, int(time.time() * 1e6)))
            self.audio_sent += 1

    # -- incoming ----------------------------------------------------------

    def _handle(self, channel: int, raw: bytes) -> None:
        msg = appmsg.parse(raw)
        if msg is None:
            return
        if msg.type == MsgType.VIDEO_KEY:
            # keyframes are AES-128-CBC encrypted with the secondary key + hello IV
            if self._media_key is None:
                return
            try:
                msg.body = decrypt(*self._media_key, msg.body)
            except ValueError:
                _LOGGER.debug("Cannot decrypt a keyframe (%d bytes)", len(msg.body))
                return
        if msg.is_video:
            if not self.state.streaming:
                self.state.streaming = True
                self._emit_state()
            if self._on_video:
                self._on_video(msg)
        elif msg.type == MsgType.AUDIO and channel != CHANNEL_DATA:
            if msg.codec == appmsg.CODEC_PCM16 and self._on_audio:
                self._on_audio(msg.body)
        elif msg.type == MsgType.MODULE:
            module = appmsg.parse_module(msg)
            if module is not None:
                self._handle_module(module)

    def _handle_module(self, m: appmsg.ModuleMessage) -> None:
        if self._on_topic:
            self._on_topic(m.topic, m.data)
        data = m.data or {}
        changed = False
        if "talkStatus" in data:
            self.state.talk_owner = int(data["talkStatus"])
            if not self.talking:
                self._talking = False
            changed = True
        if m.topic == "main/displayParams":
            ring = bool(data.get("dingdong"))
            if ring and not self.state.ringing:
                self._ring()
            self.state.ringing = ring
            self.state.battery = data.get("batLevel", self.state.battery)
            self.state.wifi_signal = data.get("wifiSignal", self.state.wifi_signal)
            self.state.human = bool(data.get("human"))
            self.state.motion = bool(data.get("motion"))
            changed = True
        elif m.topic == "main/hubLockState":
            self.state.lock_state = data.get("lockState")
            changed = True
        elif m.topic == "media/stream" and data.get("type") == "pushplay":
            self.state.streaming = True
            changed = True
        if changed:
            self._emit_state()

    def _ring(self) -> None:
        now = time.monotonic()
        if now - self._last_ring < 5:
            return
        self._last_ring = now
        if self._on_ring:
            self._on_ring()

    def stream_ended(self) -> None:
        """Called by the owner when media stopped arriving."""
        if self.state.streaming:
            self.state.streaming = False
            self._emit_state()
