"""Diagnostics with secrets removed."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from . import DoorbellConfigEntry
from .const import CONF_ENCRYPTION_KEY, CONF_KEY_ID

TO_REDACT = {CONF_ENCRYPTION_KEY, CONF_KEY_ID}


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: DoorbellConfigEntry) -> dict[str, Any]:
    hub = entry.runtime_data
    return {
        "entry": async_redact_data(dict(entry.data), TO_REDACT),
        "options": dict(entry.options),
        "state": asdict(hub.state),
        "secondary_id": f"0x{hub.bridge.client.id:04x}",
        "rtsp_clients": len(hub.bridge.rtsp.sessions),
    }
