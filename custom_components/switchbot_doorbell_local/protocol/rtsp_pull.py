"""Read the H.264 video of an RTSP stream (the monitor's Camera Account stream).

Only what the monitor needs: one TCP connection, Basic or Digest login,
TCP-interleaved RTP, single NAL / STAP-A / FU-A depacketization. Each access
unit is handed over as an Annex-B byte string with its RTP time in microseconds.

Nothing here logs the login.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import logging
import re
import struct
from urllib.parse import urlsplit

from .camera_account import DEFAULT_PORT, StreamUrl, _authorization

_LOGGER = logging.getLogger(__name__)

START = b"\x00\x00\x00\x01"
KEEPALIVE = 20.0
FIRST_PACKET = 3.0  # a fresh session that sends nothing this long is stale: reconnect
RETRY = 0.5  # the monitor answers 404 until the doorbell streams: look often
READ_TIMEOUT = 10.0
_MAX_HEADER = 16 * 1024


class PullError(Exception):
    pass


class H264Depacketizer:
    """RTP payloads in, Annex-B access units out (one per RTP timestamp)."""

    def __init__(
        self, on_frame: Callable[[bytes, int], None], on_gap: Callable[[], None] | None = None
    ) -> None:
        self.on_frame = on_frame
        self.on_gap = on_gap
        self._seq: int | None = None
        self._damaged = False  # the current access unit is incomplete: drop it
        self.packets = 0
        self.seq_gaps = 0  # diagnostics only: the monitor's numbering may skip
        self.damaged_units = 0
        self._nals: list[bytes] = []
        self._ts: int | None = None
        self._fu: bytearray | None = None
        self._unwrapped = 0
        self._last_ts: int | None = None

    def _time_us(self, ts: int) -> int:
        if self._last_ts is None:
            self._unwrapped = ts
        else:
            self._unwrapped += ((ts - self._last_ts + 2**31) % 2**32) - 2**31
        self._last_ts = ts
        return self._unwrapped * 1_000_000 // 90_000

    def _damage(self) -> None:
        if not self._damaged:
            self._damaged = True
            self.damaged_units += 1
            if self.on_gap:
                self.on_gap()

    def _flush(self) -> None:
        if self._fu is not None:  # a fragmented NAL never got its end
            self._damage()
            self._fu = None
        if self._nals and self._ts is not None and not self._damaged:
            self.on_frame(b"".join(START + n for n in self._nals), self._time_us(self._ts))
        self._nals = []
        self._damaged = False

    def packet(self, rtp: bytes) -> None:
        if len(rtp) < 12 or rtp[0] >> 6 != 2:
            return
        cc = rtp[0] & 0x0F
        offset = 12 + 4 * cc
        if rtp[0] & 0x10:
            if len(rtp) < offset + 4:
                return
            offset += 4 + 4 * struct.unpack_from("!H", rtp, offset + 2)[0]
        payload = rtp[offset:]
        if rtp[0] & 0x20 and payload:
            payload = payload[: -payload[-1]]
        if not payload:
            return
        marker = bool(rtp[1] & 0x80)
        seq = struct.unpack_from("!H", rtp, 2)[0]
        ts = struct.unpack_from("!I", rtp, 4)[0]
        self.packets += 1
        if self._ts is not None and ts != self._ts:
            self._flush()
        self._ts = ts
        if self._seq is not None and seq != (self._seq + 1) & 0xFFFF:
            # Counted only: the monitor's sequence numbers are not reliably
            # consecutive. Damage is judged from the fragments themselves.
            self.seq_gaps += 1
        self._seq = seq
        kind = payload[0] & 0x1F
        if 1 <= kind <= 23:
            self._nals.append(payload)
        elif kind == 24:  # STAP-A
            pos = 1
            while pos + 2 <= len(payload):
                size = struct.unpack_from("!H", payload, pos)[0]
                pos += 2
                if size and pos + size <= len(payload):
                    self._nals.append(payload[pos : pos + size])
                pos += size
        elif kind == 28 and len(payload) >= 2:  # FU-A
            fu = payload[1]
            if fu & 0x80:
                if self._fu is not None:  # the previous fragmented NAL never ended
                    self._damage()
                self._fu = bytearray([(payload[0] & 0xE0) | (fu & 0x1F)]) + payload[2:]
            elif self._fu is not None:
                self._fu += payload[2:]
            else:  # a middle or end fragment without its start
                self._damage()
            if fu & 0x40 and self._fu is not None:
                self._nals.append(bytes(self._fu))
                self._fu = None
        if marker:
            self._flush()


class RtspPuller:
    """Keep one RTSP video connection open while running; reconnect on failure."""

    def __init__(
        self,
        stream: StreamUrl,
        on_frame: Callable[[bytes, int], None],
        on_gap: Callable[[], None] | None = None,
    ) -> None:
        self.stream = stream
        self.on_frame = on_frame
        self.on_gap = on_gap
        self._task: asyncio.Task | None = None
        self.connected = False
        self.frames = 0

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        if not self.running:
            self._task = asyncio.get_running_loop().create_task(self._run())

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.connected = False

    async def _run(self) -> None:
        while True:
            try:
                await self._session()
            except asyncio.CancelledError:
                raise
            except (OSError, PullError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError) as err:
                _LOGGER.debug("HD stream not available (%s %s); retrying", type(err).__name__, err)
            finally:
                self.connected = False
            await asyncio.sleep(RETRY)

    async def _session(self) -> None:
        parts = urlsplit(self.stream.url)
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(parts.hostname, parts.port or DEFAULT_PORT), READ_TIMEOUT
        )
        client = _Client(reader, writer, self.stream)
        session = ""
        try:
            status, headers, body = await client.request("DESCRIBE", self.stream.url, {"Accept": "application/sdp"})
            if status != 200:
                raise PullError(f"DESCRIBE {status}")
            base = headers.get("content-base") or self.stream.url
            control = video_control(body.decode("utf-8", "replace"))
            track_url = control if control.startswith("rtsp://") else base.rstrip("/") + "/" + control.lstrip("/")
            status, headers, _ = await client.request(
                "SETUP", track_url, {"Transport": "RTP/AVP/TCP;unicast;interleaved=0-1"}
            )
            if status != 200:
                raise PullError(f"SETUP {status}")
            session = headers.get("session", "").split(";", 1)[0]
            match = re.search(r"interleaved=(\d+)", headers.get("transport", ""))
            channel = int(match.group(1)) if match else 0
            status, _, _ = await client.request("PLAY", self.stream.url, {"Session": session, "Range": "npt=0.000-"})
            if status != 200:
                raise PullError(f"PLAY {status}")
            self.connected = True
            _LOGGER.debug("HD stream connected")
            depacketizer = H264Depacketizer(self._frame, self.on_gap)
            loop = asyncio.get_running_loop()
            next_keepalive = loop.time() + KEEPALIVE
            next_report = loop.time() + 5
            started = loop.time()
            while True:
                if not depacketizer.packets and loop.time() - started > FIRST_PACKET:
                    # Reopened right after a previous view, the monitor can
                    # accept PLAY and then send nothing: start over.
                    raise PullError("no video after PLAY")
                if loop.time() >= next_report:
                    next_report = loop.time() + 30
                    _LOGGER.debug(
                        "HD stream: %d packets, %d frames, %d sequence gaps, %d damaged frames",
                        depacketizer.packets, self.frames, depacketizer.seq_gaps,
                        depacketizer.damaged_units,
                    )
                first = await asyncio.wait_for(
                    reader.readexactly(1), READ_TIMEOUT if depacketizer.packets else FIRST_PACKET
                )
                if first == b"$":
                    ch, length = struct.unpack("!BH", await reader.readexactly(3))
                    data = await reader.readexactly(length)
                    if ch == channel:
                        depacketizer.packet(data)
                else:
                    await client.skip_response(first)
                if loop.time() >= next_keepalive:
                    next_keepalive = loop.time() + KEEPALIVE
                    client.send("GET_PARAMETER", self.stream.url, {"Session": session})
        finally:
            if session:
                try:  # free the monitor's RTSP session now, not at its own timeout
                    client.send("TEARDOWN", self.stream.url, {"Session": session})
                    await asyncio.wait_for(writer.drain(), 1)
                except (OSError, TimeoutError, RuntimeError):
                    pass
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

    def _frame(self, annexb: bytes, time_us: int) -> None:
        self.frames += 1
        self.on_frame(annexb, time_us)


def video_control(sdp: str) -> str:
    """The control URL of the first video section (or the session's)."""
    section = None
    for line in sdp.splitlines():
        line = line.strip()
        if line.startswith("m="):
            section = line[2:].split(" ", 1)[0]
        elif section == "video" and line.startswith("a=control:"):
            return line[10:].strip()
    return ""


class _Client:
    def __init__(self, reader, writer, stream: StreamUrl) -> None:
        self.reader, self.writer, self.stream = reader, writer, stream
        self.cseq = 0
        self.challenge: str | None = None

    def send(self, method: str, url: str, extra: dict[str, str]) -> None:
        self.cseq += 1
        lines = [f"{method} {url} RTSP/1.0", f"CSeq: {self.cseq}", "User-Agent: switchbot-doorbell-local"]
        if self.challenge:
            lines.append("Authorization: " + _authorization(
                self.challenge, method, url, self.stream.username, self.stream.password
            ))
        lines += [f"{k}: {v}" for k, v in extra.items()]
        self.writer.write(("\r\n".join(lines) + "\r\n\r\n").encode())

    async def request(self, method: str, url: str, extra: dict[str, str]):
        for _ in range(3):
            self.send(method, url, extra)
            await self.writer.drain()
            status, headers, body = await self._response()
            challenge = headers.get("www-authenticate")
            if status == 401 and challenge and challenge != self.challenge:
                # First login, or a new nonce from the server: answer it once.
                self.challenge = challenge
                continue
            return status, headers, body
        return status, headers, body

    async def _response(self, first: bytes = b""):
        while True:
            if not first:
                first = await asyncio.wait_for(self.reader.readexactly(1), READ_TIMEOUT)
            if first == b"$":  # media before the reply: drop it
                _, length = struct.unpack("!BH", await self.reader.readexactly(3))
                await self.reader.readexactly(length)
                first = b""
                continue
            head = first + await asyncio.wait_for(self.reader.readuntil(b"\r\n\r\n"), READ_TIMEOUT)
            break
        if len(head) > _MAX_HEADER:
            raise PullError("header too long")
        lines = head.decode("utf-8", "replace").split("\r\n")
        match = re.match(r"RTSP/1\.\d (\d{3})", lines[0])
        if not match:
            raise PullError("not RTSP")
        headers: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                key = k.strip().lower()
                # Keep the first challenge: Digest is listed before Basic.
                headers.setdefault(key, v.strip())
        length = int(headers.get("content-length", "0") or 0)
        if length < 0 or length > _MAX_HEADER * 4:
            raise PullError("body too long")
        body = await self.reader.readexactly(length) if length else b""
        return int(match.group(1)), headers, body

    async def skip_response(self, first: bytes) -> None:
        await self._response(first)
