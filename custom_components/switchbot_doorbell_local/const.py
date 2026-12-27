"""Constants for the SwitchBot Video Doorbell (Local) integration."""

from __future__ import annotations

DOMAIN = "switchbot_doorbell_local"

CONF_BLE_ADDRESS = "ble_address"
CONF_KEY_ID = "key_id"
CONF_ENCRYPTION_KEY = "encryption_key"
CONF_REPEATER_MAC = "repeater_mac"
CONF_TALK_VOLUME = "talk_volume"
CONF_MONITOR_TIMEOUT = "monitor_timeout"
CONF_AUTO_MONITOR = "auto_monitor"
CONF_CAMERA_URL = "camera_account_url"
CONF_DOORBELL_ID = "doorbell_id"
# SwitchBot BLE service data: the first byte (low 7 bits) is the model.
SWITCHBOT_SERVICE_UUID = "0000fd3d-0000-1000-8000-00805f9b34fb"
MODEL_OUTDOOR_DOORBELL = 0x39
CONF_CAMERA_USERNAME = "camera_account_username"
CONF_CAMERA_PASSWORD = "camera_account_password"
CONF_CAMERA_INFO = "camera_account_info"
CONF_CAMERA_STREAMS = "camera_account_streams"

DEFAULT_TALK_VOLUME = 5
DEFAULT_MONITOR_TIMEOUT = 120

EVENT_RING = f"{DOMAIN}_ring"


def signal_state(entry_id: str) -> str:
    return f"{DOMAIN}_{entry_id}_state"


def signal_ring(entry_id: str) -> str:
    return f"{DOMAIN}_{entry_id}_ring"
