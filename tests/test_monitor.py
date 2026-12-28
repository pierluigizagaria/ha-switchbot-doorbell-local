"""Local Monitor requests, view lifetime, talk ownership and battery limits."""

import asyncio
from types import SimpleNamespace
import struct
from unittest.mock import AsyncMock, Mock, call

import pytest

from protocol import appmsg, bridge, client
from protocol.kcp import KcpSession
from protocol.views import looks_like_ha_view

MAC = bytes.fromhex("020304050607")


@pytest.fixture
def kit(monkeypatch):
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(bridge, "time", SimpleNamespace(monotonic=lambda: clock.now))
    # These scenarios never deliver video; the no-video retry has its own test.
    monkeypatch.setattr(bridge, "NO_VIDEO_RETRY", 1e9)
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
    assert [m.data["onOff"] for m in sent(hub) if "onOff" in m.data] == [1, 0]
    assert sent(hub)[-1].data["countDown"] == 5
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


def test_preview_only_keeps_video_until_last_phone_closes(kit):
    hub, clock = kit
    hub.companion_incoming("a")
    assert not sent(hub)
    hub.open_view("first")
    hub.open_view("second")
    assert hub.views.viewers == {"first", "second"} and hub.views.preview_only
    for _ in range(5):
        clock.now += 5
        hub._backchannel(b"\x91" * 160)
        hub._tick(clock.now)
    assert hub.monitoring and not hub.client.talk_requested and hub.views.call is None
    assert [m.data["countDown"] for m in sent(hub)] == [5] * 6
    hub.close_view("first")
    assert hub.monitoring
    hub.close_view("second")
    assert not hub.monitoring and sent(hub)[-1].data["countDown"] == 0


def test_answer_window_expires_without_cutting_live_video(kit):
    hub, clock = kit
    hub.monitor_timeout = 120
    hub.companion_incoming("a")
    hub.open_view("prewarm")
    clock.now += 40
    hub.companion_incoming("a")
    hub._tick(clock.now)
    assert hub.monitoring
    clock.now += 25
    hub._tick(clock.now)
    hub.companion_call("answered", "a", "late")
    hub._backchannel(b"\x91" * 160)
    assert hub.monitoring and not hub.client.talk_requested and hub.views.call is None
    assert [m.data["countDown"] for m in sent(hub)] == [5, 5, 5]
    hub.close_view("prewarm")
    assert not hub.monitoring
    hub.open_view("live")
    assert hub.monitoring


def test_second_press_reuses_preview_and_rejects_stale_answer(kit):
    hub, clock = kit
    hub.companion_incoming("a")
    hub.open_view("phone")
    deadline = hub._monitor_deadline
    clock.now += 12
    hub.companion_incoming("b")
    hub.companion_call("answered", "a", "old")
    hub._tick(clock.now)
    assert hub.views.viewers == {"phone"} and hub.views.call is None
    assert hub.monitoring and hub._monitor_deadline == deadline
    hub.companion_call("answered", "b", "new")
    assert hub.views.call == ("b", "new") and not hub.views.preview_only


def test_answer_transfers_preview_without_restart_or_extended_deadline(kit):
    hub, clock = kit
    hub.companion_incoming("a")
    hub.open_view("phone")
    deadline = hub._monitor_deadline
    clock.now += 10
    hub.companion_call("answered", "a", "call")
    assert not hub.views.preview_only and hub.views.call == ("a", "call")
    assert hub._monitor_deadline == deadline and len(sent(hub)) == 1
    assert not hub.client.talk_requested
    hub.companion_call("ended", "a", "call")
    assert hub.monitoring
    hub.close_view("phone")
    assert not hub.monitoring and sent(hub)[-1].data["countDown"] == 0


def test_preview_obeys_battery_limit_and_cooldown(kit):
    hub, clock = kit
    hub.companion_incoming("a")
    hub.open_view("phone")
    clock.now += hub.monitor_timeout
    hub._tick(clock.now)
    assert not hub.views.viewers and not hub.monitoring
    hub.companion_incoming("b")
    hub.open_view("retry")
    assert not hub.monitoring and [m.data["countDown"] for m in sent(hub)] == [5, 0]


@pytest.mark.parametrize(
    ("tracks", "expected"),
    [
        (("audio", "video"), True),
        (("video", "audio"), False),
        (("video",), False),
        (("audio", "video", "application"), False),
        (("audio", "audio", "video"), False),
        ((), False),
    ],
)
def test_offer_media_order(tracks, expected):
    offer = "v=0\r\n" + "".join(f"m={kind} 9 UDP/TLS/RTP/SAVPF 96\r\n" for kind in tracks)
    assert looks_like_ha_view(offer) is expected
    assert not looks_like_ha_view(offer.replace("audio 9", "audio 0"))


def physical_talk(hub, owner):
    hub.client._handle_module(appmsg.ModuleMessage(27, 1, "main/talkStatus", {"talkStatus": owner}, ""))


def test_ha_view_during_ring_survives_physical_hangup(kit):
    hub, clock = kit
    hub.companion_incoming("ring")
    hub.open_view("preview")
    clock.now += 2
    hub.open_view("ha", ha_view=True)
    assert hub.views.viewers == {"ha", "preview"}
    deadline = hub._monitor_deadline
    physical_talk(hub, 123)
    clock.now += 5
    hub._tick(clock.now)
    clock.now += 1
    physical_talk(hub, 0)
    hub._tick(clock.now)
    assert hub.hangup_refreshes == 1
    assert hub._monitor_deadline == deadline
    assert [m.data["countDown"] for m in sent(hub)] == [5, 5, 5]
    assert not hub.client.talk_requests
    physical_talk(hub, 0)
    hub._tick(clock.now + 1)
    assert len(sent(hub)) == 3
    hub.close_view("ha")
    assert hub.monitoring and hub.views.sessions == {"preview"}
    hub.close_view("preview")
    assert sent(hub)[-1].data["countDown"] == 0


@pytest.mark.parametrize("kind", ["ha", "video_first", "hls", "rtsp"])
@pytest.mark.parametrize("answered", [True, False])
def test_video_survives_monitor_call_with_or_without_answer(kit, kind, answered):
    hub, clock = kit
    hub.state.ringing = True
    hub._state(hub.state)
    if kind == "hls":
        hub.hls_active = lambda: True
        hub._tick(clock.now)
    elif kind == "rtsp":
        hub._viewers_changed(True)
    else:
        hub.companion_incoming("ring")
        hub.open_view("stream", ha_view=kind == "ha")
    assert hub.monitoring
    deadline = hub._monitor_deadline
    if answered:
        physical_talk(hub, 123)
    hub.state.ringing = False
    hub._state(hub.state)
    if answered:
        physical_talk(hub, 0)
    hub._tick(clock.now + 0.5)
    assert hub.hangup_refreshes == 1
    for step in range(1, 25):
        hub._tick(clock.now + step)
    assert hub.monitoring and hub._monitor_deadline == deadline
    assert len(sent(hub)) >= 7 and all(m.data["countDown"] == 5 for m in sent(hub))
    assert not hub.client.talk_requests
    if kind == "hls":
        hub.hls_active = lambda: False
        hub._tick(clock.now + 25)
    elif kind == "rtsp":
        hub._viewers_changed(False)
    else:
        hub.close_view("stream")
    assert not hub.monitoring and sent(hub)[-1].data["countDown"] == 0


def test_hls_output_cannot_renew_past_battery_limit(kit):
    hub, clock = kit
    hub.hls_active = lambda: True
    hub._tick(clock.now)
    hub.open_view("web")
    hub.close_view("web")
    assert hub.monitoring
    clock.now += hub.monitor_timeout
    hub._tick(clock.now)
    clock.now += 60
    hub._tick(clock.now)
    assert not hub.monitoring and not hub.views.hls
    assert [m.data["countDown"] for m in sent(hub)] == [5, 0]


def test_disabled_auto_monitor_includes_previews(kit):
    hub, clock = kit
    hub.auto_monitor = False
    hub.companion_incoming("ring")
    hub.open_view("preview")
    hub._backchannel(b"\x91" * 160)
    hub.open_view("ha", ha_view=True)
    physical_talk(hub, 123)
    physical_talk(hub, 0)
    hub._tick(clock.now + 1)
    assert not hub.monitoring and not sent(hub)


def test_physical_hangup_at_battery_limit_and_cooldown(kit):
    hub, clock = kit
    hub.companion_incoming("ring")
    hub.open_view("ha", ha_view=True)
    physical_talk(hub, 123)
    clock.now += hub.monitor_timeout
    physical_talk(hub, 0)
    hub._tick(clock.now)
    hub.open_view("retry", ha_view=True)
    assert not hub.monitoring
    assert [m.data["countDown"] for m in sent(hub)] == [5, 0]


def test_ha_opened_during_answered_companion_call_is_independent(kit):
    hub, _ = kit
    hub.companion_incoming("ring")
    hub.open_view("phone")
    hub.companion_call("answered", "ring", "call")
    hub.open_view("ha", ha_view=True)
    hub.companion_call("ended", "ring", "call")
    hub.close_view("phone")
    assert hub.monitoring and hub.views.viewers == {"ha"}
    hub.close_view("ha")
    assert not hub.monitoring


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
    assert hub.monitoring
    hub.close_view("phone2")
    assert not hub.monitoring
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
    assert hub.monitoring and not hub.client.talk_requested
    hub._backchannel(b"\x91" * 160)
    assert not hub.client.talk_requested
    hub.close_view("preview")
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


@pytest.fixture
async def master(monkeypatch):
    """Local monitor with independent KCP conversations on every reconnect."""
    peers = {}
    state = SimpleNamespace(allow_data=True, data_received=asyncio.Event(), channels=set())

    class Master(asyncio.DatagramProtocol):
        def datagram_received(self, packet, addr):
            conv = int.from_bytes(packet[:4], "little")
            channel = (conv >> 16) & 255
            if channel == client.CHANNEL_DATA and not state.allow_data:
                state.data_received.set()
                return
            state.channels.add(channel)
            if conv not in peers:
                peers[conv] = KcpSession(conv, lambda ack: transport.sendto(ack, addr))
            peers[conv].input(packet)

    transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
        Master, local_addr=("127.0.0.1", 0)
    )
    monkeypatch.setattr(client, "KCP_PORT", transport.get_extra_info("sockname")[1])
    try:
        yield state
    finally:
        transport.close()


async def test_two_confirmed_channels_and_single_handshake(monkeypatch, master):
    """Local UDP master acknowledges only SD initially, then both channels."""
    master.allow_data = False
    ready = asyncio.Event()
    handshake = AsyncMock()
    monkeypatch.setattr(client, "handshake", handshake)
    provider = AsyncMock()
    secondary = client.RepeaterClient(
        "127.0.0.1", MAC, provider, on_state=lambda s: ready.set() if s.connected else None
    )
    try:
        secondary.start(("a" * 16, bytes(16)))
        await asyncio.wait_for(master.data_received.wait(), 2)
        assert not secondary.connected
        master.allow_data = True
        await asyncio.wait_for(ready.wait(), 2)
        assert secondary.connected and master.channels == {1, 2}
        handshake.assert_not_called()
        provider.assert_not_called()
    finally:
        await secondary.stop()


async def test_unreadable_keyframes_renew_session_after_talk(monkeypatch, master):
    ready = asyncio.Event()
    provider = AsyncMock(return_value="b" * 16)
    handshake = AsyncMock(return_value=bytes(16))
    monkeypatch.setattr(client, "handshake", handshake)
    decode = Mock(side_effect=ValueError)
    monkeypatch.setattr(client, "decrypt", decode)
    secondary = client.RepeaterClient(
        "127.0.0.1", MAC, provider, on_state=lambda s: ready.set() if s.connected else None
    )
    key = appmsg.build(appmsg.MsgType.VIDEO_KEY, b"test")
    delta = appmsg.build(appmsg.MsgType.VIDEO, b"delta")

    def failed_group():
        secondary._handle(client.CHANNEL_SD, key)
        secondary._handle(client.CHANNEL_SD, delta)

    try:
        secondary.start(("a" * 16, bytes(16)))
        await asyncio.wait_for(ready.wait(), 2)
        failed_group()
        failed_group()
        decode.side_effect = None
        decode.return_value = b"\x00\x00\x01\x65"
        secondary._handle(client.CHANNEL_SD, key)
        assert secondary.state.video_ready
        decode.side_effect = ValueError
        failed_group()
        await asyncio.sleep(0.08)
        assert secondary.connected and secondary.video_keyframes == 1
        assert secondary.keyframe_errors == 3 and not secondary.keyframe_reconnects

        secondary.state.talk_owner = 123
        failed_group()
        failed_group()
        await asyncio.sleep(0.08)
        assert secondary.connected and secondary.state.streaming
        assert not secondary.state.video_ready
        secondary.set_talk(True)
        secondary.state.talk_owner = 0
        await asyncio.sleep(0.08)
        assert secondary.connected
        ready.clear()
        secondary.set_talk(False)
        await asyncio.wait_for(ready.wait(), 4)
        assert secondary.connected and not secondary.state.streaming
        assert not secondary.state.video_ready
        assert secondary.sessions_started == 2 and secondary.keyframe_reconnects == 1
        provider.assert_awaited_once_with(True)
        handshake.assert_awaited_once_with("127.0.0.1", "b" * 16, MAC)

        for _ in range(client.KEYFRAME_FAILURE_LIMIT):
            failed_group()
        await asyncio.sleep(0.08)
        assert secondary.keyframe_reconnects == 1 and secondary.connected
    finally:
        await secondary.stop()


@pytest.mark.parametrize("ble_available", [True, False])
async def test_channel_loss_refreshes_once_then_reuses_cache(monkeypatch, master, ble_available):
    """Simulate a night-time disconnect, then a second outage within the cooldown."""
    ready = asyncio.Event()
    provider = AsyncMock(return_value="b" * 16)
    if not ble_available:
        provider.side_effect = [OSError("unavailable"), "a" * 16, "a" * 16]
    secondary = client.RepeaterClient(
        "127.0.0.1", MAC, provider, on_state=lambda s: ready.set() if s.connected else None
    )
    monkeypatch.setattr(client, "handshake", AsyncMock(return_value=bytes(16)))
    monkeypatch.setattr(secondary._stop, "wait", AsyncMock(return_value=None))
    try:
        secondary.start(("a" * 16, bytes(16)))
        await asyncio.wait_for(ready.wait(), 2)
        for channel in (client.CHANNEL_SD, client.CHANNEL_DATA):
            ready.clear()
            secondary._channels[channel].kcp.dead = True
            await asyncio.wait_for(ready.wait(), 2)
            assert secondary.connected
        assert secondary.channel_timeouts == 2 and secondary.sessions_started == 3
        assert provider.await_args_list == [call(True)] + [call(False)] * (1 if ble_available else 2)
    finally:
        await secondary.stop()


@pytest.mark.parametrize("ble_available", [True, False])
async def test_ring_during_media_refresh(monkeypatch, master, ble_available):
    ready = asyncio.Event()
    requested = asyncio.Event()
    release = asyncio.Event()
    ring = Mock()

    async def provider(force):
        assert force
        requested.set()
        await release.wait()
        if not ble_available:
            raise OSError("no Bluetooth")
        return "b" * 16

    secondary = client.RepeaterClient(
        "127.0.0.1", MAC, provider, on_ring=ring, on_state=lambda s: ready.set() if s.connected else None
    )
    monkeypatch.setattr(client, "handshake", AsyncMock(return_value=bytes(16)))
    try:
        secondary.start(("a" * 16, bytes(16)))
        await asyncio.wait_for(ready.wait(), 2)
        secondary._failed_keyframes = client.KEYFRAME_FAILURE_LIMIT
        await asyncio.wait_for(requested.wait(), 2)
        display = appmsg.ModuleMessage(0, 0, "main/displayParams", {"dingdong": 1}, "")
        secondary._handle_module(display)
        ring.assert_called_once()
        release.set()
        await asyncio.sleep(0.08)
        assert secondary.connected and not secondary.keyframe_reconnects
        secondary._handle_module(appmsg.ModuleMessage(0, 0, "main/displayParams", {"dingdong": 0}, ""))
        ready.clear()
        if ble_available:
            await asyncio.wait_for(ready.wait(), 2)
            assert secondary.keyframe_reconnects == 1
        else:
            await asyncio.sleep(0.08)
            assert secondary.refresh_failures == 1 and secondary.sessions_started == 1
        assert secondary.connected
    finally:
        await secondary.stop()


async def test_unload_cancels_pending_bluetooth_renewal(master):
    ready = asyncio.Event()
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def provider(force):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    secondary = client.RepeaterClient(
        "127.0.0.1", MAC, provider, on_state=lambda s: ready.set() if s.connected else None
    )
    try:
        secondary.start(("a" * 16, bytes(16)))
        await asyncio.wait_for(ready.wait(), 3)
        secondary._failed_keyframes = client.KEYFRAME_FAILURE_LIMIT
        await asyncio.wait_for(started.wait(), 2)
    finally:
        await secondary.stop()
    assert cancelled.is_set() and secondary._renewal is None


def test_no_video_withdraws_and_repeats_the_request_once(kit, monkeypatch):
    hub, clock = kit
    monkeypatch.setattr(bridge, "NO_VIDEO_RETRY", 6.0)
    hub._viewers_changed(True)
    clock.now = 100 + bridge.NO_VIDEO_RETRY + 0.5
    hub._tick(clock.now)
    assert [m.data["countDown"] for m in sent(hub)] == [5, 0]
    clock.now += 1.0
    hub._tick(clock.now)
    assert [m.data["countDown"] for m in sent(hub)] == [5, 0, 5]
    clock.now += bridge.NO_VIDEO_RETRY  # only once per request
    hub._tick(clock.now)
    assert [m.data["countDown"] for m in sent(hub)].count(0) == 1
