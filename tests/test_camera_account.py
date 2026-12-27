"""Camera Account: URL handling, RTSP login and stream description parsing."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import re

import pytest

from protocol import camera_account as ca


# -- a tiny H.264 SPS writer, to test the parser against known sizes ---------


class _Writer:
    def __init__(self) -> None:
        self.bits: list[int] = []

    def u(self, n: int, value: int) -> None:
        self.bits += [(value >> (n - 1 - i)) & 1 for i in range(n)]

    def ue(self, value: int) -> None:
        value += 1
        n = value.bit_length()
        self.bits += [0] * (n - 1)
        self.u(n, value)

    def done(self) -> bytes:
        self.bits.append(1)  # rbsp stop bit
        while len(self.bits) % 8:
            self.bits.append(0)
        out = bytes(int("".join(map(str, self.bits[i:i + 8])), 2) for i in range(0, len(self.bits), 8))
        # Add emulation prevention like an encoder would.
        return re.sub(b"\x00\x00([\x00-\x03])", b"\x00\x00\x03\\1", out)


def make_sps(width: int, height: int, profile: int = 77) -> bytes:
    w = _Writer()
    w.u(8, profile)
    w.u(8, 0)
    w.u(8, 40)  # level 4.0
    w.ue(0)  # sps id
    if profile == 100:
        w.ue(1)  # chroma 4:2:0
        w.ue(0)
        w.ue(0)
        w.u(1, 0)
        w.u(1, 0)  # no scaling matrix
    w.ue(4)  # log2_max_frame_num - 4
    w.ue(0)  # poc type 0
    w.ue(4)
    w.ue(1)  # ref frames
    w.u(1, 0)
    mbs_w, mbs_h = -(-width // 16), -(-height // 16)
    w.ue(mbs_w - 1)
    w.ue(mbs_h - 1)
    w.u(1, 1)  # frame_mbs_only
    w.u(1, 1)  # direct_8x8
    crop_r, crop_b = (mbs_w * 16 - width) // 2, (mbs_h * 16 - height) // 2
    if crop_r or crop_b:
        w.u(1, 1)
        for v in (0, crop_r, 0, crop_b):
            w.ue(v)
    else:
        w.u(1, 0)
    w.u(1, 0)  # no VUI
    return b"\x67" + w.done()


@pytest.mark.parametrize(
    ("size", "profile"),
    [((640, 360), 77), ((1920, 1080), 77), ((2560, 1440), 100), ((2304, 1296), 100), ((1280, 720), 66)],
)
def test_sps_size(size, profile):
    assert ca.h264_sps_size(make_sps(*size, profile=profile)) == size


def test_sps_rejects_other_nal_units():
    with pytest.raises(ValueError):
        ca.h264_sps_size(b"\x68\xee\x3c\x80")


def sdp_for(width: int, height: int) -> str:
    sps = base64.b64encode(make_sps(width, height)).decode()
    return (
        "v=0\r\no=- 0 0 IN IP4 0.0.0.0\r\ns=live\r\nt=0 0\r\n"
        "m=video 0 RTP/AVP 96\r\na=rtpmap:96 H264/90000\r\n"
        f"a=fmtp:96 packetization-mode=1;profile-level-id=4d0028;sprop-parameter-sets={sps},aO48gA==\r\n"
        "a=framerate:15\r\na=control:track0\r\n"
        "m=audio 0 RTP/AVP 97\r\na=rtpmap:97 MPEG4-GENERIC/16000/1\r\na=control:track1\r\n"
    )


def test_sdp_parse():
    info = ca.parse_sdp(sdp_for(2560, 1440))
    assert info.as_dict() == {
        "codec": "H264", "resolution": "2560x1440", "fps": 15.0, "audio": "MPEG4-GENERIC/16000/1"
    }


def test_sdp_without_sprop_keeps_codec():
    info = ca.parse_sdp("m=video 0 RTP/AVP 96\r\na=rtpmap:96 H265/90000\r\n")
    assert info.codec == "H265" and info.width is None and info.as_dict()["resolution"] is None


# -- URLs -----------------------------------------------------------------


def test_url_login_is_taken_out_of_the_url():
    s = ca.parse_stream_url("rtsp://admin:p%40ss@192.168.1.7:554/ABC/live1")
    assert s.url == "rtsp://192.168.1.7:554/ABC/live1"
    assert (s.username, s.password) == ("admin", "p@ss")
    assert s.host == "192.168.1.7"
    assert s.with_login() == "rtsp://admin:p%40ss@192.168.1.7:554/ABC/live1"


def test_url_fields_win_over_the_url():
    s = ca.parse_stream_url("rtsp://old:old@cam/x", "new", "secret")
    assert (s.username, s.password) == ("new", "secret")
    assert "old" not in s.url


@pytest.mark.parametrize("bad", ["http://cam/x", "cam/x", "rtsp://", "rtsp://cam:99999/x", "rtsp://cam/a b"])
def test_bad_urls(bad):
    with pytest.raises(ca.InvalidUrl):
        ca.parse_stream_url(bad)


def test_repr_does_not_matter_but_password_never_in_url():
    s = ca.parse_stream_url("rtsp://cam/x", "u", "hunter2")
    assert "hunter2" not in s.url


# -- a fake RTSP server ------------------------------------------------------


class FakeRtsp:
    def __init__(self, auth: str = "digest", password: str = "secret", status: int = 200, qop: bool = True,
                 sizes: dict[str, tuple[int, int]] | None = None):
        self.auth, self.password, self.status, self.qop = auth, password, status, qop
        # Path -> size; a path not listed answers 404. None: every path is 2560x1440.
        self.sizes = sizes
        self.requests: list[str] = []
        self.server = None

    async def __aenter__(self):
        self.server = await asyncio.start_server(self.handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc):
        self.server.close()
        await self.server.wait_closed()

    def url(self, path: str = "/DEV/live1") -> str:
        return f"rtsp://127.0.0.1:{self.port}{path}"

    def _authorized(self, headers: dict[str, str], uri: str) -> bool:
        value = headers.get("authorization", "")
        if self.auth == "none":
            return True
        if self.auth == "basic":
            return value == "Basic " + base64.b64encode(f"admin:{self.password}".encode()).decode()
        fields = dict(re.findall(r'(\w+)="?([^",]*)"?', value.partition(" ")[2]))
        if not value.startswith("Digest ") or fields.get("username") != "admin":
            return False
        ha1 = hashlib.md5(f"admin:IPC:{self.password}".encode()).hexdigest()
        ha2 = hashlib.md5(f"DESCRIBE:{uri}".encode()).hexdigest()
        if self.qop:
            want = f"{ha1}:n123:{fields.get('nc')}:{fields.get('cnonce')}:auth:{ha2}"
        else:
            want = f"{ha1}:n123:{ha2}"
        return fields.get("response") == hashlib.md5(want.encode()).hexdigest()

    async def handle(self, reader, writer):
        try:
            while True:
                head = (await reader.readuntil(b"\r\n\r\n")).decode()
                self.requests.append(head)
                line, *rest = head.split("\r\n")
                uri = line.split(" ")[1]
                headers = {k.strip().lower(): v.strip() for k, _, v in (h.partition(":") for h in rest if h)}
                cseq = headers.get("cseq", "0")
                if not self._authorized(headers, uri):
                    challenge = (
                        'Basic realm="IPC"' if self.auth == "basic"
                        else 'Digest realm="IPC", nonce="n123"' + (', qop="auth"' if self.qop else "")
                    )
                    writer.write(f"RTSP/1.0 401 Unauthorized\r\nCSeq: {cseq}\r\n"
                                 f"WWW-Authenticate: {challenge}\r\n\r\n".encode())
                elif self.status != 200 or (self.sizes is not None and uri.rsplit("/", 1)[1] not in self.sizes):
                    writer.write(f"RTSP/1.0 {self.status if self.status != 200 else 404} Error\r\nCSeq: {cseq}\r\n\r\n".encode())
                else:
                    size = (2560, 1440) if self.sizes is None else self.sizes[uri.rsplit("/", 1)[1]]
                    body = sdp_for(*size).encode()
                    writer.write(f"RTSP/1.0 200 OK\r\nCSeq: {cseq}\r\nContent-Type: application/sdp\r\n"
                                 f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()


@pytest.mark.parametrize(("auth", "qop"), [("digest", True), ("digest", False), ("basic", False), ("none", False)])
def test_probe_logs_in_and_reads_the_resolution(auth, qop):
    async def run():
        async with FakeRtsp(auth=auth, qop=qop) as srv:
            stream, info = await ca.check(srv.url(), "admin", "secret", timeout=5)
            assert info.as_dict()["resolution"] == "2560x1440"
            assert stream.url == srv.url()
            # The password never goes over the wire in clear with Digest.
            if auth == "digest":
                assert all("secret" not in r for r in srv.requests)
    asyncio.run(run())


def test_wrong_password_is_invalid_auth():
    async def run():
        async with FakeRtsp() as srv:
            with pytest.raises(ca.InvalidAuth):
                await ca.check(srv.url(), "admin", "wrong", timeout=5)
    asyncio.run(run())


def test_missing_login_is_invalid_auth():
    async def run():
        async with FakeRtsp() as srv:
            with pytest.raises(ca.InvalidAuth):
                await ca.check(srv.url(), timeout=5)
    asyncio.run(run())


def test_blank_password_keeps_the_saved_one():
    async def run():
        async with FakeRtsp() as srv:
            stream, _ = await ca.check(srv.url(), "admin", "", saved_password="secret", timeout=5)
            assert stream.password == "secret"
    asyncio.run(run())


def test_server_error_is_cannot_connect():
    async def run():
        async with FakeRtsp(status=404) as srv:
            with pytest.raises(ca.CannotConnect):
                await ca.check(srv.url(), "admin", "secret", timeout=5)
    asyncio.run(run())


def test_closed_port_is_cannot_connect():
    async def run():
        server = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        server.close()
        await server.wait_closed()
        with pytest.raises(ca.CannotConnect):
            await ca.check(f"rtsp://127.0.0.1:{port}/x", "admin", "secret", timeout=5)
    asyncio.run(run())


def test_silent_server_times_out():
    async def run():
        async def hang(reader, writer):
            await asyncio.sleep(10)
        server = await asyncio.start_server(hang, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            with pytest.raises(ca.CannotConnect):
                await ca.check(f"rtsp://127.0.0.1:{port}/x", "admin", "secret", timeout=0.5)
        finally:
            server.close()
    asyncio.run(run())


# -- several streams ---------------------------------------------------------


def test_candidates_are_siblings_of_a_live_path():
    s = ca.parse_stream_url("rtsp://cam:554/B0E9FE8E168C/live1", "u", "p")
    assert [c.url for c in ca.candidate_streams(s)] == [
        "rtsp://cam:554/B0E9FE8E168C/live1", "rtsp://cam:554/B0E9FE8E168C/live0", "rtsp://cam:554/B0E9FE8E168C/live2",
    ]
    assert all(c.password == "p" for c in ca.candidate_streams(s))


def test_no_candidates_for_other_paths():
    s = ca.parse_stream_url("rtsp://cam/stream", "u", "p")
    assert ca.candidate_streams(s) == [s]


def test_discover_lists_each_distinct_stream():
    async def run():
        async with FakeRtsp(sizes={"live1": (2560, 1440), "live2": (640, 360)}) as srv:
            found = await ca.discover(srv.url("/MAC/live1"), "admin", "secret", timeout=5)
            assert [(ca.stream_name(s), i.as_dict()["resolution"]) for s, i in found] == [
                ("live1", "2560x1440"), ("live2", "640x360"),
            ]
            best, info = ca.best_stream(found)
            assert ca.stream_name(best) == "live1"
            assert ca.stream_label(best, info) == "live1 · 2560×1440 · H264 · 15 fps"
    asyncio.run(run())


def test_discover_drops_duplicates_of_the_same_stream():
    async def run():
        async with FakeRtsp() as srv:  # answers every path with the same stream
            found = await ca.discover(srv.url("/MAC/live1"), "admin", "secret", timeout=5)
            assert len(found) == 1
    asyncio.run(run())


def test_discover_needs_the_given_stream_to_answer():
    async def run():
        async with FakeRtsp(sizes={"live0": (2560, 1440)}) as srv:
            with pytest.raises(ca.CannotConnect):
                await ca.discover(srv.url("/MAC/live1"), "admin", "secret", timeout=5)
    asyncio.run(run())


def test_discover_wrong_password_stops_early():
    async def run():
        async with FakeRtsp() as srv:
            with pytest.raises(ca.InvalidAuth):
                await ca.discover(srv.url("/MAC/live1"), "admin", "nope", timeout=5)
            assert len(srv.requests) == 2  # no guessing on the other paths
    asyncio.run(run())


def test_client_reads_the_size_of_received_keyframes():
    from protocol.client import RepeaterClient

    client = RepeaterClient.__new__(RepeaterClient)
    client.video_size = None
    client.video_header_size = None
    frame = b"\x00\x00\x00\x01" + make_sps(2304, 1296, profile=100) + b"\x00\x00\x00\x01\x68\xee\x3c\x80\x00\x00\x01\x65\x88"
    client._read_video_size(frame)
    assert client.video_size == (2304, 1296)
    client._read_video_size(b"\x00\x00\x01\x41\x9a")  # no SPS: keep the last size
    assert client.video_size == (2304, 1296)


def test_account_url_is_built_from_the_monitor_and_the_doorbell():
    assert ca.account_url("192.168.1.20", "B0E9FE000001") == "rtsp://192.168.1.20:554/B0E9FE000001/live1"
    assert ca.account_url("fe80::1", "B0E9FE000001", "live0") == "rtsp://[fe80::1]:554/B0E9FE000001/live0"


def test_discover_account_lists_the_qualities_under_the_doorbell_path():
    async def run():
        async with FakeRtsp(sizes={"live0": (2304, 1296), "live1": (640, 360)}) as srv:
            found = await ca.discover_account("127.0.0.1", "DEV", "admin", "secret", timeout=5, port=srv.port)
            assert [(ca.stream_name(s), i.as_dict()["resolution"]) for s, i in found] == [
                ("live0", "2304x1296"), ("live1", "640x360"),
            ]
            assert all("/DEV/" in s.url and s.password == "secret" for s, _ in found)
    asyncio.run(run())


def test_discover_account_wrong_password_and_no_stream():
    async def run():
        async with FakeRtsp() as srv:
            with pytest.raises(ca.InvalidAuth):
                await ca.discover_account("127.0.0.1", "DEV", "admin", "nope", timeout=5, port=srv.port)
        async with FakeRtsp(sizes={}) as srv:
            with pytest.raises(ca.CannotConnect):
                await ca.discover_account("127.0.0.1", "DEV", "admin", "secret", timeout=5, port=srv.port)
    asyncio.run(run())
