"""Application messages carried inside KCP between the monitor and its peers.

Every message starts with a 56-byte header::

    0   cd ab          magic
    2   u16            message type (see MsgType)
    4   u16            codec (1 = H.264, 4 = PCM 16 bit)
    6   u16 / u16      width / height (media messages)
    10  u16            fps, or 2 for module messages
    16  u32            body length
    32  u64 / u64      timestamps (microseconds)
    52  ba dc 00 00    magic

followed by the body.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum
import json
import struct

HEADER_LEN = 56
MAGIC_HEAD = b"\xcd\xab"
MAGIC_TAIL = b"\xba\xdc\x00\x00"

CODEC_H264 = 1
CODEC_PCM16 = 4


class MsgType(IntEnum):
    """Known message types."""

    VIDEO_KEY = 0
    VIDEO = 1
    AUDIO = 2
    HEARTBEAT = 3
    HELLO = 4
    HELLO_ACK = 5
    JSON = 6
    MODULE = 8


class Module(IntEnum):
    """Module ids of the monitor's internal message center."""

    MAIN = 0
    MEDIA = 1
    LVGL = 2
    REPEATER = 3


# Message ids handled by the Media module.
MEDIA_TALK_BUTTON = 0x1A
MEDIA_TALK_STATUS = 0x1B


@dataclass(slots=True)
class AppMessage:
    """A parsed application message."""

    type: int
    header: bytes
    body: bytes

    @property
    def codec(self) -> int:
        return struct.unpack_from("<H", self.header, 4)[0]

    @property
    def width(self) -> int:
        return struct.unpack_from("<H", self.header, 6)[0]

    @property
    def height(self) -> int:
        return struct.unpack_from("<H", self.header, 8)[0]

    @property
    def timestamp_us(self) -> int:
        """The sender's capture time of a media frame, in microseconds."""
        return struct.unpack_from("<Q", self.header, 32)[0]

    @property
    def is_video(self) -> bool:
        return self.type in (MsgType.VIDEO_KEY, MsgType.VIDEO)


def build(
    msg_type: int,
    body: bytes = b"",
    *,
    u32: dict[int, int] | None = None,
    u64: dict[int, int] | None = None,
    byte10: int | None = None,
) -> bytes:
    """Build a message. ``u32``/``u64`` map header offsets to values."""
    header = bytearray(HEADER_LEN)
    header[0:2] = MAGIC_HEAD
    struct.pack_into("<H", header, 2, msg_type)
    struct.pack_into("<I", header, 16, len(body))
    for offset, value in (u32 or {}).items():
        struct.pack_into("<I", header, offset, value & 0xFFFFFFFF)
    for offset, value in (u64 or {}).items():
        struct.pack_into("<Q", header, offset, value & 0xFFFFFFFFFFFFFFFF)
    if byte10 is not None:
        header[10] = byte10
    header[52:56] = MAGIC_TAIL
    return bytes(header) + body


def parse(data: bytes) -> AppMessage | None:
    """Parse a reassembled KCP message; return None if it is not an app message."""
    if len(data) < HEADER_LEN or data[0:2] != MAGIC_HEAD:
        return None
    msg_type = struct.unpack_from("<H", data, 2)[0]
    return AppMessage(msg_type, bytes(data[:HEADER_LEN]), bytes(data[HEADER_LEN:]))


def heartbeat(counter: int) -> bytes:
    """Keep-alive sent once per second on every channel."""
    return build(MsgType.HEARTBEAT, u32={8: counter})


def audio_pcm16(pcm: bytes, tick_us: int) -> bytes:
    """Talk audio: 16 kHz mono PCM, 640 bytes (20 ms) per message."""
    return build(MsgType.AUDIO, pcm, u32={4: CODEC_PCM16}, u64={32: tick_us, 40: tick_us})


def module_message(msg_id: int, module: int, payload: dict, tick_us: int) -> bytes:
    """A message for the monitor's internal message center (type 8)."""
    text = json.dumps(payload, separators=(",", ":")).encode() + b"\x00"
    body = struct.pack("<4I", msg_id, module, 2, 1) + text
    return build(MsgType.MODULE, body, u64={32: tick_us, 40: tick_us}, byte10=2)


def monitor_view(mac: bytes, active: bool, tick_us: int) -> bytes:
    """Secondary display's Monitor button. This never requests the talk channel."""
    data = {"timestamp": tick_us // 1000, "countDown": 5 if active else 0, "mac": mac.hex().upper()}
    # The display-to-display route uses method 4 and a length-delimited topic.
    body = struct.pack("<4I", 0, Module.LVGL, 4, 1)
    body += b"slave/keepLive=" + json.dumps(data, separators=(",", ":")).encode()
    return build(MsgType.MODULE, body, u64={32: tick_us, 40: tick_us}, byte10=2)


def ring_display(doorbell_id: str, tick_us: int) -> bytes:
    """Make the main monitor ring and open its call screen.

    The master sends ``media/stream`` to its secondaries when the doorbell rings;
    its own screen accepts the same topic with type ``playring`` from a secondary.
    ``doorbell_id`` (the doorbell's address as the master writes it) may be empty.
    """
    data = {"timestamp": tick_us // 1000 % 10**9, "cliId": doorbell_id, "type": "playring"}
    body = struct.pack("<4I", 0, Module.LVGL, 8, 1)
    body += b"media/stream=" + json.dumps(data, separators=(",", ":")).encode() + b"\x00"
    return build(MsgType.MODULE, body, u64={32: tick_us, 40: tick_us}, byte10=2)


@dataclass(slots=True)
class ModuleMessage:
    """A parsed type-8 message: four header words plus a text payload."""

    msg_id: int
    module: int
    topic: str | None
    data: dict | None
    text: str


def parse_module(msg: AppMessage) -> ModuleMessage | None:
    """Decode a type-8 message body (``<4I> [topic=]json``)."""
    if msg.type != MsgType.MODULE or len(msg.body) < 16:
        return None
    msg_id, module, _, _ = struct.unpack_from("<4I", msg.body, 0)
    text = msg.body[16:].split(b"\x00", 1)[0].decode("utf-8", "replace")
    topic = None
    brace = text.find("{")
    if brace > 0 and text[brace - 1] == "=":
        topic = text[: brace - 1]
    data = None
    if brace >= 0:
        try:
            data = json.loads(text[brace:])
        except ValueError:
            data = None
    return ModuleMessage(msg_id, module, topic, data, text)
