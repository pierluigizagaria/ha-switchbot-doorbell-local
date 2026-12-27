"""Config flow: monitor IP, its Bluetooth address and its BLE encryption key."""

from __future__ import annotations

import asyncio
from ipaddress import IPv4Address
import logging
import re
import secrets
import time
from collections.abc import Mapping
from typing import Any

from switchbot import SwitchbotAuthenticationError, SwitchbotLock

try:
    import probatio as vol
except ImportError:  # Older Home Assistant releases
    import voluptuous as vol

from homeassistant.components import bluetooth
from homeassistant.components.application_credentials import ClientCredential
from homeassistant.config_entries import ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_ACCESS_TOKEN, CONF_HOST, CONF_PASSWORD, CONF_TOKEN, CONF_USERNAME
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.config_entry_oauth2_flow import AbstractOAuth2FlowHandler
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .const import (
    CONF_AUTO_MONITOR,
    CONF_CAMERA_INFO,
    CONF_CAMERA_STREAMS,
    CONF_CAMERA_PASSWORD,
    CONF_CAMERA_URL,
    CONF_CAMERA_USERNAME,
    CONF_BLE_ADDRESS,
    CONF_ENCRYPTION_KEY,
    CONF_KEY_ID,
    CONF_MONITOR_TIMEOUT,
    CONF_REPEATER_MAC,
    CONF_TALK_VOLUME,
    DEFAULT_MONITOR_TIMEOUT,
    DEFAULT_TALK_VOLUME,
    DOMAIN,
)
from .protocol.camera_account import (
    CameraAccountError,
    best_stream,
    stream_label,
    stream_name,
)
from .protocol.camera_account import discover as camera_account_discover
from .protocol.blekey import BleKeyError, fetch_repeater_info
from .protocol.handshake import HandshakeError, handshake

try:
    from homeassistant.components.switchbot.application_credentials import (
        async_get_auth_implementation as switchbot_oauth,
    )
    from homeassistant.components.switchbot.const import OAUTH_CLIENT_ID
except ImportError:  # Older Core versions lack the SwitchBot OAuth provider.
    switchbot_oauth = None

_LOGGER = logging.getLogger(__name__)

# How long the monitor session validated during setup can be handed to the integration.
SESSION_HANDOFF_SECONDS = 10
# Setup already uses these keys for the monitor and the SwitchBot sign-in.
SETUP_CAMERA_ERRORS = {
    "cannot_connect": "camera_unreachable",
    "invalid_auth": "camera_invalid_auth",
    "invalid_url": "camera_invalid_url",
}

SWITCHBOT_SERVICE = "0000fd3d-0000-1000-8000-00805f9b34fb"
INDOOR_MONITOR = 0x3A
MAC_RE = re.compile(r"(?:[0-9A-F]{2}:){5}[0-9A-F]{2}")


def _is_monitor(info: bluetooth.BluetoothServiceInfoBleak) -> bool:
    """Recognize the indoor monitor in normal operation, excluding the outdoor unit."""
    data = info.service_data.get(SWITCHBOT_SERVICE)
    return bool(info.connectable and data and (data[0] & 0x7F) == INDOOR_MONITOR)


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


class DoorbellConfigFlow(AbstractOAuth2FlowHandler, domain=DOMAIN):
    """Set up the doorbell kit as a local secondary monitor."""

    VERSION = 1
    DOMAIN = DOMAIN

    def __init__(self) -> None:
        super().__init__()
        self._data: dict[str, Any] = {}
        self._monitors: list[str] = []
        self._entry_data: dict[str, Any] = {}
        self._session: tuple | None = None
        self._streams: list = []

    @property
    def logger(self) -> logging.Logger:
        return _LOGGER

    @staticmethod
    @callback
    def async_get_options_flow(entry) -> OptionsFlow:
        return DoorbellOptionsFlow()

    async def async_step_bluetooth(
        self, discovery_info: bluetooth.BluetoothServiceInfoBleak
    ) -> ConfigFlowResult:
        """Offer a discovery card without connecting to the device or the cloud."""
        if not _is_monitor(discovery_info):
            return self.async_abort(reason="not_supported")
        address = discovery_info.address.upper()
        await self.async_set_unique_id(address)
        self._abort_if_unique_id_configured()
        self.context["title_placeholders"] = {"suffix": address[-5:]}
        self._monitors = [address]
        return self._show_monitors()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is None:
            if hasattr(bluetooth, "async_request_active_scan"):
                await bluetooth.async_request_active_scan(self.hass)
            configured = self._async_current_ids(include_ignore=False)
            self._monitors = sorted({
                info.address.upper()
                for info in bluetooth.async_discovered_service_info(self.hass, connectable=True)
                if _is_monitor(info) and info.address.upper() not in configured
            })
            if not self._monitors:
                return await self.async_step_no_monitors()
            return self._show_monitors()
        address = user_input[CONF_BLE_ADDRESS]
        if address == "manual":
            return await self.async_step_manual_address()
        if address not in self._monitors or bluetooth.async_ble_device_from_address(
            self.hass, address, connectable=True
        ) is None:
            return self._show_monitors({CONF_BLE_ADDRESS: "ble_not_found"})
        return await self._select_monitor(address)

    async def async_step_no_monitors(self, user_input=None) -> ConfigFlowResult:
        return self.async_show_menu(step_id="no_monitors", menu_options=["user", "manual_address"])

    def _show_monitors(self, errors: dict[str, str] | None = None) -> ConfigFlowResult:
        choices = [
            {"value": address, "label": f"SwitchBot Video Doorbell ({address[-5:]})"}
            for address in self._monitors
        ]
        choices.append({"value": "manual", "label": "Manual"})
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema({
                vol.Required(CONF_BLE_ADDRESS): SelectSelector(SelectSelectorConfig(
                    options=choices, mode=SelectSelectorMode.LIST, translation_key="monitor"
                ))
            }),
            errors=errors or {},
        )

    async def async_step_manual_address(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            address = user_input[CONF_BLE_ADDRESS].strip().upper().replace("-", ":")
            if re.fullmatch(r"[0-9A-F]{12}", address):
                address = ":".join(address[i : i + 2] for i in range(0, 12, 2))
            if not MAC_RE.fullmatch(address):
                errors[CONF_BLE_ADDRESS] = "invalid_mac"
            elif not bluetooth.async_ble_device_from_address(self.hass, address, connectable=True):
                errors[CONF_BLE_ADDRESS] = "ble_not_found"
            else:
                return await self._select_monitor(address, user_input.get(CONF_HOST, "").strip())
        return self.async_show_form(
            step_id="manual_address",
            data_schema=vol.Schema(
                {vol.Required(CONF_BLE_ADDRESS): TextSelector(), vol.Optional(CONF_HOST): TextSelector()}
            ),
        )

    async def _select_monitor(self, address: str, host: str = "") -> ConfigFlowResult:
        await self.async_set_unique_id(address, raise_on_progress=False)
        self._abort_if_unique_id_configured()
        self._data = {CONF_HOST: host, CONF_BLE_ADDRESS: address}
        return await self.async_step_key_source()

    async def async_step_key_source(self, user_input=None) -> ConfigFlowResult:
        methods = ["account", "manual_key"]
        if switchbot_oauth and hasattr(SwitchbotLock, "async_retrieve_encryption_key_by_token"):
            methods.insert(0, "oauth_login")
        return self.async_show_menu(
            step_id="key_source",
            menu_options=methods,
            description_placeholders={"suffix": self._data[CONF_BLE_ADDRESS][-5:]},
        )

    async def async_step_oauth_login(self, user_input=None) -> ConfigFlowResult:
        """Ask HA's built-in SwitchBot provider for a fresh browser authorization."""
        if switchbot_oauth is None:
            return self.async_abort(reason="oauth_unavailable")
        self.flow_impl = await switchbot_oauth(
            self.hass, DOMAIN, ClientCredential(OAUTH_CLIENT_ID, "", name="SwitchBot")
        )
        return await self.async_step_auth()

    async def async_oauth_create_entry(self, data: dict[str, Any]) -> ConfigFlowResult:
        """Use the grant only for this monitor. Persist neither tokens nor the callback."""
        self.external_data = None
        token = data[CONF_TOKEN].get(CONF_ACCESS_TOKEN)
        if not isinstance(token, str) or not token:
            return self.async_abort(reason="oauth_error")
        try:
            async with asyncio.timeout(30):
                details = await SwitchbotLock.async_retrieve_encryption_key_by_token(
                    async_get_clientsession(self.hass), self._data[CONF_BLE_ADDRESS], token
                )
        except SwitchbotAuthenticationError:
            return self.async_abort(reason="oauth_unauthorized")
        except Exception as err:  # noqa: BLE001 - never include provider responses in logs
            _LOGGER.debug("SwitchBot OAuth key request failed (%s)", type(err).__name__)
            return self.async_abort(reason="key_unavailable")
        return await self._validate_and_create(details, "oauth_login")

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
        )

    async def _validate_and_create(self, details: dict, step: str) -> ConfigFlowResult:
        def fail(reason: str) -> ConfigFlowResult:
            if step == "oauth_login":
                return self.async_abort(reason=reason)
            form = self._account_form if step == "account" else self._manual_form
            return form({"base": reason})

        key_id = details.get(CONF_KEY_ID) if isinstance(details, dict) else None
        enc = details.get(CONF_ENCRYPTION_KEY) if isinstance(details, dict) else None
        if not (
            isinstance(key_id, str) and re.fullmatch(r"[0-9a-fA-F]{2}", key_id.strip())
            and isinstance(enc, str) and re.fullmatch(r"[0-9a-fA-F]{32}", enc.strip())
        ):
            if step == "oauth_login":
                return fail("key_unavailable")
            return fail("account_failed" if step == "account" else "invalid_key_format")
        key_id, enc = key_id.strip().lower(), enc.strip().lower()
        address = self._data[CONF_BLE_ADDRESS]
        ble_device = bluetooth.async_ble_device_from_address(
            self.hass, address, connectable=True
        )
        if ble_device is None:
            return fail("ble_not_found")
        repeater_mac = _random_repeater_mac()
        try:
            info = await fetch_repeater_info(ble_device, key_id, enc)
            host = self._data[CONF_HOST] or _monitor_ip(info.master_ip)
            if not host:
                return fail("no_monitor_ip")
            iv = await handshake(host, info.key, bytes.fromhex(repeater_mac.replace(":", "")))
        except BleKeyError:
            return fail("ble_refused")
        except (HandshakeError, OSError):
            return fail("cannot_connect")
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("Monitor validation failed (%s)", type(err).__name__)
            return fail("unknown")
        self._entry_data = {
            CONF_HOST: host,
            CONF_BLE_ADDRESS: address,
            CONF_KEY_ID: key_id,
            CONF_ENCRYPTION_KEY: enc,
            CONF_REPEATER_MAC: repeater_mac,
        }
        self._session = (info.key, iv, time.monotonic())
        return await self.async_step_camera_account()

    async def async_step_camera_account(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Optional: the monitor's own higher-resolution stream (Camera Account)."""
        errors: dict[str, str] = {}
        if user_input is not None:
            if not (user_input.get(CONF_CAMERA_URL) or "").strip():
                return self._finish({})
            try:
                self._streams = await camera_account_discover(
                    user_input[CONF_CAMERA_URL], user_input.get(CONF_CAMERA_USERNAME, ""),
                    user_input.get(CONF_CAMERA_PASSWORD, ""),
                )
            except CameraAccountError as err:
                errors[CONF_CAMERA_URL] = SETUP_CAMERA_ERRORS[err.reason]
            except Exception as err:  # noqa: BLE001
                _LOGGER.error("Camera Account check failed (%s)", type(err).__name__)
                errors[CONF_CAMERA_URL] = "unknown"
            else:
                return await self.async_step_camera_quality()
        return self.async_show_form(
            step_id="camera_account", data_schema=camera_account_schema(user_input or {}), errors=errors,
            last_step=False,
        )

    async def async_step_camera_quality(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self._finish(camera_options(*pick_stream(self._streams, user_input), self._streams))
        return self.async_show_form(
            step_id="camera_quality", data_schema=quality_schema(self._streams),
            description_placeholders={"streams": streams_text(self._streams)},
        )

    def _finish(self, options: dict[str, Any]) -> ConfigFlowResult:
        key, iv, validated = self._session
        self._session = None
        # Hand off the validated session once, without putting it in entry.data, and only
        # while it is fresh. Otherwise the integration asks the monitor for a new key.
        if time.monotonic() - validated < SESSION_HANDOFF_SECONDS:
            pending = self.hass.data.setdefault(DOMAIN, {})
            repeater_mac = self._entry_data[CONF_REPEATER_MAC]
            pending[repeater_mac] = (key, iv)
            self.hass.loop.call_later(10, pending.pop, repeater_mac, None)
        return self.async_create_entry(
            title=f"SwitchBot Video Doorbell ({self._entry_data[CONF_BLE_ADDRESS][-5:]})",
            data=self._entry_data,
            options=options,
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
        )


class DoorbellOptionsFlow(OptionsFlow):
    def __init__(self) -> None:
        self._options: dict[str, Any] = {}
        self._streams: list = []

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        current = self.config_entry.options
        errors: dict[str, str] = {}
        if user_input is not None:
            self._options = {
                CONF_TALK_VOLUME: int(user_input[CONF_TALK_VOLUME]),
                CONF_AUTO_MONITOR: user_input[CONF_AUTO_MONITOR],
                CONF_MONITOR_TIMEOUT: int(user_input[CONF_MONITOR_TIMEOUT]),
            }
            url = (user_input.get(CONF_CAMERA_URL) or "").strip()
            if not url:
                return self.async_create_entry(data=self._options)
            unchanged = (
                url == current.get(CONF_CAMERA_URL)
                and (user_input.get(CONF_CAMERA_USERNAME) or "").strip() == current.get(CONF_CAMERA_USERNAME, "")
                and not user_input.get(CONF_CAMERA_PASSWORD)
            )
            if unchanged:
                # Only the other options changed: keep the checked stream, don't wake the doorbell.
                kept = {key: current[key] for key in CAMERA_KEYS if key in current}
                return self.async_create_entry(data={**self._options, **kept})
            try:
                self._streams = await camera_account_discover(
                    url,
                    user_input.get(CONF_CAMERA_USERNAME, ""),
                    user_input.get(CONF_CAMERA_PASSWORD, ""),
                    # The password field is never prefilled: blank keeps the saved one.
                    current.get(CONF_CAMERA_PASSWORD, ""),
                )
            except CameraAccountError as err:
                errors[CONF_CAMERA_URL] = err.reason
            except Exception as err:  # noqa: BLE001
                _LOGGER.error("Camera Account check failed (%s)", type(err).__name__)
                errors[CONF_CAMERA_URL] = "unknown"
            else:
                return await self.async_step_camera_quality()
        values = user_input or current
        schema = {
            vol.Required(
                CONF_TALK_VOLUME, default=values.get(CONF_TALK_VOLUME, DEFAULT_TALK_VOLUME),
            ): NumberSelector(NumberSelectorConfig(min=1, max=10, step=1)),
            vol.Required(CONF_AUTO_MONITOR, default=values.get(CONF_AUTO_MONITOR, True)): BooleanSelector(),
            vol.Required(
                CONF_MONITOR_TIMEOUT, default=values.get(CONF_MONITOR_TIMEOUT, DEFAULT_MONITOR_TIMEOUT),
            ): NumberSelector(NumberSelectorConfig(min=30, max=300, step=30, unit_of_measurement="s")),
        }
        schema.update(camera_account_schema(values).schema)
        return self.async_show_form(step_id="init", data_schema=vol.Schema(schema), errors=errors)

    async def async_step_camera_quality(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self._save(*pick_stream(self._streams, user_input))
        default = self.config_entry.options.get(CONF_CAMERA_URL)
        return self.async_show_form(
            step_id="camera_quality", data_schema=quality_schema(self._streams, default),
            description_placeholders={"streams": streams_text(self._streams)},
        )

    def _save(self, stream, info) -> ConfigFlowResult:
        return self.async_create_entry(data={**self._options, **camera_options(stream, info, self._streams)})


# -- Camera Account helpers shared by setup and options ----------------------

CONF_STREAM = "stream"
CAMERA_KEYS = (CONF_CAMERA_URL, CONF_CAMERA_USERNAME, CONF_CAMERA_PASSWORD, CONF_CAMERA_INFO, CONF_CAMERA_STREAMS)


def camera_account_schema(values: Mapping[str, Any]) -> vol.Schema:
    return vol.Schema(
        {
            vol.Optional(
                CONF_CAMERA_URL, description={"suggested_value": values.get(CONF_CAMERA_URL, "")}
            ): TextSelector(TextSelectorConfig(type=TextSelectorType.URL)),
            vol.Optional(
                CONF_CAMERA_USERNAME, description={"suggested_value": values.get(CONF_CAMERA_USERNAME, "")}
            ): TextSelector(),
            vol.Optional(CONF_CAMERA_PASSWORD): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
        }
    )


def quality_schema(streams: list, default: str | None = None) -> vol.Schema:
    options = [SelectOptionDict(value=stream.url, label=stream_label(stream, info)) for stream, info in streams]
    urls = [stream.url for stream, _ in streams]
    if default not in urls:
        default = best_stream(streams)[0].url
    return vol.Schema(
        {
            vol.Required(CONF_STREAM, default=default): SelectSelector(
                SelectSelectorConfig(options=options, mode=SelectSelectorMode.LIST)
            )
        }
    )


def streams_text(streams: list) -> str:
    return "\n".join(f"- {stream_label(stream, info)}" for stream, info in streams)


def pick_stream(streams: list, user_input: Mapping[str, Any]):
    chosen = user_input.get(CONF_STREAM)
    for stream, info in streams:
        if stream.url == chosen:
            return stream, info
    return best_stream(streams)


def camera_options(stream, info, streams: list) -> dict[str, Any]:
    return {
        CONF_CAMERA_URL: stream.url,
        CONF_CAMERA_USERNAME: stream.username,
        CONF_CAMERA_PASSWORD: stream.password,
        CONF_CAMERA_INFO: {"path": stream_name(stream), **info.as_dict()},
        CONF_CAMERA_STREAMS: [{"path": stream_name(s), **i.as_dict()} for s, i in streams],
    }
