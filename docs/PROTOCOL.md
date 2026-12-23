# Local protocol of the SwitchBot Smart Video Doorbell monitor

Observed on monitor firmware 2.02.033. All values little endian unless noted.

## Bluetooth discovery

The indoor monitor advertises SwitchBot service data under UUID `0xFD3D`.
In normal operation the low seven bits of byte 0 are `0x3A` for the monitor
and `0x39` for the observed outdoor unit. Only connectable advertisements
with the indoor model code are offered for setup. Discovery reads the
advertisement without opening a connection.

## 1. Secondary-monitor key (Bluetooth)

The monitor exposes the usual SwitchBot GATT service `cba20d00-224d-11e6-9fb8-0002a5d5c51b`
(write `cba20002`, notify `cba20003`) with the encrypted command channel used by SwitchBot
locks: `57 00 00 00 0f 21 03 <key id>` returns the IV (AES-CTR, 16 bytes, or AES-GCM,
12 bytes, mode in byte 2 of the answer); encrypted commands are `57 <key id> <2 bytes> <ciphertext>`.

| Command | Meaning |
|---|---|
| `0f 70 01 01` | generate a new secondary-monitor key (the master asks its Linux side over UART, cmd `0x23`) |
| `0f 70 01 02` | read the answer in 10-byte chunks: `status, n_chunks, total_len, index, data[10]` |

The answer is a TLV: `0` SSID, `1` Wi‑Fi password, `2` master IP, `3` key (16 ASCII chars),
`4` BLE MAC. The key is kept in RAM only and must be requested again after a reboot.

## 2. Handshake (TCP 1600)

48-byte header: `u16 0xAF55, u16 type, u32 len, u64 utc_ms, 16-byte ASCII IV, 6-byte MAC, pad`.
Payload: AES-128-CBC + PKCS#7 with the secondary key and the IV chosen by the client.

1. client → `client hello` (type 0, IV in header)
2. master → `server hello` (type 1)
3. client → `server hello ack` (type 2)

The secondary's id is the last two bytes of the MAC it presents.

## 3. KCP sessions (UDP 43210)

Standard ikcp segments (`conv, cmd 81/82/83/84, frg, wnd, ts, sn, una, len`), mtu 1400.
`conv = counter << 24 | channel << 16 | id`; channels: `0` HD, `1` SD, `2` DATA.
The secondary uses SD and DATA, each with a heartbeat (type 3) every second.
The integration waits for both channels to answer before reporting a connection.

## 4. Application messages

56-byte header: `cd ab, u16 type, u16 codec, u16 width, u16 height, u16 fps, …, u32 len @16,
u64 ts @32, u64 ts @40, ba dc 00 00 @52`, followed by `len` bytes.

| Type | Content |
|---|---|
| 0 | H.264 keyframe, **AES-128-CBC + PKCS#7** with the secondary key and the hello IV (IV reset per frame) |
| 1 | H.264 Annex‑B (other frames), plaintext |
| 2 | PCM 16-bit mono 16 kHz (codec 4) |
| 3 | heartbeat |
| 8 | module message: `u32 msg_id, u32 module, u32 method, u32 value_type` + `topic=json` or `json\0` |

Topics on the DATA channel: `main/displayParams` (`dingdong` = ring, `batLevel`, `human`,
`motion`, `wifiSignal`), `main/talkStatus` (`talkStatus` = id of the monitor holding the call),
`main/hubLockState`, `media/stream` (`pushplay` when the doorbell starts streaming).

Modules of the master's message center: `0` main, `1` media, `2` lvgl (UI), `3` repeater.

## 5. Monitor mode

On firmware 2.02.033 the secondary's display sends a type-8 message on DATA
with header `<4I 0, 2, 4, 1>` followed by `slave/keepLive=` and a JSON object.
The fields are `timestamp` (monotonic milliseconds), `countDown` (5 while
viewing, 0 to release), and `mac` (the secondary's own twelve uppercase hex
digits). Renew every four seconds to allow for scheduling delays. The
indoor monitor separately tracks the viewer's expiry and the conversation owner.

### Viewing during a call

The bridge distinguishes a request for video from the arrival of frames.
After ringing ends without speech or another monitor releases speech
(`talkStatus` changes from its ID to zero), an existing view requests
`slave/keepLive` on the next
watchdog tick. This uses the same message as normal viewing and preserves the
original deadline. It does not press the talk button. Continuity across a
physical hang-up still needs verification on hardware.

Each WebRTC view keeps its request until it closes or the battery limit is
reached. HA HLS counts when HA has issued a playback endpoint and its output
is active. The standalone RTSP server counts playing video clients, excluding
snapshots. In HA a persistent go2rtc source may outlive its clients.
Check `automatic_views`, `hls_view` and `monitor_requests` in diagnostics.

HA assigns a WebRTC session ID without the Companion ring ID. For cameras
without a data channel, the [HA frontend](https://github.com/home-assistant/frontend/blob/20261125.7/src/components/ha-web-rtc-player.ts#L429-L437)
adds audio then video. Companion's [Android](https://github.com/Niek/doorbell-companion/blob/v1.0.22/app/android/app/src/main/kotlin/nl/niek/doorbellcompanion/HomeAssistantRemote.kt#L738-L748)
and [iOS](https://github.com/Niek/doorbell-companion/blob/v1.0.22/app/ios/Runner/CameraCall.swift#L175-L187)
players add video then audio. Track order is only a hint for handling the
shared microphone channel. A preview-only session cannot request speech
before an answer. Neither the offer order nor the Companion answer timeout
controls the lifetime of a video request.

To check a physical hang-up, compare `automatic_views`, `monitor_active`,
`hangup_refreshes_scheduled`, `monitor_requests` and `video_frames` before
and after it. A scheduled renewal alone does not confirm video delivery.
The streaming sensor can stay on for six seconds after the last frame.

## 6. Talking

1. Send on DATA a type-8 message `msg_id 0x1a`, module `1`:
   `{"timestamp":…,"type":"lvglButtonTalk","onOff":1,"id":<secondary id>,"talkingVolume":5,"pidName":"lvgl"}` + NUL.
2. The master answers `0x1b` `{"type":"hub_talk","talkStatus":<id>}` if nobody else holds the call.
3. Send type-2 messages on SD: codec 4, 640 bytes (20 ms) of PCM16 16 kHz each.
4. Release with `onOff: 0`.

## 7. Lock state and the unlock key

On the master, a press of the screen's unlock key goes to Main as
`main/hubLockControl`, then over UART to the monitor's Bluetooth chip, which
contacts the bound lock. Every lock report from the chip becomes
`main/hubLockState={"lockState":N}` for the master's screen **and every
secondary**. The chip state maps to `N` as 0 → 3 (locked), 2 → 4 (unlocked),
1 or 3 → 2 (abnormal).

The screen keeps the last `lockState` it received:

| `lockState` | Screen |
|---|---|
| 2 | abnormal: the key only shows "lock abnormal, contact the owner" |
| 3 | locked |
| 4 | unlocked |

During the unlock animation the screen shows success only if it receives `4`.
A `3` is ignored while unlocking.

The master forwards a secondary's type-8 message to the module named in its
header (`RepeaterApp_server_recv_handle`: anything but the repeater module goes
to `RepeaterApp_msg_send_async`). A secondary can therefore send the screen
module (`2`, method `4`) the same text Main sends:

```
main/hubLockState={"lockState":3}\0
```

With the monitor bound to a lock address where no lock exists, each press ends
with the chip reporting `lockState` 2 to every secondary about 10 seconds later.
Without a local adapter that can pose as the lock, the integration treats that
as a key press and resends `3` so the key stays usable.

### Posing as the bound lock

The chip finds the bound lock by its advertisement, connects, and speaks the
SwitchBot lock protocol on the usual service (`cba20d00…`, write `cba20002`,
notify `cba20003`) with the key shared at binding time:

```
57 00 00 00 0f 21 03 <slot>        -> 01 00 00 00 <IV 16 bytes>
57 <slot> <iv0 iv1> CTR(0f4e010300800101)  unlock
                                   -> 01 <slot> <iv0 iv1> CTR(98 08 7f 7f 00)
57 <slot> <iv0 iv1> CTR(0f4f8102)  state poll, about 1 s later
                                   -> 01 <slot> <iv0 iv1> CTR(81|91 + 13 bytes)
```

Home Assistant's BlueZ adapter registers that service and a connectable
advertisement copied from a SwitchBot Lock Ultra (manufacturer `0x0969`:
`<address> 23 b2 00 26 00 00`; service data `fd3d`: `00 80 26 00 10 a5 b8`) on
its public address, and the monitor is bound to that address. The unlock
command then arrives about 100 ms after the IV request, and the monitor shows a
successful unlock. Advertising every 30–60 ms instead of BlueZ's 1.28 s lets
the chip find the lock sooner.

The protocol has no message authentication, and the fake lock is open to
anything in range. The integration accepts a command only if its header names
the key id and the first two IV bytes of a session started within 30 seconds
(at most eight commands each), and only if it decrypts to `0f4e010300000000`
(lock), `0f4e0103 ?? 80 ?? ??` (unlock) or `0f4f81 ??` (state). Any other frame
is rejected and its sender disconnected; three rejections within ten minutes
lock the emulator out for five minutes. While Home Assistant poses as the lock,
a "lock abnormal" report is not treated as a key press.

The master keeps at most five secondaries (`repeater_add_quadruples`). A
handshake with a new MAC takes a slot even when it fails. A restart frees the
slots that never completed a handshake.

