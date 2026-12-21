"""Run the doorbell bridge from a PC, without Home Assistant.

    python tools/bridge_cli.py --host 192.168.1.50 --ble AA:BB:CC:DD:EE:FF \
        --key-id 01 --rtsp-port 8554

The monitor's BLE encryption key is read from the environment variable
``SWITCHBOT_ENCRYPTION_KEY`` (32 hex characters) so it never appears in the
shell history. The RTSP URL is printed; open it with
``ffplay -rtsp_transport tcp <url>`` or point go2rtc at it.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import pathlib
import secrets
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "custom_components" / "switchbot_doorbell_local"))

from bleak import BleakScanner  # noqa: E402

from protocol.blekey import fetch_repeater_info  # noqa: E402
from protocol.bridge import DoorbellBridge  # noqa: E402


def random_mac() -> bytes:
    mac = bytearray(secrets.token_bytes(6))
    mac[0] = (mac[0] & 0xFC) | 0x02  # locally administered, unicast
    return bytes(mac)


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", required=True, help="IP of the master monitor")
    ap.add_argument("--ble", required=True, help="BLE MAC of the master monitor")
    ap.add_argument("--key-id", required=True)
    ap.add_argument("--mac", help="MAC to present as secondary (default: random)")
    ap.add_argument("--rtsp-host", default="127.0.0.1")
    ap.add_argument("--rtsp-port", type=int, default=8554)
    ap.add_argument("--rtsp-path", help="RTSP path (random by default)")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO, format="%(asctime)s %(name)s %(message)s")
    logging.getLogger("bleak").setLevel(logging.INFO)
    enc_key = os.environ.get("SWITCHBOT_ENCRYPTION_KEY", "")
    if len(enc_key) != 32:
        sys.exit("set SWITCHBOT_ENCRYPTION_KEY to the monitor's 32-hex-character BLE key")
    mac = bytes.fromhex(a.mac.replace(":", "")) if a.mac else random_mac()
    cached: dict[str, str] = {}

    async def key_provider(force: bool) -> str:
        if force or "key" not in cached:
            logging.info("Requesting a secondary key from the monitor over Bluetooth")
            dev = await BleakScanner.find_device_by_address(a.ble, timeout=20)
            if dev is None:
                raise OSError("monitor not found over Bluetooth")
            info = await fetch_repeater_info(dev, a.key_id, enc_key)
            cached["key"] = info.key
            logging.info("Got a secondary key (master reports IP %s)", info.master_ip)
        return cached["key"]

    bridge = DoorbellBridge(
        a.host,
        mac,
        key_provider,
        rtsp_host=a.rtsp_host,
        rtsp_port=a.rtsp_port,
        rtsp_path=a.rtsp_path,
        on_ring=lambda: logging.info(">>> RING"),
        on_state=lambda s: logging.info(
            "state: connected=%s streaming=%s talk_owner=0x%04x battery=%s lock=%s",
            s.connected, s.streaming, s.talk_owner, s.battery, s.lock_state,
        ),
    )
    await bridge.start()
    logging.info("Secondary id 0x%04x, RTSP on %s", bridge.client.id, bridge.stream_url)
    try:
        await asyncio.Event().wait()
    finally:
        await bridge.stop()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
