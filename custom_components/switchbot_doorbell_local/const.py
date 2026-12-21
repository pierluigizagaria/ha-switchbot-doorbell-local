"""Constants for the SwitchBot Video Doorbell (Local) integration."""

from __future__ import annotations

DOMAIN = "switchbot_doorbell_local"

CONF_BLE_ADDRESS = "ble_address"
CONF_KEY_ID = "key_id"
CONF_ENCRYPTION_KEY = "encryption_key"
CONF_REPEATER_MAC = "repeater_mac"
CONF_TALK_VOLUME = "talk_volume"

DEFAULT_TALK_VOLUME = 5

EVENT_RING = f"{DOMAIN}_ring"


def signal_state(entry_id: str) -> str:
    return f"{DOMAIN}_{entry_id}_state"


def signal_ring(entry_id: str) -> str:
    return f"{DOMAIN}_{entry_id}_ring"
