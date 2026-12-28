"""Glue between the secondary-monitor session and the local RTSP server.

doorbell -> master -> (KCP, SD channel) -> RtspServer -> go2rtc -> WebRTC
phone mic -> go2rtc backchannel -> RtspServer -> talk audio (KCP) -> doorbell

The HD path serves the same audio and backchannel, with the video read from the
monitor's own RTSP stream (Camera Account). It starts on the first HD keyframe
and never changes resolution mid-stream: players (Android's decoder above all)
do not survive an SPS change inside one track. Only if no HD keyframe arrives
within HD_WAIT does that session get the SD video instead, for its whole life.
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
from .camera_account import StreamUrl, h264_sps_size
from .rtsp import RtspServer, split_annexb
from .rtsp_pull import RtspPuller
from .views import ViewRequests

_LOGGER = logging.getLogger(__name__)

TALK_CHUNK = 640  # 20 ms of 16 kHz mono PCM16
VOICE_PEAK = 400  # below this a backchannel frame counts as silence
TALK_IDLE_RELEASE = 20.0  # seconds of silence before releasing the talk button
BACKCHANNEL_GONE = 3.0  # seconds without backchannel packets
STREAM_GONE = 6.0  # seconds without video
MONITOR_REFRESH = 4.0  # renew before the monitor's five-second countdown expires
MONITOR_RETRY_DELAY = 15.0  # a reconnecting background client must not reset the battery limit
MONITOR_WARNING = 15.0
NO_VIDEO_WARNING = 10.0  # seconds after a view request with no video from the monitor
NO_VIDEO_RETRY = 6.0  # no video this long: withdraw the request and ask again, once
HD_GONE = 3.0  # an HD gap this long: wait for the next HD keyframe before sending more
HD_WAIT = 12.0  # no HD keyframe this long after a player came: serve SD to it instead
HD_LINGER = 10.0  # keep reading the HD stream this long after its last player left
HD_RING_PREP = 45.0  # on a ring, read the HD stream this long so an answer opens in 2K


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
        monitor_timeout: int = 120,
        auto_monitor: bool = True,
        track_webrtc: bool = False,
        on_monitor_warning: Callable[[], None] | None = None,
        on_state: Callable[[DoorbellState], None] | None = None,
        on_ring: Callable[[], None] | None = None,
    ) -> None:
        self._on_state = on_state
        self._on_ring = on_ring
        self.talk_volume = talk_volume
        self.monitor_timeout = monitor_timeout
        self.auto_monitor = auto_monitor
        self.views = ViewRequests()
        self._track_webrtc = track_webrtc
        self.hls_active: Callable[[], bool] | None = None
        self._hls_open = False
        self._on_monitor_warning = on_monitor_warning
        self._monitor_deadline: float | None = None
        self._next_refresh = 0.0
        self._auto_after = 0.0
        self._warned = False
        self._blocked = False
        self._connected = False
        self._other_talking = False
        self._ringing = False
        self.hangup_refreshes = 0
        self.video_frames = 0
        self.audio_packets = 0
        self.mic_packets = 0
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
            # In HA a single persistent go2rtc source can serve many short sessions.
            on_viewers=None if track_webrtc else self._viewers_changed,
        )
        self.rtsp_hd = RtspServer(
            rtsp_host,
            0,
            (rtsp_path or secrets.token_urlsafe(12)) + "-hd",
            on_backchannel=self._backchannel,
            on_backchannel_closed=self._backchannel_closed,
            on_viewers=self._hd_viewers,
        )
        self._hd_puller: RtspPuller | None = None
        self._hd_stop: asyncio.TimerHandle | None = None
        self._hd_mode = "wait"  # wait (nothing sent), hd, or sd (HD never came)
        self._hd_since = 0.0  # when the HD path got its players
        self._hd_last = 0.0
        self._hd_gap = False  # after an HD gap, resume only from a keyframe
        self._hd_sps: bytes | None = None
        self._hd_size: tuple[int, int] | None = None  # resolution of the HD path's first SPS
        self._talk_buf = b""
        self._talk_last_sample = 0
        self._last_backchannel = 0.0
        self._last_voice = 0.0
        self._video_deadline: float | None = None
        self._monitor_started = 0.0
        self._rerequested = False
        self._first_video_logged = True
        self._watch: asyncio.Task | None = None

    @property
    def state(self) -> DoorbellState:
        return self.client.state

    @property
    def stream_url(self) -> str:
        return self.rtsp.url

    @property
    def hd_stream_url(self) -> str:
        return self.rtsp_hd.url

    @property
    def hd_live(self) -> bool:
        return self._hd_mode == "hd"

    def set_hd_source(self, stream: StreamUrl | None) -> None:
        """The monitor's HD stream, or None to serve SD video on the HD path too."""
        if self._hd_puller is not None:
            asyncio.get_running_loop().create_task(self._hd_puller.stop())
        self._hd_puller = RtspPuller(stream, self._hd_frame, self._hd_damaged) if stream else None
        self._reset_hd_path()
        if self._hd_puller and self.rtsp_hd.viewers:
            self._hd_puller.start()

    def _reset_hd_path(self) -> None:
        self._hd_mode = "wait" if self._hd_puller is not None else "sd"
        self._hd_since = time.monotonic()
        self._hd_gap = False
        self._hd_size = None
        # The next DESCRIBE must not advertise parameter sets of another resolution.
        self.rtsp_hd.sps = self.rtsp_hd.pps = None

    def _hd_viewers(self, active: bool) -> None:
        if self._hd_stop is not None:
            self._hd_stop.cancel()
            self._hd_stop = None
        if self._hd_puller is None:
            return
        _LOGGER.debug("HD path: %s", "player connected" if active else "no players")
        if active:
            if self._hd_mode == "sd" or not self._hd_puller.running:
                self._reset_hd_path()
            self._hd_puller.start()
        else:
            self._hd_stop = asyncio.get_running_loop().call_later(HD_LINGER, self._stop_hd_puller)

    def _stop_hd_puller(self) -> None:
        self._hd_stop = None
        if self._hd_puller is not None and not self.rtsp_hd.viewers:
            asyncio.get_running_loop().create_task(self._hd_puller.stop())
            self._reset_hd_path()

    def _hd_damaged(self) -> None:
        """A packet of the HD stream went missing: resume from the next keyframe."""
        if self._hd_mode == "hd" and not self._hd_gap:
            _LOGGER.debug("HD stream: lost packet, waiting for the next keyframe")
        self._hd_gap = True

    def _sps_ok(self, nal: bytes) -> bool:
        try:
            size = h264_sps_size(nal)
        except (IndexError, ValueError):
            size = None
        if nal != self._hd_sps:
            self._hd_sps = nal
            _LOGGER.debug(
                "HD stream SPS: %s (%d bytes)%s",
                "%dx%d" % size if size else "unreadable", len(nal),
                "" if size and 16 <= size[0] <= 4096 and 16 <= size[1] <= 4096
                else " " + nal[:24].hex(),
            )
        if size is None or not (16 <= size[0] <= 4096 and 16 <= size[1] <= 4096):
            return False
        if self._hd_size is None:
            self._hd_size = size
        return size == self._hd_size

    def _hd_frame(self, annexb: bytes, time_us: int) -> None:
        now = time.monotonic()
        nals = split_annexb(annexb)
        kinds = [nal[0] & 0x1F for nal in nals]
        if any(k == 0 or k > 23 for k in kinds):
            _LOGGER.debug("HD stream: unexpected NAL types %s", kinds)
        if not all(self._sps_ok(nal) for nal in nals if nal[0] & 0x1F == 7):
            # Never forward a corrupt or different-size SPS: phones' decoders
            # crash on it. Resume from the next good keyframe.
            self._hd_gap = True
            return
        keyframe = 5 in kinds and 7 in kinds
        if self._hd_mode == "sd":
            return
        if self._hd_mode == "wait":
            if not keyframe:
                return
            _LOGGER.debug("HD path: first HD keyframe %.1f s after the player came", now - self._hd_since)
            self._hd_mode = "hd"
            self._hd_gap = False
        elif self._hd_gap or now - self._hd_last > HD_GONE:
            if not keyframe:
                self._hd_gap = True
                return
            self._hd_gap = False
        self._hd_last = now
        self.rtsp_hd.push_video(annexb, time_us)

    async def start(self, initial_session: tuple[str, bytes] | None = None) -> None:
        await self.rtsp.start()
        await self.rtsp_hd.start()
        self.client.start(initial_session)
        self._watch = asyncio.get_running_loop().create_task(self._watchdog())

    async def stop(self) -> None:
        if self._watch:
            self._watch.cancel()
            await asyncio.gather(self._watch, return_exceptions=True)
        self.views.reset()
        self._end_monitor("shutdown")
        await self.client.stop()
        if self._hd_stop is not None:
            self._hd_stop.cancel()
        if self._hd_puller is not None:
            await self._hd_puller.stop()
        await self.rtsp.stop()
        await self.rtsp_hd.stop()

    # -- doorbell -> clients -------------------------------------------------

    def _state(self, state: DoorbellState) -> None:
        was_connected, self._connected = self._connected, state.connected
        was_other_talking = self._other_talking
        self._other_talking = state.connected and state.talk_owner not in (0, self.client.id)
        was_ringing, self._ringing = self._ringing, state.ringing
        if not state.connected:
            self._talk_buf = b""
            self._talk_last_sample = 0
        elif not was_connected:
            if self.monitoring:
                # Resume on the original deadline, even after repeated reconnects.
                self._next_refresh = 0.0
            elif self.views.active:
                self._start_monitor()
        elif (
            (was_other_talking or (was_ringing and not state.ringing))
            and state.talk_owner == 0 and self.monitoring and self.views.active
        ):
            # Renew on the next watchdog tick, after battery and viewer checks.
            # The monitor may stop sending video when a call or unanswered ring ends.
            self._next_refresh = 0.0
            self.hangup_refreshes += 1
        # pushplay can precede the first frame. Give each new call its own timeout,
        # without extending it on unrelated status updates.
        if not state.streaming:
            self._video_deadline = None
        elif self._video_deadline is None:
            self._video_deadline = time.monotonic() + STREAM_GONE
        if self._on_state:
            self._on_state(state)

    def _ring(self) -> None:
        self._prepare_hd()
        if self._on_ring:
            self._on_ring()

    def _prepare_hd(self) -> None:
        """Someone rang: the doorbell is awake, so get the 2K stream flowing now.

        A call answered within HD_RING_PREP then starts in 2K at once instead of
        waiting for the monitor's RTSP and the doorbell's 2K encoder.
        """
        if self._hd_puller is None or self.rtsp_hd.viewers:
            return
        if not self._hd_puller.running:
            _LOGGER.debug("Ring: preparing the HD stream")
            self._reset_hd_path()
            self._hd_puller.start()
        if self._hd_stop is not None:
            self._hd_stop.cancel()
        self._hd_stop = asyncio.get_running_loop().call_later(HD_RING_PREP, self._stop_hd_puller)

    def _video(self, msg: AppMessage) -> None:
        self.video_frames += 1
        if not self._first_video_logged:
            self._first_video_logged = True
            _LOGGER.debug(
                "First video from the monitor %.1f s after the view request (RTSP players: %d)",
                time.monotonic() - self._monitor_started, len(self.rtsp.sessions),
            )
        now = time.monotonic()
        self._video_deadline = now + STREAM_GONE
        source_us = getattr(msg, "timestamp_us", None)
        self.rtsp.push_video(msg.body, source_us)
        if not self.rtsp_hd.sessions or self._hd_mode == "hd":
            return
        if self._hd_mode == "wait":
            # Count from the later of the HD reader's start and this view's
            # request: a player reconnecting (go2rtc retries a silent source)
            # must not restart the clock, nor may a ring that came earlier.
            since = max(self._hd_since, self._monitor_started)
            if now - since < HD_WAIT:
                return
            kinds = {nal[0] & 0x1F for nal in split_annexb(msg.body)}
            if 5 not in kinds or 7 not in kinds:
                return
            _LOGGER.debug("HD path: no HD stream after %.0f s, serving SD to this player", now - since)
            self._hd_mode = "sd"
        self.rtsp_hd.push_video(msg.body, source_us)

    def _audio(self, pcm16k: bytes) -> None:
        self.audio_packets += 1
        if self.rtsp.sessions or self.rtsp_hd.sessions:
            ulaw = g711.pcm16_to_ulaw(g711.downsample_16k_to_8k(pcm16k))
            self.rtsp.push_audio_ulaw(ulaw)
            self.rtsp_hd.push_audio_ulaw(ulaw)

    # -- clients -> doorbell -------------------------------------------------

    @property
    def monitoring(self) -> bool:
        return self._monitor_deadline is not None

    def _viewers_changed(self, active: bool) -> None:
        """Only for the standalone RTSP bridge, which has no HA session events."""
        if active:
            self.open_view("rtsp")
        else:
            self.close_view("rtsp")

    def open_view(self, session: str, *, ha_view: bool = False) -> None:
        now = time.monotonic()
        if session in self.views.sessions:
            return
        allowed = now >= self._auto_after
        _LOGGER.debug(
            "View opened (HA player: %s, automatic video: %s, connected: %s)",
            ha_view, self.auto_monitor and allowed, self.client.connected,
        )
        self.views.opened(session, now, self.auto_monitor and allowed, ha_view=ha_view)
        if allowed:
            self._blocked = False
        if self.views.active:
            self._start_monitor()

    def hold_video(self, session: str) -> None:
        """Wake the doorbell for a check, whatever the automatic-wake option says."""
        if session in self.views.sessions:
            return
        self.views.sessions.add(session)
        self.views.viewers.add(session)
        self._start_monitor()

    def close_view(self, session: str) -> None:
        if session not in self.views.sessions:
            return
        _LOGGER.debug("View closed")
        self.views.closed(session, time.monotonic())
        if not self.views.sessions or self.views.preview_only:
            self._release_talk("last talk-capable viewer left")
        self._stop_if_unused("view closed")

    def companion_incoming(self, ring: str) -> None:
        self.views.incoming(ring, time.monotonic())

    def companion_call(self, action: str, ring: str, call: str) -> None:
        """Respond to the shared HA automation, never to individual phone hangups."""
        if action == "answered" and self.views.answered(ring, call, time.monotonic()):
            self._blocked = False
            self._start_monitor()
        elif action == "ended" and self.views.ended(ring, call):
            if not self.views.viewers or self.views.preview_only:
                self._release_talk("call ended")
                self._blocked = True
            self._stop_if_unused("call ended")

    def _stop_if_unused(self, reason: str) -> None:
        if not self.views.active and not self.client.talk_requested:
            self._end_monitor(reason)

    def _start_monitor(self) -> None:
        if self.monitoring:
            return
        if not self.client.connected:
            _LOGGER.debug("Video requested while the monitor session is down")
            return
        now = time.monotonic()
        self._monitor_started = now
        self._first_video_logged = False
        self._rerequested = False
        _LOGGER.debug("Asking the monitor for video")
        self._monitor_deadline = now + self.monitor_timeout
        self._next_refresh = now + MONITOR_REFRESH
        self._warned = False
        self.client.set_monitor(True)
        if self._on_state:
            self._on_state(self.state)

    def _end_monitor(self, reason: str) -> None:
        self._release_talk(reason)
        if not self.monitoring:
            return
        self._monitor_deadline = None
        _LOGGER.debug("Releasing the monitor's video (%s)", reason)
        self.client.set_monitor(False)
        if self._on_state:
            self._on_state(self.state)

    def _backchannel(self, ulaw: bytes) -> None:
        self.mic_packets += 1
        if (
            self._blocked or not self.client.connected or self.views.preview_only
            or (self._track_webrtc and not self.views.sessions)
        ):
            return
        now = time.monotonic()
        self._last_backchannel = now
        pcm8k = g711.ulaw_to_pcm16(ulaw)
        pcm16k, self._talk_last_sample = g711.upsample_8k_to_16k(pcm8k, self._talk_last_sample)
        if g711.peak(pcm8k) >= VOICE_PEAK:
            self._last_voice = now
            if self.client.connected and self.client.may_request_talk():
                self._start_monitor()
                _LOGGER.debug("Voice on the backchannel: taking the conversation")
                self.client.set_talk(True, self.talk_volume)
        self._talk_buf += pcm16k
        while len(self._talk_buf) >= TALK_CHUNK:
            chunk, self._talk_buf = self._talk_buf[:TALK_CHUNK], self._talk_buf[TALK_CHUNK:]
            if self.client.talking:
                self.client.send_talk_audio(chunk)

    def _backchannel_closed(self) -> None:
        self._release_talk("backchannel closed")
        self._stop_if_unused("backchannel closed")

    def _release_talk(self, why: str) -> None:
        self._talk_buf = b""
        self._talk_last_sample = 0
        if self.client.talk_requested:
            _LOGGER.debug("Releasing the conversation (%s)", why)
            self.client.set_talk(False, self.talk_volume)

    def _tick(self, now: float) -> None:
        # Only a requested HLS output counts. A preloaded or lingering RTSP
        # source cannot tell us whether a player is using it. Detect edges so
        # an unchanged output cannot restart the battery timer.
        hls_open = self.hls_active is not None and self.hls_active()
        if hls_open != self._hls_open:
            self._hls_open = hls_open
            self.views.hls = hls_open and self.auto_monitor and now >= self._auto_after
            if self.views.hls:
                self._start_monitor()
        if self.views.expire(now):
            self._release_talk("call disconnected")
        if self.client.talk_requested:
            if now - self._last_backchannel > BACKCHANNEL_GONE:
                self._release_talk("no backchannel audio")
            elif now - self._last_voice > TALK_IDLE_RELEASE:
                self._release_talk("silence")
        if self._video_deadline is not None and now >= self._video_deadline:
            self.client.stream_ended()
        if self._monitor_deadline is None:
            return
        if not self.views.active and not self.client.talk_requested:
            self._end_monitor("no active requests")
            return
        if (
            not self._first_video_logged
            and not self._rerequested
            and now - self._monitor_started >= NO_VIDEO_RETRY
            and self.client.connected
        ):
            # Sometimes the monitor takes the request but never wakes the
            # doorbell; closing and reopening the view fixes it, so do that.
            self._rerequested = True
            _LOGGER.debug("No video %.0f s after asking: asking the monitor again", now - self._monitor_started)
            self.client.set_monitor(False)
            self._next_refresh = now + 1.0
        if (
            not self._first_video_logged
            and now - self._monitor_started >= NO_VIDEO_WARNING
        ):
            self._first_video_logged = True
            try:
                channels = self.client.channel_status()
            except (TypeError, AttributeError):
                channels = {}
            _LOGGER.warning(
                "No video from the monitor %.0f s after asking for it "
                "(session up: %s, keyframes read: %d, unreadable: %d, channels: %s)",
                now - self._monitor_started, self.client.connected,
                self.client.video_keyframes, self.client.keyframe_errors, channels,
            )
        remaining = self._monitor_deadline - now
        if remaining <= 0:
            self._blocked = True
            self._auto_after = now + MONITOR_RETRY_DELAY
            self.views.reset()
            self._end_monitor("battery limit")
            return
        if remaining <= MONITOR_WARNING and not self._warned:
            self._warned = True
            if self._on_monitor_warning:
                self._on_monitor_warning()
        if self.client.connected and now >= self._next_refresh:
            self.client.set_monitor(True)
            self._next_refresh = now + MONITOR_REFRESH

    async def _watchdog(self) -> None:
        while True:
            await asyncio.sleep(0.5)
            self._tick(time.monotonic())
