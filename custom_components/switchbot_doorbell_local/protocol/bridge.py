"""Glue between the secondary-monitor session and the local RTSP server.

doorbell -> master -> (KCP, SD channel) -> RtspServer -> go2rtc -> WebRTC
phone mic -> go2rtc backchannel -> RtspServer -> talk audio (KCP) -> doorbell
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import logging
import secrets
import time

from . import g711
from .appmsg import AppMessage
from .client import DoorbellState, KeyProvider, RepeaterClient
from .rtsp import RtspServer

_LOGGER = logging.getLogger(__name__)

TALK_CHUNK = 640  # 20 ms of 16 kHz mono PCM16
VOICE_PEAK = 400  # below this a backchannel frame counts as silence
TALK_IDLE_RELEASE = 20.0  # seconds of silence before releasing the talk button
BACKCHANNEL_GONE = 3.0  # seconds without backchannel packets
STREAM_GONE = 6.0  # seconds without video


class DoorbellBridge:
    """Run the session and the RTSP server together."""

    def __init__(
        self,
        host: str,
        mac: bytes,
        key_provider: KeyProvider,
        *,
        rtsp_host: str = "127.0.0.1",
        rtsp_port: int = 0,
        rtsp_path: str | None = None,
        talk_volume: int = 5,
        on_state: Callable[[DoorbellState], None] | None = None,
        on_ring: Callable[[], None] | None = None,
    ) -> None:
        self._on_state = on_state
        self._on_ring = on_ring
        self.talk_volume = talk_volume
        self.client = RepeaterClient(
            host,
            mac,
            key_provider,
            on_state=self._state,
            on_ring=self._ring,
            on_video=self._video,
            on_audio=self._audio,
        )
        self.rtsp = RtspServer(
            rtsp_host,
            rtsp_port,
            rtsp_path or secrets.token_urlsafe(12),
            on_backchannel=self._backchannel,
            on_backchannel_closed=self._backchannel_closed,
        )
        self._talk_buf = b""
        self._talk_last_sample = 0
        self._last_backchannel = 0.0
        self._last_voice = 0.0
        self._last_video = 0.0
        self._watch: asyncio.Task | None = None

    @property
    def state(self) -> DoorbellState:
        return self.client.state

    @property
    def stream_url(self) -> str:
        return self.rtsp.url

    async def start(self) -> None:
        await self.rtsp.start()
        self.client.start()
        self._watch = asyncio.get_running_loop().create_task(self._watchdog())

    async def stop(self) -> None:
        if self._watch:
            self._watch.cancel()
            await asyncio.gather(self._watch, return_exceptions=True)
        if self.client.talking:
            self.client.set_talk(False, self.talk_volume)
        await self.client.stop()
        await self.rtsp.stop()

    # -- doorbell -> clients -------------------------------------------------

    def _state(self, state: DoorbellState) -> None:
        if self._on_state:
            self._on_state(state)

    def _ring(self) -> None:
        if self._on_ring:
            self._on_ring()

    def _video(self, msg: AppMessage) -> None:
        self._last_video = time.monotonic()
        self.rtsp.push_video(msg.body)

    def _audio(self, pcm16k: bytes) -> None:
        if self.rtsp.sessions:
            self.rtsp.push_audio_ulaw(g711.pcm16_to_ulaw(g711.downsample_16k_to_8k(pcm16k)))

    # -- clients -> doorbell -------------------------------------------------

    def _backchannel(self, ulaw: bytes) -> None:
        now = time.monotonic()
        self._last_backchannel = now
        pcm8k = g711.ulaw_to_pcm16(ulaw)
        pcm16k, self._talk_last_sample = g711.upsample_8k_to_16k(pcm8k, self._talk_last_sample)
        if g711.peak(pcm8k) >= VOICE_PEAK:
            self._last_voice = now
            if self.client.connected and self.client.may_request_talk():
                _LOGGER.debug("Voice on the backchannel: taking the conversation")
                self.client.set_talk(True, self.talk_volume)
        self._talk_buf += pcm16k
        while len(self._talk_buf) >= TALK_CHUNK:
            chunk, self._talk_buf = self._talk_buf[:TALK_CHUNK], self._talk_buf[TALK_CHUNK:]
            if self.client.talking:
                self.client.send_talk_audio(chunk)

    def _backchannel_closed(self) -> None:
        self._release_talk("backchannel closed")

    def _release_talk(self, why: str) -> None:
        self._talk_buf = b""
        if self.client.talking:
            _LOGGER.debug("Releasing the conversation (%s)", why)
            self.client.set_talk(False, self.talk_volume)

    async def _watchdog(self) -> None:
        while True:
            await asyncio.sleep(1)
            now = time.monotonic()
            if self.client.talking:
                if now - self._last_backchannel > BACKCHANNEL_GONE:
                    self._release_talk("no backchannel audio")
                elif now - self._last_voice > TALK_IDLE_RELEASE:
                    self._release_talk("silence")
            if self.state.streaming and now - self._last_video > STREAM_GONE:
                self.client.stream_ended()
