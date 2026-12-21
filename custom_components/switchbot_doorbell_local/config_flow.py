"""Config flow: monitor IP, its Bluetooth address and its BLE encryption key."""

from __future__ import annotations

import asyncio
from ipaddress import IPv4Address
import logging
import re
import secrets
from typing import Any

from switchbot import SwitchbotAuthenticationError, SwitchbotLock

try:
    import probatio as vol
except ImportError:  # Older Home Assistant releases
    import voluptuous as vol

from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .const import (
    CONF_BLE_ADDRESS,
    CONF_ENCRYPTION_KEY,
    CONF_KEY_ID,
    CONF_REPEATER_MAC,
    CONF_TALK_VOLUME,
    DEFAULT_TALK_VOLUME,
    DOMAIN,
)
from .protocol.blekey import BleKeyError, fetch_repeater_info
from .protocol.handshake import HandshakeError, handshake

_LOGGER = logging.getLogger(__name__)

SWITCHBOT_MANUFACTURER_ID = 2409
MAC_RE = re.compile(r"(?:[0-9A-F]{2}:){5}[0-9A-F]{2}")


def _monitor_ip(value: str) -> str | None:
    """Use only a usable unicast address when discovering the monitor over BLE."""
    try:
        address = IPv4Address(value.strip())
    except ValueError:
        return None
    if address.is_unspecified or address.is_loopback or address.is_multicast or address.is_reserved:
        return None
    return str(address)


def _random_repeater_mac() -> str:
    mac = bytearray(secrets.token_bytes(6))
    mac[0] = (mac[0] & 0xFC) | 0x02  # locally administered, unicast
    if mac[4] == 0 and mac[5] == 0:
        mac[5] = 1  # id 0 means "nobody" for the master
    return ":".join(f"{b:02X}" for b in mac)


class DoorbellConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up the doorbell kit as a local secondary monitor."""

    VERSION = 1

    def __init__(self) -> None:
        self._data: dict[str, Any] = {}

    @staticmethod
    @callback
    def async_get_options_flow(entry) -> OptionsFlow:
        return DoorbellOptionsFlow()

    def _ble_choices(self) -> list[dict[str, str]]:
        found = {}
        for info in bluetooth.async_discovered_service_info(self.hass, connectable=True):
            if SWITCHBOT_MANUFACTURER_ID in info.manufacturer_data:
                address = info.address.upper()
                found[address] = f"{info.name} ({address})" if info.name and info.name != address else address
        return [{"value": addr, "label": found[addr]} for addr in sorted(found)]

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            address = user_input[CONF_BLE_ADDRESS].strip().upper().replace("-", ":")
            if re.fullmatch(r"[0-9A-F]{12}", address):
                address = ":".join(address[i:i+2] for i in range(0, 12, 2))
            if not MAC_RE.fullmatch(address):
                errors[CONF_BLE_ADDRESS] = "invalid_mac"
            elif not bluetooth.async_ble_device_from_address(self.hass, address, connectable=True):
                errors[CONF_BLE_ADDRESS] = "ble_not_found"
            else:
                await self.async_set_unique_id(address)
                self._abort_if_unique_id_configured()
                self._data = {CONF_HOST: user_input.get(CONF_HOST, "").strip(), CONF_BLE_ADDRESS: address}
                return await self.async_step_key_source()
        choices = self._ble_choices()
        address_selector = (
            SelectSelector(SelectSelectorConfig(options=choices, custom_value=True, mode=SelectSelectorMode.DROPDOWN))
            if choices
            else TextSelector()
        )
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {vol.Required(CONF_BLE_ADDRESS): address_selector, vol.Optional(CONF_HOST): TextSelector()}
            ),
            errors=errors,
        )

    async def async_step_key_source(self, user_input=None) -> ConfigFlowResult:
        return self.async_show_menu(step_id="key_source", menu_options=["account", "manual_key"])

    async def async_step_manual_key(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return await self._validate_and_create(user_input, "manual_key")
        return self._manual_form({})

    async def async_step_account(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Fetch the monitor's BLE key once from the SwitchBot account (password not stored)."""
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                async with asyncio.timeout(30):
                    info = await SwitchbotLock.async_retrieve_encryption_key(
                        async_get_clientsession(self.hass),
                        self._data[CONF_BLE_ADDRESS],
                        user_input[CONF_USERNAME].strip(),
                        user_input[CONF_PASSWORD],
                    )
            except SwitchbotAuthenticationError:
                errors["base"] = "invalid_auth"
            except Exception as err:  # noqa: BLE001 - library raises several types
                _LOGGER.debug("Key retrieval failed (%s)", type(err).__name__)
                errors["base"] = "account_failed"
            else:
                return await self._validate_and_create(info, "account")
        return self._account_form(errors)

    def _account_form(self, errors: dict[str, str]) -> ConfigFlowResult:
        return self.async_show_form(
            step_id="account",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_USERNAME): TextSelector(TextSelectorConfig(type=TextSelectorType.EMAIL)),
                    vol.Required(CONF_PASSWORD): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
                }
            ),
            errors=errors,
        )

    async def _validate_and_create(self, details: dict, step: str) -> ConfigFlowResult:
        form = self._account_form if step == "account" else self._manual_form
        key_id = details.get(CONF_KEY_ID) if isinstance(details, dict) else None
        enc = details.get(CONF_ENCRYPTION_KEY) if isinstance(details, dict) else None
        if not (
            isinstance(key_id, str) and re.fullmatch(r"[0-9a-fA-F]{2}", key_id.strip())
            and isinstance(enc, str) and re.fullmatch(r"[0-9a-fA-F]{32}", enc.strip())
        ):
            return form({"base": "account_failed" if step == "account" else "invalid_key_format"})
        key_id, enc = key_id.strip().lower(), enc.strip().lower()
        address = self._data[CONF_BLE_ADDRESS]
        ble_device = bluetooth.async_ble_device_from_address(
            self.hass, address, connectable=True
        )
        if ble_device is None:
            return form({"base": "ble_not_found"})
        repeater_mac = _random_repeater_mac()
        try:
            info = await fetch_repeater_info(ble_device, key_id, enc)
            host = self._data[CONF_HOST] or _monitor_ip(info.master_ip)
            if not host:
                return form({"base": "no_monitor_ip"})
            await handshake(host, info.key, bytes.fromhex(repeater_mac.replace(":", "")))
        except BleKeyError:
            return form({"base": "ble_refused"})
        except (HandshakeError, OSError):
            return form({"base": "cannot_connect"})
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("Monitor validation failed (%s)", type(err).__name__)
            return form({"base": "unknown"})
        return self.async_create_entry(
            title=f"SwitchBot Video Doorbell ({address[-5:]})",
            data={
                CONF_HOST: host,
                CONF_BLE_ADDRESS: address,
                CONF_KEY_ID: key_id,
                CONF_ENCRYPTION_KEY: enc,
                CONF_REPEATER_MAC: repeater_mac,
            },
        )

    def _manual_form(self, errors: dict) -> ConfigFlowResult:
        return self.async_show_form(
            step_id="manual_key",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_KEY_ID): TextSelector(),
                    vol.Required(CONF_ENCRYPTION_KEY): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
                }
            ),
            errors=errors,
        )


class DoorbellOptionsFlow(OptionsFlow):
    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data={CONF_TALK_VOLUME: int(user_input[CONF_TALK_VOLUME])})
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_TALK_VOLUME,
                        default=self.config_entry.options.get(CONF_TALK_VOLUME, DEFAULT_TALK_VOLUME),
                    ): NumberSelector(NumberSelectorConfig(min=1, max=10, step=1))
                }
            ),
        )
