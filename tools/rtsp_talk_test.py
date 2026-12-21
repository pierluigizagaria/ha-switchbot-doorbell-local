"""Exercise the RTSP backchannel like go2rtc does: DESCRIBE with the ONVIF
Require header, SETUP all tracks over TCP, PLAY, then send a beeping tone
(PCMU 8 kHz, 20 ms packets) for a few seconds while counting what arrives.

    python tools/rtsp_talk_test.py rtsp://127.0.0.1:8554/doorbell --seconds 8
"""

from __future__ import annotations

import argparse
import asyncio
import math
import pathlib
import struct
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "custom_components" / "switchbot_doorbell_local"))

from protocol import g711  # noqa: E402


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("url")
    ap.add_argument("--seconds", type=float, default=8)
    ap.add_argument("--wait", type=float, default=0, help="seconds to wait before talking")
    ap.add_argument("--wait-video", action="store_true", help="start talking 2 s after the first video packet")
    a = ap.parse_args()
    host, port = a.url.split("//")[1].split("/")[0].split(":")
    reader, writer = await asyncio.open_connection(host, int(port))
    cseq = 0
    session = ""

    async def req(method, url, extra=""):
        nonlocal cseq, session
        cseq += 1
        sess = f"Session: {session}\r\n" if session else ""
        writer.write(f"{method} {url} RTSP/1.0\r\nCSeq: {cseq}\r\n{sess}{extra}\r\n".encode())
        await writer.drain()
        head = (await reader.readuntil(b"\r\n\r\n")).decode()
        body = b""
        for line in head.split("\r\n"):
            if line.lower().startswith("content-length"):
                body = await reader.readexactly(int(line.split(":")[1]))
            if line.lower().startswith("session:"):
                session = line.split(":", 1)[1].split(";")[0].strip()
        return head.split("\r\n")[0], body.decode()

    status, sdp = await req("DESCRIBE", a.url, "Require: www.onvif.org/ver20/backchannel\r\n")
    print(status)
    print(sdp)
    for track, ch in ((0, 0), (1, 2), (2, 4)):
        print(await req("SETUP", f"{a.url}/trackID={track}", f"Transport: RTP/AVP/TCP;unicast;interleaved={ch}-{ch + 1}\r\n"))
    print(await req("PLAY", a.url))

    counts = {0: 0, 2: 0}

    async def rx():
        while True:
            b = await reader.readexactly(1)
            if b != b"$":
                continue
            ch, n = struct.unpack("!BH", await reader.readexactly(3))
            await reader.readexactly(n)
            counts[ch] = counts.get(ch, 0) + 1

    task = asyncio.create_task(rx())
    if a.wait_video:
        print("waiting for video (ring the doorbell)...", flush=True)
        while counts.get(0, 0) == 0:
            await asyncio.sleep(0.1)
        print("video arrived, talking in 2 s", flush=True)
        await asyncio.sleep(2)
    await asyncio.sleep(a.wait)
    seq, ts, i = 0, 0, 0
    start = time.monotonic()
    while time.monotonic() - start < a.seconds:
        pcm = bytearray()
        for _ in range(160):
            on = (i // 4000) % 2 == 0
            pcm += struct.pack("<h", int(12000 * math.sin(2 * math.pi * 1000 * i / 8000)) if on else 0)
            i += 1
        rtp = struct.pack("!BBHII", 0x80, 0, seq & 0xFFFF, ts, 0x1234) + g711.pcm16_to_ulaw(bytes(pcm))
        writer.write(b"$" + bytes([4]) + struct.pack("!H", len(rtp)) + rtp)
        await writer.drain()
        seq += 1
        ts += 160
        await asyncio.sleep(max(0, start + seq * 0.02 - time.monotonic()))
    await asyncio.sleep(1)
    print("sent %d backchannel packets; received video=%d audio=%d RTP packets" % (seq, counts.get(0, 0), counts.get(2, 0)))
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    print(await req("TEARDOWN", a.url))
    writer.close()


asyncio.run(main())
