"""The HD path: reading the monitor's RTSP video and switching between HD and SD."""

import asyncio
import base64
import struct
from types import SimpleNamespace
from unittest.mock import Mock

from protocol import bridge
from protocol.camera_account import StreamUrl
from protocol.rtsp_pull import H264Depacketizer, RtspPuller, video_control

SPS = bytes.fromhex("6742c01e95a0280f68")
PPS = bytes.fromhex("68ce3c80")
IDR = bytes([0x65]) + bytes(range(200)) * 10
P = bytes([0x41]) + b"\x01" * 50


_SEQ = [0]


def rtp(payload: bytes, ts: int, marker: bool, seq: int | None = None) -> bytes:
    if seq is None:
        _SEQ[0] = (_SEQ[0] + 1) & 0xFFFF
        seq = _SEQ[0]
    return struct.pack("!BBHII", 0x80, (0x80 if marker else 0) | 96, seq, ts, 1234) + payload


def fu_a(nal: bytes, size: int = 300) -> list[bytes]:
    body, out = nal[1:], []
    for pos in range(0, len(body), size):
        start, end = pos == 0, pos + size >= len(body)
        header = (0x80 if start else 0) | (0x40 if end else 0) | (nal[0] & 0x1F)
        out.append(bytes([(nal[0] & 0xE0) | 28, header]) + body[pos : pos + size])
    return out


def annexb(*nals: bytes) -> bytes:
    return b"".join(b"\x00\x00\x00\x01" + n for n in nals)


def test_depacketizer_single_stap_and_fu_a():
    frames = []
    d = H264Depacketizer(lambda data, t: frames.append((data, t)))
    stap = bytes([24]) + struct.pack("!H", len(SPS)) + SPS + struct.pack("!H", len(PPS)) + PPS
    d.packet(rtp(stap, 9000, False))
    parts = fu_a(IDR)
    for i, part in enumerate(parts):
        d.packet(rtp(part, 9000, i == len(parts) - 1))
    d.packet(rtp(P, 12000, True))
    assert frames[0] == (annexb(SPS, PPS, IDR), 100_000)
    assert frames[1] == (annexb(P), 133_333)


def test_depacketizer_flushes_on_a_new_timestamp_without_marker():
    frames = []
    d = H264Depacketizer(lambda data, t: frames.append(data))
    d.packet(rtp(P, 0, False))
    d.packet(rtp(P, 3000, False))
    assert frames == [annexb(P)]


def test_video_control_reads_the_video_section():
    sdp = "v=0\r\na=control:*\r\nm=video 0 RTP/AVP 96\r\na=control:trackID=0\r\nm=audio 0 RTP/AVP 97\r\na=control:trackID=1\r\n"
    assert video_control(sdp) == "trackID=0"


def make_bridge(monkeypatch, with_hd=True):
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(bridge, "time", SimpleNamespace(monotonic=lambda: clock.now))
    hub = bridge.DoorbellBridge("127.0.0.1", bytes.fromhex("020000000001"), None)
    hub.rtsp.push_video = Mock()
    hub.rtsp_hd.push_video = Mock()
    hub.rtsp_hd.sessions = {object()}
    if with_hd:
        hub._hd_puller = Mock(running=True)
    hub._reset_hd_path()
    return hub, clock


def sd(*nals):
    return SimpleNamespace(body=annexb(*nals), timestamp_us=1)


def test_hd_path_sends_nothing_until_the_first_hd_keyframe(monkeypatch):
    hub, clock = make_bridge(monkeypatch)
    hub._video(sd(SPS, PPS, IDR))  # SD never starts the HD path
    hub._hd_frame(annexb(P), 0)  # HD joined mid-GOP
    assert hub.rtsp_hd.push_video.call_count == 0
    hub._hd_frame(annexb(SPS, PPS, IDR), 0)
    hub._hd_frame(annexb(P), 33_000)
    assert hub.hd_live and hub.rtsp_hd.push_video.call_count == 2
    hub._video(sd(SPS, PPS, IDR))  # still no SD on the HD path
    assert hub.rtsp_hd.push_video.call_count == 2
    assert hub.rtsp.push_video.call_count == 2  # the main path always gets SD


def test_hd_gap_resumes_only_from_a_keyframe_and_never_falls_back_to_sd(monkeypatch):
    hub, clock = make_bridge(monkeypatch)
    hub._hd_frame(annexb(SPS, PPS, IDR), 0)
    clock.now += bridge.HD_GONE + 0.5
    hub._video(sd(SPS, PPS, IDR))
    hub._hd_frame(annexb(P), 0)
    assert hub.rtsp_hd.push_video.call_count == 1
    hub._hd_frame(annexb(SPS, PPS, IDR), 0)
    assert hub.rtsp_hd.push_video.call_count == 2


def test_hd_path_serves_sd_for_the_whole_session_if_hd_never_comes(monkeypatch):
    hub, clock = make_bridge(monkeypatch)
    clock.now += bridge.HD_WAIT + 1
    hub._video(sd(P))  # waits for an SD keyframe
    hub._video(sd(SPS, PPS, IDR))
    hub._hd_frame(annexb(SPS, PPS, IDR), 0)  # HD arriving late does not switch
    hub._video(sd(P))
    assert not hub.hd_live and hub.rtsp_hd.push_video.call_count == 2


def test_without_an_hd_source_the_hd_path_serves_sd(monkeypatch):
    hub, _ = make_bridge(monkeypatch, with_hd=False)
    hub._video(sd(SPS, PPS, IDR))
    assert hub.rtsp_hd.push_video.call_count == 1


def test_audio_reaches_both_paths(monkeypatch):
    hub, _ = make_bridge(monkeypatch)
    hub.rtsp.push_audio_ulaw = Mock()
    hub.rtsp_hd.push_audio_ulaw = Mock()
    hub._audio(b"\x00\x00" * 320)
    assert hub.rtsp.push_audio_ulaw.call_count == 1 and hub.rtsp_hd.push_audio_ulaw.call_count == 1


class FakeMonitor:
    """Basic login, one video track, then an SPS/PPS/IDR access unit and a P frame."""

    def __init__(self, silent_plays: int = 0) -> None:
        self.methods: list[str] = []
        self.silent_plays = silent_plays  # PLAYs answered with no video (a stale session)

    async def __aenter__(self):
        self.server = await asyncio.start_server(self.handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc):
        self.server.close()
        await self.server.wait_closed()

    async def handle(self, reader, writer):
        token = base64.b64encode(b"admin:secret").decode()
        try:
            while True:
                head = (await reader.readuntil(b"\r\n\r\n")).decode()
                lines = head.split("\r\n")
                method = lines[0].split(" ")[0]
                headers = {k.strip().lower(): v.strip() for k, _, v in (line.partition(":") for line in lines[1:]) if k}
                cseq = headers.get("cseq", "0")
                if headers.get("authorization") != f"Basic {token}":
                    writer.write(f'RTSP/1.0 401 Unauthorized\r\nCSeq: {cseq}\r\nWWW-Authenticate: Basic realm="x"\r\n\r\n'.encode())
                    continue
                self.methods.append(method)
                if method == "DESCRIBE":
                    body = "v=0\r\nm=video 0 RTP/AVP 96\r\na=rtpmap:96 H264/90000\r\na=control:trackID=0\r\n"
                    writer.write(f"RTSP/1.0 200 OK\r\nCSeq: {cseq}\r\nContent-Length: {len(body)}\r\n\r\n{body}".encode())
                elif method == "SETUP":
                    writer.write(f"RTSP/1.0 200 OK\r\nCSeq: {cseq}\r\nSession: 42;timeout=60\r\nTransport: RTP/AVP/TCP;unicast;interleaved=0-1\r\n\r\n".encode())
                elif method == "PLAY":
                    writer.write(f"RTSP/1.0 200 OK\r\nCSeq: {cseq}\r\nSession: 42\r\n\r\n".encode())
                    if self.silent_plays:
                        self.silent_plays -= 1
                        await writer.drain()
                        continue
                    packets = [rtp(SPS, 0, False), rtp(PPS, 0, False)]
                    parts = fu_a(IDR)
                    packets += [rtp(p, 0, i == len(parts) - 1) for i, p in enumerate(parts)]
                    packets.append(rtp(P, 3000, True))
                    for packet in packets:
                        writer.write(b"$\x00" + struct.pack("!H", len(packet)) + packet)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()


def test_puller_logs_in_and_reads_frames():
    async def run():
        async with FakeMonitor() as monitor:
            frames = []
            got = asyncio.Event()

            def on_frame(data, t):
                frames.append(data)
                if len(frames) == 2:
                    got.set()

            url = f"rtsp://127.0.0.1:{monitor.port}/DEV/live0"
            puller = RtspPuller(StreamUrl(url, "admin", "secret"), on_frame)
            puller.start()
            await asyncio.wait_for(got.wait(), 5)
            await puller.stop()
            assert frames == [annexb(SPS, PPS, IDR), annexb(P)]
            assert monitor.methods[:3] == ["DESCRIBE", "SETUP", "PLAY"]
    asyncio.run(run())


def test_puller_reconnects_a_session_that_sends_nothing(monkeypatch):
    from protocol import rtsp_pull
    monkeypatch.setattr(rtsp_pull, "FIRST_PACKET", 0.3)
    monkeypatch.setattr(rtsp_pull, "RETRY", 0.05)

    async def run():
        async with FakeMonitor(silent_plays=1) as monitor:
            got = asyncio.Event()
            puller = RtspPuller(
                StreamUrl(f"rtsp://127.0.0.1:{monitor.port}/DEV/live0", "admin", "secret"),
                lambda data, t: got.set(),
            )
            puller.start()
            await asyncio.wait_for(got.wait(), 5)
            await asyncio.wait_for(puller.stop(), 5)
            assert monitor.methods.count("PLAY") == 2
            assert "TEARDOWN" in monitor.methods  # the stale session was released
    asyncio.run(run())


def rtp_seq(seq, ts, payload, marker=True):
    return struct.pack("!BBHII", 0x80, 0x80 if marker else 0, seq, ts, 1) + payload


def test_depacketizer_drops_incomplete_fragmented_nals():
    frames, gaps = [], []
    d = H264Depacketizer(lambda au, t: frames.append(au), lambda: gaps.append(1))
    d.packet(rtp_seq(1, 0, SPS, marker=False))
    d.packet(rtp_seq(2, 0, IDR[:100]))
    # an FU-A end without its start
    d.packet(rtp_seq(4, 3000, bytes([0x7C, 0x45]) + IDR[50:90]))
    # an FU-A start that never ends before the next timestamp
    d.packet(rtp_seq(5, 6000, bytes([0x7C, 0x85]) + IDR[1:50], marker=False))
    d.packet(rtp_seq(6, 9000, P))
    # a plain sequence gap with complete NALs is only counted
    d.packet(rtp_seq(9, 12000, P))
    assert gaps == [1, 1]
    assert frames[1:] == [b"\x00\x00\x00\x01" + P] * 2
    assert d.seq_gaps == 2 and d.damaged_units == 2


def test_hd_path_never_forwards_a_corrupt_or_resized_sps(monkeypatch):
    hub, clock = make_bridge(monkeypatch)
    hub._hd_frame(annexb(SPS, PPS, IDR), 0)
    hub._hd_frame(annexb(P), 33_000)
    bad = bytes.fromhex("67") + b"\xff" * 35  # unreadable / absurd size
    hub._hd_frame(annexb(bad, PPS, IDR), 66_000)
    hub._hd_frame(annexb(P), 99_000)  # waits for a good keyframe
    assert hub.rtsp_hd.push_video.call_count == 2
    hub._hd_frame(annexb(SPS, PPS, IDR), 132_000)
    hub._hd_frame(annexb(P), 165_000)
    assert hub.rtsp_hd.push_video.call_count == 4


def test_lost_packet_makes_the_hd_path_wait_for_a_keyframe(monkeypatch):
    hub, clock = make_bridge(monkeypatch)
    hub._hd_frame(annexb(SPS, PPS, IDR), 0)
    hub._hd_damaged()
    hub._hd_frame(annexb(P), 33_000)
    assert hub.rtsp_hd.push_video.call_count == 1
    hub._hd_frame(annexb(SPS, PPS, IDR), 66_000)
    assert hub.rtsp_hd.push_video.call_count == 2


def test_a_ring_prepares_the_hd_stream_and_an_answer_gets_it_at_once(monkeypatch):
    hub, clock = make_bridge(monkeypatch)
    viewers = SimpleNamespace(n=0)
    monkeypatch.setattr(type(hub.rtsp_hd), "viewers", property(lambda self: viewers.n))
    hub.rtsp_hd.sessions = set()
    hub._hd_puller = Mock(running=False)
    later = []
    loop = SimpleNamespace(call_later=lambda delay, fn: later.append((delay, fn)) or Mock())
    monkeypatch.setattr(bridge.asyncio, "get_running_loop", lambda: loop)
    hub._ring()
    hub._hd_puller.start.assert_called_once()
    assert later and later[0][0] == bridge.HD_RING_PREP
    hub._hd_puller.running = True
    hub._hd_frame(annexb(SPS, PPS, IDR), 0)  # 2K arrives before anyone answers
    assert hub.hd_live
    viewers.n = 1
    hub.rtsp_hd.sessions = {object()}
    hub._hd_viewers(True)  # the answer: no reset, frames keep flowing
    hub._hd_frame(annexb(P), 33_000)
    assert hub.hd_live and hub.rtsp_hd.push_video.call_count == 2


def test_a_reconnecting_player_does_not_restart_the_sd_fallback_clock(monkeypatch):
    hub, clock = make_bridge(monkeypatch)
    loop = SimpleNamespace(call_later=lambda delay, fn: Mock())
    monkeypatch.setattr(bridge.asyncio, "get_running_loop", lambda: loop)
    hub._monitor_started = clock.now
    clock.now += bridge.HD_WAIT - 1
    hub._hd_viewers(False)
    hub._hd_viewers(True)  # go2rtc retrying a silent source
    clock.now += 2
    hub._video(sd(SPS, PPS, IDR))
    assert hub.rtsp_hd.push_video.call_count == 1  # SD served, clock not restarted
