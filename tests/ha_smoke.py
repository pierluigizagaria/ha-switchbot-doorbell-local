"""Smoke test in the official HA container, without BLE or network access."""

import asyncio
from pathlib import Path
import shutil
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from homeassistant import bootstrap, loader
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

DOMAIN = "switchbot_doorbell_local"
ADDRESS = "02:00:00:00:00:01"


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
    hub.state.streaming = False
    assert await hub.async_snapshot() == image
    print("PASS: H.264 and PCMU over RTSP/TCP, FFmpeg JPEG and snapshot cache")


async def main():
    config = Path("/tmp/ha-test")
    shutil.copytree(Path(__file__).resolve().parents[1] / "custom_components", config / "custom_components")
    hass = HomeAssistant(str(config))
    loader.async_setup(hass)
    hass.config.skip_pip = True
    try:
        assert await bootstrap.async_from_config_dict(
            {"homeassistant": {"time_zone": "UTC", "unit_system": "metric", "country": "IT"}}, hass
        )
        await hass.async_start()
        from custom_components.switchbot_doorbell_local import config_flow as cf
        from custom_components.switchbot_doorbell_local.camera import DoorbellCamera
        from custom_components.switchbot_doorbell_local.protocol.client import RepeaterClient

        flow = hass.config_entries.flow
        with (
            patch.object(cf.bluetooth, "async_discovered_service_info", return_value=[]),
            patch.object(cf.bluetooth, "async_ble_device_from_address", return_value=object()),
            patch.object(cf, "fetch_repeater_info", AsyncMock(return_value=SimpleNamespace(key="test"))),
            patch.object(cf, "handshake", AsyncMock()),
            patch.object(RepeaterClient, "start"),
        ):
            step = await flow.async_init(DOMAIN, context={"source": "user"})
            assert step["step_id"] == "user", step
            fid = step["flow_id"]
            step = await flow.async_configure(fid, {"host": "127.0.0.1", "ble_address": ADDRESS})
            assert step["step_id"] == "key_source", step
            step = await flow.async_configure(fid, {"next_step_id": "manual_key"})
            assert step["step_id"] == "manual_key", step
            step = await flow.async_configure(fid, {"key_id": "01", "encryption_key": "aa" * 16})
            assert step["type"] == "create_entry", step
            await hass.async_block_till_done()
            entry = step["result"]
            assert entry.state.value == "loaded", entry.state
            hub = entry.runtime_data
            entities = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
            assert len(entities) == 11, [e.entity_id for e in entities]
            camera = next(e for e in entities if e.domain == "camera")
            ring = next(e for e in entities if e.domain == "event")
            assert camera.device_id and camera.device_id == ring.device_id
            assert DoorbellCamera(hub).camera_entity_capabilities.two_way_audio
            events = []
            hass.bus.async_listen(f"{DOMAIN}_ring", events.append)
            hub.bridge.client._set_connected(True)
            hub._on_ring()
            await hass.async_block_till_done()
            assert events[0].data["device_id"] == camera.device_id
            assert hass.states.get(ring.entity_id).attributes["event_type"] == "ring"
            assert hass.states.get(camera.entity_id).state == "idle"
            await check_snapshot(hub)
            assert await hass.config_entries.async_unload(entry.entry_id)
            print("PASS: config flow, 11 entities, camera, two-way audio flag, ring and unload")
    finally:
        await hass.async_stop()


asyncio.run(main())
