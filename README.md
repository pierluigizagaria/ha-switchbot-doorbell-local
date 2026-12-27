# ![SwitchBot Video Doorbell (Local) for Home Assistant](docs/banner.webp)

Local Home Assistant integration for the **SwitchBot Smart Video Doorbell with
indoor monitor**. Home Assistant joins the kit as a **secondary monitor**, the
role the monitor's firmware offers to extra indoor screens, and gets:

- **ring events**, about 1 s after the press (event entity with the `doorbell` device class)
- **live video** (H.264 640×360) and **doorbell audio**
- **two-way audio**: your voice plays on the doorbell's speaker
- call state, motion and person detection, battery and Wi‑Fi signal

There is no SwitchBot cloud at runtime, no Camera Account or RTSP setup on the
device, and no extra hardware: only Home Assistant's Bluetooth (local adapter
or ESPHome proxy) and your network. If you do turn on Camera Account, the
integration can add the monitor's own RTSP stream as an optional
[HD camera](#optional-hd-camera-camera-account).

The interface is available in English, Italian, German, French and Spanish.

> Unofficial project, not affiliated with or endorsed by SwitchBot / Wonderlabs.
> It talks only to your own device on your own network.

**Status:** experimental. Tested with one kit on indoor monitor firmware 2.02.033.
Other firmware versions still need testing.

## Contents

- [How it works](#how-it-works)
- [Requirements](#requirements)
- [Installation](#installation)
- [Using it](#using-it)
- [Entities and options](#entities-and-options)
- [Troubleshooting](#troubleshooting)
- [Limitations](#limitations)
- [Development](#development)

## How it works

```
doorbell ──Wi‑Fi──> indoor monitor (master) ──KCP/UDP 43210──> Home Assistant (secondary)
                                                                  │
                                    local RTSP + ONVIF backchannel ▼
                                    go2rtc ──WebRTC──> HA frontend and apps
```

1. Over the monitor's encrypted SwitchBot Bluetooth channel, the integration asks
   for a *secondary-monitor key*. It requests a new one after a monitor reboot,
   a lost connection or repeated video errors.
2. It performs the secondary handshake (TCP 1600, AES-128-CBC) and keeps the
   monitor's SD and DATA channels open (KCP over UDP).
3. It republishes the media as a local RTSP stream with an ONVIF audio
   backchannel. Home Assistant's built-in go2rtc turns it into WebRTC, talk-back
   included.

The protocol is documented in [docs/PROTOCOL.md](docs/PROTOCOL.md).

## Requirements

- Home Assistant 2026.4 or newer, with the built-in go2rtc (the default).
- A Bluetooth adapter or ESPHome Bluetooth proxy in range of the indoor monitor.
- A stable LAN address for the monitor; a DHCP reservation is the easiest way.
  Setup reads the address over Bluetooth.
- The monitor's Bluetooth key. Setup can get it from your SwitchBot account, or
  you can enter it by hand.
- For talk-back: **Settings → System → Labs → Two-way audio** enabled (tested on
  Home Assistant Core 2026.12.3), a WebRTC player and microphone permission on
  the client.

## Installation

1. In **HACS**, add `https://github.com/pierluigizagaria/ha-switchbot-doorbell-local`
   as a custom repository of type **Integration** and install it. Or copy
   `custom_components/switchbot_doorbell_local` into `config/custom_components`.
2. Restart Home Assistant.
3. Open **Settings → Devices & services** and select **Configure** on the
   discovered SwitchBot Video Doorbell, or use **Add integration → SwitchBot
   Video Doorbell (Local)**.
4. Choose the **indoor monitor** by the last four characters of its Bluetooth
   address. The outdoor unit and other SwitchBot products are filtered out. If
   the monitor is missing, scan again or enter its Bluetooth address by hand.
5. Choose how to get the monitor's Bluetooth key. The options follow
   [SwitchBot Bluetooth in Home Assistant](https://www.home-assistant.io/integrations/switchbot/):
   - **Sign in with SwitchBot (OAuth, recommended)** opens SwitchBot's own sign-in
     page. It needs a Home Assistant version that ships the SwitchBot OAuth
     provider; otherwise the option is hidden.
   - **Use email and password** requests the key once from your SwitchBot
     account. For third-party sign-in, use OAuth.
   - **Enter Bluetooth key manually** works offline: the two-digit hexadecimal key
     ID and the 32-digit hexadecimal key of that monitor.
6. Repeat for each kit. The device name ends with the last two bytes of the
   monitor's Bluetooth address.

The account or OAuth sign-in is used only during setup and is not stored. The
monitor's Bluetooth key is saved in the config entry, so keep your backups private.

**First test:** check that **Connected to monitor** is on, press the doorbell, and
look for the **Doorbell** event and the camera on the device page. Then open the
live view, listen, and try the microphone while the indoor monitor is idle.

## Using it

### Live view

Open the camera in Home Assistant. With **Wake the doorbell when opening live
video** on (the default), each WebRTC session and each active HLS player keeps
the video running, whether or not anyone is talking. If you open the camera
during a ring, you can keep watching after the monitor stops ringing or hangs up.

The doorbell's battery limit still applies. Home Assistant stops renewing the
video after two minutes by default (30 to 300 seconds in the options). A
notification appears 15 seconds before the limit. To watch again, close the
camera and reopen it after 15 seconds.

The request ends when the last player closes and no answered call needs video.
HLS players close on Home Assistant's idle timeout, so the doorbell can stay
awake briefly after you close one. Snapshots and stream preload don't wake it.
A dashboard that is always open would keep it awake: turn off automatic wake in
the options if you have one.

### Talking

Turn on the microphone to take the conversation. When you mute, speech is
released after a short pause while viewing continues. Only one monitor holds
the conversation at a time (see [Limitations](#limitations)).

### Calls on your phone

For ring notifications and calls on your phone, we recommend
[Doorbell Companion](https://github.com/Niek/doorbell-companion), a separate app
that works with this integration's camera and doorbell event. It signs in to
Home Assistant on its own, and its
[automation](https://github.com/Niek/doorbell-companion/blob/main/app/assets/doorbell_automation.json)
announces rings and reports when a call is answered or ends.

An open Companion preview counts as a live view, so you can watch while the
phone rings without answering. A notification alone doesn't wake the doorbell,
and Companion's 65-second answer window doesn't cut off an open stream.

### Away from home

At home the phone reaches Home Assistant directly, so WebRTC and two-way audio
just work. Away from home, through a tunnel that only carries web traffic (such
as Cloudflare Tunnel) or on mobile networks that share one public address
between many customers, WebRTC may find no direct path. Home Assistant then
falls back to plain video, and two-way audio can't start.

A TURN relay fixes this without opening router ports or installing anything on
the phone:

- **Home Assistant Cloud (Nabu Casa)** includes one.
- **[Cloudflare TURN](https://github.com/luiscast84/ha-cloudflare-turn)** (HACS)
  hands Cloudflare relay credentials to every WebRTC camera. Create a TURN key in
  the Cloudflare dashboard under **Realtime → TURN Server** and enter it in that
  integration.

This integration needs no extra setup for either.

### Ringing the monitor for another doorbell

The **Ring monitor** button makes the indoor monitor ring and open its call
screen, as a press of the SwitchBot doorbell would. Use it to have the monitor
ring for another doorbell or intercom, for example:

```yaml
alias: Intercom rings the SwitchBot monitor
triggers:
  - trigger: state
    entity_id: event.intercom_ding   # your other doorbell's event entity
    not_from: [unknown, unavailable]
actions:
  - action: button.press
    target:
      entity_id: button.video_doorbell_xx_xx_ring_monitor
```

It doesn't fire this integration's doorbell event, so it doesn't start a second
call on your phone. The monitor rings at most once every 5 seconds, and not while
it is on silent.

### Optional HD camera (Camera Account)

The secondary-monitor link carries the stream the doorbell sends the monitor's
480×272 screen: 640×360. The monitor also has its own RTSP server, which
SwitchBot switches on from the app as **Camera Account**. On its own it serves
640×360 too; with the [microSD mod](#2k-hd-stream-microsd-mod) it serves the
doorbell's 2304×1296 stream, and the integration adds a second camera, **HD video**,
with the same audio and talk-back as the main one.

1. In the SwitchBot app, open the doorbell's settings, turn on **Camera Account**
   and set a username and password.
2. In Home Assistant, open the integration's options (**Configure**), choose
   **Configure HD stream (Camera Account)** and enter that username and password.
   There's no address to copy: the integration builds it from the monitor's address
   and the doorbell's Bluetooth address, which HA's Bluetooth already sees.
3. On submit, the integration wakes the doorbell by itself, logs in once and checks
   the resolution (up to about a minute). If it finds the 2K stream, it adds the
   **HD video** camera. If the monitor only serves 640×360, the same as the main
   camera, it adds nothing and points you to the
   [microSD mod](#2k-hd-stream-microsd-mod), which is what gives 2K.

To remove the HD camera, clear both fields.

Good to know:

- Both cameras have the doorbell's audio and talk-back: the integration serves the
  HD camera itself, with the monitor's 2K video and the sound of the
  secondary-monitor link. Its video starts directly in 2K, a few seconds after
  the doorbell wakes, and never changes resolution during a view (phones'
  decoders don't survive that). Only if the 2K stream doesn't come within
  12 seconds does that view get the 640×360 video instead.
- When someone rings, the integration starts reading the 2K stream straight
  away, for up to 45 seconds, so a call answered from Doorbell Companion opens
  in 2K at once. The doorbell is already awake for the ring; the cost is the
  2K encoding during that time, even if nobody answers.
- Only one person can talk at a time, whichever camera they use.
- Its still image is the main camera's, so a dashboard thumbnail doesn't keep
  waking the doorbell. Opening the HD camera wakes it by itself and waits a few
  seconds for the monitor's stream, like the app's live view:
  don't record it around the clock on a battery doorbell.
- The stream is plain RTSP on your network with a password, which SwitchBot itself
  describes as less secure than its encrypted video. The login is stored in the
  config entry like other Home Assistant credentials and is removed from
  diagnostics and logs.
- Leave the URL empty in the options to remove the HD camera. The password field
  is never shown back: leave it empty to keep the saved one.


### 2K HD stream (microSD mod)

Out of the box the monitor's RTSP server serves the same 640×360 stream as the
secondary-monitor link, so the HD camera adds no detail. The doorbell does have a
2304×1296 encoder, but the monitor only asks for it when the SwitchBot app opens
its live view in HD, and sends that stream to the cloud. A small, optional mod on
the **monitor's microSD card** makes the monitor's RTSP server serve the 2K stream
instead. With it, the HD camera is **2304×1296, H.264** (`live0`). Everything else
stays as it is: the monitor's screen, other secondary monitors and the main camera
keep the 640×360 stream.

**How it works.** At every boot the monitor runs a script it finds on the card at
`wlab_factory_test/daemon.sh`. The mod's script copies the monitor's RTSP program
(`kvs_app`) to RAM, changes two places in that copy, and mounts it over the
original:

1. the RTSP server reads the HD buffer instead of the SD one;
2. when an RTSP session starts, it asks the doorbell for the main stream once (the
   same request the app sends for HD).

The monitor's flash is never written. Removing the folder and restarting the
monitor brings everything back.

**Safeguards.**

- It only changes one exact build of `kvs_app` (firmware 2.02.037). It checks the
  program's md5 and the original bytes first; on any other build, for example after
  a SwitchBot update, it changes nothing and says so in `mod.log`.
- If the modified program restarts three times in five minutes, the script puts the
  original back and disables itself.
- It installs no network service and sends nothing anywhere.

**Install.**

1. Take the microSD card out of the monitor (or open it in a card reader).
2. Copy [`extras/microsd-mod/wlab_factory_test`](extras/microsd-mod) to the root of
   the card. Keep your recordings folder as it is.
3. Put the card back and restart the monitor.
4. Turn on Camera Account in the SwitchBot app and set up the HD stream in the
   integration's options: it finds `live0` at 2304×1296 and adds the HD camera.

**Remove.** Delete the `wlab_factory_test` folder (or create an empty file named
`disable` in it) and restart the monitor.

**Risks.** This modifies how the monitor runs, so SwitchBot won't support it, and
you use it at your own risk. While the HD camera is open the doorbell encodes and
sends both streams, which uses more battery and Wi‑Fi airtime: open it when you
want to look, don't record it around the clock. A firmware update makes the mod
switch itself off until the patch table is updated for the new build.

## Entities and options

| Entity | Notes |
|---|---|
| `camera.*` | live view, and a snapshot cached at each ring |
| `camera.*_hd_video` | optional, only with Camera Account: the monitor's RTSP stream |
| `event.*` | **Doorbell** (`ring`) |
| `button.*` | **Ring monitor**: makes the indoor monitor ring and open its call screen |
| `binary_sensor.*` | connected to monitor, live stream, call answered, talking from Home Assistant, motion, person |
| `sensor.*` | battery, Wi‑Fi signal (disabled by default) |

Each ring also fires the bus event `switchbot_doorbell_local_ring`, with the
config entry ID and the device ID.

| Option | Default | Effect |
|---|---|---|
| Talk volume at the doorbell | 5 | speaker volume for your voice, 1–10 |
| Wake the doorbell when opening live video | on | a live view wakes the doorbell |
| Live view time limit | 120 s | how long one live view keeps the doorbell awake |
| Camera Account username, password | empty | adds the **HD video** camera; see [Optional HD camera](#optional-hd-camera-camera-account) |

## Troubleshooting

### The image freezes

**Connected to monitor** tracks the two network channels. **Live stream** turns
on once a video keyframe can be read. While idle, the camera can still show a
cached image.

To check a frozen stream, open the camera and download the integration's
diagnostics twice, a few seconds apart. `video_keyframes` should go up. If
`keyframe_errors` rises while no new keyframes arrive, the problem is before
the player.

After three keyframe errors in a row, the integration requests a fresh session
over Bluetooth. It keeps listening for rings meanwhile, and waits while a ring or
a conversation is in progress. Recovery runs at most once every five minutes. A
lost channel can also trigger a refresh on reconnect: see `keyframe_reconnects`,
`channel_timeouts` and `refresh_failures` in diagnostics. A player that timed out
may need to be reopened.

### The indoor monitor reports a secondary-monitor error

The monitor can warn about a disconnected secondary even while Home Assistant
receives video. Check both channels in diagnostics. Configure each kit only once
in Home Assistant, and don't run `tools/bridge_cli.py` against the same kit at the
same time.

## Limitations

- Only one monitor holds the conversation at a time. If you answer on the indoor
  monitor, Home Assistant can't talk until it hangs up, and the other way round.
- The indoor monitor's unlock key (for a bound SwitchBot lock) isn't exposed in
  Home Assistant.
- The monitor accepts at most five secondary monitors.
- Getting the Bluetooth key from the SwitchBot account has only been tested with
  simulated responses. It depends on SwitchBot returning a key for the selected
  monitor.

## Development

```
python -m pip install pytest pytest-asyncio cryptography bleak
python -m pytest
```

An isolated Home Assistant smoke test with two simulated monitors, run from the
repository root, checks discovery, manual setup, simulated account and OAuth
responses, event isolation, FFmpeg and unload:

```sh
docker run --rm --network none --entrypoint python \
  -v "$PWD/custom_components:/test/custom_components:ro" -v "$PWD/tests:/test/tests:ro" \
  ghcr.io/home-assistant/home-assistant:2026.12.3 /test/tests/ha_smoke.py
```

`tools/bridge_cli.py` runs the same bridge on a PC and prints an RTSP URL.
`tools/rtsp_talk_test.py` acts like go2rtc and sends a test tone over the backchannel.

## License

MIT
