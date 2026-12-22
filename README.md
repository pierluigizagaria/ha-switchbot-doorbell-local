# ![SwitchBot Video Doorbell (Local) for Home Assistant](docs/banner.webp)

Local integration for the **SwitchBot Smart Video Doorbell with indoor monitor**.
Home Assistant joins the kit as a **secondary monitor**, the role the monitor's own
firmware offers to extra indoor screens, and gets:

- **ring events**, ~1 s after the press (event entity with the `doorbell` device class)
- **live video** (H.264 640×360) and **doorbell audio**
- **two-way audio**: your voice is played by the doorbell speaker
- call state, motion / person, battery

No SwitchBot cloud at runtime, no Camera Account / RTSP set-up on the device, no extra
hardware: only Home Assistant's Bluetooth (adapter or ESPHome proxy) and Wi‑Fi.

This is an experimental integration. The bridge has been tested with one real kit
on monitor firmware 2.02.033. Other firmware versions need field testing.
Full end-to-end testing with [Doorbell Companion](https://github.com/Niek/doorbell-companion)
is still in progress. For discovery,
the camera and the doorbell event live on the same device.

> Unofficial project, not affiliated with or endorsed by SwitchBot / Wonderlabs.
> It talks to your own device on your own network.

## How it works

```
doorbell ──Wi‑Fi──> indoor monitor (master) ──KCP/UDP 43210──> Home Assistant (secondary)
                                                                  │
                                    local RTSP + ONVIF backchannel ▼
                                    go2rtc ──WebRTC──> HA frontend / Doorbell Companion
```

1. Over Bluetooth, using the monitor's encrypted SwitchBot BLE channel, the integration asks
   the monitor for a *secondary-monitor key*. The integration can renew it after
   a monitor reboot, a lost connection or repeated video errors.
2. It performs the secondary handshake (TCP 1600, AES-128-CBC) and keeps the SD and DATA KCP channels open.
3. It republishes the media as a local RTSP stream with an ONVIF audio backchannel that
   Home Assistant's built-in go2rtc turns into WebRTC, including talk-back.

The protocol is documented in [docs/PROTOCOL.md](docs/PROTOCOL.md).

## Requirements

- Home Assistant 2026.4 or newer, with the built-in go2rtc (default).
- A Bluetooth adapter or ESPHome Bluetooth proxy within range of the indoor monitor.
- The indoor monitor's Bluetooth address and a stable LAN address. Home Assistant
  can read the IP over Bluetooth during setup. A DHCP reservation keeps it stable.
- Each monitor needs its own BLE key. Try the linked SwitchBot account during setup
  or enter the key manually. Account retrieval has been tested with simulated
  responses only. It depends on SwitchBot returning a key for the selected monitor.
- For talk-back, use a Home Assistant version with **Settings → System → Labs →
  Two-way audio** (tested capability on Core 2026.12.3). Enable it, use WebRTC,
  and grant the client microphone permission.

## Installation

1. Open **Settings → Marketplace** (HACS on older versions).
2. Add `https://github.com/pierluigizagaria/ha-switchbot-doorbell-local` as a
   custom repository of type **Integration** and install it. Alternatively, copy
   `custom_components/switchbot_doorbell_local` into `config/custom_components`.
3. Restart Home Assistant Core. Open **Settings → Devices & services** and choose
   **Configure** on the discovered SwitchBot Video Doorbell. Alternatively, use
   **Add integration → SwitchBot Video Doorbell (Local)** to search for monitors.
4. Choose the **indoor monitor** by the last four characters of its Bluetooth address.
   The integration filters out the outdoor unit and other SwitchBot products. If
   the monitor is missing, scan again or enter its Bluetooth address manually.
   The IP is detected automatically unless you specify one during manual setup.
5. Choose a method to obtain the monitor's Bluetooth key. The choices follow
   [SwitchBot Bluetooth in Home Assistant](https://www.home-assistant.io/integrations/switchbot/).
   - **Sign in with SwitchBot (OAuth, recommended)** opens SwitchBot's authorization
     page. Enter credentials only there. This uses the SwitchBot OAuth provider
     bundled with compatible Home Assistant versions. The grant is used during
     setup only. Older versions without this provider omit the option.
   - **Use email and password** requests the key once with a SwitchBot account.
     For third-party sign-in, choose OAuth instead.
   - **Enter Bluetooth key manually** works offline. Use the two-digit hexadecimal
     ID and the 32-digit hexadecimal key for that monitor.
6. Repeat for each kit. The last two bytes of the Bluetooth address appear in the
   device name. Each monitor has its own camera, events and sensors. Home Assistant
   saves the BLE key in the config entry, so keep backups private. The integration
   does not save account credentials or OAuth tokens.

Doorbell Companion signs in to Home Assistant separately. SwitchBot authorization
does not restrict Doorbell Companion's Home Assistant permissions.

For the first test, check **Connected to monitor**, press the doorbell, and verify
the **Doorbell** event and camera on the device page. Open the live view during
the call, listen, and test the microphone while the indoor monitor is idle.

## Live view and calls

Open the camera in Home Assistant or use **View live** in Doorbell Companion.
Each WebRTC session can request video without taking the microphone. The last
session to close releases the request. The outdoor unit can continue sending
video briefly, or longer if someone is using the physical display. Snapshots,
RTSP preload and a lingering go2rtc source alone do not request wake-up.
Use WebRTC for on-demand video. An HLS-only client can view an already awake
doorbell. A live dashboard can create WebRTC sessions automatically. Disable
automatic wake in the integration options if your dashboard is always open.

The [Doorbell Companion automation](https://github.com/Niek/doorbell-companion/blob/main/app/assets/doorbell_automation.json)
announces a ring and reports when a call is answered or the last participant leaves.
The integration matches these events to the camera. For 30 seconds after the
notification, new sessions default to previews. The integration uses WebRTC
track order to recognize a separate HA view during a ring or Companion call.
The current HA player requests audio before video, while Companion requests
video first for this camera. This is a hint, so other players or future app
versions may behave differently. A live dashboard also counts as an HA view.
Answering in Companion keeps video awake even with the microphone muted.
Without those events, normal WebRTC session handling applies.

When someone hangs up on the physical monitor, HA renews video if a separate
view or an answered Companion call still needs it. A preview alone cannot
trigger this renewal. The original battery deadline still applies.

Speak with the microphone enabled to request the conversation. Muting releases
speech after a short idle period while viewing continues. HA stops renewing video
after two minutes by default (configurable from 30 to 300 seconds). A notification
appears 15 seconds before that limit. Close the camera and reopen it after a
15-second cooldown to request another session.

Upgrading from 0.2.0 removes the separate Monitor switch. Remove references to
that switch from your dashboards and automations. Existing camera and ring
entities keep their IDs.

## Entities

| Entity | Notes |
|---|---|
| `camera.*` | live view and cached ring snapshot |
| `event.*` | `ring` |
| `binary_sensor.*` | connected, live stream, call answered, talking from Home Assistant, motion, person |
| `sensor.*` | battery, Wi‑Fi signal, lock state (last two disabled by default) |

The bus event `switchbot_doorbell_local_ring` includes the config entry ID and,
once registered, the Home Assistant device ID.

### If the image freezes

**Connected to monitor** tracks the two network channels. **Live stream**
turns on once the integration can read a video keyframe. The camera can
still show a cached image while idle. To check a frozen stream, open the
camera and compare the integration diagnostics a few seconds apart.
`video_keyframes` should increase. A rising `keyframe_errors` count with
no new readable keyframes indicates a problem upstream of the player.

After three consecutive keyframe errors, the integration requests a fresh
session over Bluetooth. It continues listening for rings during the request
and defers the handoff while ringing or talking. Repeated recovery attempts
are limited to one every five minutes. A lost network channel can also trigger
a Bluetooth refresh on reconnect. Check `keyframe_reconnects`, `channel_timeouts`
and `refresh_failures` in diagnostics. A client that timed out may need to
reopen the camera after recovery.

## Limitations

- Only one monitor can hold the conversation: if you answer on the physical monitor,
  Home Assistant cannot talk until it is released (and vice versa).
- The indoor display can warn about a disconnected secondary even when HA receives
  video. Check both channels in diagnostics. Each kit should have just one HA
  configuration. Avoid running a separate PC bridge at the same time.

## Development

```
python -m pip install pytest pytest-asyncio cryptography bleak
python -m pytest
```

Run an isolated Home Assistant smoke test with two simulated monitors from the
repository root. This checks discovery, manual setup, simulated account and OAuth
responses, event isolation, FFmpeg and unload.

```sh
docker run --rm --network none --entrypoint python \
  -v "$PWD/custom_components:/test/custom_components:ro" -v "$PWD/tests:/test/tests:ro" \
  ghcr.io/home-assistant/home-assistant:2026.12.3 /test/tests/ha_smoke.py
```

`tools/bridge_cli.py` runs the same bridge on a PC (prints an RTSP URL);
`tools/rtsp_talk_test.py` acts like go2rtc and sends a test tone over the backchannel.

## License

MIT
