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
CONF_UNLOCK_KEY = "unlock_key"
CONF_UNLOCK_LOCK_MAC = "unlock_lock_mac"
CONF_UNLOCK_LOCK_KEY = "unlock_lock_key"
CONF_TURN_KEY_ID = "turn_key_id"
CONF_TURN_API_TOKEN = "turn_api_token"

DEFAULT_TALK_VOLUME = 5
DEFAULT_MONITOR_TIMEOUT = 120

EVENT_RING = f"{DOMAIN}_ring"
EVENT_UNLOCK_KEY = f"{DOMAIN}_unlock_key"
# Event types of the lock key entity.
ACTION_UNLOCK = "unlock"
ACTION_LOCK = "lock"


def signal_state(entry_id: str) -> str:
    return f"{DOMAIN}_{entry_id}_state"


def signal_ring(entry_id: str) -> str:
    return f"{DOMAIN}_{entry_id}_ring"


def signal_unlock_key(entry_id: str) -> str:
    return f"{DOMAIN}_{entry_id}_unlock_key"
