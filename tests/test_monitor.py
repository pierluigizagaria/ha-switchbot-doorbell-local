"""Local Monitor requests, view lifetime, talk ownership and battery limits."""

import asyncio
from types import SimpleNamespace
import struct
from unittest.mock import AsyncMock, Mock

import pytest

from protocol import appmsg, bridge, client
from protocol.kcp import KcpSession

MAC = bytes.fromhex("020304050607")


@pytest.fixture
def kit(monkeypatch):
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(bridge, "time", SimpleNamespace(monotonic=lambda: clock.now))
    hub = bridge.DoorbellBridge("127.0.0.1", MAC, AsyncMock(), monitor_timeout=30, on_monitor_warning=Mock())
    hub.client._channels = {1: Mock(), 2: Mock()}
    hub.client._set_connected(True)
    return hub, clock


def sent(hub):
    return [
        appmsg.parse_module(appmsg.parse(call.args[0]))
        for call in hub.client._channels[2].kcp.send.call_args_list
    ]


def test_native_display_message():
    msg = appmsg.parse(appmsg.monitor_view(MAC, True, 12345678))
    assert struct.unpack_from("<4I", msg.body) == (0, 2, 4, 1)
    assert msg.body[16:] == b'slave/keepLive={"timestamp":12345,"countDown":5,"mac":"020304050607"}'
    assert appmsg.parse_module(appmsg.parse(appmsg.monitor_view(MAC, False, 0))).data["countDown"] == 0


def test_monitor_without_talk_expires_and_does_not_loop(kit):
    hub, clock = kit
    hub._viewers_changed(True)
    for dt in (1, 5, 10, 15, 20, 25, 30, 31):
        clock.now = 100 + dt
        hub._tick(clock.now)
    assert not hub.monitoring
    assert [m.data["countDown"] for m in sent(hub)] == [5] * 6 + [0]
    assert hub.client.talk_requests == 0
    hub._on_monitor_warning.assert_called_once()
    hub._backchannel(b"\x91" * 160)
    hub._viewers_changed(False)
    hub._viewers_changed(True)
    assert not hub.monitoring and not hub.client.talk_requested
    hub._viewers_changed(False)
    clock.now += bridge.MONITOR_RETRY_DELAY
    hub._viewers_changed(True)
    assert hub.monitoring
    hub._viewers_changed(False)
    assert not hub.monitoring


def test_muting_releases_talk_without_closing_monitor(kit):
    hub, clock = kit
    hub._viewers_changed(True)
    hub._backchannel(b"\xff" * 160)
    assert not hub.client.talk_requested
    hub._backchannel(b"\x91" * 160)
    assert hub.client.talk_requested and hub.client.audio_sent == 0
    hub.client._handle_module(appmsg.ModuleMessage(27, 1, None, {"talkStatus": hub.client.id}, ""))
    hub._backchannel(b"\x91" * 160)
    assert hub.client.audio_sent == 1
    hub._tick(clock.now + 4)
    assert not hub.client.talk_requested and hub.monitoring
    assert sent(hub)[-1].data["onOff"] == 0
    hub._backchannel(b"\x91" * 160)
    assert hub.client.audio_sent == 1


def test_does_not_take_over_or_hang_up_another_monitor(kit):
    hub, _ = kit
    hub.client.state.talk_owner = 123
    hub._viewers_changed(True)
    hub._backchannel(b"\x91" * 160)
    hub._viewers_changed(False)
    assert all(m.topic == "slave/keepLive" for m in sent(hub))
    assert hub.client.audio_sent == 0


def test_auto_monitor_disabled(kit):
    hub, _ = kit
    hub.auto_monitor = False
    hub._viewers_changed(True)
    assert not sent(hub)
    hub._backchannel(b"\x91" * 160)
    hub._viewers_changed(False)
    assert [m.data["countDown"] for m in sent(hub) if m.topic] == [5, 0]


def test_reconnection_never_extends_battery_limit(kit):
    hub, clock = kit
    hub.open_view("session")
    clock.now += 20
    hub.client._set_connected(False)
    hub._tick(clock.now)
    assert len(sent(hub)) == 1
    hub.client._set_connected(True)
    hub._tick(clock.now)
    assert len(sent(hub)) == 2
    clock.now += 10
    hub._tick(clock.now)
    assert not hub.monitoring and sent(hub)[-1].data["countDown"] == 0


def test_preview_never_keeps_a_missed_ring_awake(kit):
    hub, clock = kit
    hub.companion_incoming("a")
    hub.open_view("prewarm")
    clock.now += 70
    hub._tick(clock.now)
    hub.companion_call("answered", "a", "late")
    hub.close_view("prewarm")
    assert not sent(hub)
    hub.open_view("live")
    assert hub.monitoring


def test_shared_call_and_independent_viewer(kit):
    hub, clock = kit
    hub.open_view("dashboard")
    hub.companion_incoming("a")
    hub.open_view("phone1")
    hub.companion_call("answered", "a", "owner")
    hub.open_view("phone2")
    hub.close_view("phone1")
    hub.companion_call("ended", "b", "owner")
    hub.companion_call("ended", "a", "other")
    assert hub.views.call == ("a", "owner")
    hub.companion_call("ended", "a", "owner")
    assert hub.monitoring and hub.views.call is None
    hub.close_view("dashboard")
    assert not hub.monitoring
    hub.close_view("phone2")
    assert [m.data["countDown"] for m in sent(hub)] == [5, 0]


def test_call_without_hangup_expires_after_last_connection(kit):
    hub, clock = kit
    hub.companion_incoming("a")
    hub.companion_call("answered", "a", "call")
    assert hub.monitoring
    hub.open_view("phone")
    hub.close_view("phone")
    clock.now += 4
    hub._tick(clock.now)
    assert hub.monitoring
    hub.open_view("reconnect")
    clock.now += 5
    hub._tick(clock.now)
    assert hub.monitoring
    hub.close_view("reconnect")
    clock.now += 10
    hub._tick(clock.now)
    assert not hub.monitoring


def test_companion_voice_released_on_hangup_without_waiting_for_socket(kit):
    hub, _ = kit
    hub.companion_incoming("a")
    hub.open_view("preview")
    hub.companion_call("answered", "a", "call")
    assert hub.monitoring and not hub.client.talk_requested
    hub._backchannel(b"\x91" * 160)
    assert hub.client.talk_requested
    hub.companion_call("ended", "a", "call")
    assert not hub.monitoring and not hub.client.talk_requested
    hub._backchannel(b"\x91" * 160)
    assert not hub.monitoring


async def test_rtsp_snapshot_and_overlapping_viewers(kit):
    hub, _ = kit
    server = hub.rtsp
    await server.start()

    async def open_video(suffix=""):
        reader, writer = await asyncio.open_connection(server.host, server.port)
        url = server.url + suffix

        async def request(method, track="", headers=""):
            writer.write(f"{method} {url}{track} RTSP/1.0\r\nCSeq: 1\r\n{headers}\r\n".encode())
            reply = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 2)
            assert reply.startswith(b"RTSP/1.0 200")
            if b"Content-Length:" in reply:
                await reader.readexactly(int(reply.split(b"Content-Length: ")[1].split()[0]))

        await request("DESCRIBE")
        await request("SETUP", "/trackID=0", "Transport: RTP/AVP/TCP;unicast;interleaved=0-1\r\n")
        await request("PLAY")

        async def close():
            await request("TEARDOWN")
            writer.close()
            await writer.wait_closed()

        return close

    try:
        still = await open_video("/snapshot")
        assert not sent(hub)
        one = await open_video()
        two = await open_video()
        assert server.viewers == 2 and len(sent(hub)) == 1
        await one()
        assert hub.monitoring and server.viewers == 1
        await two()
        assert not hub.monitoring and not server.viewers
        await still()
        assert [m.data["countDown"] for m in sent(hub)] == [5, 0]
    finally:
        await server.stop()


async def test_two_confirmed_channels_and_single_handshake(monkeypatch):
    """Local UDP master acknowledges only SD initially, then both channels."""
    peers = {}
    data_received = asyncio.Event()
    ready = asyncio.Event()
    allow_data = False

    class Master(asyncio.DatagramProtocol):
        def datagram_received(self, packet, addr):
            conv = int.from_bytes(packet[:4], "little")
            channel = (conv >> 16) & 255
            if channel == client.CHANNEL_DATA and not allow_data:
                data_received.set()
                return
            if channel not in peers:
                peers[channel] = KcpSession(conv, lambda ack: transport.sendto(ack, addr))
            peers[channel].input(packet)

    transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
        Master, local_addr=("127.0.0.1", 0)
    )
    monkeypatch.setattr(client, "KCP_PORT", transport.get_extra_info("sockname")[1])
    handshake = AsyncMock()
    monkeypatch.setattr(client, "handshake", handshake)
    provider = AsyncMock()
    secondary = client.RepeaterClient(
        "127.0.0.1", MAC, provider, on_state=lambda s: ready.set() if s.connected else None
    )
    try:
        secondary.start(("a" * 16, bytes(16)))
        await asyncio.wait_for(data_received.wait(), 2)
        assert not secondary.connected
        allow_data = True
        await asyncio.wait_for(ready.wait(), 2)
        assert secondary.connected and set(peers) == {1, 2}
        handshake.assert_not_called()
        provider.assert_not_called()
    finally:
        await secondary.stop()
        transport.close()
