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

The master keeps at most five secondaries (`repeater_add_quadruples`). A
handshake with a new MAC takes a slot even when it fails; a restart frees the
slots that never completed a handshake.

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
The master forwards a secondary's type-8 message to the module it names (other than
`3`), so a secondary can address the master's screen directly.

### Making the monitor ring

On a ring the master sends its secondaries, to module 2 with method 8:

```
media/stream={"timestamp":31274144,"cliId":"B0E9FE8E168C","type":"pushplay"}
```

`cliId` is the doorbell's address. The screen's handler for this topic accepts
`pushplay` (ignored when its `timestamp` is not newer than the last one) and
`playring`. Both open the call page, which plays the ringtone unless the monitor
is on silent. A secondary that sends the `playring` form to the master's screen
makes the master ring and show its call screen; the master then forwards the
message to every secondary. `cliId` may be empty. The integration's **Ring
monitor** button sends it, with the doorbell's address once it has seen one.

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

## 7. Lock state

When a SwitchBot lock is bound to the monitor, a press of the screen's unlock key
goes from the screen to Main (`main/hubLockControl`), then over UART to the
monitor's Bluetooth chip, which contacts the lock. Every lock report from the chip
becomes `main/hubLockState={"lockState":N}` for the master's screen and every
secondary:

| `lockState` | Meaning on the screen |
|---|---|
| 2 | abnormal: the key shows "lock abnormal, contact the owner" |
| 3 | locked |
| 4 | unlocked |

The chip state maps as 0 → 3, 2 → 4, 1 or 3 → 2. The integration ignores this
topic.

## Camera Account (the monitor's RTSP server)

Camera Account is switched on from the SwitchBot app, through the cloud. The
monitor then runs an RTSP server (`kvs_app`) on TCP 554 of the home network.

- The monitor reports one URL per doorbell to the app as `rtspSubUrl`, built as
  `rtsp://<user>:<password>@<monitor IP>:554/<doorbell MAC>/live1`. In this
  firmware "sub" means the doorbell (the monitor is the "hub"), not a lower
  quality.
- `kvs_app` takes the whole path after the host as the stream name, and keeps
  one writer per configured camera (`rtspConfig` entries: `mac`, `enabled`,
  `username`, `password`).
- Login is Basic or Digest (MD5). DESCRIBE answers with an SDP carrying the
  H.264 SPS, which is where the integration reads the resolution.
- The secondary-monitor link can't carry this stream: the main monitor forwards
  the doorbell's data to secondaries only on the SD channel
  (`RepeaterApp_send_kcp_data_to_slave` → channel 1).
