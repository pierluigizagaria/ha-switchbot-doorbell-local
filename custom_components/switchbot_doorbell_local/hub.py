"""Runs the secondary-monitor bridge inside Home Assistant."""

from __future__ import annotations

import asyncio
import logging
import secrets
from datetime import timedelta

from homeassistant.components import bluetooth, persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval

from .const import (
    CONF_TURN_API_TOKEN,
    CONF_TURN_KEY_ID,
    CONF_AUTO_MONITOR,
    CONF_BLE_ADDRESS,
    CONF_ENCRYPTION_KEY,
    CONF_KEY_ID,
    CONF_MONITOR_TIMEOUT,
    CONF_REPEATER_MAC,
    CONF_TALK_VOLUME,
    CONF_UNLOCK_KEY,
    CONF_UNLOCK_LOCK_KEY,
    CONF_UNLOCK_LOCK_MAC,
    DEFAULT_MONITOR_TIMEOUT,
    DEFAULT_TALK_VOLUME,
    DOMAIN,
    EVENT_RING,
    ACTION_LOCK,
    ACTION_UNLOCK,
    EVENT_UNLOCK_KEY,
    signal_ring,
    signal_state,
    signal_unlock_key,
)
from .protocol.blekey import bind_lock, fetch_repeater_info
from .protocol.bridge import DoorbellBridge
from .protocol.client import DoorbellState
from .protocol.turn import CloudflareTurn
from .protocol.lockemu import KIND_INVALID, KIND_IV, KIND_LOCK, KIND_LOCKOUT, KIND_UNLOCK, LockEmulator

_LOGGER = logging.getLogger(__name__)

SNAPSHOT_DELAY = 2.0
BIND_RETRY = 60.0
BIND_ATTEMPTS = 10
# Like the lock's auto-lock: report it locked again after an unlock.
RELOCK_DELAY = 5.0
LOCKOUT_MINUTES = 5
PERIPHERAL_ATTEMPTS = 6
PERIPHERAL_RETRY = 20.0
# Seconds between re-registrations of the lock advertisement.
WATCHDOG_INTERVAL = 15


class DoorbellHub:
    """Owns the bridge and the latest state/snapshot."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self._key: str | None = None
        self._key_lock = asyncio.Lock()
        self.last_image: bytes | None = None
        self.options = dict(entry.options)
        self._bind_task: asyncio.Task | None = None
        self._peripheral = None
        self._unsub_watchdog = None
        self._emulator: LockEmulator | None = None
        self._snapshot_task: asyncio.Task | None = None
        self._warning_id = f"{DOMAIN}_battery_{entry.entry_id}"
        self._warning_active = False
        data = entry.data
        self.ble_address: str = data[CONF_BLE_ADDRESS].upper()
        self.unlock_key: bool = entry.options.get(CONF_UNLOCK_KEY, False)
        self.turn: CloudflareTurn | None = None
        self.bridge = DoorbellBridge(
            data[CONF_HOST],
            bytes.fromhex(data[CONF_REPEATER_MAC].replace(":", "")),
            self._key_provider,
            rtsp_host="127.0.0.1",
            rtsp_port=0,
            talk_volume=entry.options.get(CONF_TALK_VOLUME, DEFAULT_TALK_VOLUME),
            monitor_timeout=entry.options.get(CONF_MONITOR_TIMEOUT, DEFAULT_MONITOR_TIMEOUT),
            auto_monitor=entry.options.get(CONF_AUTO_MONITOR, True),
            track_webrtc=True,
            on_monitor_warning=self._monitor_warning,
            on_state=self._on_state,
            on_ring=self._on_ring,
            on_unlock_key=self._on_unlock_key,
            hold_lock_ok=self.unlock_key,
        )

    @property
    def state(self) -> DoorbellState:
        return self.bridge.state

    @property
    def stream_url(self) -> str:
        return self.bridge.stream_url

    async def async_start(self) -> None:
        session = self.hass.data.get(DOMAIN, {}).pop(self.entry.data[CONF_REPEATER_MAC], None)
        if session is not None:
            self._key = session[0]
        await self.bridge.start(session)
        key_id = self.entry.options.get(CONF_TURN_KEY_ID)
        token = self.entry.options.get(CONF_TURN_API_TOKEN)
        if key_id and token:
            self.turn = CloudflareTurn(async_get_clientsession(self.hass), key_id, token)
            self.turn.start()
        if self.unlock_key:
            self._bind_task = self.hass.async_create_background_task(
                self._setup_unlock_key(), "switchbot_doorbell_local unlock key"
            )
        elif CONF_UNLOCK_LOCK_MAC in self.entry.data or CONF_UNLOCK_LOCK_KEY in self.entry.data:
            # Forget the binding: switching the option on again binds afresh.
            data = {
                k: v
                for k, v in self.entry.data.items()
                if k not in (CONF_UNLOCK_LOCK_MAC, CONF_UNLOCK_LOCK_KEY)
            }
            self.hass.config_entries.async_update_entry(self.entry, data=data)

    async def async_stop(self) -> None:
        if self.turn is not None:
            await self.turn.stop()
            self.turn = None
        if self._bind_task:
            self._bind_task.cancel()
            await asyncio.gather(self._bind_task, return_exceptions=True)
        if self._unsub_watchdog is not None:
            self._unsub_watchdog()
            self._unsub_watchdog = None
        if self._peripheral is not None:
            await self._peripheral.stop()
            self._peripheral = None
        if self._snapshot_task:
            self._snapshot_task.cancel()
            await asyncio.gather(self._snapshot_task, return_exceptions=True)
        await self.bridge.stop()

    @property
    def ble_lock(self) -> asyncio.Lock:
        """Held while the integration talks to the monitor over Bluetooth."""
        return self._key_lock

    async def _setup_unlock_key(self) -> None:
        """Make the monitor's unlock key report to Home Assistant.

        Preferred: this host's Bluetooth adapter poses as the lock, so the monitor
        connects here at once and shows a successful unlock. Otherwise the key is
        bound to an address where no lock exists, and the press is only known
        when the monitor gives up (about 10 seconds).
        """
        data = self.entry.data
        stored_key = data.get(CONF_UNLOCK_LOCK_KEY)
        key = bytes.fromhex(stored_key) if stored_key else secrets.token_bytes(16)
        address = err = None
        for attempt in range(1, PERIPHERAL_ATTEMPTS + 1):
            try:
                from .peripheral import LockPeripheral

                emulator = LockEmulator(key, self._on_lock_command)
                # BlueZ may refuse the short advertising interval, or be busy for a
                # while after a restart: the last attempts use its default interval.
                self._peripheral = LockPeripheral(
                    emulator,
                    fast=attempt <= PERIPHERAL_ATTEMPTS // 2,
                    monitor_address=self.ble_address,
                    reset_adapter=attempt == 2,
                )
                # Never while a key request holds the monitor's Bluetooth link.
                async with self._key_lock:
                    address = await self._peripheral.start()
                self._emulator = emulator
                # The monitor reaches this lock: a "lock abnormal" report is no
                # longer a key press (only a failed attempt to reach us).
                self.bridge.client.abnormal_is_press = False
                self._unsub_watchdog = async_track_time_interval(
                    self.hass, self._check_peripheral, timedelta(seconds=WATCHDOG_INTERVAL)
                )
                break
            except asyncio.CancelledError:
                raise
            except ImportError as exc:
                err = exc
                break
            except Exception as exc:  # noqa: BLE001
                err = exc
                self._peripheral = None
                _LOGGER.debug("Posing as the lock, attempt %d/%d: %s", attempt, PERIPHERAL_ATTEMPTS, exc)
                await asyncio.sleep(PERIPHERAL_RETRY)
        if address is None:
            self._peripheral = None
            _LOGGER.warning(
                "This host's Bluetooth adapter cannot pose as the monitor's lock (%s); "
                "the unlock key is reported about 10 seconds after a press",
                err,
            )
            if not data.get(CONF_UNLOCK_LOCK_MAC):
                # SwitchBot's address prefix, random rest: nothing answers there.
                await self._bind_unlock_key(bytes.fromhex("B0E9FE") + secrets.token_bytes(3), key)
            return
        if data.get(CONF_UNLOCK_LOCK_MAC) == address and stored_key:
            return
        await self._bind_unlock_key(bytes.fromhex(address.replace(":", "")), key)

    async def _check_peripheral(self, _now=None) -> None:
        """Restart the lock advertisement if the adapter dropped it."""
        peripheral = self._peripheral
        if peripheral is None or self._key_lock.locked():
            return
        try:
            async with self._key_lock:
                await peripheral.check()
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("Cannot advertise as the monitor's lock again: %s", exc)

    @callback
    def _on_lock_command(self, kind: str, plaintext: bytes) -> None:
        """A command from the monitor's Bluetooth chip to the lock we pose as."""
        if kind == KIND_INVALID:
            _LOGGER.debug("Rejected a frame sent to the lock this host poses as")
            return
        if kind == KIND_LOCKOUT:
            _LOGGER.warning(
                "Repeated invalid frames were sent to the lock this host poses as; "
                "ignoring lock commands for %d minutes",
                LOCKOUT_MINUTES,
            )
            persistent_notification.async_create(
                self.hass,
                "Something in Bluetooth range sent repeated invalid commands to the lock "
                f"that Home Assistant poses as for the indoor monitor. Lock and unlock "
                f"from the monitor are ignored for {LOCKOUT_MINUTES} minutes.",
                title=self.entry.title,
                notification_id=f"{DOMAIN}_lock_lockout_{self.entry.entry_id}",
            )
            return
        _LOGGER.debug("Lock command from the monitor: %s %s", kind, plaintext.hex() if kind != KIND_IV else "")
        if kind == KIND_UNLOCK:
            self.bridge.client.report_unlock_key()
            self.hass.loop.call_later(RELOCK_DELAY, self._relock)
        elif kind == KIND_LOCK:
            self._fire_lock_key(ACTION_LOCK)

    @callback
    def _relock(self) -> None:
        if self._emulator is not None:
            self._emulator.locked = True

    @property
    def lock_invalid_frames(self) -> int | None:
        return self._emulator.invalid_frames if self._emulator is not None else None

    @property
    def lock_lockouts(self) -> int | None:
        return self._emulator.lockouts if self._emulator is not None else None

    @property
    def lock_commands(self) -> int | None:
        """Commands from the monitor to this host posing as its lock (None: not posing)."""
        return self._emulator.commands if self._emulator is not None else None

    async def _bind_unlock_key(self, mac: bytes, key: bytes) -> None:
        """Bind the monitor's unlock key to ``mac`` with the shared ``key``."""
        for attempt in range(1, BIND_ATTEMPTS + 1):
            try:
                ble_device = bluetooth.async_ble_device_from_address(
                    self.hass, self.ble_address, connectable=True
                )
                if ble_device is None:
                    raise OSError("monitor not reachable by any Bluetooth adapter or proxy")
                # BlueZ refuses a second connection while the key request is running.
                async with self._key_lock:
                    slot = await bind_lock(
                        ble_device,
                        self.entry.data[CONF_KEY_ID],
                        self.entry.data[CONF_ENCRYPTION_KEY],
                        mac,
                        key,
                    )
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning(
                    "Could not bind the monitor's unlock key (attempt %d/%d): %s",
                    attempt, BIND_ATTEMPTS, err,
                )
                await asyncio.sleep(BIND_RETRY)
                continue
            address = ":".join(f"{b:02X}" for b in mac)
            _LOGGER.info("Monitor's unlock key bound to %s (slot %02x)", address, slot)
            self.hass.config_entries.async_update_entry(
                self.entry,
                data={**self.entry.data, CONF_UNLOCK_LOCK_MAC: address, CONF_UNLOCK_LOCK_KEY: key.hex()},
            )
            # A screen that showed "lock abnormal" takes the key back at once.
            self.bridge.client.send_lock_ok()
            return
        _LOGGER.error("Gave up binding the monitor's unlock key; reload the integration to retry")

    async def _key_provider(self, force: bool) -> str:
        """Secondary key: cached, or requested from the monitor over Bluetooth."""
        async with self._key_lock:
            if self._key and not force:
                return self._key
            ble_device = bluetooth.async_ble_device_from_address(
                self.hass, self.ble_address, connectable=True
            )
            if ble_device is None:
                raise OSError(
                    f"monitor {self.ble_address} is not reachable by any Bluetooth adapter or proxy"
                )
            _LOGGER.info("Requesting a secondary-monitor key over Bluetooth")
            info = await fetch_repeater_info(
                ble_device, self.entry.data[CONF_KEY_ID], self.entry.data[CONF_ENCRYPTION_KEY]
            )
            if info.master_ip != self.entry.data[CONF_HOST]:
                _LOGGER.warning(
                    "The monitor reports IP %s but the integration is configured with %s",
                    info.master_ip,
                    self.entry.data[CONF_HOST],
                )
            self._key = info.key
            return self._key

    @callback
    def _monitor_warning(self) -> None:
        self._warning_active = True
        message = (
            "Tra 15 secondi Home Assistant smetterà di mantenere attiva la diretta per "
            "risparmiare la batteria. Per continuare, chiudi la camera e riaprila dopo 15 secondi."
            if self.hass.config.language == "it" else
            "Home Assistant will stop keeping the video awake in 15 seconds to save battery. "
            "To continue, close the camera and reopen it after 15 seconds."
        )
        persistent_notification.async_create(
            self.hass, message, title=self.entry.title, notification_id=self._warning_id
        )

    @callback
    def _on_state(self, state: DoorbellState) -> None:
        if self._warning_active and not self.bridge.monitoring:
            persistent_notification.async_dismiss(self.hass, self._warning_id)
            self._warning_active = False
        async_dispatcher_send(self.hass, signal_state(self.entry.entry_id))

    def _event_data(self) -> dict:
        registry = dr.async_get(self.hass)
        identifier = (DOMAIN, self.ble_address)
        if hasattr(registry, "async_get_device_by_identifier"):
            device = registry.async_get_device_by_identifier(identifier, self.entry.entry_id)
        else:
            device = registry.async_get_device(identifiers={identifier})
        data = {"config_entry_id": self.entry.entry_id}
        if device is not None:
            data["device_id"] = device.id
        return data

    @callback
    def _on_ring(self) -> None:
        if self._snapshot_task is None:
            self._snapshot_task = self.hass.async_create_background_task(
                self._grab_snapshot(), "switchbot_doorbell_local snapshot"
            )
        self.hass.bus.async_fire(EVENT_RING, self._event_data())
        async_dispatcher_send(self.hass, signal_ring(self.entry.entry_id))

    @callback
    def _on_unlock_key(self) -> None:
        self._fire_lock_key(ACTION_UNLOCK)

    @callback
    def _fire_lock_key(self, action: str) -> None:
        _LOGGER.debug("Lock key on the monitor: %s", action)
        self.hass.bus.async_fire(EVENT_UNLOCK_KEY, {**self._event_data(), "action": action})
        async_dispatcher_send(self.hass, signal_unlock_key(self.entry.entry_id), action)

    async def _grab_snapshot(self) -> None:
        try:
            await asyncio.sleep(SNAPSHOT_DELAY)
            await self.async_snapshot()
        finally:
            self._snapshot_task = None

    async def async_snapshot(self) -> bytes | None:
        """One JPEG from the live stream (only while the doorbell is streaming)."""
        if not self.state.streaming:
            return self.last_image
        from haffmpeg.tools import IMAGE_JPEG, ImageFrame
        from homeassistant.components.ffmpeg import get_ffmpeg_manager

        ffmpeg = ImageFrame(get_ffmpeg_manager(self.hass).binary)
        image = await ffmpeg.get_image(
            f"-rtsp_transport tcp -i {self.stream_url}/snapshot", output_format=IMAGE_JPEG, timeout=8
        )
        if image:
            self.last_image = image
        return image or self.last_image
