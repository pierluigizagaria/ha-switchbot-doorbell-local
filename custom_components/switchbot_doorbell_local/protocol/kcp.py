"""A small KCP implementation (sans I/O), compatible with ikcp.

Segment header (little endian, 24 bytes)::

    conv u32 | cmd u8 | frg u8 | wnd u16 | ts u32 | sn u32 | una u32 | len u32

Only what the monitor uses is implemented: PUSH/ACK with retransmission,
in-order delivery with fragment reassembly, and replies to window probes.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import struct
import time

HEADER = struct.Struct("<IBBHIIII")
CMD_PUSH = 81
CMD_ACK = 82
CMD_WASK = 83
CMD_WINS = 84


def _now() -> float:
    return time.monotonic()


def _ms(now: float) -> int:
    return int(now * 1000) & 0xFFFFFFFF


@dataclass(slots=True)
class _Pending:
    sn: int
    frg: int
    data: bytes
    sent_at: float
    xmit: int


class KcpSession:
    """One KCP conversation. ``output`` sends a datagram to the peer."""

    def __init__(
        self,
        conv: int,
        output: Callable[[bytes], None],
        *,
        mtu: int = 1400,
        wnd: int = 256,
        rto: float = 0.1,
        max_xmit: int = 30,
    ) -> None:
        self.conv = conv
        self._output = output
        self.mss = mtu - HEADER.size
        self.wnd = wnd
        self.rto = rto
        self.max_xmit = max_xmit
        self.snd_nxt = 0
        self.rcv_nxt = 0
        self._pending: dict[int, _Pending] = {}
        self._rcv_buf: dict[int, tuple[int, bytes]] = {}
        self.last_rx = _now()
        self.dead = False

    # -- sending -----------------------------------------------------------

    def send(self, data: bytes) -> None:
        """Queue one message (fragmented if needed) and transmit it."""
        chunks = [data[i : i + self.mss] for i in range(0, len(data), self.mss)] or [b""]
        if len(chunks) > 255:
            raise ValueError("message too large for KCP")
        now = _now()
        for index, chunk in enumerate(chunks):
            seg = _Pending(self.snd_nxt, len(chunks) - 1 - index, chunk, now, 1)
            self._pending[seg.sn] = seg
            self.snd_nxt += 1
            self._emit(CMD_PUSH, seg.frg, now, seg.sn, chunk)

    def update(self, now: float | None = None) -> None:
        """Retransmit segments whose ACK is overdue."""
        now = _now() if now is None else now
        for seg in list(self._pending.values()):
            if now - seg.sent_at >= self.rto * min(seg.xmit, 8):
                seg.xmit += 1
                seg.sent_at = now
                if seg.xmit > self.max_xmit:
                    self.dead = True
                self._emit(CMD_PUSH, seg.frg, now, seg.sn, seg.data)

    @property
    def unacked(self) -> int:
        return len(self._pending)

    # -- receiving ---------------------------------------------------------

    def input(self, datagram: bytes) -> list[bytes]:
        """Feed a datagram; return the complete messages it delivered."""
        delivered: list[bytes] = []
        acks: list[bytes] = []
        offset = 0
        while offset + HEADER.size <= len(datagram):
            conv, cmd, frg, _wnd, ts, sn, una, length = HEADER.unpack_from(datagram, offset)
            body = datagram[offset + HEADER.size : offset + HEADER.size + length]
            offset += HEADER.size + length
            if conv != self.conv:
                continue
            self.last_rx = _now()
            for old in [s for s in self._pending if s < una]:
                del self._pending[old]
            if cmd == CMD_ACK:
                self._pending.pop(sn, None)
            elif cmd == CMD_PUSH:
                acks.append(HEADER.pack(self.conv, CMD_ACK, 0, self.wnd, ts, sn, 0, 0))
                if sn >= self.rcv_nxt and sn not in self._rcv_buf:
                    self._rcv_buf[sn] = (frg, bytes(body))
                delivered.extend(self._drain())
            elif cmd == CMD_WASK:
                self._emit(CMD_WINS, 0, _now(), 0, b"")
        if acks:
            # una must reflect what was just delivered
            una_now = self.rcv_nxt
            self._output(
                b"".join(a[:16] + struct.pack("<I", una_now) + a[20:] for a in acks)
            )
        return delivered

    def _drain(self) -> list[bytes]:
        out: list[bytes] = []
        while True:
            sn = self.rcv_nxt
            parts: list[bytes] = []
            while sn in self._rcv_buf:
                frg, chunk = self._rcv_buf[sn]
                parts.append(chunk)
                if frg == 0:
                    break
                sn += 1
            else:
                return out
            for done in range(self.rcv_nxt, sn + 1):
                self._rcv_buf.pop(done, None)
            self.rcv_nxt = sn + 1
            out.append(b"".join(parts))

    # -- helpers -----------------------------------------------------------

    def _emit(self, cmd: int, frg: int, now: float, sn: int, data: bytes) -> None:
        self._output(
            HEADER.pack(self.conv, cmd, frg, self.wnd, _ms(now), sn, self.rcv_nxt, len(data))
            + data
        )
