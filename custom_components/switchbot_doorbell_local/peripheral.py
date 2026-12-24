"""Home Assistant's own Bluetooth adapter posing as a SwitchBot lock (BlueZ).

Registers, over D-Bus, a GATT application with the SwitchBot service and a
connectable advertisement shaped like a SwitchBot lock's, on the adapter's
public address. The monitor's unlock key is then bound to that address, so the
monitor's Bluetooth chip connects here when the key is pressed.

Linux / BlueZ only. No postponed annotations here: dbus-fast reads the D-Bus
signatures from them.
"""

import asyncio
import time
import logging

from dbus_fast import BusType, Message, MessageType, Variant
from dbus_fast.aio import MessageBus
from dbus_fast.service import PropertyAccess, ServiceInterface, dbus_property, method

from .protocol.lockemu import LockEmulator

_LOGGER = logging.getLogger(__name__)

BLUEZ = "org.bluez"
SERVICE_UUID = "cba20d00-224d-11e6-9fb8-0002a5d5c51b"
RX_UUID = "cba20002-224d-11e6-9fb8-0002a5d5c51b"
TX_UUID = "cba20003-224d-11e6-9fb8-0002a5d5c51b"
FD3D_UUID = "0000fd3d-0000-1000-8000-00805f9b34fb"
SWITCHBOT_COMPANY_ID = 0x0969
# A SwitchBot Lock Ultra's advertisement, after its address.
LOCK_MFR_TAIL = bytes.fromhex("23b200260000")
LOCK_SERVICE_DATA = bytes.fromhex("0080260010a5b8")

ROOT = "/io/github/switchbot_doorbell_local"
APP_PATH = ROOT + "/lock"
SERVICE_PATH = APP_PATH + "/service0"
RX_PATH = SERVICE_PATH + "/char0"
TX_PATH = SERVICE_PATH + "/char1"
ADV_PATH = ROOT + "/advertisement0"
ADV_MIN_INTERVAL_MS = 30
ADV_MAX_INTERVAL_MS = 60


# Seconds between adapter restarts the watchdog may do.
RESET_INTERVAL = 600.0
# Tries, and seconds between them, before the watchdog restarts the adapter.
REGISTER_ATTEMPTS = 3
REGISTER_RETRY = 3.0


class PeripheralError(Exception):
    """The adapter could not act as a lock."""


class _Service(ServiceInterface):
    def __init__(self) -> None:
        super().__init__("org.bluez.GattService1")

    @dbus_property(access=PropertyAccess.READ)
    def UUID(self) -> "s":  # noqa: N802
        return SERVICE_UUID

    @dbus_property(access=PropertyAccess.READ)
    def Primary(self) -> "b":  # noqa: N802
        return True


class _Characteristic(ServiceInterface):
    def __init__(self, uuid: str, flags: list, on_write=None) -> None:
        super().__init__("org.bluez.GattCharacteristic1")
        self._uuid = uuid
        self._flags = flags
        self._on_write = on_write
        self._value = b""
        self.notifying = False

    @dbus_property(access=PropertyAccess.READ)
    def UUID(self) -> "s":  # noqa: N802
        return self._uuid

    @dbus_property(access=PropertyAccess.READ)
    def Service(self) -> "o":  # noqa: N802
        return SERVICE_PATH

    @dbus_property(access=PropertyAccess.READ)
    def Flags(self) -> "as":  # noqa: N802
        return self._flags

    @dbus_property(access=PropertyAccess.READ)
    def Value(self) -> "ay":  # noqa: N802
        return self._value

    @method()
    def ReadValue(self, options: "a{sv}") -> "ay":  # noqa: N802
        return self._value

    @method()
    def WriteValue(self, value: "ay", options: "a{sv}"):  # noqa: N802
        if self._on_write:
            device = options.get("device")
            self._on_write(bytes(value), device.value if device is not None else None)

    @method()
    def StartNotify(self):  # noqa: N802
        self.notifying = True

    @method()
    def StopNotify(self):  # noqa: N802
        self.notifying = False

    def notify(self, value: bytes) -> None:
        self._value = value
        self.emit_properties_changed({"Value": value})


class _Advertisement(ServiceInterface):
    def __init__(self, address: bytes) -> None:
        super().__init__("org.bluez.LEAdvertisement1")
        self._mfr = address + LOCK_MFR_TAIL

    @dbus_property(access=PropertyAccess.READ)
    def Type(self) -> "s":  # noqa: N802
        return "peripheral"

    @dbus_property(access=PropertyAccess.READ)
    def ManufacturerData(self) -> "a{qv}":  # noqa: N802
        return {SWITCHBOT_COMPANY_ID: Variant("ay", self._mfr)}

    @dbus_property(access=PropertyAccess.READ)
    def ServiceData(self) -> "a{sv}":  # noqa: N802
        return {FD3D_UUID: Variant("ay", LOCK_SERVICE_DATA)}

    @method()
    def Release(self):  # noqa: N802
        _LOGGER.debug("BlueZ released the lock advertisement")


class _FastAdvertisement(_Advertisement):
    # BlueZ otherwise advertises every 1.28 s: the monitor's chip has to see the
    # lock before connecting, so a short interval shortens the unlock. Ignored by
    # a BlueZ without these (experimental before 5.70) properties.
    @dbus_property(access=PropertyAccess.READ)
    def MinInterval(self) -> "u":  # noqa: N802
        return ADV_MIN_INTERVAL_MS

    @dbus_property(access=PropertyAccess.READ)
    def MaxInterval(self) -> "u":  # noqa: N802
        return ADV_MAX_INTERVAL_MS


class LockPeripheral:
    """The adapter, its GATT application and its advertisement."""

    def __init__(
        self,
        emulator: LockEmulator,
        adapter: str | None = None,
        fast: bool = True,
        monitor_address: str | None = None,
        reset_adapter: bool = False,
    ) -> None:
        self._emulator = emulator
        self._reset_adapter = reset_adapter
        self._fast = fast
        self._monitor_address = monitor_address
        self._adapter_name = adapter
        self._bus: MessageBus | None = None
        self._adapter_path: str | None = None
        self.address: str | None = None
        self._tasks: set = set()
        self._last_reset: float | None = None
        self._tx = _Characteristic(TX_UUID, ["notify"])
        self._rx = _Characteristic(RX_UUID, ["write", "write-without-response"], self._on_write)

    def _on_write(self, frame: bytes, device: str | None) -> None:
        try:
            reply = self._emulator.handle(frame)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Could not answer the monitor's lock command")
            reply, rejected = b"\x01", True
        else:
            rejected = self._emulator.last_rejected
        self._tx.notify(reply)
        if rejected and device:
            # Whoever sent a frame the monitor never sends: drop the link.
            task = asyncio.get_running_loop().create_task(self._disconnect(device))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def _disconnect(self, device: str) -> None:
        try:
            await self._call(device, "org.bluez.Device1", "Disconnect")
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Could not drop %s: %s", device, err)

    async def _call(self, path: str, interface: str, member: str, signature: str = "", body=None):
        assert self._bus is not None
        reply = await self._bus.call(
            Message(
                destination=BLUEZ,
                path=path,
                interface=interface,
                member=member,
                signature=signature,
                body=body or [],
            )
        )
        if reply.message_type == MessageType.ERROR:
            raise PeripheralError(f"{member}: {reply.error_name} {reply.body}")
        return reply.body

    async def start(self) -> str:
        """Advertise as a lock; return the adapter's public address."""
        self._bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
        objects = (await self._call("/", "org.freedesktop.DBus.ObjectManager", "GetManagedObjects"))[0]
        for path, interfaces in sorted(objects.items()):
            adapter = interfaces.get("org.bluez.Adapter1")
            if adapter is None or "org.bluez.GattManager1" not in interfaces:
                continue
            if "org.bluez.LEAdvertisingManager1" not in interfaces:
                continue
            if self._adapter_name and not path.endswith("/" + self._adapter_name):
                continue
            if adapter.get("AddressType", Variant("s", "public")).value != "public":
                continue
            self._adapter_path = path
            self.address = adapter["Address"].value.upper()
            break
        if self._adapter_path is None or self.address is None:
            await self.stop()
            raise PeripheralError("no BlueZ adapter with a public address can advertise")
        address = bytes.fromhex(self.address.replace(":", ""))
        self._bus.export(SERVICE_PATH, _Service())
        self._bus.export(RX_PATH, self._rx)
        self._bus.export(TX_PATH, self._tx)
        self._bus.export(ADV_PATH, (_FastAdvertisement if self._fast else _Advertisement)(address))
        connected = [
            interfaces["org.bluez.Device1"]["Address"].value
            for path, interfaces in objects.items()
            if path.startswith(self._adapter_path + "/")
            and "org.bluez.Device1" in interfaces
            and interfaces["org.bluez.Device1"].get("Connected", Variant("b", False)).value
        ]
        _LOGGER.debug("Devices connected to %s: %s", self._adapter_path, connected)
        manager = objects[self._adapter_path].get("org.bluez.LEAdvertisingManager1", {})
        adapter_props = objects[self._adapter_path]["org.bluez.Adapter1"]
        _LOGGER.debug(
            "Advertising on %s: %s; adapter roles %s",
            self._adapter_path,
            {k: v.value for k, v in manager.items()},
            adapter_props.get("Roles", Variant("as", [])).value,
        )
        try:
            await self._call(
                self._adapter_path, "org.bluez.GattManager1", "RegisterApplication", "oa{sv}", [APP_PATH, {}]
            )
            try:
                await self._register_advertisement()
            except PeripheralError:
                # A link the monitor's chip kept open to the previous lock (for
                # example across a Home Assistant restart) stops the adapter from
                # advertising: drop it and try again.
                if self._monitor_address and self._monitor_address.upper() in (a.upper() for a in connected):
                    device = self._adapter_path + "/dev_" + self._monitor_address.upper().replace(":", "_")
                    _LOGGER.debug("Disconnecting the monitor's leftover link %s", device)
                    await self._call(device, "org.bluez.Device1", "Disconnect")
                    await asyncio.sleep(2)
                elif not self._reset_adapter:
                    raise
                else:
                    # The controller can keep a link BlueZ no longer knows about and
                    # then refuses connectable advertising ("connection limit
                    # exceeded"). Powering the adapter off and on resets it; Home
                    # Assistant's other Bluetooth devices reconnect by themselves.
                    _LOGGER.warning(
                        "Bluetooth adapter %s refuses to advertise as the lock; restarting it",
                        self._adapter_path,
                    )
                    self._last_reset = time.monotonic()
                    await self._set_powered(False)
                    await asyncio.sleep(3)
                    await self._set_powered(True)
                    await asyncio.sleep(5)
                await self._register_advertisement()
        except Exception:
            await self.stop()
            raise
        _LOGGER.info("Bluetooth adapter %s advertises as the monitor's lock", self._adapter_path)
        return self.address

    async def check(self) -> None:
        """Register the advertisement again so the controller keeps sending it.

        When another link (Home Assistant connecting to some other device, for
        example) takes the controller's connection slots, the controller ends
        the advertising set and BlueZ's attempt to turn it back on can fail. BlueZ
        then keeps the advertisement registered but off the air and tells
        nobody, so its state cannot be trusted: re-register it every time. If
        BlueZ refuses a few times in a row, restart the adapter, at most once
        every RESET_INTERVAL seconds.
        """
        if self._bus is None or self._adapter_path is None:
            return
        err: PeripheralError | None = None
        for attempt in range(REGISTER_ATTEMPTS):
            try:
                await self._reregister()
                return
            except PeripheralError as exc:
                err = exc
                _LOGGER.debug("Registering the lock advertisement again, attempt %d: %s", attempt + 1, exc)
                await asyncio.sleep(REGISTER_RETRY)
        now = time.monotonic()
        if self._last_reset is not None and now - self._last_reset < RESET_INTERVAL:
            raise err
        self._last_reset = now
        _LOGGER.warning(
            "Bluetooth adapter %s stopped advertising as the lock; restarting it",
            self._adapter_path,
        )
        await self._set_powered(False)
        await asyncio.sleep(3)
        await self._set_powered(True)
        await asyncio.sleep(5)
        await self._reregister()
        _LOGGER.info("Bluetooth adapter %s advertises as the monitor's lock again", self._adapter_path)

    async def _reregister(self) -> None:
        try:
            await self._call(
                self._adapter_path, "org.bluez.LEAdvertisingManager1", "UnregisterAdvertisement", "o", [ADV_PATH]
            )
        except PeripheralError:
            pass
        await self._register_advertisement()

    async def _set_powered(self, on: bool) -> None:
        await self._call(
            self._adapter_path,
            "org.freedesktop.DBus.Properties",
            "Set",
            "ssv",
            ["org.bluez.Adapter1", "Powered", Variant("b", on)],
        )

    async def _register_advertisement(self) -> None:
        await self._call(
            self._adapter_path,
            "org.bluez.LEAdvertisingManager1",
            "RegisterAdvertisement",
            "oa{sv}",
            [ADV_PATH, {}],
        )

    async def stop(self) -> None:
        if self._bus is None:
            return
        if self._adapter_path:
            for interface, member, path in (
                ("org.bluez.LEAdvertisingManager1", "UnregisterAdvertisement", ADV_PATH),
                ("org.bluez.GattManager1", "UnregisterApplication", APP_PATH),
            ):
                try:
                    await self._call(self._adapter_path, interface, member, "o", [path])
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("%s: %s", member, err)
        for path in (ADV_PATH, TX_PATH, RX_PATH, SERVICE_PATH):
            self._bus.unexport(path)
        self._bus.disconnect()
        self._bus = None
