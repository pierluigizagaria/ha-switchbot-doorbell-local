"""SwitchBot Camera Account: the monitor's own RTSP stream.

When Camera Account is switched on in the SwitchBot app, the monitor serves the
doorbell on ``rtsp://<user>:<password>@<monitor>:554/<path>/live1``. This module
builds that URL and probes it with a single DESCRIBE (Basic or Digest login), so
the options flow can check the login and diagnostics can show the resolution.

Nothing here logs or returns the password.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import re
from dataclasses import dataclass
from urllib.parse import quote, unquote, urlsplit, urlunsplit

DEFAULT_PORT = 554
PROBE_TIMEOUT = 20.0
_MAX_RESPONSE = 64 * 1024
# Stream names the monitor's RTSP server answers to (Camera Account reports live1).
STREAM_NAMES = ("live0", "live1", "live2")


class CameraAccountError(Exception):
    """Base error. ``reason`` is a stable key for the options flow."""

    reason = "cannot_connect"


class InvalidUrl(CameraAccountError):
    reason = "invalid_url"


class InvalidAuth(CameraAccountError):
    reason = "invalid_auth"


class CannotConnect(CameraAccountError):
    reason = "cannot_connect"


class DoorbellUnknown(CameraAccountError):
    """The doorbell never streamed, so its RTSP path is not known yet."""

    reason = "doorbell_unknown"


@dataclass(frozen=True, slots=True)
class StreamUrl:
    """An RTSP URL split into the part without the login, and the login."""

    url: str  # rtsp://host:port/path, no credentials
    username: str
    password: str

    @property
    def host(self) -> str:
        return urlsplit(self.url).hostname or ""

    def with_login(self) -> str:
        parts = urlsplit(self.url)
        netloc = parts.netloc
        if self.username or self.password:
            netloc = f"{quote(self.username, safe='')}:{quote(self.password, safe='')}@{netloc}"
        return urlunsplit((parts.scheme, netloc, parts.path, parts.query, ""))


def parse_stream_url(raw: str, username: str = "", password: str = "") -> StreamUrl:
    """Accept the URL as the app shows it, with or without the login in it."""
    raw = raw.strip()
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError as err:
        raise InvalidUrl from err
    if parts.scheme.lower() != "rtsp" or not parts.hostname or any(c.isspace() for c in raw):
        raise InvalidUrl
    user = username or unquote(parts.username or "")
    pwd = password or unquote(parts.password or "")
    host = parts.hostname
    if ":" in host:  # IPv6
        host = f"[{host}]"
    netloc = f"{host}:{port}" if port else host
    clean = urlunsplit(("rtsp", netloc, parts.path or "/", parts.query, ""))
    return StreamUrl(clean, user, pwd)


@dataclass(frozen=True, slots=True)
class ProbeResult:
    codec: str | None = None
    width: int | None = None
    height: int | None = None
    fps: float | None = None
    audio: str | None = None

    def as_dict(self) -> dict:
        return {
            "codec": self.codec,
            "resolution": f"{self.width}x{self.height}" if self.width and self.height else None,
            "fps": self.fps,
            "audio": self.audio,
        }


async def check(
    url: str, username: str = "", password: str = "", saved_password: str = "", timeout: float = PROBE_TIMEOUT
) -> tuple[StreamUrl, ProbeResult]:
    """Validate what the user typed in the options form.

    A blank password keeps the saved one, because the form never shows it back.
    """
    stream = parse_stream_url(url, (username or "").strip(), password or saved_password)
    return stream, await probe(stream, timeout)


def candidate_streams(stream: StreamUrl) -> list[StreamUrl]:
    """The URL the user gave, then the monitor's other stream names next to it."""
    parts = urlsplit(stream.url)
    head, _, last = parts.path.rpartition("/")
    out = [stream]
    if re.fullmatch(r"live\d", last):
        for name in STREAM_NAMES:
            if name != last:
                url = urlunsplit((parts.scheme, parts.netloc, f"{head}/{name}", parts.query, ""))
                out.append(StreamUrl(url, stream.username, stream.password))
    return out


async def discover(
    url: str, username: str = "", password: str = "", saved_password: str = "", timeout: float = PROBE_TIMEOUT
) -> list[tuple[StreamUrl, ProbeResult]]:
    """Check the login on the given URL, then list every stream the monitor offers.

    The first stream must answer (a wrong login or address is an error); the
    others are only listed when they answer too.
    """
    stream, info = await check(url, username, password, saved_password, timeout)
    found = [(stream, info)]
    for other in candidate_streams(stream)[1:]:
        try:
            other_info = await probe(other, timeout)
        except CameraAccountError:
            continue
        if other_info != info or other_info.width is None:
            found.append((other, other_info))
    return found


def account_url(host: str, doorbell_id: str, name: str = "live1", port: int = DEFAULT_PORT) -> str:
    """The monitor's Camera Account address: rtsp://<monitor>:554/<doorbell id>/<name>."""
    if ":" in host:
        host = f"[{host}]"
    return f"rtsp://{host}:{port}/{doorbell_id}/{name}"


async def discover_account(
    host: str, doorbell_id: str, username: str, password: str, timeout: float = PROBE_TIMEOUT,
    port: int = DEFAULT_PORT,
) -> list[tuple[StreamUrl, ProbeResult]]:
    """Probe every stream name under the doorbell's path. A wrong login is an error."""
    found: list[tuple[StreamUrl, ProbeResult]] = []
    for name in STREAM_NAMES:
        stream = StreamUrl(account_url(host, doorbell_id, name, port), username, password)
        try:
            info = await probe(stream, timeout)
        except InvalidAuth:
            raise
        except CameraAccountError:
            continue
        if info.width is None or all(info != other for _, other in found):
            found.append((stream, info))
    if not found:
        raise CannotConnect
    return found


def stream_name(stream: StreamUrl) -> str:
    return urlsplit(stream.url).path.rpartition("/")[2] or "/"


def stream_label(stream: StreamUrl, info: ProbeResult) -> str:
    bits = [stream_name(stream)]
    if info.width and info.height:
        bits.append(f"{info.width}×{info.height}")
    if info.codec:
        bits.append(info.codec)
    if info.fps:
        bits.append(f"{info.fps:g} fps")
    return " · ".join(bits)


def best_stream(streams: list[tuple[StreamUrl, ProbeResult]]) -> tuple[StreamUrl, ProbeResult]:
    return max(streams, key=lambda item: (item[1].width or 0) * (item[1].height or 0))


async def probe(stream: StreamUrl, timeout: float = PROBE_TIMEOUT) -> ProbeResult:
    """DESCRIBE the stream and read codec and resolution from its SDP."""
    try:
        return await asyncio.wait_for(_probe(stream), timeout)
    except (TimeoutError, OSError, asyncio.IncompleteReadError, asyncio.LimitOverrunError) as err:
        raise CannotConnect from err


async def _probe(stream: StreamUrl) -> ProbeResult:
    parts = urlsplit(stream.url)
    reader, writer = await asyncio.open_connection(parts.hostname, parts.port or DEFAULT_PORT)
    try:
        status, headers, body = await _describe(reader, writer, stream.url, 1, None)
        if status == 401:
            challenge = headers.get("www-authenticate", "")
            if not (stream.username or stream.password) or not challenge:
                raise InvalidAuth
            auth = _authorization(challenge, "DESCRIBE", stream.url, stream.username, stream.password)
            status, headers, body = await _describe(reader, writer, stream.url, 2, auth)
            if status == 401:
                raise InvalidAuth
        if status != 200:
            raise CannotConnect
        return parse_sdp(body.decode("utf-8", "replace"))
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except OSError:
            pass


async def _describe(reader, writer, url: str, cseq: int, auth: str | None):
    lines = [f"DESCRIBE {url} RTSP/1.0", f"CSeq: {cseq}", "Accept: application/sdp",
             "User-Agent: switchbot-doorbell-local"]
    if auth:
        lines.append(f"Authorization: {auth}")
    writer.write(("\r\n".join(lines) + "\r\n\r\n").encode())
    await writer.drain()
    head = await reader.readuntil(b"\r\n\r\n")
    if len(head) > _MAX_RESPONSE:
        raise CannotConnect
    status_line, *header_lines = head.decode("latin-1").split("\r\n")
    match = re.match(r"RTSP/1\.\d (\d{3})", status_line)
    if not match:
        raise CannotConnect
    headers: dict[str, str] = {}
    for line in header_lines:
        name, sep, value = line.partition(":")
        if sep:
            key = name.strip().lower()
            # Keep the strongest challenge when a server offers several.
            if key == "www-authenticate" and key in headers and not value.strip().lower().startswith("digest"):
                continue
            headers[key] = value.strip()
    length = int(headers.get("content-length", "0") or 0)
    if length < 0 or length > _MAX_RESPONSE:
        raise CannotConnect
    body = await reader.readexactly(length) if length else b""
    return int(match.group(1)), headers, body


def _authorization(challenge: str, method: str, uri: str, username: str, password: str) -> str:
    scheme, _, params = challenge.partition(" ")
    if scheme.lower() == "basic":
        token = base64.b64encode(f"{username}:{password}".encode()).decode()
        return f"Basic {token}"
    if scheme.lower() != "digest":
        raise InvalidAuth
    fields = dict(re.findall(r'(\w+)="?([^",]*)"?', params))
    realm, nonce = fields.get("realm", ""), fields.get("nonce", "")
    algorithm = fields.get("algorithm", "MD5")
    if algorithm.upper() != "MD5":
        raise InvalidAuth
    ha1 = _md5(f"{username}:{realm}:{password}")
    ha2 = _md5(f"{method}:{uri}")
    out = [f'username="{username}"', f'realm="{realm}"', f'nonce="{nonce}"', f'uri="{uri}"']
    qop = fields.get("qop", "")
    if "auth" in [q.strip() for q in qop.split(",")]:
        cnonce = os.urandom(8).hex()
        response = _md5(f"{ha1}:{nonce}:00000001:{cnonce}:auth:{ha2}")
        out += ['qop=auth', 'nc=00000001', f'cnonce="{cnonce}"']
    else:
        response = _md5(f"{ha1}:{nonce}:{ha2}")
    out.append(f'response="{response}"')
    if "opaque" in fields:
        out.append(f'opaque="{fields["opaque"]}"')
    return "Digest " + ", ".join(out)


def _md5(text: str) -> str:
    return hashlib.md5(text.encode(), usedforsecurity=False).hexdigest()


# ---- SDP and H.264 SPS -------------------------------------------------------


def parse_sdp(sdp: str) -> ProbeResult:
    codec = audio = None
    width = height = None
    fps = None
    section = None
    payloads: dict[str, str] = {}
    sps: bytes | None = None
    for line in sdp.splitlines():
        line = line.strip()
        if line.startswith("m="):
            section = line[2:].split(" ", 1)[0]
            continue
        if not line.startswith("a="):
            continue
        attr = line[2:]
        if attr.startswith("rtpmap:"):
            pt, _, enc = attr[7:].partition(" ")
            name = enc.split("/", 1)[0].upper()
            if section == "video":
                payloads[pt] = name
                codec = codec or name
            elif section == "audio" and audio is None:
                audio = enc
        elif section == "video" and attr.startswith("fmtp:") and "sprop-parameter-sets=" in attr:
            sets = attr.split("sprop-parameter-sets=", 1)[1].split(";", 1)[0]
            try:
                sps = base64.b64decode(sets.split(",", 1)[0] + "==")
            except ValueError:
                sps = None
        elif section == "video" and attr.startswith("framerate:"):
            try:
                fps = float(attr[10:])
            except ValueError:
                pass
        elif section == "video" and attr.startswith("x-dimensions:"):
            dims = re.match(r"\s*(\d+)\s*,\s*(\d+)", attr[13:])
            if dims:
                width, height = int(dims.group(1)), int(dims.group(2))
    if sps and (codec in (None, "H264")):
        try:
            width, height = h264_sps_size(sps)
        except (IndexError, ValueError):
            pass
    return ProbeResult(codec, width, height, fps, audio)


class _Bits:
    def __init__(self, data: bytes) -> None:
        # Drop emulation-prevention bytes (00 00 03 -> 00 00).
        self.data = re.sub(b"\x00\x00\x03", b"\x00\x00", data)
        self.pos = 0

    def bit(self) -> int:
        byte = self.data[self.pos >> 3]
        value = (byte >> (7 - (self.pos & 7))) & 1
        self.pos += 1
        return value

    def bits(self, n: int) -> int:
        value = 0
        for _ in range(n):
            value = (value << 1) | self.bit()
        return value

    def ue(self) -> int:
        zeros = 0
        while self.bit() == 0:
            zeros += 1
            if zeros > 31:
                raise ValueError("bad exp-Golomb")
        return (1 << zeros) - 1 + self.bits(zeros)

    def se(self) -> int:
        value = self.ue()
        return (value + 1) // 2 if value & 1 else -(value // 2)


def h264_sps_size(nal: bytes) -> tuple[int, int]:
    """Width and height in pixels from an H.264 SPS NAL unit."""
    if nal[:4] == b"\x00\x00\x00\x01":
        nal = nal[4:]
    elif nal[:3] == b"\x00\x00\x01":
        nal = nal[3:]
    if not nal or nal[0] & 0x1F != 7:
        raise ValueError("not an SPS")
    r = _Bits(nal[1:])
    profile = r.bits(8)
    r.bits(16)  # constraint flags, level
    r.ue()  # seq_parameter_set_id
    chroma = 1
    separate_planes = 0
    if profile in (100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134, 135):
        chroma = r.ue()
        if chroma == 3:
            separate_planes = r.bit()
        r.ue()
        r.ue()  # bit depths
        r.bit()  # qpprime_y_zero_transform_bypass
        if r.bit():  # seq_scaling_matrix_present
            for i in range(8 if chroma != 3 else 12):
                if r.bit():
                    size = 16 if i < 6 else 64
                    last = nxt = 8
                    for _ in range(size):
                        if nxt:
                            nxt = (last + r.se() + 256) % 256
                        last = nxt or last
    r.ue()  # log2_max_frame_num
    poc_type = r.ue()
    if poc_type == 0:
        r.ue()
    elif poc_type == 1:
        r.bit()
        r.se()
        r.se()
        for _ in range(r.ue()):
            r.se()
    r.ue()  # max_num_ref_frames
    r.bit()  # gaps_in_frame_num_allowed
    mbs_w = r.ue() + 1
    map_h = r.ue() + 1
    frame_mbs_only = r.bit()
    if not frame_mbs_only:
        r.bit()
    r.bit()  # direct_8x8_inference
    width = mbs_w * 16
    height = (2 - frame_mbs_only) * map_h * 16
    if r.bit():  # frame_cropping
        left, right, top, bottom = r.ue(), r.ue(), r.ue(), r.ue()
        if chroma == 0 or separate_planes:
            cx, cy = 1, 2 - frame_mbs_only
        else:
            cx = 2 if chroma in (1, 2) else 1
            cy = (2 if chroma == 1 else 1) * (2 - frame_mbs_only)
        width -= (left + right) * cx
        height -= (top + bottom) * cy
    return width, height
