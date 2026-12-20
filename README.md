# NotifyMotion for Frigate

**An alarm for your CCTV camera on Linux.** NotifyMotion plays an alarm sound on a speaker of your choice when a
person (or vehicle) walks into a zone or crosses a line on your camera picture. It can also make your DVR / NVR
(or SecuritySpy) beep at the same moment, on a channel that shows the live picture with boxes around people.

[Frigate](https://frigate.video) does the hard part (watching the camera, detecting and tracking people,
recording). NotifyMotion adds what Frigate doesn't: **alarm rules, an alarm sound, a desktop app, a phone page,
and a DVR alarm channel**. It is the Linux successor of NotifyMotion for Intel Macs, which did the same next to
SecuritySpy.

## Contents
- [What it does](#what-it-does)
- [How it works](#how-it-works)
- [Requirements](#requirements)
- [Setup](#setup)
- [Using it](#using-it)
- [Alarm rules](#alarm-rules)
- [The DVR channel](#the-dvr-channel)
- [Configuration](#configuration)
- [Security](#security)
- [Troubleshooting](#troubleshooting)
- [Development](#development)
- [License](#license)

## What it does
- **Zone alarm**: rings when someone enters a zone you draw on the picture. You choose when they count as
  inside: **feet** inside, **legs** inside (the lower 40 % of their box touches the zone), or **any** part of the
  box.
- **Crossing line**: rings when someone crosses a line, in one direction or both (A → B, B → A).
- **Alarm sound**: 8 built-in tones, each zone / line with its own tone and volume, played once, twice, or
  in a loop until you press Stop. The alarm goes to a chosen speaker (e.g. a USB sound card wired to speakers
  in another room); if it is unplugged, the laptop's own speaker is used and the alarm moves back when it
  returns.
- **Sensible rules**: rings once per person, then a cooldown that ends early when the zone is empty again;
  parked cars don't ring; people and vehicles have separate cooldowns; a warning tone when the camera goes
  offline.
- **Arm / disarm / mute**, by hand or on a daily schedule (set in the config file). Disarmed or muted, alarms are still recorded silently.
- **Desktop app** (GTK 4 / libadwaita): live picture with the zone and line drawn on it, drawing the zone and line
  with the mouse, settings, and an alarm library with Frigate's pictures.
- **Tray icon**: armed / muted / ringing at a glance, arm, mute and stop from the panel, a notification for each
  alarm.
- **Phone page** on your home Wi-Fi (password protected): arm, mute, **STOP SOUND**, test sounds, recent alarms.
- **DVR channel (optional)**: an ONVIF camera your DVR / NVR or SecuritySpy can add. Its picture shows Frigate's
  live boxes (label and score) with your zone and line on top, blinking on an alarm; its **Motion** alarm follows
  NotifyMotion, so the DVR beeps too.

## How it works
```
 IP camera ──RTSP──▶ Frigate (Docker; detection on the Intel GPU with OpenVINO)
                       │  events over MQTT                    │  annotated picture
                       ▼                                       ▼
                  Mosquitto (Docker, localhost)      go2rtc: picture + NotifyMotion's
                       │                              zone/line overlay → H.264 (GPU)
                       ▼                                       │  rtsp://<laptop>:8554/<camera>_dvr
           NotifyMotion service (systemd user service)         ▼
             ├─ alarm rules: zone, line, cooldowns     SecuritySpy (or the relay below)
             ├─ sound ──▶ the alarm speaker
             ├─ RTSP relay of that stream, port 8556 ──▶ DVR / NVR
             ├─ ONVIF camera + motion alarm, port 8080 ──▶ DVR / NVR
             ├─ phone page + API, port 8090 ◀── desktop app, tray icon, phone
             └─ camera health (Frigate's API)
```
1. **Frigate** watches the camera and tracks every person / vehicle. Each time a tracked object appears,
   moves, changes zone or disappears, Frigate publishes an event on MQTT.
2. **NotifyMotion** (a background service) reads those events, applies the alarm rules and plays the sound. It
   keeps running with or without the app open, and starts at boot.
3. **The desktop app, the tray icon and the phone page** all talk to the service through its small web API
   (port 8090). Closing them never stops the alarms.
4. **For the DVR**, the service also acts as an ONVIF camera (port 8080) whose motion alarm it raises on each
   alarm, and draws the zone / line overlay that Frigate's go2rtc lays over its annotated picture.

The service itself is plain Python (standard library only: no pip, no virtualenv).

## Requirements
| | |
|---|---|
| OS | Linux with **systemd** and **PipeWire** (developed on Linux Mint, Cinnamon) |
| Python | 3.11 or newer (the system Python is fine) |
| Frigate | **0.18** in Docker, with MQTT enabled |
| MQTT broker | Mosquitto (a Docker service next to Frigate; example in `frigate/`) |
| Sound | `pw-play` (package `pipewire-bin`) and `pactl` (package `pulseaudio-utils`) |
| Desktop app | GTK 4 + libadwaita for Python: `python3-gi`, `gir1.2-gtk-4.0`, `gir1.2-adw-1`, `python3-cairo`, `python3-gi-cairo` |
| Tray icon | `gir1.2-xapp-1.0` (Cinnamon / XApp status icon) and `gir1.2-notify-0.7` |
| DVR channel | a spare ~5% of one CPU core (libx264 in Frigate's go2rtc); for its watchdog, `docker` access for your user (`sudo usermod -aG docker $USER`, then log in again) |

On Linux Mint / Ubuntu / Debian:
```sh
sudo apt install pipewire-bin pulseaudio-utils python3-gi python3-gi-cairo python3-cairo \
                 gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-xapp-1.0 gir1.2-notify-0.7
```
The service alone needs only Python, `pw-play` and `pactl`; the rest is for the app and the tray.

## Setup
### 1. Frigate and Mosquitto
Add the Mosquitto service and Frigate's MQTT settings; examples are in [`frigate/`](frigate/):
- [`docker-compose-snippet.yml`](frigate/docker-compose-snippet.yml): the `mosquitto` service (published on
  localhost only) and the Frigate ports NotifyMotion uses (`127.0.0.1:5000` for the API, `8554` for RTSP).
- [`mosquitto.conf`](frigate/mosquitto.conf): goes to `~/frigate/mosquitto/config/`.
- [`config-snippet.yml`](frigate/config-snippet.yml): `mqtt`, the OpenVINO detector and model, and the DVR
  stream templates.

Then `docker compose up -d` in your Frigate folder.

**Detection model (optional):** the snippet uses YOLOv9-s at 320×320 on the Intel GPU (~24 ms a detection on a
UHD 630). [`tools_yolov9_to_320.py`](tools_yolov9_to_320.py) rebuilds a 640×640 YOLOv9 OpenVINO model for
320×320 input. Frigate's default model works too.

### 2. Install NotifyMotion
```sh
git clone <this repository> && cd <it>
./install.sh
```
`install.sh` (no sudo) copies the app to `~/.local/share/notifymotion/app`, adds the commands `notifymotion`,
`notifymotion-app` and `notifymotion-tray`, the menu entry and icons, enables the `notifymotion` systemd
**user** service and starts the tray icon at login. So that the service also runs from boot with nobody logged
in, run once: `loginctl enable-linger` (the installer reminds you if it is off). On the first run it writes `~/.config/notifymotion/config.toml` with a fresh password for the phone
page. Run it again after any update; your settings are kept.

### 3. Pick the camera, speaker and zone
Open **NotifyMotion** from the menu:
1. **Settings → Camera**: the Frigate camera to watch.
2. **Settings → Alarm**: the alarm speaker (▶ plays a test).
3. **Draw Zone…** (Ctrl+D): click the corners on the live picture, **Save**. The zone is written straight into
   Frigate (no restart) and becomes the alarm zone. Then **Settings → Detection → Rings when**: feet / legs /
   any.
4. **Draw Line…** (Ctrl+Shift+D, optional): click the two ends, choose the strip width and direction, **Save**.
   The line is stored in Frigate as two thin zones side by side (`line_a`, `line_b`); walking from A into B is
   a crossing A → B.

You can also draw zones in Frigate's own UI (Settings → Masks / Zones) and pick them in Settings → Detection.

### 4. Optional extras
- **DVR / NVR / SecuritySpy channel**: see [The DVR channel](#the-dvr-channel).
- **Readable box labels**: Frigate writes box labels in black on the label's colour, hard to read on blue.
  Copy [`frigate/frigate_label_patch.py`](frigate/frigate_label_patch.py) to `~/frigate/config/notifymotion/`
  and add the `entrypoint` line from `docker-compose-snippet.yml`: labels become white on dark colours and a bit
  larger. After a Frigate update that changed this code it does nothing (`docker logs frigate` says so).
- **Phone page from your phone**: keep the laptop's address fixed (a DHCP reservation in your router).

## Using it
- **Desktop app** (*NotifyMotion* in the menu):
  - the main window shows the live picture: the alarm zone in red, the line's A (blue) and B (orange) strips
    with arrows, other Frigate zones dashed;
  - the header has **Armed / Disarmed**, Mute, **Stop sound** (while ringing), the camera, Library and Settings;
  - banners warn when something is wrong (service down, camera offline, speaker missing, zone not in Frigate);
  - **Alarm Library** (Ctrl+L): every alarm, rang or silent, with Frigate's pictures, filters, and
    **Open in Frigate**.
- **Tray icon**: a CCTV camera. Green dot = armed, yellow = muted, red blinking = ringing, slashed = disarmed.
  Left click opens the app; right click arms, stops, mutes.
- **Phone**: `http://<laptop IP>:8090`, user `admin`, the password from Settings → Phone (or
  `[web] password` in the config). Tip: "Add to Home screen".
- **Terminal**:
  ```sh
  notifymotion --speakers          # list the audio outputs, mark the alarm speaker
  notifymotion --test zone         # play the zone sound (or line, offline)
  journalctl --user -u notifymotion -f
  systemctl --user restart notifymotion
  ```

## Alarm rules
- **Zone**: a confirmed, **moving** person (or vehicle) inside the zone rings **once per tracked object**. Then
  a cooldown (`cooldown_seconds`), which ends early once the zone has been empty for
  `rearm_after_empty_seconds`. Parked / standing-still objects neither ring nor keep the zone "occupied".
- **When someone counts as inside** (`zone.rule`):
  - `feet`: the middle of the box's bottom edge is in the zone (Frigate's own test);
  - `legs`: the lower 40 % of the box touches the zone (good when feet are hidden or the zone edge is tight);
  - `any`: any part of the box touches it.

  For `legs` / `any` the service tests each box Frigate reports against the zone's outline from Frigate's config.
  Frigate sends a new box when the person moves ~6 % of the frame, changes zone, or every 5 s.
- **Line**: each tracked object rings once per direction (`both`, `a_to_b`, `b_to_a`), with its own cooldown.
  Two people crossing together both count.
- People and vehicles have separate cooldowns. `min_score` adds a bar on top of Frigate's own threshold.
- **Disarmed or muted**: alarms are recorded silently (Library, phone page).
- **Camera offline** (no frames for `offline_after_seconds`): a warning tone when armed.

## The DVR channel
Your DVR / NVR (or SecuritySpy) adds the laptop as an **ONVIF IP camera**. Its picture is Frigate's live
picture with a box, label and score around every person / vehicle in the whole frame, plus NotifyMotion's zone
and line, which blink for 4 s on an alarm. Its **Motion** alarm follows NotifyMotion: each alarm's **Rings on**
ticks (Laptop, UGREEN USB, **DVR Beep**) choose where it rings; by default the line crossing beeps the DVR and
the zone doesn't. Settings → DVR adds "also when disarmed".

**Turn it on**: Settings → **DVR** → *DVR channel* on, **Save**. A password is generated; the page shows the
address, port and password to enter in the DVR, and a **Send Test Alarm** button.

**Frigate side**: the `nm_dvr_in` / `nm_dvr_h264` templates and the `<camera>_dvr` stream from
[`config-snippet.yml`](frigate/config-snippet.yml). go2rtc encodes the stream with libx264 on the CPU
(~5% of one core) only while someone watches; every extra viewer gets a copy at no extra cost. The DVR is sent to NotifyMotion's own
RTSP server on **8556** (`dvr.relay`), which re-serves that stream as the Mac app did (parameter sets in
front of each keyframe, a viewer starts at a keyframe). With go2rtc's own RTSP, a Hikvision DVR recorded the
channel and passed it to Hik-Connect but its monitor said "No Link". The DVR's web page live view doesn't show
this channel either way; check the monitor or Hik-Connect. The service
also checks the picture every 30 s while a DVR watches and restarts the stream if it freezes (`dvr.watchdog`;
it runs `docker exec` into Frigate's container, so your user needs docker access). A nearly black picture
(covered lens, no IR at night) isn't judged.

**On a Hikvision DVR / NVR**: Camera → IP Camera → Custom Add: Protocol **ONVIF**, the laptop's IP,
Management Port **8080**, the user name and password from Settings → DVR, Transfer Protocol **TCP**. Then
Event → Basic Event → **Motion** for that channel: enable it, Linkage Action → **Audible Warning**, arming
schedule all day. Hikvision accepts line crossing / intrusion events only from its own cameras, so NotifyMotion's
alarms arrive as Motion.

**In SecuritySpy**: add a camera with Address = the laptop's IP, **HTTP port 8080** (ONVIF), **RTSP port 8556**
(video: NotifyMotion's relay; **8554**, go2rtc's own, when `dvr.relay` is off), Profile **ONVIF**, Format **RTSP**, the user name and password from Settings → DVR. To trigger on
NotifyMotion's alarms, set the camera's motion capture to use the camera's own (ONVIF) motion events.

| | |
|---|---|
| Picture | H.264 1280×720, 15 fps, ~2.5 Mbit/s per viewer |
| Delay | ~1.5 s behind the camera (Frigate's annotated picture ~0.75 s, overlay + encoding ~0.7 s) |
| Viewers | any number for the picture; up to 16 alarm subscriptions (most DVRs use one) |

The picture is 1280×720 because Frigate draws its boxes on its detection frames (`detect` size).

## Configuration
Everything in the app's Settings is stored in `~/.config/notifymotion/config.toml` (commented, readable by you
only). You can edit it by hand, then `systemctl --user restart notifymotion`. Sections:

| Section | What |
|---|---|
| `[frigate]` | MQTT address, Frigate's API and UI addresses, the camera to watch |
| `[audio]` | the alarm speaker, its volume, silent lead-in, one alarm at a time, longest loop |
| `[zone]`, `[zone.sound]` | Frigate zone name, `rule` (feet / legs / any), objects, score, cooldown, re-arm, sound |
| `[line]`, `[line.sound]` | the two strip zones, direction, objects, score, cooldown, sound |
| `[web]` | the phone page / API: on, port (8090), user, password |
| `[health]` | camera offline after N seconds, warning sound |
| `[schedule]` | arm / disarm times (`enabled`, `arm_at`, `disarm_at`): config file only, not in Settings; when on, "Mute until morning" lasts until `disarm_at` |
| `[dvr]` | DVR channel: on, ONVIF port (8080), user, password, stream name, what raises its alarm, overlay |

| File | |
|---|---|
| `~/.config/notifymotion/config.toml` | settings |
| `~/.local/state/notifymotion/` | armed / mute state, alarm history, tone cache |
| `~/.local/share/notifymotion/app` | the installed app |
| `~/.config/systemd/user/notifymotion.service` | the service |
| `~/frigate/config/notifymotion/dvr_overlay.png` | the DVR overlay (written by the service) |

## Security
NotifyMotion is made for a trusted home network. **Never forward its ports (8080, 8090, 8554, 8556) to the internet**:
use a VPN (e.g. WireGuard or Tailscale) to reach the phone page from outside.

- The phone page / API (8090) uses HTTP Basic auth over plain HTTP: anyone who can watch your Wi-Fi traffic can
  read the password. A wrong password waits 1 s before answering.
- The DVR channel (8080) speaks ONVIF over plain HTTP with WS-Security / HTTP Digest logins, as DVRs expect; it
  sends alarms only to the subscribing DVR's own address or another LAN IP (not to loopback, link-local or host
  names).
- The RTSP picture (8554) is served by Frigate's go2rtc, with no password by default: anyone on your network can
  watch it. The relay for the DVR (8556) asks for the DVR user name and password (Digest or Basic).
- `config.toml` holds these passwords and is saved readable by you only (`0600`).

## Troubleshooting
| Problem | Check |
|---|---|
| The app says "Service not answering" | `systemctl --user status notifymotion`; Settings → Phone → *Control page* must stay on (the app uses it too) |
| No sound | `notifymotion --speakers`; Settings → Alarm → speaker and ▶ test |
| The zone never rings | the zone name in Settings → Detection must exist in Frigate for that camera (the app shows a banner if not) |
| The line never rings | each strip should be about a stride wide, so a walking person is detected in both |
| DVR / SecuritySpy doesn't connect | ONVIF is on **8080**, video on **8556** for the DVR (relay) and **8554** (go2rtc); `journalctl --user -u notifymotion` logs each new DVR address and refused logins |
| DVR picture freezes and isn't restarted | Settings → DVR shows the watchdog's error; "no access to docker" → `sudo usermod -aG docker $USER` and log in again |
| DVR doesn't beep | Settings → DVR shows its alarm subscriptions; set the channel's Motion action in the DVR; **Send Test Alarm** |
| Another device can't reach the laptop | a firewall: `sudo ufw allow 8080,8090,8554,8556/tcp` |

## Development
```sh
python3 -m unittest discover -s tests -t .        # no camera or Frigate needed
python3 -m notifymotion --config my.toml --verbose
python3 -m nmapp
```
| | |
|---|---|
| `notifymotion/` | the service: `rules.py` (alarm rules, pure), `app.py` (wiring, state, history), `mqtt.py` (minimal MQTT client), `audio.py` (PipeWire playback, speaker handling), `web.py` (phone page + API), `onvif.py` (ONVIF camera), `dvr_overlay.py` + `overlay.py` (zone / line drawing), `rtsp_server.py` + `rtsp_relay.py` (the DVR's RTSP: go2rtc's stream re-served), `dvr_watchdog.py` (restarts a frozen DVR picture), `config.py` |
| `nmapp/` | the desktop app (`window.py`, `live.py`, `settings.py`, `library.py`, `client.py`) and the tray icon (`tray.py`, GTK 3) |
| `sounds/`, `assets/` | tones, app and tray icons |
| `frigate/` | Frigate / Mosquitto examples and the label patch |
| `tests/` | unit tests (rules, config, API, ONVIF, RTSP relay, DVR watchdog, overlay, geometry) |

**Coming from the Mac app**: detection, tracking, recording and snapshots moved to Frigate. The alarm rules,
tones, zone rules, DVR (ONVIF) output and the app's look were carried over.

## License
GPL-3.0-or-later, as the Mac app. See [LICENSE](LICENSE).
