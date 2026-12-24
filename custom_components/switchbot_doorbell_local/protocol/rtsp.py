"""Minimal RTSP server with an ONVIF audio backchannel.

Serves one stream to go2rtc / ffmpeg over TCP-interleaved RTP:

* track 0: H.264 video from the doorbell
* track 1: PCMU 8 kHz audio from the doorbell
* track 2: PCMU 8 kHz backchannel (client -> doorbell), offered only when the
  client sends ``Require: www.onvif.org/ver20/backchannel`` (go2rtc does).
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable
import logging
import random
import re
import struct
import time

_LOGGER = logging.getLogger(__name__)

BACKCHANNEL_TAG = "www.onvif.org/ver20/backchannel"
RTP_MTU = 1400
PT_H264 = 96
PT_PCMU = 0


def split_annexb(data: bytes) -> list[bytes]:
    """Split an Annex-B byte stream into NAL units (without start codes)."""
    nals: list[bytes] = []
    i = data.find(b"\x00\x00\x01")
    if i < 0:
        return [data] if data else []
    while i >= 0:
        start = i + 3
        nxt = data.find(b"\x00\x00\x01", start)
        end = len(data) if nxt < 0 else nxt
        nal = data[start:end]
        if nxt >= 0 and nal.endswith(b"\x00"):
            nal = nal[:-1]  # 4-byte start code of the next NAL
        if nal:
            nals.append(nal)
        i = nxt
    return nals


def h264_payloads(nals: list[bytes], mtu: int = RTP_MTU) -> list[bytes]:
    """RTP payloads (single NAL or FU-A) for one access unit."""
    out: list[bytes] = []
    for nal in nals:
        if len(nal) <= mtu:
            out.append(nal)
            continue
        header = nal[0]
        fu_indicator = (header & 0xE0) | 28
        nal_type = header & 0x1F
        body = nal[1:]
        step = mtu - 2
        for pos in range(0, len(body), step):
            start = pos == 0
            end = pos + step >= len(body)
            fu_header = (0x80 if start else 0) | (0x40 if end else 0) | nal_type
            out.append(bytes([fu_indicator, fu_header]) + body[pos : pos + step])
    return out


SOURCE_GAP_US = 2_000_000  # a longer gap, or a step back, is a new stream
MAX_DRIFT_S = 2

class _Track:
    def __init__(self, pt: int, clock: int) -> None:
        self.pt = pt
        self.clock = clock
        self.ssrc = random.getrandbits(32)
        self.seq = random.getrandbits(16)
        self.base = time.monotonic()
        self.next_ts: int | None = None
        self._anchor: tuple[int, int] | None = None  # (source microseconds, RTP timestamp)
        self._last_source: int | None = None

    def ts(self) -> int:
        return int((time.monotonic() - self.base) * self.clock) & 0xFFFFFFFF

    def video_ts(self, source_us: int | None) -> int:
        """RTP timestamp from the sender's capture time, so the player keeps the
        doorbell's pacing however the frames arrive over Wi-Fi.

        Falls back to the arrival clock for frames without a capture time, and
        starts again from it when the sender's clock restarts, jumps, or drifts
        more than two seconds away from ours.
        """
        now = self.ts()
        if source_us is None:
            return now
        last = self._last_source
        self._last_source = source_us
        if self._anchor is not None and last is not None and 0 <= source_us - last <= SOURCE_GAP_US:
            src0, ts0 = self._anchor
            ts = (ts0 + (source_us - src0) * self.clock // 1_000_000) & 0xFFFFFFFF
            drift = ((ts - now + 2**31) % 2**32) - 2**31
            if abs(drift) <= self.clock * MAX_DRIFT_S:
                return ts
        self._anchor = (source_us, now)
        return now

    def audio_ts(self, samples: int) -> int:
        """Sample-accurate timestamps, resynchronised to the clock on drift."""
        now = self.ts()
        if self.next_ts is None or abs(((now - self.next_ts + 2**31) % 2**32) - 2**31) > self.clock // 5:
            self.next_ts = now
        ts = self.next_ts
        self.next_ts = (ts + samples) & 0xFFFFFFFF
        return ts

    def packet(self, payload: bytes, marker: bool, ts: int) -> bytes:
        self.seq = (self.seq + 1) & 0xFFFF
        return (
            struct.pack("!BBHII", 0x80, (0x80 if marker else 0) | self.pt, self.seq, ts, self.ssrc)
            + payload
        )


class _Session:
    def __init__(self, server: RtspServer, writer: asyncio.StreamWriter) -> None:
        self.server = server
        self.writer = writer
        self.id = "%08x" % random.getrandbits(32)
        self.backchannel = False
        self.channels: dict[int, int] = {}  # track -> interleaved rtp channel
        self.playing = False
        self.snapshot = False
        self.tracks = {0: _Track(PT_H264, 90000), 1: _Track(PT_PCMU, 8000)}
        self.waiting_keyframe = True

    def send_rtp(self, track: int, packets: list[bytes]) -> None:
        ch = self.channels.get(track)
        if ch is None or not self.playing or self.writer.is_closing():
            return
        self.writer.write(b"".join(b"$" + bytes([ch]) + struct.pack("!H", len(p)) + p for p in packets))


class RtspServer:
    """One stream, many clients."""

    def __init__(
        self,
        host: str,
        port: int,
        path: str,
        *,
        on_backchannel: Callable[[bytes], None] | None = None,
        on_backchannel_closed: Callable[[], None] | None = None,
        on_viewers: Callable[[bool], None] | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.path = path.strip("/")
        self.on_backchannel = on_backchannel
        self.on_backchannel_closed = on_backchannel_closed
        self.on_viewers = on_viewers
        self.sps: bytes | None = None
        self.pps: bytes | None = None
        self.sessions: set[_Session] = set()
        self._server: asyncio.base_events.Server | None = None

    @property
    def url(self) -> str:
        return f"rtsp://{self.host}:{self.port}/{self.path}"

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._client, self.host, self.port)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self._server:
            self._server.close()
        for s in list(self.sessions):
            s.writer.close()
        self.sessions.clear()

    @property
    def has_clients(self) -> bool:
        return any(s.playing for s in self.sessions)

    @property
    def viewers(self) -> int:
        return sum(s.playing and not s.snapshot and 0 in s.channels for s in self.sessions)

    def _set_playing(self, session: _Session, playing: bool) -> None:
        if session.playing == playing:
            return
        had_viewers = bool(self.viewers)
        session.playing = playing
        if not playing and 2 in session.channels and self.on_backchannel_closed:
            if not any(s.playing and 2 in s.channels for s in self.sessions):
                self.on_backchannel_closed()
        if self.on_viewers and had_viewers != bool(self.viewers):
            self.on_viewers(not had_viewers)

    # -- media in ----------------------------------------------------------

    def push_video(self, annexb: bytes, source_us: int | None = None) -> None:
        nals = split_annexb(annexb)
        keyframe = False
        for nal in nals:
            t = nal[0] & 0x1F
            if t == 7:
                self.sps = nal
            elif t == 8:
                self.pps = nal
            elif t == 5:
                keyframe = True
        payloads = h264_payloads(nals)
        if not payloads:
            return
        for s in self.sessions:
            if not s.playing:
                continue
            if s.waiting_keyframe:
                if not keyframe:
                    continue
                s.waiting_keyframe = False
            track = s.tracks[0]
            ts = track.video_ts(source_us)
            s.send_rtp(0, [track.packet(p, i == len(payloads) - 1, ts) for i, p in enumerate(payloads)])

    def push_audio_ulaw(self, ulaw: bytes) -> None:
        for s in self.sessions:
            track = s.tracks[1]
            # 20 ms per packet keeps go2rtc and WebRTC happy
            pkts = []
            for i in range(0, len(ulaw), 160):
                chunk = ulaw[i : i + 160]
                pkts.append(track.packet(chunk, False, track.audio_ts(len(chunk))))
            s.send_rtp(1, pkts)

    # -- RTSP --------------------------------------------------------------

    def _sdp(self, backchannel: bool) -> str:
        fmtp = "packetization-mode=1"
        if self.sps and self.pps:
            fmtp += ";profile-level-id=%s;sprop-parameter-sets=%s,%s" % (
                self.sps[1:4].hex(),
                base64.b64encode(self.sps).decode(),
                base64.b64encode(self.pps).decode(),
            )
        lines = [
            "v=0",
            "o=- 0 0 IN IP4 %s" % self.host,
            "s=SwitchBot Video Doorbell",
            "t=0 0",
            "a=control:*",
            "m=video 0 RTP/AVP %d" % PT_H264,
            "a=rtpmap:%d H264/90000" % PT_H264,
            "a=fmtp:%d %s" % (PT_H264, fmtp),
            "a=control:trackID=0",
            "a=recvonly",
            "m=audio 0 RTP/AVP %d" % PT_PCMU,
            "a=rtpmap:%d PCMU/8000" % PT_PCMU,
            "a=control:trackID=1",
            "a=recvonly",
        ]
        if backchannel:
            lines += [
                "m=audio 0 RTP/AVP %d" % PT_PCMU,
                "a=rtpmap:%d PCMU/8000" % PT_PCMU,
                "a=control:trackID=2",
                "a=sendonly",
            ]
        return "\r\n".join(lines) + "\r\n"

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        session = _Session(self, writer)
        self.sessions.add(session)
        try:
            while True:
                first = await reader.readexactly(1)
                if first == b"$":
                    ch, length = struct.unpack("!BH", await reader.readexactly(3))
                    packet = await reader.readexactly(length)
                    self._interleaved(session, ch, packet)
                    continue
                head = first + await reader.readuntil(b"\r\n\r\n")
                lines = head.decode("utf-8", "replace").split("\r\n")
                method, uri, _ = (lines[0].split(" ") + ["", ""])[:3]
                headers = {}
                for line in lines[1:]:
                    if ":" in line:
                        k, v = line.split(":", 1)
                        headers[k.strip().lower()] = v.strip()
                if "content-length" in headers:
                    await reader.readexactly(int(headers["content-length"]))
                self._request(session, method, uri, headers)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError, asyncio.LimitOverrunError):
            pass
        finally:
            self._set_playing(session, False)
            self.sessions.discard(session)
            writer.close()

    def _interleaved(self, session: _Session, ch: int, packet: bytes) -> None:
        if not session.playing or not session.backchannel or session.channels.get(2) != ch or len(packet) < 12:
            return
        cc = packet[0] & 0x0F
        offset = 12 + 4 * cc
        if packet[0] & 0x10 and len(packet) >= offset + 4:
            offset += 4 + 4 * struct.unpack_from("!H", packet, offset + 2)[0]
        payload = packet[offset:]
        if packet[0] & 0x20 and payload:
            payload = payload[: -payload[-1]]
        if (packet[1] & 0x7F) == PT_PCMU and payload and self.on_backchannel:
            self.on_backchannel(payload)

    def _reply(self, session: _Session, cseq: str, status: str = "200 OK", extra: dict | None = None, body: str = "") -> None:
        out = [f"RTSP/1.0 {status}", f"CSeq: {cseq}", "Server: switchbot-doorbell-local"]
        for k, v in (extra or {}).items():
            out.append(f"{k}: {v}")
        if body:
            out.append(f"Content-Length: {len(body.encode())}")
        session.writer.write(("\r\n".join(out) + "\r\n\r\n" + body).encode())

    def _request(self, session: _Session, method: str, uri: str, headers: dict) -> None:
        cseq = headers.get("cseq", "0")
        path_ok = f"/{self.path}" in uri
        if method == "OPTIONS":
            self._reply(session, cseq, extra={"Public": "OPTIONS, DESCRIBE, SETUP, PLAY, TEARDOWN, GET_PARAMETER"})
        elif not path_ok:
            self._reply(session, cseq, "404 Not Found")
        elif method == "DESCRIBE":
            session.snapshot = uri.rstrip("/").endswith(f"/{self.path}/snapshot")
            session.backchannel = not session.snapshot and BACKCHANNEL_TAG in headers.get("require", "")
            sdp = self._sdp(session.backchannel)
            self._reply(session, cseq, extra={"Content-Type": "application/sdp", "Content-Base": uri.rstrip("/") + "/"}, body=sdp)
        elif method == "SETUP":
            m = re.search(r"trackID=(\d)", uri)
            track = int(m.group(1)) if m else 0
            transport = headers.get("transport", "")
            im = re.search(r"interleaved=(\d+)(?:-(\d+))?", transport)
            if "TCP" not in transport.upper() or im is None:
                self._reply(session, cseq, "461 Unsupported Transport")
                return
            if track == 2 and not session.backchannel:
                self._reply(session, cseq, "404 Not Found")
                return
            rtp = int(im.group(1))
            session.channels[track] = rtp
            self._reply(
                session,
                cseq,
                extra={
                    "Transport": f"RTP/AVP/TCP;unicast;interleaved={rtp}-{rtp + 1}",
                    "Session": f"{session.id};timeout=60",
                },
            )
        elif method == "PLAY":
            self._set_playing(session, True)
            session.waiting_keyframe = True
            self._reply(session, cseq, extra={"Session": session.id, "Range": "npt=0.000-"})
        elif method == "GET_PARAMETER":
            self._reply(session, cseq, extra={"Session": session.id})
        elif method == "TEARDOWN":
            self._reply(session, cseq, extra={"Session": session.id})
            self._set_playing(session, False)
            session.backchannel = False
            session.channels.clear()
        else:
            self._reply(session, cseq, "405 Method Not Allowed")
