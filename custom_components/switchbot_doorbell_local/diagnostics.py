"""Diagnostics with secrets removed."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from . import DoorbellConfigEntry
from .const import (
    CONF_CAMERA_INFO,
    CONF_CAMERA_STREAMS,
    CONF_CAMERA_PASSWORD,
    CONF_CAMERA_URL,
    CONF_CAMERA_USERNAME,
    CONF_ENCRYPTION_KEY,
    CONF_KEY_ID,
)

TO_REDACT = {CONF_ENCRYPTION_KEY, CONF_KEY_ID, CONF_CAMERA_URL, CONF_CAMERA_USERNAME, CONF_CAMERA_PASSWORD}


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: DoorbellConfigEntry) -> dict[str, Any]:
    hub = entry.runtime_data
    bridge = hub.bridge
    client = bridge.client
    return {
        "entry": async_redact_data(dict(entry.data), TO_REDACT),
        "options": async_redact_data(dict(entry.options), TO_REDACT),
        "camera_account": {
            "configured": hub.camera_account is not None,
            "stream": entry.options.get(CONF_CAMERA_INFO),
            "streams_found": entry.options.get(CONF_CAMERA_STREAMS),
        },
        "state": asdict(hub.state),
        "secondary_id": f"0x{hub.bridge.client.id:04x}",
        "rtsp_clients": len(hub.bridge.rtsp.sessions),
        "rtsp_video_sources": bridge.rtsp.viewers,
        "webrtc_sessions": len(bridge.views.sessions),
        "automatic_views": len(bridge.views.viewers),
        "hls_view": bridge.views.hls,
        "companion_call": bridge.views.call is not None,
        "monitor_active": bridge.monitoring,
        "channels": client.channel_status(),
        "video_resolution": {
            "keyframe_sps": "%dx%d" % client.video_size if client.video_size else None,
            "frame_header": "%dx%d" % client.video_header_size if client.video_header_size else None,
        },
        "counters": {
            "sessions_started": client.sessions_started,
            "monitor_requests": client.monitor_requests,
            "hangup_refreshes_scheduled": bridge.hangup_refreshes,
            "video_frames": bridge.video_frames,
            "video_keyframes": client.video_keyframes,
            "keyframe_errors": client.keyframe_errors,
            "keyframe_reconnects": client.keyframe_reconnects,
            "channel_timeouts": client.channel_timeouts,
            "refresh_failures": client.refresh_failures,
            "audio_packets": bridge.audio_packets,
            "mic_packets": bridge.mic_packets,
            "talk_requests": client.talk_requests,
            "talk_packets_sent": client.audio_sent,
        },
    }
