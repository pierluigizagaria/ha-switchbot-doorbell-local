"""Unit tests for the pure protocol modules."""

from __future__ import annotations

import asyncio
import random
import struct

import pytest

from protocol import appmsg, bridge, g711, handshake
from protocol.appmsg import Module, MsgType
from protocol.blekey import bind_lock_steps, parse_tlv
from protocol.client import RepeaterClient, mac_id
from protocol.kcp import CMD_ACK, CMD_PUSH, HEADER, KcpSession
from protocol.rtsp import RtspServer, h264_payloads, split_annexb


# -- app messages -----------------------------------------------------------


def test_heartbeat_layout():
    msg = appmsg.heartbeat(7)
    assert len(msg) == 56
    assert msg[:4] == bytes.fromhex("cdab0300")
    assert msg[52:] == appmsg.MAGIC_TAIL
    assert struct.unpack_from("<I", msg, 8)[0] == 7


def test_talk_button_message_matches_capture():
    payload = {"timestamp": 1, "type": "lvglButtonTalk", "onOff": 1, "id": 1, "talkingVolume": 5, "pidName": "lvgl"}
    raw = appmsg.module_message(appmsg.MEDIA_TALK_BUTTON, Module.MEDIA, payload, 123)
    msg = appmsg.parse(raw)
    assert msg.type == MsgType.MODULE and raw[10] == 2
    assert struct.unpack_from("<I", raw, 16)[0] == len(msg.body)
    assert struct.unpack_from("<4I", msg.body) == (0x1A, 1, 2, 1)
    assert msg.body.endswith(b"\x00")
    parsed = appmsg.parse_module(msg)
    assert parsed.data == payload and parsed.topic is None


def test_parse_topic_message():
    body = struct.pack("<4I", 0, 2, 8, 1) + b'main/displayParams={"dingdong":1,"batLevel":90}'
    msg = appmsg.parse(appmsg.build(MsgType.MODULE, body, byte10=2))
    m = appmsg.parse_module(msg)
    assert m.topic == "main/displayParams"
    assert m.data == {"dingdong": 1, "batLevel": 90}


def test_audio_message():
    raw = appmsg.audio_pcm16(b"\x01\x00" * 320, 5)
    msg = appmsg.parse(raw)
    assert msg.type == MsgType.AUDIO and msg.codec == appmsg.CODEC_PCM16 and len(msg.body) == 640


def test_mac_id():
    assert mac_id(bytes.fromhex("0248410000ab")) == 0x00AB


def test_stream_start_waits_for_first_frame_after_idle(monkeypatch):
    from types import SimpleNamespace

    now = 100.0
    monkeypatch.setattr(bridge, "time", SimpleNamespace(monotonic=lambda: now))
    hub = bridge.DoorbellBridge("localhost", bytes.fromhex("020000000001"), None)
    start = appmsg.ModuleMessage(0, 1, "media/stream", {"type": "pushplay"}, "")
    hub.client._handle_module(start)
    assert hub._video_deadline == now + bridge.STREAM_GONE
    hub.client.stream_ended()
    assert hub._video_deadline is None
    now += 60
    hub.client._handle_module(start)
    deadline = now + bridge.STREAM_GONE
    assert hub._video_deadline == deadline
    now += 0.5
    hub.client._handle_module(start)
    assert hub._video_deadline == deadline
    hub._video(SimpleNamespace(body=b"\x65\x00"))
    assert hub._video_deadline == now + bridge.STREAM_GONE


def test_disconnect_clears_transient_call_state():
    client = RepeaterClient("localhost", bytes.fromhex("020000000001"), None)
    client._set_connected(True)
    state = client.state
    state.streaming = state.ringing = state.human = state.motion = True
    state.talk_owner = 2
    assert not client.may_request_talk()
    client._set_connected(False)
    assert not any((state.streaming, state.ringing, state.human, state.motion, state.talk_owner))



def test_screen_lock_state_message():
    """Same layout the monitor's Main uses for its screen, routed to the LVGL module."""
    msg = appmsg.parse(appmsg.screen_lock_state(appmsg.SCREEN_LOCK_LOCKED, 7))
    m = appmsg.parse_module(msg)
    assert msg.type == MsgType.MODULE and m.module == Module.LVGL and m.msg_id == 0
    assert struct.unpack_from("<4I", msg.body, 0)[2] == 4
    assert m.topic == "main/hubLockState" and m.data == {"lockState": 3}
    assert msg.body.endswith(b"\x00")


class _FakeKcp:
    def __init__(self):
        self.sent = []

    def send(self, data):
        self.sent.append(appmsg.parse_module(appmsg.parse(data)))


def _client_with_data_channel(**kw):
    from types import SimpleNamespace

    client = RepeaterClient("localhost", bytes.fromhex("020000000001"), None, **kw)
    kcp = _FakeKcp()
    client._channels[2] = SimpleNamespace(kcp=kcp)
    client._set_connected(True)
    return client, kcp


def test_unlock_key_press_reported_and_lock_held(monkeypatch):
    presses = []
    client, kcp = _client_with_data_channel(on_unlock_key=lambda: presses.append(1), hold_lock_ok=True)
    abnormal = appmsg.ModuleMessage(0, 2, "main/hubLockState", {"lockState": 2}, "")
    client._handle_module(abnormal)
    assert presses == [1]
    assert [m.data for m in kcp.sent] == [{"lockState": 3}]
    # The chip may report twice for one press: one event only.
    client._handle_module(abnormal)
    assert presses == [1]
    # A later press is a new event.
    client._last_unlock_key -= 20
    client._handle_module(abnormal)
    assert presses == [1, 1]
    # Our own "locked" coming back does not trigger anything.
    client._handle_module(appmsg.ModuleMessage(0, 2, "main/hubLockState", {"lockState": 3}, ""))
    assert presses == [1, 1] and len(kcp.sent) == 3


def test_abnormal_report_is_no_press_when_posing_as_the_lock():
    presses = []
    client, kcp = _client_with_data_channel(on_unlock_key=lambda: presses.append(1), hold_lock_ok=True)
    client.abnormal_is_press = False
    client._handle_module(appmsg.ModuleMessage(0, 2, "main/hubLockState", {"lockState": 2}, ""))
    assert presses == []
    assert [m.data for m in kcp.sent] == [{"lockState": 3}]


def test_unlock_key_disabled_leaves_lock_state_alone():
    presses = []
    client, kcp = _client_with_data_channel(on_unlock_key=lambda: presses.append(1))
    client._handle_module(appmsg.ModuleMessage(0, 2, "main/hubLockState", {"lockState": 2}, ""))
    assert presses == [] and kcp.sent == []
    assert client.state.lock_state == 2


# -- KCP --------------------------------------------------------------------


def _pair(drop=0.0, seed=1):
    rnd = random.Random(seed)
    a_out, b_out = [], []
    a = KcpSession(0x01020304, a_out.append, mtu=200)
    b = KcpSession(0x01020304, b_out.append, mtu=200)
    return a, b, a_out, b_out, rnd, drop


def _pump(src_out, dst, rnd, drop):
    got = []
    while src_out:
        d = src_out.pop(0)
        if rnd.random() >= drop:
            got += dst.input(d)
    return got


def test_kcp_fragmentation_and_order():
    a, b, a_out, b_out, rnd, drop = _pair()
    msgs = [bytes([i]) * (i * 97 + 3) for i in range(1, 12)]
    for m in msgs:
        a.send(m)
    assert _pump(a_out, b, rnd, drop) == msgs
    _pump(b_out, a, rnd, drop)
    assert a.unacked == 0


def test_kcp_retransmission_with_loss():
    a, b, a_out, b_out, rnd, drop = _pair(drop=0.3, seed=4)
    msgs = [bytes([i]) * 500 for i in range(20)]
    for m in msgs:
        a.send(m)
    got, now = [], 0.0
    for _ in range(200):
        got += _pump(a_out, b, rnd, drop)
        _pump(b_out, a, rnd, drop)
        now += 0.05
        a.update(now=1e9 + now)  # far future: everything overdue
        if a.unacked == 0:
            break
    got += _pump(a_out, b, rnd, 0)
    assert got == msgs


def test_kcp_ack_format():
    out = []
    s = KcpSession(5, out.append)
    seg = HEADER.pack(5, CMD_PUSH, 0, 128, 42, 0, 0, 3) + b"abc"
    assert s.input(seg) == [b"abc"]
    conv, cmd, frg, wnd, ts, sn, una, length = HEADER.unpack_from(out[0])
    assert (conv, cmd, ts, sn, una, length) == (5, CMD_ACK, 42, 0, 1, 0)


def test_kcp_ignores_other_conv():
    s = KcpSession(5, [].append)
    assert s.input(HEADER.pack(6, CMD_PUSH, 0, 128, 0, 0, 0, 1) + b"x") == []


# -- handshake --------------------------------------------------------------


def test_handshake_crypto_roundtrip():
    key, iv = b"k" * 16, handshake.random_iv()
    ct = handshake.encrypt(key, iv, b"client hello")
    assert len(ct) == 16 and handshake.decrypt(key, iv, ct) == b"client hello"


def test_handshake_frame_layout():
    iv = b"A" * 16
    f = handshake.build_frame(0, b"x" * 16, bytes(range(6)), iv)
    assert handshake.parse_header(f[:48]) == (0xAF55, 0, 16)
    assert f[16:32] == iv and f[32:38] == bytes(range(6)) and len(f) == 64


@pytest.mark.asyncio
async def test_handshake_against_fake_master():
    key = "0123456789abcdef"

    async def master(reader, writer):
        head = await reader.readexactly(48)
        _, _, length = handshake.parse_header(head)
        iv = head[16:32]
        body = await reader.readexactly(length)
        assert handshake.decrypt(key.encode(), iv, body) == b"client hello"
        writer.write(handshake.build_frame(1, handshake.encrypt(key.encode(), iv, b"server hello"), b"\0" * 6, None))
        await writer.drain()
        head = await reader.readexactly(48)
        assert handshake.parse_header(head)[1] == 2
        await reader.readexactly(handshake.parse_header(head)[2])
        writer.close()

    server = await asyncio.start_server(master, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    await handshake.handshake("127.0.0.1", key, b"\x02" * 6, port=port)
    with pytest.raises(handshake.WrongKeyError):
        await handshake.handshake("127.0.0.1", "fedcba9876543210", b"\x02" * 6, port=port)
    server.close()


# -- BLE TLV ----------------------------------------------------------------


def test_parse_tlv():
    buf = bytes([0, 3]) + b"abc" + bytes([2, 2]) + b"ip" + bytes([3, 1]) + b"k"
    assert parse_tlv(buf) == {0: b"abc", 2: b"ip", 3: b"k"}


# -- G.711 ------------------------------------------------------------------


def test_ulaw_roundtrip_error_small():
    samples = [0, 100, -100, 1000, -1000, 8000, -8000, 32000, -32000]
    pcm = struct.pack("<%dh" % len(samples), *samples)
    back = struct.unpack("<%dh" % len(samples), g711.ulaw_to_pcm16(g711.pcm16_to_ulaw(pcm)))
    for a, b in zip(samples, back):
        assert abs(a - b) <= max(16, abs(a) // 16)


def test_resample_lengths():
    pcm16k = b"\x10\x00" * 320
    pcm8k = g711.downsample_16k_to_8k(pcm16k)
    assert len(pcm8k) == 320
    up, last = g711.upsample_8k_to_16k(pcm8k)
    assert len(up) == 640 and last == 16


# -- RTSP -------------------------------------------------------------------


def test_split_annexb_and_fua():
    sps, pps, idr = b"\x67\x42\x00\x1e", b"\x68\xce", b"\x65" + bytes(3000)
    au = b"\x00\x00\x00\x01" + sps + b"\x00\x00\x00\x01" + pps + b"\x00\x00\x01" + idr
    assert split_annexb(au) == [sps, pps, idr]
    payloads = h264_payloads([idr], mtu=1000)
    assert payloads[0][0] & 0x1F == 28 and payloads[0][1] & 0x80
    assert payloads[-1][1] & 0x40
    assert b"".join(p[2:] for p in payloads) == idr[1:]


@pytest.mark.asyncio
async def test_rtsp_backchannel_flow():
    received = []
    srv = RtspServer("127.0.0.1", 0, "door", on_backchannel=received.append)
    await srv.start()
    reader, writer = await asyncio.open_connection("127.0.0.1", srv.port)

    async def req(text):
        writer.write(text.encode())
        await writer.drain()
        head = await reader.readuntil(b"\r\n\r\n")
        m = [l for l in head.decode().split("\r\n") if l.lower().startswith("content-length")]
        body = await reader.readexactly(int(m[0].split(":")[1])) if m else b""
        return head.decode(), body.decode()

    url = f"rtsp://127.0.0.1:{srv.port}/door"
    head, sdp = await req(f"DESCRIBE {url} RTSP/1.0\r\nCSeq: 1\r\nRequire: www.onvif.org/ver20/backchannel\r\n\r\n")
    assert "200 OK" in head and "trackID=2" in sdp and "a=sendonly" in sdp
    for i, ch in ((0, 0), (1, 2), (2, 4)):
        head, _ = await req(f"SETUP {url}/trackID={i} RTSP/1.0\r\nCSeq: {i + 2}\r\nTransport: RTP/AVP/TCP;unicast;interleaved={ch}-{ch + 1}\r\n\r\n")
        assert "200 OK" in head
    head, _ = await req(f"PLAY {url} RTSP/1.0\r\nCSeq: 9\r\n\r\n")
    assert "200 OK" in head
    rtp = struct.pack("!BBHII", 0x80, 0, 1, 0, 1) + b"\xff" * 160
    writer.write(b"$" + bytes([4]) + struct.pack("!H", len(rtp)) + rtp)
    await writer.drain()
    srv.push_video(b"\x00\x00\x00\x01\x67\x42\x00\x1e\x00\x00\x00\x01\x68\xce\x00\x00\x00\x01\x65" + b"\x11" * 50)
    frame = await asyncio.wait_for(reader.readexactly(4), 2)
    assert frame[0:2] == b"$\x00"
    await asyncio.sleep(0.05)
    assert received == [b"\xff" * 160]
    writer.close()
    await srv.stop()


def test_bind_lock_steps_match_app_capture():
    key = bytes(range(16))
    steps = bind_lock_steps(0x15, bytes.fromhex("b0e9fe000001"), key)
    assert [s.hex() for s in steps] == [
        "0f20031565",
        "0f20041500" + key[:8].hex(),
        "0f20041501" + key[8:].hex(),
        "0f6e01010315b0e9fe000001",
    ]



def test_video_timestamps_follow_the_sender_clock(monkeypatch):
    """Bursty Wi-Fi arrival must not reach the player: RTP follows capture time."""
    from protocol import rtsp as rtsp_mod

    clock = [100.0]
    monkeypatch.setattr(rtsp_mod.time, "monotonic", lambda: clock[0])
    track = rtsp_mod._Track(96, 90000)

    # Frames captured every 80 ms; the first arrives late, then a burst.
    arrivals = [0.0, 0.70, 0.71, 0.72, 0.73, 0.80, 0.90, 0.95, 1.05]
    stamps = []
    for i, at in enumerate(arrivals):
        clock[0] = 100.0 + at
        stamps.append(track.video_ts(500_000 + i * 80_000))
    assert [b - a for a, b in zip(stamps, stamps[1:])] == [7200] * (len(stamps) - 1)

    # The sender's clock restarts: start again from our clock, still moving forward.
    clock[0] = 100.0 + 3.0
    restarted = track.video_ts(10_000)
    assert restarted == int(3.0 * 90000)
    clock[0] = 100.0 + 3.1
    assert track.video_ts(90_000) - restarted == 7200

    # Without a capture time the arrival clock is used.
    clock[0] = 100.0 + 4.0
    assert track.video_ts(None) == int(4.0 * 90000)


def test_video_timestamps_resync_when_the_sender_drifts(monkeypatch):
    from protocol import rtsp as rtsp_mod

    clock = [0.0]
    monkeypatch.setattr(rtsp_mod.time, "monotonic", lambda: clock[0])
    track = rtsp_mod._Track(96, 90000)
    track.video_ts(0)
    # Capture time runs one second per frame while only 0.1 s pass here.
    for i in range(1, 4):
        clock[0] = i * 0.1
        ts = track.video_ts(i * 1_000_000)
    assert abs(ts - int(clock[0] * 90000)) <= 2 * 90000
