# SPDX-License-Identifier: GPL-3.0-or-later
"""config.toml: Frigate connection, outputs (laptop speakers, UGREEN USB, DVR beep), zone, line, control page,
health, schedule.
Tolerant like the Mac app's settings.json: a missing or bad key takes its default (and is logged)."""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import tomllib
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from pathlib import Path

log = logging.getLogger("notifymotion.config")
_warnings: ContextVar[list[str] | None] = ContextVar("config_warnings", default=None)


def _warn(text: str) -> None:
    """Log a config problem, and hand it to the parse() under way in this thread when it collects them."""
    log.warning("config: %s", text)
    got = _warnings.get()
    if got is not None:
        got.append(text)

VEHICLES = frozenset({"car", "motorcycle", "bus", "truck"})
MODES = ("once", "twice", "loop")
DIRECTIONS = ("both", "a_to_b", "b_to_a")
OUTPUTS = ("laptop", "usb", "dvr")    # where an alarm rings: the laptop's speakers, the UGREEN USB card, the DVR
SPEAKERS = ("laptop", "usb")
SOUNDS = ("soft-chime", "doorbell", "triple-beep", "urgent-beep", "siren-sweep", "bell-ding", "gentle-ping",
          "modern-buzzer")


def config_dir() -> Path:
    if os.environ.get("NOTIFYMOTION_CONFIG_DIR"):
        return Path(os.environ["NOTIFYMOTION_CONFIG_DIR"])
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "notifymotion"


def state_dir() -> Path:
    if os.environ.get("NOTIFYMOTION_STATE_DIR"):
        return Path(os.environ["NOTIFYMOTION_STATE_DIR"])
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "notifymotion"


@dataclass
class SoundCfg:
    sound: str = "siren-sweep"
    volume: float = 0.8          # 0..1, the alarm's own loudness (the card's volume is audio.sink_volume)
    mode: str = "twice"          # once | twice | loop (until Stop, at most audio.loop_max_seconds)
    outputs: list[str] = field(default_factory=lambda: ["usb"])   # any of OUTPUTS; [] = only logged


@dataclass
class ZoneCfg:
    enabled: bool = True
    name: str = "alarm_zone"     # the Frigate zone's name
    objects: list[str] = field(default_factory=lambda: ["person"])   # labels, or "vehicle" for all vehicles
    min_score: float = 0.0       # extra bar on Frigate's score; 0 = trust Frigate's own threshold
    cooldown_seconds: float = 30.0
    rearm_after_empty_seconds: float = 5.0   # cooldown ends early once the zone was empty this long; 0 = off
    rule: str = "feet"           # feet (Frigate's own test) | legs (bottom 40 % of the box) | any (any overlap)
    sound: SoundCfg = field(default_factory=SoundCfg)


@dataclass
class LineCfg:
    enabled: bool = True
    zone_a: str = "line_a"       # two thin Frigate zones side by side; going A then B is a crossing A → B
    zone_b: str = "line_b"
    direction: str = "both"      # both | a_to_b | b_to_a
    objects: list[str] = field(default_factory=lambda: ["person"])
    min_score: float = 0.0
    cooldown_seconds: float = 10.0
    sound: SoundCfg = field(default_factory=lambda: SoundCfg(sound="doorbell", mode="once", outputs=["usb", "dvr"]))
    points: list[float] = field(default_factory=list)   # x1, y1, x2, y2 (0..1) as drawn in the app
    strip: float = 0.04                                  # width of each strip, fraction of the picture height


@dataclass
class FrigateCfg:
    mqtt_host: str = "127.0.0.1"
    mqtt_port: int = 1883
    mqtt_username: str = ""
    mqtt_password: str = ""
    topic_prefix: str = "frigate"
    api_url: str = "http://127.0.0.1:5000"     # Frigate's local unauthenticated API (stats, thumbnails)
    ui_url: str = ""                           # link on the control page; "" = https://<this host>:8971
    camera: str = "hikvision"                  # "" = every camera


@dataclass
class AudioCfg:
    speaker: str = "usb"         # the UGREEN USB card's PipeWire sink: exact name, or part of its name/description
    sink_volume: int = 100       # set on the USB card (and unmuted) before each alarm, percent; 0 = leave it
    usb_fallback: bool = True    # the USB card is unplugged: its alarms ring on the laptop's speakers instead
    laptop_speaker: str = "pci"  # the laptop's own sound card, like `speaker`; matching nothing = the default output
    laptop_volume: int = 80      # set on the laptop (and unmuted) for an alarm, then put back; 0 = leave the volume
    lead_in_ms: int = 300        # silence before each tone, so a sleeping USB card doesn't clip the start
    one_alarm_at_a_time: bool = False
    loop_max_seconds: float = 120.0


@dataclass
class WebCfg:
    enabled: bool = True
    listen: str = "0.0.0.0"
    port: int = 8090
    username: str = "admin"
    password: str = ""


@dataclass
class HealthCfg:
    offline_after_seconds: float = 90.0
    offline_alarm_when_disarmed: bool = False
    offline_sound: SoundCfg = field(default_factory=lambda: SoundCfg(sound="triple-beep", volume=0.6, mode="twice"))


@dataclass
class DvrCfg:
    """A DVR/NVR adds NotifyMotion as an ONVIF camera; its Motion alarm (the DVR's beep, popup, recording) follows
    NotifyMotion's triggers. The picture is Frigate's H.264 copy (go2rtc stream `stream`)."""
    enabled: bool = False
    port: int = 8080                  # ONVIF (HTTP): the DVR's "management port"
    username: str = "admin"
    password: str = ""
    stream: str = "hikvision_dvr"     # go2rtc stream name in Frigate's config
    rtsp_port: int = 8554             # Frigate's RTSP restream port
    relay: bool = True                # the DVR gets the picture from NotifyMotion's own RTSP server (relay_port)
    relay_port: int = 8556            # that server's port (the Hikvision monitor said No Link with go2rtc's)
    when_disarmed: bool = True        # send even when NotifyMotion is disarmed (the DVR has its own arming)
    overlay: bool = True              # draw the zone and the line on the DVR's picture (Frigate draws the boxes)
    overlay_file: str = "~/frigate/config/notifymotion/dvr_overlay.png"   # /config/... inside Frigate
    watchdog: bool = True             # restart the stream when its picture freezes (needs docker access)
    frigate_container: str = "frigate"   # Frigate's docker container (the watchdog runs ffmpeg in it)


@dataclass
class ScheduleCfg:
    enabled: bool = False
    arm_at: str = "22:00"
    disarm_at: str = "06:30"


@dataclass
class Config:
    frigate: FrigateCfg = field(default_factory=FrigateCfg)
    audio: AudioCfg = field(default_factory=AudioCfg)
    zone: ZoneCfg = field(default_factory=ZoneCfg)
    line: LineCfg = field(default_factory=LineCfg)
    web: WebCfg = field(default_factory=WebCfg)
    health: HealthCfg = field(default_factory=HealthCfg)
    schedule: ScheduleCfg = field(default_factory=ScheduleCfg)
    dvr: DvrCfg = field(default_factory=DvrCfg)
    path: Path | None = None


# MARK: - Tolerant reading


def pick_camera(configured: str, cams: dict) -> str | None:
    """The Frigate camera to use: the configured one, or Frigate's only camera when watching all; None when
    that is unclear (the configured one is missing, or there are several)."""
    if configured:
        return configured if configured in cams else None
    return next(iter(cams)) if len(cams) == 1 else None


def _take(table: dict, key: str, default, where: str, check=None):
    if key not in table:
        return default
    v = table[key]
    want = type(default)
    ok = isinstance(v, want) or (want is float and isinstance(v, int) and not isinstance(v, bool))
    if ok and want is list and key != "points":
        ok = all(isinstance(x, str) for x in v)
    if ok and check is not None:
        ok = check(v)
    if not ok:
        _warn(f"{where}.{key} = {v!r} is not valid, using {default!r}")
        return default
    return float(v) if want is float else v


def _clock(v: str) -> bool:
    return bool(re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", v))


def _valid_outputs(v: list) -> bool:
    return all(x in OUTPUTS for x in v) and len(set(v)) == len(v)


def _old_outputs(t: dict, usb_spec: str, to_dvr: bool) -> list[str]:
    """outputs for a config from before them: the one `speaker` (empty = the USB card), plus the DVR when the old
    dvr.send_zone / send_line said so."""
    sp = t.get("speaker", "") if isinstance(t.get("speaker", ""), str) else ""
    out = ["usb"] if not sp or sp == usb_spec or "usb" in sp.casefold() else ["laptop"]
    return out + (["dvr"] if to_dvr else [])


def _sound(t: dict, d: SoundCfg, where: str, old: list[str] | None = None) -> SoundCfg:
    """`old`: the outputs to use when the table has none (a config written before outputs existed)."""
    if not isinstance(t, dict):
        return d
    outputs = d.outputs if "outputs" in t or old is None or not t else old
    outputs = _take(t, "outputs", list(outputs), where, _valid_outputs)
    return SoundCfg(
        sound=_take(t, "sound", d.sound, where, lambda v: v in SOUNDS),
        volume=_take(t, "volume", d.volume, where, lambda v: 0 <= v <= 1),
        mode=_take(t, "mode", d.mode, where, lambda v: v in MODES),
        outputs=[o for o in OUTPUTS if o in outputs],
    )


def _section(raw: dict, name: str) -> dict:
    t = raw.get(name, {})
    return t if isinstance(t, dict) else {}


def parse(raw: dict, warnings: list[str] | None = None) -> Config:
    """Settings from a TOML / JSON table; every problem is logged and, when given, added to `warnings`."""
    token = _warnings.set(warnings)
    try:
        return _parse(raw)
    finally:
        _warnings.reset(token)


def _parse(raw: dict) -> Config:
    c = Config()
    f, d = _section(raw, "frigate"), c.frigate
    c.frigate = FrigateCfg(
        mqtt_host=_take(f, "mqtt_host", d.mqtt_host, "frigate"),
        mqtt_port=_take(f, "mqtt_port", d.mqtt_port, "frigate", lambda v: 0 < v < 65536),
        mqtt_username=_take(f, "mqtt_username", d.mqtt_username, "frigate"),
        mqtt_password=_take(f, "mqtt_password", d.mqtt_password, "frigate"),
        topic_prefix=_take(f, "topic_prefix", d.topic_prefix, "frigate", lambda v: bool(v.strip("/"))).strip("/"),
        api_url=_take(f, "api_url", d.api_url, "frigate").rstrip("/"),
        ui_url=_take(f, "ui_url", d.ui_url, "frigate").rstrip("/"),
        camera=_take(f, "camera", d.camera, "frigate"),
    )
    a, d = _section(raw, "audio"), c.audio
    c.audio = AudioCfg(
        speaker=_take(a, "speaker", d.speaker, "audio"),
        sink_volume=_take(a, "sink_volume", d.sink_volume, "audio", lambda v: 0 <= v <= 150),
        usb_fallback=_take(a, "usb_fallback", d.usb_fallback, "audio"),
        laptop_speaker=_take(a, "laptop_speaker", d.laptop_speaker, "audio"),
        laptop_volume=_take(a, "laptop_volume", d.laptop_volume, "audio", lambda v: 0 <= v <= 150),
        lead_in_ms=_take(a, "lead_in_ms", d.lead_in_ms, "audio", lambda v: 0 <= v <= 3000),
        one_alarm_at_a_time=_take(a, "one_alarm_at_a_time", d.one_alarm_at_a_time, "audio"),
        loop_max_seconds=_take(a, "loop_max_seconds", d.loop_max_seconds, "audio", lambda v: 5 <= v <= 3600),
    )
    old_dvr = _section(raw, "dvr")      # dvr.send_zone / send_line: before outputs, the DVR was chosen there
    usb = c.audio.speaker
    z, d = _section(raw, "zone"), c.zone
    c.zone = ZoneCfg(
        enabled=_take(z, "enabled", d.enabled, "zone"),
        name=_take(z, "name", d.name, "zone", bool),
        objects=_take(z, "objects", d.objects, "zone", bool),
        min_score=_take(z, "min_score", d.min_score, "zone", lambda v: 0 <= v <= 1),
        cooldown_seconds=_take(z, "cooldown_seconds", d.cooldown_seconds, "zone", lambda v: v >= 0),
        rearm_after_empty_seconds=_take(z, "rearm_after_empty_seconds", d.rearm_after_empty_seconds, "zone",
                                        lambda v: v >= 0),
        rule=_take(z, "rule", d.rule, "zone", lambda v: v in ("feet", "legs", "any")),
        sound=_sound(z.get("sound", {}), d.sound, "zone.sound",
                     _old_outputs(z.get("sound", {}), usb, old_dvr.get("send_zone") is True)),
    )
    ln, d = _section(raw, "line"), c.line
    c.line = LineCfg(
        enabled=_take(ln, "enabled", d.enabled, "line"),
        zone_a=_take(ln, "zone_a", d.zone_a, "line", bool),
        zone_b=_take(ln, "zone_b", d.zone_b, "line", bool),
        direction=_take(ln, "direction", d.direction, "line", lambda v: v in DIRECTIONS),
        objects=_take(ln, "objects", d.objects, "line", bool),
        min_score=_take(ln, "min_score", d.min_score, "line", lambda v: 0 <= v <= 1),
        cooldown_seconds=_take(ln, "cooldown_seconds", d.cooldown_seconds, "line", lambda v: v >= 0),
        sound=_sound(ln.get("sound", {}), d.sound, "line.sound",
                     _old_outputs(ln.get("sound", {}), usb, old_dvr.get("send_line", True) is True)),
        points=_take(ln, "points", d.points, "line",
                     lambda v: len(v) in (0, 4) and all(isinstance(x, (int, float)) and 0 <= x <= 1 for x in v)),
        strip=_take(ln, "strip", d.strip, "line", lambda v: 0.005 <= v <= 0.3),
    )
    c.line.points = [float(x) for x in c.line.points]
    if c.line.zone_a == c.line.zone_b:
        _warn("line.zone_a and line.zone_b are the same zone: the line is off")
        c.line.enabled = False
    w, d = _section(raw, "web"), c.web
    c.web = WebCfg(
        enabled=_take(w, "enabled", d.enabled, "web"),
        listen=_take(w, "listen", d.listen, "web"),
        port=_take(w, "port", d.port, "web", lambda v: 0 < v < 65536),
        username=_take(w, "username", d.username, "web", bool),
        password=_take(w, "password", d.password, "web"),
    )
    h, d = _section(raw, "health"), c.health
    c.health = HealthCfg(
        offline_after_seconds=_take(h, "offline_after_seconds", d.offline_after_seconds, "health", lambda v: v >= 15),
        offline_alarm_when_disarmed=_take(h, "offline_alarm_when_disarmed", d.offline_alarm_when_disarmed, "health"),
        offline_sound=_sound(h.get("offline_sound", {}), d.offline_sound, "health.offline_sound",
                             _old_outputs(h.get("offline_sound", {}), usb, False)),
    )
    s, d = _section(raw, "schedule"), c.schedule
    c.schedule = ScheduleCfg(
        enabled=_take(s, "enabled", d.enabled, "schedule"),
        arm_at=_take(s, "arm_at", d.arm_at, "schedule", _clock),
        disarm_at=_take(s, "disarm_at", d.disarm_at, "schedule", _clock),
    )
    v, d = _section(raw, "dvr"), c.dvr
    c.dvr = DvrCfg(
        enabled=_take(v, "enabled", d.enabled, "dvr"),
        port=_take(v, "port", d.port, "dvr", lambda x: 0 < x < 65536),
        username=_take(v, "username", d.username, "dvr", bool),
        password=_take(v, "password", d.password, "dvr"),
        stream=_take(v, "stream", d.stream, "dvr", lambda x: bool(re.fullmatch(r"[\w.-]+", x))),
        rtsp_port=_take(v, "rtsp_port", d.rtsp_port, "dvr", lambda x: 0 < x < 65536),
        relay=_take(v, "relay", d.relay, "dvr"),
        relay_port=_take(v, "relay_port", d.relay_port, "dvr", lambda x: 1024 <= x < 65536),
        when_disarmed=_take(v, "when_disarmed", d.when_disarmed, "dvr"),
        overlay=_take(v, "overlay", d.overlay, "dvr"),
        overlay_file=_take(v, "overlay_file", d.overlay_file, "dvr", lambda x: x.endswith(".png")),
        watchdog=_take(v, "watchdog", d.watchdog, "dvr"),
        frigate_container=_take(v, "frigate_container", d.frigate_container, "dvr",
                                lambda x: bool(re.fullmatch(r"[\w.-]+", x))),
    )
    return c


def load(path: Path) -> Config:
    with open(path, "rb") as fh:
        c = parse(tomllib.load(fh))
    c.path = path
    if c.web.enabled and not c.web.password:
        log.warning("config: web.password is empty: the control page is off")
        c.web.enabled = False
    if c.dvr.enabled and not c.dvr.password:
        log.warning("config: dvr.password is empty: the DVR channel is off")
        c.dvr.enabled = False
    if c.dvr.enabled and c.web.enabled and c.dvr.port == c.web.port:
        log.warning("config: dvr.port is the control page's port: the DVR channel is off")
        c.dvr.enabled = False
    return c


def to_dict(c: Config) -> dict:
    d = asdict(c)
    d.pop("path", None)
    return d


def _toml_value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, str):
        return json.dumps(v, ensure_ascii=False)
    if isinstance(v, list):
        return "[" + ", ".join(_toml_value(x) for x in v) + "]"
    raise TypeError(f"cannot write {type(v).__name__} to TOML")


def to_toml(c: Config) -> str:
    out = ["# NotifyMotion for Frigate. Written by the NotifyMotion app; you can still edit it by hand",
           "# (then: systemctl --user restart notifymotion). Sounds: " + " ".join(SOUNDS)]

    def table(name: str, d: dict) -> None:
        out.append(f"\n[{name}]")
        subs = []
        for k, v in d.items():
            if isinstance(v, dict):
                subs.append((f"{name}.{k}", v))
            else:
                out.append(f"{k} = {_toml_value(v)}")
        for n, sub in subs:
            table(n, sub)

    for name, d in to_dict(c).items():
        table(name, d)
    return "\n".join(out) + "\n"


def save(c: Config, path: Path) -> None:
    """Atomically, readable by this user only (it holds the control-page password)."""
    text = to_toml(c)
    tomllib.loads(text)  # never write a file we can't read back
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(text)
    os.replace(tmp, path)


def write_default(path: Path) -> None:
    """First run: the commented default config with a fresh control-page password, readable by this user only."""
    text = DEFAULT_TOML.replace("@PASSWORD@", secrets.token_urlsafe(12))
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(text)


DEFAULT_TOML = """\
# NotifyMotion for Frigate. Restart after editing:  systemctl --user restart notifymotion
# Sounds: soft-chime doorbell triple-beep urgent-beep siren-sweep bell-ding gentle-ping modern-buzzer
# Modes: once | twice | loop (until Stop on the control page, at most audio.loop_max_seconds)

[frigate]
mqtt_host = "127.0.0.1"
mqtt_port = 1883
topic_prefix = "frigate"
api_url = "http://127.0.0.1:5000"   # Frigate's local API (camera health, thumbnails)
ui_url = ""                         # Frigate link on the control page; empty = https://<this laptop>:8971
camera = "hikvision"                # empty = every camera

# Three outputs an alarm can ring on (each alarm ticks them in its `outputs`): "laptop" (the laptop's speakers),
# "usb" (the UGREEN USB card) and "dvr" (the DVR's beep, see [dvr]).
[audio]
speaker = "usb"          # the UGREEN card: exact PipeWire sink name or part of it (notifymotion --speakers lists them)
sink_volume = 100        # the card's volume, set (and unmuted) before every alarm; 0 = leave it alone
usb_fallback = true      # the UGREEN card is unplugged: its alarms ring on the laptop's speakers instead
laptop_speaker = "pci"   # the laptop's own sound card, like `speaker`; matching nothing = the default output
laptop_volume = 80       # set (and unmuted) for an alarm, then put back as it was; 0 = leave the volume alone
lead_in_ms = 300         # silence before each tone so a sleeping USB card doesn't cut off the start
one_alarm_at_a_time = false
loop_max_seconds = 120

# Draw a zone with this name in Frigate (Settings -> Masks / Zones). Frigate counts an object as inside
# when the bottom middle of its box (the feet) is in the zone.
[zone]
enabled = true
name = "alarm_zone"
objects = ["person"]          # labels, or "vehicle" = car, motorcycle, bus, truck
min_score = 0.0               # extra bar on Frigate's score (0..1); 0 = trust Frigate
cooldown_seconds = 30
rearm_after_empty_seconds = 5 # the cooldown ends early once the zone has been empty this long; 0 = off
rule = "feet"                 # feet (Frigate's test) | legs (bottom 40 % of the box touches the zone) | any

[zone.sound]
sound = "siren-sweep"
volume = 0.8
mode = "twice"
outputs = ["usb"]             # any of "laptop", "usb", "dvr"

# The crossing line = two thin Frigate zones drawn side by side along the line.
# Entering line_a then line_b is a crossing A -> B.
[line]
enabled = true
zone_a = "line_a"
zone_b = "line_b"
direction = "both"            # both | a_to_b | b_to_a
objects = ["person"]
min_score = 0.0
cooldown_seconds = 10

[line.sound]
sound = "doorbell"
volume = 0.8
mode = "once"
outputs = ["usb", "dvr"]

# Control page for your phone: http://<this laptop's IP>:8090
[web]
enabled = true
listen = "0.0.0.0"
port = 8090
username = "admin"
password = "@PASSWORD@"

# Camera offline (Frigate gets no frames) for this long -> a warning tone (when armed).
[health]
offline_after_seconds = 90
offline_alarm_when_disarmed = false

[health.offline_sound]
sound = "triple-beep"
volume = 0.6
mode = "twice"
outputs = ["usb"]

# Arm and disarm automatically at these times (you can still change it by hand in between).
[schedule]
enabled = false
arm_at = "22:00"
disarm_at = "06:30"

# DVR channel: add this laptop to your DVR as an ONVIF camera (port below, this username / password);
# the DVR's Motion alarm (its beep) rings for the alarms with "dvr" in their outputs. Picture: Frigate's go2rtc
# stream `stream`.
[dvr]
enabled = false
port = 8080
username = "admin"
password = ""
stream = "hikvision_dvr"
rtsp_port = 8554
relay = true            # the DVR's picture comes from NotifyMotion's own RTSP server on relay_port
relay_port = 8556
when_disarmed = true
overlay = true          # zone + line on the DVR's picture (Frigate draws the boxes)
overlay_file = "~/frigate/config/notifymotion/dvr_overlay.png"
watchdog = true         # restart the stream if its picture freezes (runs ffmpeg in Frigate's container)
frigate_container = "frigate"
"""
