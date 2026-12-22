"""Smoke test in the official HA container, without BLE or network access."""

import asyncio
from pathlib import Path
import shutil
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import parse_qs, urlsplit

from aiohttp.resolver import ThreadedResolver
from homeassistant import bootstrap, loader
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

DOMAIN = "switchbot_doorbell_local"
ADDRESS = "02:00:00:00:00:01"
SECOND = "02:00:00:00:00:AB"
SERVICE = "0000fd3d-0000-1000-8000-00805f9b34fb"


def advertisement(address, data, connectable=True):
    return SimpleNamespace(
        address=address, service_data={SERVICE: data}, connectable=connectable,
        manufacturer_data={2409: b""},
    )


def listed_choices(step):
    selector = step["data_schema"].schema["ble_address"]
    return [item["value"] for item in selector.config["options"]]


async def check_discovery(hass, cf, ads):
    """Only real monitor signatures should offer configuration."""
    flow = hass.config_entries.flow
    for adv in ads[3:]:
        result = await flow.async_init(DOMAIN, context={"source": "bluetooth"}, data=adv)
        assert result["reason"] == "not_supported", result
    assert not cf.fetch_repeater_info.called
    with patch.object(cf.bluetooth, "async_discovered_service_info", return_value=ads[3:]):
        step = await flow.async_init(DOMAIN, context={"source": "user"})
        assert step["menu_options"] == ["user", "manual_address"]
        fid = step["flow_id"]
    step = await flow.async_configure(fid, {"next_step_id": "user"})
    assert listed_choices(step) == [ADDRESS, SECOND, "manual"]
    flow.async_abort(fid)
    step = await flow.async_init(DOMAIN, context={"source": "bluetooth"}, data=ads[0])
    assert any(
        p["flow_id"] == step["flow_id"] and p["context"]["unique_id"] == ADDRESS
        for p in flow.async_progress_by_handler(DOMAIN)
    )
    assert listed_choices(step) == [ADDRESS, "manual"]
    assert not cf.fetch_repeater_info.called
    print("PASS: native Bluetooth discovery, device filtering, scan retry and explicit choice")
    return step


async def check_second_monitor(hass, cf, first, first_ring):
    """Set up another monitor through the account path using synthetic responses."""
    flow = hass.config_entries.flow
    duplicate = await flow.async_init(
        DOMAIN, context={"source": "bluetooth"}, data=advertisement(ADDRESS, b"\x3a\x00\x00")
    )
    assert duplicate["reason"] == "already_configured", duplicate
    step = await flow.async_init(DOMAIN, context={"source": "user"})
    fid = step["flow_id"]
    assert listed_choices(step) == [SECOND, "manual"]
    step = await flow.async_configure(fid, {"ble_address": SECOND})
    assert step["menu_options"] == ["oauth_login", "account", "manual_key"]
    step = await flow.async_configure(fid, {"next_step_id": "account"})
    assert step["step_id"] == "account"
    login = {"username": "demo@example.invalid", "password": "test-only"}
    # Docker --network none has no multicast interface for HA's zeroconf resolver.
    with patch(
        "homeassistant.helpers.aiohttp_client._async_get_or_create_resolver", return_value=ThreadedResolver()
    ):
        session = cf.async_get_clientsession(hass)
    responses = [
        cf.SwitchbotAuthenticationError("rejected"),
        {"key_id": "02", "encryption_key": None},
        {"key_id": "02", "encryption_key": "BB" * 16},
    ]
    with patch.object(
        cf.SwitchbotLock, "async_retrieve_encryption_key", AsyncMock(side_effect=responses)
    ) as fetch:
        for error in ("invalid_auth", "account_failed"):
            step = await flow.async_configure(fid, login)
            assert step.get("errors") == {"base": error}, (error, step.get("errors"), fetch.await_count)
            assert cf.fetch_repeater_info.await_count == 1
        step = await flow.async_configure(fid, login)
        assert fetch.await_args.args == (session, SECOND, login["username"], login["password"])
        assert step["type"] == "create_entry", step
        await hass.async_block_till_done()

    entry = step["result"]
    assert set(entry.data) == {"ble_address", "host", "key_id", "encryption_key", "repeater_mac"}
    assert entry.unique_id == SECOND and entry.data["host"] == "192.0.2.2"
    assert entry.data["encryption_key"] == "bb" * 16
    assert cf.fetch_repeater_info.await_args.args[1:] == ("02", "bb" * 16)
    assert cf.handshake.await_args.args[0] == "192.0.2.2"
    assert first.data["encryption_key"] == "aa" * 16 and first.data["host"] == "127.0.0.1"
    assert entry.data["repeater_mac"] != first.data["repeater_mac"]
    assert entry.runtime_data.stream_url != first.runtime_data.stream_url
    entities = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    assert len(entities) == 11
    second_ring = next(e for e in entities if e.domain == "event")
    assert second_ring.device_id != first_ring.device_id
    entry.runtime_data._on_ring()
    await hass.async_block_till_done()
    assert hass.states.get(second_ring.entity_id).attributes["event_type"] == "ring"
    assert hass.states.get(first_ring.entity_id).state == "unknown"
    assert await hass.config_entries.async_unload(entry.entry_id)
    print("PASS: simulated account, retries, automatic IP, duplicate prevention, two independent kits")


async def check_oauth(hass, cf):
    """Use Core's actual SwitchBot authorize URL with a simulated callback and cloud."""
    from homeassistant.components.switchbot import application_credentials as provider
    from homeassistant.helpers.config_entry_oauth2_flow import MY_AUTH_CALLBACK_PATH
    from switchbot import OAUTH_AUTHORIZE_URL

    flow = hass.config_entries.flow
    address = "02:00:00:00:00:CD"

    async def open_browser():
        step = await flow.async_init(
            DOMAIN, context={"source": "bluetooth"}, data=advertisement(address, b"\x3a\x00\x00")
        )
        fid = step["flow_id"]
        await flow.async_configure(fid, {"ble_address": address})
        step = await flow.async_configure(fid, {"next_step_id": "oauth_login"})
        assert step["type"] == "external"
        url = urlsplit(step["url"])
        assert url.scheme == "https" and url.netloc == urlsplit(OAUTH_AUTHORIZE_URL).netloc
        params = parse_qs(url.query)
        assert params["redirect_uri"] == [MY_AUTH_CALLBACK_PATH] and params["state"]
        return fid

    fid = await open_browser()
    await flow.async_configure(fid, {"error": "access_denied"})
    assert (await flow.async_configure(fid))["reason"] == "user_rejected_authorize"
    with (
        patch.object(provider, "exchange_oauth_code", AsyncMock(return_value={
            "access_token": "simulated", "refresh_token": "discard", "expires_in": 300,
        })),
        patch.object(cf.SwitchbotLock, "async_retrieve_encryption_key_by_token", AsyncMock(
            return_value={"key_id": "03", "encryption_key": "cc" * 16}
        )) as get_key,
    ):
        fid = await open_browser()
        step = await flow.async_configure(fid, {
            "code": "simulated-code", "state": {"redirect_uri": MY_AUTH_CALLBACK_PATH},
        })
        assert step["type"] == "external_done"
        step = await flow.async_configure(fid)
        assert step["type"] == "create_entry"
        await hass.async_block_till_done()
        entry = step["result"]
        assert get_key.await_args.args[1:] == (address, "simulated")
        assert entry.unique_id == address
        assert set(entry.data) == {"ble_address", "host", "key_id", "encryption_key", "repeater_mac"}
        assert await hass.config_entries.async_unload(entry.entry_id)
    print("PASS: SwitchBot OAuth URL, rejection, simulated grant and local-only entry")


async def check_video_ready(hass, hub, camera_id, live_id):
    """Packets without a readable keyframe must not advertise live video."""
    from custom_components.switchbot_doorbell_local.protocol import appmsg, client

    secondary = hub.bridge.client
    secondary._media_key = (bytes(16), bytes(16))
    key = appmsg.build(appmsg.MsgType.VIDEO_KEY, b"test")
    delta = appmsg.build(appmsg.MsgType.VIDEO, b"\x41\x22")

    async def check(live):
        await hass.async_block_till_done()
        assert hass.states.get(camera_id).state == ("streaming" if live else "idle")
        assert hass.states.get(live_id).state == ("on" if live else "off")

    secondary._handle_module(appmsg.ModuleMessage(0, 1, "media/stream", {"type": "pushplay"}, ""))
    secondary._handle(client.CHANNEL_SD, delta)
    await check(False)
    with patch.object(client, "decrypt", return_value=b"\x00\x00\x01\x65"):
        secondary._handle(client.CHANNEL_SD, key)
    await check(True)
    with patch.object(client, "decrypt", side_effect=ValueError):
        secondary._handle(client.CHANNEL_SD, key)
    secondary._handle(client.CHANNEL_SD, delta)
    await check(False)
    secondary.stream_ended()
    print("PASS: HA camera and live sensor require a readable video keyframe")


async def check_snapshot(hub):
    """Send a synthetic keyframe repeatedly to the real FFmpeg snapshot reader."""
    process = await asyncio.create_subprocess_exec(
        "ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=640x360",
        "-frames:v", "1", "-c:v", "libx264", "-f", "h264", "-",
        stdout=asyncio.subprocess.PIPE,
    )
    frame, _ = await process.communicate()
    assert process.returncode == 0 and frame
    hub.bridge.rtsp.push_video(frame)
    hub.state.streaming = True
    snapshot = asyncio.create_task(hub.async_snapshot())
    while not snapshot.done():
        hub.bridge.rtsp.push_video(frame)
        hub.bridge.rtsp.push_audio_ulaw(b"\xff" * 320)
        await asyncio.sleep(0.04)
    image = await snapshot
    assert image and image.startswith(b"\xff\xd8")
    assert not hub.bridge.monitoring
    hub.state.streaming = False
    assert await hub.async_snapshot() == image
    print("PASS: H.264 and PCMU over RTSP/TCP, FFmpeg JPEG and snapshot cache")


async def check_view_sessions(hass, hub, entity_id):
    """Exercise the actual HA camera using an isolated WebRTC provider."""
    from homeassistant.components import camera

    entity = camera.get_camera_from_entity_id(hass, entity_id)
    bridge = hub.bridge
    provider = Mock(
        domain="test",
        async_is_supported=Mock(return_value=True),
        async_register_camera=AsyncMock(),
        async_unregister_camera=AsyncMock(),
        async_on_webrtc_candidate=AsyncMock(),
        async_handle_async_webrtc_offer=AsyncMock(),
    )
    remove = camera.async_register_webrtc_provider(hass, provider)
    await hass.async_block_till_done()
    try:
        assert entity.webrtc_provider.domain == "test"
        assert bridge.rtsp.on_viewers is None
        await entity.async_handle_async_webrtc_offer("offer", "first", Mock())
        await entity.async_handle_async_webrtc_offer("offer", "second", Mock())
        await entity.async_on_webrtc_candidate("first", "candidate")
        provider.async_on_webrtc_candidate.assert_awaited_once_with("first", "candidate")
        assert bridge.monitoring and bridge.client.monitor_requests == 1
        entity.close_webrtc_session("first")
        assert bridge.monitoring
        bridge._tick(bridge._monitor_deadline - 10)
        assert hub._warning_active
        entity.close_webrtc_session("second")
        assert not bridge.monitoring and not hub._warning_active
        assert provider.async_close_session.call_count == 2

        async def event(name, **data):
            hass.bus.async_fire("doorbell_companion_" + name, data)
            await hass.async_block_till_done()

        await event("send_call", ring_id="ring", doorbell={"camera_entity_id": entity_id})
        audio = "m=audio 9 UDP/TLS/RTP/SAVPF 111\r\na=recvonly\r\n"
        video = "m=video 9 UDP/TLS/RTP/SAVPF 96\r\na=recvonly\r\n"
        await entity.async_handle_async_webrtc_offer("v=0\r\n" + video + audio, "preview", Mock())
        assert bridge.monitoring and bridge.views.preview_only
        assert not bridge.client.talk_requested and bridge.views.call is None
        await entity.async_handle_async_webrtc_offer("v=0\r\n" + audio + video, "ha", Mock())
        assert bridge.monitoring and bridge.views.viewers == {"ha", "preview"}
        entity.close_webrtc_session("ha")
        assert bridge.monitoring and bridge.views.sessions == {"preview"}
        await event("call", action="answered", ring_id="ring", call_id="a", camera_entity_id="camera.other")
        assert bridge.monitoring and bridge.views.call is None
        await event("call", action="answered", ring_id="ring", call_id="a", camera_entity_id=entity_id)
        assert bridge.monitoring and not bridge.client.talk_requested
        await event("call", action="ended", ring_id="ring", call_id="a", camera_entity_id=entity_id)
        assert bridge.monitoring
        entity.close_webrtc_session("preview")
        assert not bridge.monitoring
        provider.async_handle_async_webrtc_offer.side_effect = (
            lambda camera_, sdp, sid, send: send(camera.WebRTCError("failed", "test"))
        )
        await entity.async_handle_async_webrtc_offer("offer", "error", Mock())
        assert not bridge.monitoring and not bridge.views.sessions
        print("PASS: HA WebRTC sessions, provider errors, Companion preview, answer and hangup")
        stream = await entity.async_create_stream()
        output = stream.add_provider("hls")
        assert not bridge.hls_active()  # preload alone
        stream.endpoint_url("hls")
        bridge._tick(asyncio.get_running_loop().time())
        assert bridge.views.hls and bridge.monitoring
        await stream.remove_provider(output)
        bridge._tick(asyncio.get_running_loop().time())
        assert not bridge.views.hls and not bridge.monitoring
        print("PASS: actual HA HLS output, preload exclusion and player release")
    finally:
        remove()
        await hass.async_block_till_done()

    # Negotiate with the bundled go2rtc on loopback. No camera or microphone needed.
    import json
    from aiohttp import ClientSession, ClientConnectionError
    from homeassistant.components import go2rtc
    from homeassistant.components.camera.webrtc import WebRTCAnswer, WebRTCError

    url = "http://127.0.0.1:1984"
    config_path = Path("/tmp/ha-test/go2rtc.yaml")
    config_path.write_text(json.dumps({
            "api": {"listen": "127.0.0.1:1984"},
            "rtsp": {"listen": "127.0.0.1:8554"},
            "webrtc": {"listen": "127.0.0.1:8555/tcp", "ice_servers": []},
        }))
    process = await asyncio.create_subprocess_exec("go2rtc", "-config", str(config_path))
    try:
        async with ClientSession() as session:
            for attempt in range(50):
                try:
                    async with session.get(url + "/api") as response:
                        response.raise_for_status()
                    break
                except ClientConnectionError:
                    await asyncio.sleep(0.1)
            api = go2rtc.Go2RtcRestClient(session, url)
            native = go2rtc.WebRTCProvider(hass, url, session, api)
            await native.initialize()
            remove = camera.async_register_webrtc_provider(hass, native)
            await hass.async_block_till_done()
            try:
                assert entity.webrtc_provider.domain == "go2rtc"
                offer = "\r\n".join([
                    "v=0", "o=- 123 1 IN IP4 127.0.0.1", "s=-", "t=0 0", "a=group:BUNDLE 0 1",
                    "a=fingerprint:sha-256 " + ":".join(["AB"] * 32),
                    "m=audio 9 UDP/TLS/RTP/SAVPF 0", "c=IN IP4 0.0.0.0",
                    "a=mid:0", "a=recvonly", "a=rtcp-mux", "a=setup:actpass",
                    "a=ice-ufrag:test", "a=ice-pwd:syntheticTestForLoopbackOnly",
                    "a=rtpmap:0 PCMU/8000",
                    "m=video 9 UDP/TLS/RTP/SAVPF 96", "c=IN IP4 0.0.0.0",
                    "a=mid:1", "a=recvonly", "a=rtcp-mux", "a=setup:actpass",
                    "a=ice-ufrag:test", "a=ice-pwd:syntheticTestForLoopbackOnly",
                    "a=rtpmap:96 H264/90000", "a=fmtp:96 packetization-mode=1;profile-level-id=42e01f", "",
                ])
                queue = asyncio.Queue()
                await event("send_call", ring_id="native-ring", doorbell={"camera_entity_id": entity_id})
                await entity.async_handle_async_webrtc_offer(offer, "native", queue.put_nowait)
                async with asyncio.timeout(10):
                    while True:
                        message = await queue.get()
                        assert not isinstance(message, WebRTCError), message.message.replace(bridge.stream_url, "test")
                        if isinstance(message, WebRTCAnswer):
                            assert "H264" in message.answer
                            break
                assert bridge.monitoring and bridge.views.viewers == {"native"}
                assert not bridge.client.talk_requested
                entity.close_webrtc_session("native")
                assert not bridge.monitoring and not bridge.views.sessions
            finally:
                remove()
                await hass.async_block_till_done()
                await native.teardown()
        print("PASS: native go2rtc, real WebRTC offer/answer and close on loopback")
    finally:
        if process.returncode is None:
            process.terminate()
        await process.wait()


async def main():
    config = Path("/tmp/ha-test")
    shutil.copytree(Path(__file__).resolve().parents[1] / "custom_components", config / "custom_components")
    hass = HomeAssistant(str(config))
    loader.async_setup(hass)
    hass.config.skip_pip = True
    try:
        assert await bootstrap.async_from_config_dict(
            {"homeassistant": {"time_zone": "UTC", "unit_system": "metric", "country": "IT"}, "stream": {}}, hass
        )
        await hass.async_start()
        from custom_components.switchbot_doorbell_local import config_flow as cf
        from custom_components.switchbot_doorbell_local.camera import DoorbellCamera
        from custom_components.switchbot_doorbell_local.protocol.client import RepeaterClient

        flow = hass.config_entries.flow
        ads = [
            advertisement(ADDRESS, b"\x3a\x00\x00"),
            advertisement(ADDRESS, b"\x3a\x00\x00"),
            advertisement(SECOND, b"\xba\x00\x00"),
            advertisement("02:00:00:00:00:03", b"\x39\x00\x64"),  # outdoor
            advertisement("02:00:00:00:00:04", b"\x1a\x00\x00"),  # pairing
            advertisement("02:00:00:00:00:05", b""),
            advertisement("02:00:00:00:00:06", b"\x3a\x00\x00", False),
            advertisement("02:00:00:00:00:07", b"\x48\x00"),
        ]
        with (
            patch.object(cf.bluetooth, "async_request_active_scan", AsyncMock()),
            patch.object(cf.bluetooth, "async_discovered_service_info", return_value=ads),
            patch.object(cf.bluetooth, "async_ble_device_from_address", return_value=object()),
            patch.object(cf, "fetch_repeater_info", AsyncMock(
                return_value=SimpleNamespace(key="test", master_ip="192.0.2.2")
            )),
            patch.object(cf, "handshake", AsyncMock(return_value=bytes(16))),
            patch.object(RepeaterClient, "start") as start,
        ):
            step = await check_discovery(hass, cf, ads)
            assert step["step_id"] == "user", step
            fid = step["flow_id"]
            with patch.object(cf.bluetooth, "async_ble_device_from_address", return_value=None):
                step = await flow.async_configure(fid, {"ble_address": ADDRESS})
                assert step["errors"] == {"ble_address": "ble_not_found"}
            step = await flow.async_configure(fid, {"ble_address": "manual"})
            assert step["step_id"] == "manual_address"
            step = await flow.async_configure(fid, {"host": "127.0.0.1", "ble_address": ADDRESS.replace(":", "")})
            assert step["step_id"] == "key_source", step
            step = await flow.async_configure(fid, {"next_step_id": "manual_key"})
            assert step["step_id"] == "manual_key", step
            step = await flow.async_configure(fid, {"key_id": "01", "encryption_key": "aa" * 16})
            assert step["type"] == "create_entry", step
            await hass.async_block_till_done()
            entry = step["result"]
            assert entry.state.value == "loaded", entry.state
            hub = entry.runtime_data
            start.assert_called_once_with(("test", bytes(16)))
            assert not hass.data[DOMAIN]
            entities = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
            assert len(entities) == 11, [e.entity_id for e in entities]
            assert not any(e.domain == "switch" for e in entities)
            camera = next(e for e in entities if e.domain == "camera")
            ring = next(e for e in entities if e.domain == "event")
            assert camera.device_id and camera.device_id == ring.device_id
            assert DoorbellCamera(hub).camera_entity_capabilities.two_way_audio
            await check_second_monitor(hass, cf, entry, ring)
            await check_oauth(hass, cf)
            events = []
            hass.bus.async_listen(f"{DOMAIN}_ring", events.append)
            hub.bridge.client._set_connected(True)
            hub.bridge.client._channels = {1: Mock(), 2: Mock()}
            await check_view_sessions(hass, hub, camera.entity_id)
            live = next(e for e in entities if e.unique_id.endswith("_streaming"))
            await check_video_ready(hass, hub, camera.entity_id, live.entity_id)
            hub._on_ring()
            await hass.async_block_till_done()
            assert events[0].data["device_id"] == camera.device_id
            assert hass.states.get(ring.entity_id).attributes["event_type"] == "ring"
            assert hass.states.get(camera.entity_id).state == "idle"
            await check_snapshot(hub)
            assert await hass.config_entries.async_unload(entry.entry_id)
            registry = er.async_get(hass)
            legacy = registry.async_get_or_create(
                "switch", DOMAIN, f"{ADDRESS}_monitor", config_entry=entry,
                suggested_object_id="renamed_monitor",
            )
            assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
            assert registry.async_get(legacy.entity_id) is None
            assert registry.async_get(camera.entity_id).device_id == camera.device_id
            assert registry.async_get(ring.entity_id).device_id == ring.device_id
            assert await hass.config_entries.async_unload(entry.entry_id)
            print("PASS: upgrade from legacy switch, camera and ring kept")
            print("PASS: single session handoff, 11 entities, camera, audio flag, ring and unload")
    finally:
        await hass.async_stop()


asyncio.run(main())
