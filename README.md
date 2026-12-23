# NotifyMotion for Frigate

**An alarm for your CCTV camera on Linux.** NotifyMotion plays an alarm sound on the laptop and on a speaker of
your choice (e.g. a USB sound card wired to speakers in another room) when a person (or vehicle) walks into a
zone on your camera picture.

[Frigate](https://frigate.video) does the hard part (watching the camera, detecting and tracking people,
recording). NotifyMotion adds what Frigate doesn't: **an alarm rule, an alarm sound, a desktop app and a phone
page**. It is the Linux successor of NotifyMotion for Intel Macs, which did the same next to SecuritySpy.

## Contents
- [What it does](#what-it-does)
- [How it works](#how-it-works)
- [Requirements](#requirements)
- [Setup](#setup)
- [Using it](#using-it)
- [Alarm rules](#alarm-rules)
- [Configuration](#configuration)
- [Security](#security)
- [Troubleshooting](#troubleshooting)
- [Development](#development)
- [License](#license)

## What it does
- **Zone alarm**: rings when someone enters a zone you draw on the picture. You choose when they count as
  inside: **feet** inside, **legs** inside (the lower 40 % of their box touches the zone), or **any** part of the
  box.
- **Alarm sound**: 8 built-in tones with their own volume, played once, twice, or in a loop until you press
  Stop. Each alarm rings on the **laptop**, the **USB sound card**, or both. If the USB card is unplugged, the
  laptop's own speaker is used and the alarm moves back when it returns.
- **Sensible rules**: rings once per person, then a cooldown that ends early when the zone is empty again;
  parked cars don't ring; people and vehicles have separate cooldowns; a warning tone when the camera goes
  offline.
- **Arm / disarm / mute** (15 min, 1 h, until morning, until armed). Disarmed or muted, alarms are still
  recorded silently.
- **Two outputs**: the USB card is unmuted and set to its alarm volume before every alarm (USB cards often come
  back muted after a replug); the laptop is set to its own alarm volume and put back as it was afterwards.
- **Desktop app** (GTK 4 / libadwaita): live picture with the zone drawn on it, drawing the zone with the mouse
  (written straight into Frigate), settings with a Test button for each speaker and each sound, and banners when
  something is wrong.
- **Alarm Library**: every alarm, rang or silent, with Frigate's pictures; filters by day, kind, people /
  vehicles and result; a large view with ← / →, **Open in Frigate**, and **Delete** (or clear the whole Library;
  Frigate keeps its own events and recordings).
- **Tray icon**: armed / muted / ringing at a glance, arm, mute and stop from the panel, a silent notification for each
  alarm.
- **Phone page** on your home Wi-Fi (password protected): arm, mute, **STOP SOUND**, test sounds, recent alarms.

## How it works
```
                ┌── main stream ──▶ DVR / NVR ──▶ TV        (live picture; the DVR records on its own)
 IP camera ─────┤
                └── RTSP ──▶ Frigate (Docker; go2rtc: main stream → recording, sub-stream → detection
                               │       on the Intel GPU with OpenVINO)
                               │  events over MQTT
                               ▼
                          Mosquitto (Docker, localhost)
                               │
                               ▼
                   NotifyMotion service (systemd user service)
                     ├─ alarm rules: zone, cooldowns
                     ├─ sound ──▶ laptop speakers and / or the USB sound card
                     ├─ phone page + API, port 8090 ◀── desktop app, tray icon, phone
                     └─ camera health (Frigate's API)
```
1. **Frigate** watches the camera and tracks every person / vehicle. Each time a tracked object appears,
   moves, changes zone or disappears, Frigate publishes an event on MQTT.
2. **NotifyMotion** (a background service) reads those events, applies the alarm rules and plays the sound. It
   keeps running with or without the app open, and starts at boot.
3. **The desktop app, the tray icon and the phone page** all talk to the service through its small web API
   (port 8090). Closing them never stops the alarms.

A DVR / NVR, if you have one, takes the camera directly and has nothing to do with NotifyMotion.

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

On Linux Mint / Ubuntu / Debian:
```sh
sudo apt install pipewire-bin pulseaudio-utils python3-gi python3-gi-cairo python3-cairo \
                 gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-xapp-1.0 gir1.2-notify-0.7
```
The service alone needs only Python, `pw-play` and `pactl`; the rest is for the app and the tray.

## Setup
### 1. Frigate and Mosquitto
Add the Mosquitto service and Frigate's settings; examples are in [`frigate/`](frigate/):
- [`docker-compose-snippet.yml`](frigate/docker-compose-snippet.yml): the `mosquitto` service (published on
  localhost only) and the Frigate ports (`127.0.0.1:5000` for the API NotifyMotion uses, `127.0.0.1:8554` for
  go2rtc's restream).
- [`mosquitto.conf`](frigate/mosquitto.conf): goes to `~/frigate/mosquitto/config/`.
- [`config-snippet.yml`](frigate/config-snippet.yml): `mqtt`, the OpenVINO detector and model, the camera's
  main stream and sub-stream through go2rtc (main for recording, sub for detection), and recording kept only
  around a person in the alarm zone.

Then `docker compose up -d` in your Frigate folder.

**Sub-stream for detection:** set `detect` width / height to the sub-stream's size (on a Hikvision camera:
Configuration → Video → Sub Stream). Zones are stored relative to the picture, so they keep their place as
long as both streams have the same shape (16:9). If far-away people are missed, detect on the main stream.

**Detection model (optional):** the snippet uses YOLOv9-s at 320×320 on the Intel GPU (~24 ms a detection on a
UHD 630). [`tools_yolov9_to_320.py`](tools_yolov9_to_320.py) rebuilds a 640×640 YOLOv9 OpenVINO model for
320×320 input. Frigate's default model works too.

### 2. Install NotifyMotion
```sh
git clone https://github.com/Doom-Lord/NotifyMotion-Frigate.git && cd NotifyMotion-Frigate
./install.sh
```
`install.sh` (no sudo) copies the app to `~/.local/share/notifymotion/app`, adds the commands `notifymotion`,
`notifymotion-app` and `notifymotion-tray`, the menu entry and icons, enables the `notifymotion` systemd
**user** service and starts the tray icon at login. So that the service also runs from boot with nobody logged
in, run once: `loginctl enable-linger` (the installer reminds you if it is off). On the first run it writes
`~/.config/notifymotion/config.toml` with a fresh password for the phone page. Run it again after any update;
your settings are kept.

### 3. Pick the camera, speakers and zone
Open **NotifyMotion** from the menu:
1. **Settings → Camera**: the Frigate camera to watch.
2. **Settings → Alarm**: the USB sound card and the laptop speakers (each with a Test button), and which of the
   two the zone alarm **rings on**.
3. **Draw Zone…** (Ctrl+D): click the corners on the live picture, **Save**. The zone is written straight into
   Frigate (no restart) and becomes the alarm zone. The camera from step 1 has to exist in Frigate. Then
   **Settings → Detection → Rings when**: feet / legs / any.

You can also draw zones in Frigate's own UI (Settings → Masks / Zones) and pick them in Settings → Detection.

**Phone page from your phone**: keep the laptop's address fixed (a DHCP reservation in your router).

## Using it
- **Desktop app** (*NotifyMotion* in the menu):
  - the main window shows the live picture of the camera chosen in Settings → Camera: the alarm zone in red,
    other Frigate zones dashed; the title shows the camera and its frame rate;
  - the header has **Armed / Disarmed**, Mute, **Stop sound** (while ringing), the Library and Settings;
  - the status line shows Frigate, the alarm link (MQTT), the USB speaker, the detector's speed and the last
    alarm;
  - banners warn when something is wrong (service down, camera offline, USB speaker unplugged, zone not in
    Frigate), most with a button that starts the service or opens the right Settings tab;
  - **Alarm Library** (Ctrl+L): see above; ← / → step through alarms, Delete deletes one, F5 refreshes;
  - **Info** (Ctrl+I): service version, Frigate version, detector model and speed, cameras, speaker, MQTT;
  - **Settings** (Ctrl+,), one tab each with its own Save button (Ctrl+S); closing with unsaved changes asks
    first:
    - *General*: service status and restart, the tray icon, open the app at login;
    - *Camera*: the alarm camera, Frigate and MQTT addresses, the camera-offline warning and its sound;
    - *Detection*: the zone, *Rings when* (feet / legs / any), people / vehicles, minimum score, cooldown,
      re-arm;
    - *Alarm*: the USB card (volume, fall back to the laptop), the laptop speakers (alarm volume), the zone's
      sound, volume, play mode and *Rings on* ticks, silent lead-in, one alarm at a time, longest loop;
    - *Phone*: the phone page's address (with a Copy button), port, user and password.
  - Keyboard: Ctrl+Shift+A arm / disarm, Ctrl+. stop the sound, Ctrl+D draw the zone, Ctrl+? all shortcuts,
    Ctrl+Q quit. While drawing: Ctrl+Z / Backspace undo, Enter save, Esc cancel.
- **Tray icon**: a CCTV camera. Green dot = armed, yellow = muted, red blinking = ringing, slashed = disarmed.
  Left click opens the app; right click arms, stops, mutes, unmutes, opens the Library or Settings. A desktop
  notification for every alarm that rings and every camera offline / back.
- **Phone**: `http://<laptop IP>:8090`, user `admin`, the password from Settings → Phone (or
  `[web] password` in the config): arm / disarm, mute, **STOP SOUND**, health (camera, Frigate, MQTT, both
  speakers), test sounds, the latest alarms with thumbnails, and a link to Frigate. Tip: "Add to Home screen".
- **Terminal**:
  ```sh
  notifymotion --speakers          # list the audio outputs, mark the USB and laptop ones
  notifymotion --test zone         # play the zone sound (or offline)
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
- People and vehicles have separate cooldowns. `min_score` adds a bar on top of Frigate's own threshold.
- **Disarmed or muted**, or no *Rings on* speaker ticked: alarms are recorded silently (Library, phone page).
  "Mute until morning" ends at 07:00.
- **Camera offline** (no frames for `offline_after_seconds`): a warning tone when armed.

## Configuration
Everything in the app's Settings is stored in `~/.config/notifymotion/config.toml` (commented, readable by you
only). You can edit it by hand, then `systemctl --user restart notifymotion`. Sections:

| Section | What |
|---|---|
| `[frigate]` | MQTT address, Frigate's API and UI addresses, the camera to watch |
| `[audio]` | the USB sound card and the laptop speakers, their volumes, silent lead-in, one alarm at a time, longest loop |
| `[zone]`, `[zone.sound]` | Frigate zone name, `rule` (feet / legs / any), objects, score, cooldown, re-arm, sound and `outputs` (`"laptop"`, `"usb"`) |
| `[web]` | the phone page / API: on, port (8090), user, password |
| `[health]` | camera offline after N seconds, warning sound |

Sections from older versions (`[line]`, `[schedule]`, `[dvr]`) are ignored and dropped the next time the
settings are saved.

| File | |
|---|---|
| `~/.config/notifymotion/config.toml` | settings |
| `~/.local/state/notifymotion/` | armed / mute state, alarm history, tone cache, a picture of each alarm (shown when Frigate kept none) |
| `~/.local/share/notifymotion/app` | the installed app |
| `~/.config/systemd/user/notifymotion.service` | the service |

## Security
NotifyMotion is made for a trusted home network. **Never forward its port 8090 to the internet**: use a VPN
(e.g. WireGuard or Tailscale) to reach the phone page from outside.

- The phone page / API (8090) uses HTTP Basic auth over plain HTTP: anyone who can watch your Wi-Fi traffic can
  read the password. A wrong password waits 1 s before answering.
- Frigate's API (5000) and go2rtc's restream (8554) are published on localhost only.
- `config.toml` holds the password and is saved readable by you only (`0600`).

## Troubleshooting
| Problem | Check |
|---|---|
| The app says "Service not answering" | `systemctl --user status notifymotion`; Settings → Phone → *Control page* must stay on (the app uses it too) |
| No sound | `notifymotion --speakers`; Settings → Alarm → the Test buttons, and the zone's *Rings on* ticks |
| The zone never rings | the zone name in Settings → Detection must exist in Frigate for that camera (the app shows a banner if not) |
| People are missed | Frigate's detect size must match the sub-stream; try detecting on the main stream |
| The phone can't reach the laptop | a firewall: `sudo ufw allow 8090/tcp` |
| Other apps' sounds play on the alarm speaker | the USB card became the default output when it was plugged in: Settings → Sound → Output → the laptop's speakers (`wpctl set-default <id>`, ids from `wpctl status`). Alarms still use the speakers picked in NotifyMotion |

## Development
```sh
python3 -m unittest discover -s tests -t .        # no camera or Frigate needed
python3 -m notifymotion --config my.toml --verbose
python3 -m nmapp
```
| | |
|---|---|
| `notifymotion/` | the service: `rules.py` (alarm rules, pure), `app.py` (wiring, state, history), `mqtt.py` (minimal MQTT client), `audio.py` (PipeWire playback, speaker handling), `web.py` (phone page + API), `overlay.py` + `geometry.py` (zone drawing and tests), `config.py` |
| `nmapp/` | the desktop app (`window.py`, `live.py`, `settings.py`, `library.py`, `client.py`) and the tray icon (`tray.py`, GTK 3) |
| `sounds/`, `assets/` | tones, app and tray icons |
| `frigate/` | Frigate / Mosquitto examples |
| `tests/` | unit tests (rules, config, API, geometry) |

**Coming from the Mac app**: detection, tracking, recording and snapshots moved to Frigate. The alarm rules,
tones, zone rules and the app's look were carried over. Version 1.2 dropped the DVR channel (the DVR takes the
camera directly), the crossing line and the arming schedule.

## License
GPL-3.0-or-later, as the Mac app. See [LICENSE](LICENSE).
