"""Diagnostics with secrets removed."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from . import DoorbellConfigEntry
from .const import CONF_ENCRYPTION_KEY, CONF_KEY_ID, CONF_TURN_API_TOKEN, CONF_TURN_KEY_ID, CONF_UNLOCK_LOCK_KEY

TO_REDACT = {CONF_ENCRYPTION_KEY, CONF_KEY_ID, CONF_UNLOCK_LOCK_KEY, CONF_TURN_API_TOKEN, CONF_TURN_KEY_ID}


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: DoorbellConfigEntry) -> dict[str, Any]:
    hub = entry.runtime_data
    bridge = hub.bridge
    client = bridge.client
    return {
        "entry": async_redact_data(dict(entry.data), TO_REDACT),
        "options": async_redact_data(dict(entry.options), TO_REDACT),
        "state": asdict(hub.state),
        "secondary_id": f"0x{hub.bridge.client.id:04x}",
        "turn_relay_ready": bool(hub.turn is not None and hub.turn.ice_servers()),
        "rtsp_clients": len(hub.bridge.rtsp.sessions),
        "rtsp_video_sources": bridge.rtsp.viewers,
        "webrtc_sessions": len(bridge.views.sessions),
        "automatic_views": len(bridge.views.viewers),
        "hls_view": bridge.views.hls,
        "companion_call": bridge.views.call is not None,
        "monitor_active": bridge.monitoring,
        "channels": client.channel_status(),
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
            "unlock_key_presses": client.unlock_key_presses,
            "lock_commands": hub.lock_commands,
            "lock_invalid_frames": hub.lock_invalid_frames,
            "lock_lockouts": hub.lock_lockouts,
        },
    }
