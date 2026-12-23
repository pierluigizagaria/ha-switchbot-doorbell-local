"""Ask the master monitor, over Bluetooth, for the secondary-monitor key.

Uses the monitor's regular encrypted SwitchBot BLE channel (key id + 16-byte
encryption key of the monitor, the same values the SwitchBot app uses).

    0f 70 01 01   the master generates a fresh secondary key
    0f 70 01 02   read the resulting TLV in 10-byte chunks

TLV types: 0 SSID, 1 Wi-Fi password, 2 master IP, 3 secondary key, 4 BLE MAC.
Only the IP and the secondary key are returned; the Wi-Fi credentials are
dropped immediately.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging

from bleak.backends.device import BLEDevice
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

_LOGGER = logging.getLogger(__name__)

SERVICE_UUID = "cba20d00-224d-11e6-9fb8-0002a5d5c51b"
WRITE_UUID = "cba20002-224d-11e6-9fb8-0002a5d5c51b"
NOTIFY_UUID = "cba20003-224d-11e6-9fb8-0002a5d5c51b"

MODE_CTR = 0
MODE_GCM = 1


class BleKeyError(Exception):
    """The monitor refused the request or did not answer."""


@dataclass(slots=True)
class RepeaterInfo:
    """What a secondary monitor needs to join the master."""

    master_ip: str
    key: str


def parse_tlv(buf: bytes) -> dict[int, bytes]:
    fields: dict[int, bytes] = {}
    i = 0
    while i + 2 <= len(buf):
        t, length = buf[i], buf[i + 1]
        fields[t] = buf[i + 2 : i + 2 + length]
        i += 2 + length
    return fields


class _Channel:
    """Encrypted request/response over the SwitchBot GATT characteristics."""

    def __init__(self, client, key_id: int, key: bytes) -> None:
        self._client = client
        self._key_id = key_id
        self._key = key
        self._iv: bytes | None = None
        self._mode = MODE_CTR
        self._future: asyncio.Future[bytes] | None = None

    def _on_notify(self, _sender, data: bytearray) -> None:
        if self._future and not self._future.done():
            self._future.set_result(bytes(data))

    async def start(self) -> None:
        await self._client.start_notify(NOTIFY_UUID, self._on_notify)
        reply = await self._raw(bytes([0x57, 0, 0, 0, 0x0F, 0x21, 0x03, self._key_id]))
        if not reply or reply[0] != 1:
            raise BleKeyError(f"encryption init refused ({reply.hex() if reply else None})")
        self._mode = reply[2] if len(reply) > 2 else MODE_CTR
        self._iv = reply[4:-4] if self._mode == MODE_GCM else reply[4:]
        if len(self._iv) != (12 if self._mode == MODE_GCM else 16):
            raise BleKeyError("unexpected IV length")

    async def _raw(self, packet: bytes, timeout: float = 5.0) -> bytes:
        self._future = asyncio.get_running_loop().create_future()
        await self._client.write_gatt_char(WRITE_UUID, packet, response=False)
        return await asyncio.wait_for(self._future, timeout)

    def _cipher(self, tag: bytes | None = None) -> Cipher:
        assert self._iv is not None
        if self._mode == MODE_GCM:
            return Cipher(algorithms.AES(self._key), modes.GCM(self._iv, tag) if tag else modes.GCM(self._iv))
        return Cipher(algorithms.AES(self._key), modes.CTR(self._iv))

    async def command(self, payload: bytes) -> bytes:
        """Send ``57 <payload>`` encrypted; return status byte + decrypted body."""
        enc = self._cipher().encryptor()
        ciphertext = enc.update(payload) + enc.finalize()
        header = enc.tag[:2] if self._mode == MODE_GCM else self._iv[:2]
        reply = await self._raw(bytes([0x57, self._key_id]) + header + ciphertext)
        if self._mode == MODE_GCM:
            dec = self._cipher(b"\x00" * 16).decryptor()
            body = dec.update(reply[4:])
            self._iv = (int.from_bytes(self._iv, "big") + 1).to_bytes(12, "big")
        else:
            dec = self._cipher().decryptor()
            body = dec.update(reply[4:]) + dec.finalize()
        return reply[:1] + body


async def fetch_repeater_info(
    ble_device: BLEDevice, key_id: str, encryption_key: str
) -> RepeaterInfo:
    """Connect, request a secondary key, read it back, disconnect."""
    from bleak_retry_connector import BleakClientWithServiceCache, establish_connection

    client = await establish_connection(
        BleakClientWithServiceCache, ble_device, ble_device.name or ble_device.address
    )
    try:
        chan = _Channel(client, int(key_id, 16), bytes.fromhex(encryption_key))
        await chan.start()
        status = await chan.command(bytes.fromhex("0f700101"))
        if not status or status[0] != 1:
            raise BleKeyError(
                "monitor refused 0f7001 (status %s): wrong key id / encryption key?"
                % (status[:1].hex() if status else None)
            )
        await asyncio.sleep(1.0)
        buf = b""
        total = None
        for _ in range(40):
            chunk = await chan.command(bytes.fromhex("0f700102"))
            if len(chunk) < 4 or chunk[0] != 1:
                break
            n_chunks, length, index = chunk[1], chunk[2], chunk[3]
            total = length
            buf += chunk[4:]
            if index >= n_chunks or len(buf) >= length:
                break
        if total:
            buf = buf[:total]
        fields = parse_tlv(buf)
        fields.pop(0, None)
        fields.pop(1, None)  # never keep the home Wi-Fi password
        if 2 not in fields or 3 not in fields or len(fields[3]) != 16:
            raise BleKeyError("incomplete answer from the monitor")
        return RepeaterInfo(fields[2].decode("ascii", "replace"), fields[3].decode("latin-1"))
    finally:
        await client.disconnect()


DEFAULT_LOCK_SLOT = 0x15


def bind_lock_steps(slot: int, lock_mac: bytes, lock_key: bytes) -> list[bytes]:
    """The SwitchBot app's commands that bind a lock to the monitor (captured)."""
    return [
        bytes([0x0F, 0x20, 0x03, slot, 0x65]),
        bytes([0x0F, 0x20, 0x04, slot, 0x00]) + lock_key[:8],
        bytes([0x0F, 0x20, 0x04, slot, 0x01]) + lock_key[8:],
        bytes([0x0F, 0x6E, 0x01, 0x01, 0x03, slot]) + lock_mac,
    ]


async def bind_lock(
    ble_device: BLEDevice, key_id: str, encryption_key: str, lock_mac: bytes, lock_key: bytes
) -> int:
    """Bind the monitor's unlock key to ``lock_mac``, the way the SwitchBot app does.

    ``0f 6f 01 03 03`` reads the current binding (``03 <bound> <slot>``); the slot
    is reused. ``0f 20 03 <slot> 65`` and two ``0f 20 04 <slot> 00|01 <8 bytes>``
    store the 16-byte key shared with the lock, ``0f 6e 01 01 03 <slot> <mac>``
    binds the lock. This replaces any lock bound to the monitor.
    """
    from bleak_retry_connector import BleakClientWithServiceCache, establish_connection

    if len(lock_mac) != 6 or len(lock_key) != 16:
        raise ValueError("lock MAC must be 6 bytes and the key 16")
    client = await establish_connection(
        BleakClientWithServiceCache, ble_device, ble_device.name or ble_device.address
    )
    try:
        chan = _Channel(client, int(key_id, 16), bytes.fromhex(encryption_key))
        await chan.start()
        current = await chan.command(bytes.fromhex("0f6f010303"))
        slot = DEFAULT_LOCK_SLOT
        if len(current) >= 4 and current[0] == 1 and current[1] == 3 and current[2]:
            slot = current[3]
        for step in bind_lock_steps(slot, lock_mac, lock_key):
            status = await chan.command(step)
            if not status or status[0] != 1:
                raise BleKeyError(
                    "monitor refused %s (status %s)" % (step[:2].hex(), status[:1].hex() if status else None)
                )
        return slot
    finally:
        await client.disconnect()

