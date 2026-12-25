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
The camera and the doorbell event live on the same device, so apps that pair a
doorbell event with a camera can find them. To get calls and talk from your
phone, we recommend [Doorbell Companion](https://github.com/Niek/doorbell-companion),
a separate project that works with this integration.

The interface is available in English, Italian, German, French and Spanish.

> Unofficial project, not affiliated with or endorsed by SwitchBot / Wonderlabs.
> It talks to your own device on your own network.

## How it works

```
doorbell ──Wi‑Fi──> indoor monitor (master) ──KCP/UDP 43210──> Home Assistant (secondary)
                                                                  │
                                    local RTSP + ONVIF backchannel ▼
                                    go2rtc ──WebRTC──> HA frontend and apps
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

If you use Doorbell Companion, it signs in to Home Assistant separately. SwitchBot authorization
does not restrict Doorbell Companion's Home Assistant permissions.

For the first test, check **Connected to monitor**, press the doorbell, and verify
the **Doorbell** event and camera on the device page. Open the live view during
the call, listen, and test the microphone while the indoor monitor is idle.

## Live view and calls

Open the camera in Home Assistant, or use **View live** if you use Doorbell Companion.
With automatic wake enabled, each WebRTC session and active HA HLS player
keeps video running independently of the call and microphone. If you open
the camera during a ring, you can keep watching after the indoor monitor
stops ringing or hangs up. The original battery limit still applies.

HA releases the request when the last player closes and no answered call
needs video. HLS players rely on HA's idle timeout, so the outdoor unit can
stay awake briefly after you close the player. Snapshots, stream preload and
a lingering go2rtc source alone do not request wake-up. A live dashboard can
open a player automatically. Disable automatic wake in the integration options
if your dashboard is always open.

With Doorbell Companion, its [automation](https://github.com/Niek/doorbell-companion/blob/main/app/assets/doorbell_automation.json)
announces a ring and reports when a call is answered or the last participant leaves.
An open preview counts as a video session. You can watch while the phone
rings without answering or speaking. Companion can open a preview in the
background, so even an unanswered ring may keep the doorbell awake longer.
A notification alone does not request video. The 65-second answer window
only matches Companion call events. It does not cut off an open stream.

Speak with the microphone enabled to request the conversation. Muting releases
speech after a short idle period while viewing continues. HA stops renewing video
after two minutes by default (configurable from 30 to 300 seconds). A notification
appears 15 seconds before that limit. Close the camera and reopen it after a
15-second cooldown to request another session.

Upgrading from 0.2.0 removes the separate Monitor switch. Remove references to
that switch from your dashboards and automations. Existing camera and ring
entities keep their IDs.

### Away from home (WebRTC relay)

At home the phone reaches Home Assistant directly, so WebRTC and two-way audio
just work. Away from home through a tunnel that only carries web traffic, such
as Cloudflare Tunnel, WebRTC has no path for its media: Home Assistant falls back
to plain video and two-way audio cannot start.

A TURN relay fixes this without opening router ports or installing anything on
the phone. Home Assistant and the phone each connect out to the relay. To use
Cloudflare's relay:

1. In the Cloudflare dashboard, open **Realtime > TURN Server** and create a TURN key.
   Copy its key ID and API token (the token is shown only once).
2. In Home Assistant, open this integration's options and enter the key ID and token.
   They are checked with Cloudflare when you save.

Only the doorbell camera uses the relay; other cameras are not affected. The
integration asks Cloudflare for credentials that last 24 hours and renews them
every 12 hours. Viewers only receive these short-lived credentials, never the
token. Cloudflare bills TURN traffic beyond a free monthly allowance: check its
current pricing. Clear the key ID in the options to switch the relay off.
Home Assistant Cloud (Nabu Casa) users already have a relay and do not need this.

## Entities

| Entity | Notes |
|---|---|
| `camera.*` | live view and cached ring snapshot |
| `event.*` | **Doorbell** (`ring`); **Lock key** (`unlock`, `lock`; with the unlock key option) |
| `binary_sensor.*` | connected, live stream, call answered, talking from Home Assistant, motion, person |
| `sensor.*` | battery, Wi‑Fi signal (disabled by default) |

The bus event `switchbot_doorbell_local_ring` includes the config entry ID and,
once registered, the Home Assistant device ID.

### Unlock key without a lock

The indoor monitor shows its unlock key only when a SwitchBot lock is bound to
it. With **Unlock key without a lock** enabled in the integration options, the
key can drive something else through Home Assistant, for example a gate.

When the integration reloads, Home Assistant's own Bluetooth adapter starts
advertising as a SwitchBot lock, and the monitor's unlock key is bound to it
over Bluetooth, replacing any lock bound to the monitor. When you press the key,
the monitor connects to Home Assistant and sends the unlock: Home Assistant fires
the **Lock key** event (`unlock`) and the bus event
`switchbot_doorbell_local_unlock_key` (`action: unlock`) at once, and answers
like a lock that opened, so the monitor shows a successful unlock. A lock
command from the monitor fires the same event with `lock`. The lock reports
itself locked again after 5 seconds.

The lock Home Assistant poses as is reachable by anything in Bluetooth range,
and SwitchBot's lock protocol encrypts commands without authenticating them.
So only the exact frames the monitor sends are accepted, under the key id and
IV of a session opened seconds earlier with the shared key; any other frame
drops the sender's link, and three invalid frames within ten minutes make
Home Assistant ignore lock commands for five minutes and show a notification.
If you drive a gate from these events, keep the gate's own safety in mind: the
monitor's key, and anyone who can use it, opens it.

This needs a local Bluetooth adapter on a Linux host with BlueZ (Home Assistant
OS, for example) in range of the monitor; ESPHome proxies cannot advertise as a
lock. Without one, the key is bound to an address where no lock exists: the
press then reaches Home Assistant only when the monitor gives up, about 10
seconds later, and the monitor shows "unlock failed".

The adapter is shared with Home Assistant's other Bluetooth devices. On some
controllers, every connection Home Assistant opens to another device (for
example a SwitchBot keypad the SwitchBot integration reconnects to every few
seconds) ends the lock advertisement; BlueZ turns it back on, but when the
controller is out of connection slots it gives up silently, and still reports
the advertisement as active. So the integration registers the advertisement
again every 15 seconds, restarting the adapter if BlueZ keeps refusing (at
most every 10 minutes), and the key works again within seconds. For the steadiest result, let a Bluetooth proxy or another
adapter handle the devices Home Assistant connects to, so this adapter only
scans and poses as the lock.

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

- With **Unlock key without a lock** and no local Bluetooth adapter that can
  advertise, the monitor shows "unlock failed" after each press. Enabling it unbinds any real lock from the monitor: bind
  the lock again from the SwitchBot app if you turn the option off.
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
