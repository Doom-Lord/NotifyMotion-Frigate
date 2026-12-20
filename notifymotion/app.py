# SPDX-License-Identifier: GPL-3.0-or-later
"""Wires it together: MQTT -> rules -> alarm policy -> sound, plus armed / mute state (kept across restarts),
the alarm history, the arming schedule and Frigate / camera health."""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path

from . import VERSION
from .alarm import Snooze, decide
from .audio import NAMES, SoundPlayer
from .config import Config, SoundCfg, pick_camera
from .mqtt import Subscriber
from .dvr_overlay import DvrOverlay
from .dvr_watchdog import DvrWatchdog
from .geometry import parse_coords
from .onvif import OnvifServer, StreamInfo, lan_address
from .rtsp_relay import RtspRelay
from .rtsp_server import RTSPServer
from .rules import Rules, Trigger

log = logging.getLogger("notifymotion")

HISTORY_MAX = 2000
HEALTH_EVERY = 15.0
TICK = 5.0
ZONE_SHAPE_EVERY = 60.0
DIRECTION_TEXT = {"a_to_b": "A → B", "b_to_a": "B → A"}


def _write_json(path: Path, data) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w") as fh:
        json.dump(data, fh)
    os.replace(tmp, path)


def _dvr_server(c: Config) -> tuple:
    d = c.dvr
    return (d.enabled, d.port, d.username, d.password, d.stream, d.rtsp_port, d.relay, d.relay_port)


def dvr_stream_port(d) -> int:
    """The RTSP port the DVR is sent to: NotifyMotion's relay, or Frigate's go2rtc."""
    return d.relay_port if d.relay else d.rtsp_port


MORNING = "07:00"     # "mute until morning" without a schedule


def next_morning(now: datetime, schedule) -> datetime:
    """When "until morning" ends: the schedule's disarm time when the schedule is on, else MORNING; always the
    next such time after `now` (tonight's mute ends tomorrow, an early-morning mute ends today)."""
    h, m = (schedule.disarm_at if schedule.enabled else MORNING).split(":")
    t = now.replace(hour=int(h), minute=int(m), second=0, microsecond=0)
    return t if t > now else t + timedelta(days=1)


def in_window(now: datetime, start: str, end: str) -> bool:
    """Is the clock time `now` inside start..end (which may wrap past midnight)?"""
    def mins(s: str) -> int:
        h, m = s.split(":")
        return int(h) * 60 + int(m)
    t, a, b = now.hour * 60 + now.minute, mins(start), mins(end)
    return a <= t < b if a <= b else (t >= a or t < b)


DVR_SUBSCRIBE_GRACE = 120.0   # s after starting before "no DVR subscribed" counts as a problem


def dvr_warning(st: dict, up_seconds: float) -> str | None:
    """One line on what is wrong with the DVR channel (for banners, the tray and the phone page); None when fine."""
    if not st.get("enabled"):
        return None
    if not st.get("running"):
        return f"The DVR channel isn't running: {st.get('error') or 'restart the service'}"
    if st.get("problems"):
        text = "; ".join(st["problems"])
        return text[:1].upper() + text[1:]
    if st.get("subscribers", 0) == 0 and up_seconds >= DVR_SUBSCRIBE_GRACE:
        return "No DVR is subscribed to the alarm: check the DVR's camera settings and its IP address"
    if st.get("picture_warning"):
        return st["picture_warning"]
    if st.get("overlay") and st.get("overlay_error"):
        return f"DVR picture overlay: {st['overlay_error']}"
    return None


class App:
    def __init__(self, cfg: Config, state_dir: Path):
        self.cfg = cfg
        self.state_dir = state_dir
        state_dir.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.rules = Rules(cfg.zone, cfg.line, cfg.frigate.camera)
        self.zone_shape: tuple = ([], 0, 0)     # the alarm zone's outline (0..1) and Frigate's detect size
        self.zone_shape_error: str | None = None
        self.player = SoundPlayer(cfg.audio, state_dir / "sounds-cache")
        self.armed = True
        self.snooze = Snooze()
        self.history: deque[dict] = deque(maxlen=HISTORY_MAX)
        self.frigate_available: bool | None = None
        self.camera = {"online": None, "fps": None, "since": None, "error": None}
        self._camera_ok_at = time.monotonic()
        self._only_camera: str | None = None    # Frigate's camera when it has just one (for "all cameras")
        self._schedule_last: bool | None = None
        self._stop = threading.Event()
        self.started_at = datetime.now()
        self._load()
        p = cfg.frigate.topic_prefix
        self.onvif: OnvifServer | None = None
        self.dvr_error: str | None = None
        self.overlay: DvrOverlay | None = None
        self.watchdog: DvrWatchdog | None = None
        self.rtsp: RTSPServer | None = None
        self.relay: RtspRelay | None = None
        self.mqtt = Subscriber(cfg.frigate.mqtt_host, cfg.frigate.mqtt_port, [f"{p}/events", f"{p}/available"],
                               self.on_message, None, cfg.frigate.mqtt_username, cfg.frigate.mqtt_password)

    # MARK: state

    def _load(self) -> None:
        try:
            s = json.loads((self.state_dir / "state.json").read_text())
            self.armed = bool(s.get("armed", True))
            until = s.get("snooze_until")
            self.snooze = Snooze(datetime.fromisoformat(until) if until else None, bool(s.get("snooze_until_rearmed")))
        except (OSError, ValueError, TypeError):
            pass
        self._history_lines = 0
        self._next_id = 1
        try:
            lines = (self.state_dir / "history.jsonl").read_text().splitlines()
            self._history_lines = len(lines)
            by_id: dict[int, dict] = {}
            for line in lines[-HISTORY_MAX * 3 // 2:]:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(e, dict):
                    continue
                if "patch" in e:                 # a later change to an entry (e.g. the DVR's answer)
                    if isinstance(e["patch"], dict) and e.get("id") in by_id:
                        by_id[e["id"]].update(e["patch"])
                    continue
                self.history.append(e)
                if isinstance(e.get("id"), int):
                    by_id[e["id"]] = e
                    self._next_id = max(self._next_id, e["id"] + 1)
        except OSError:
            pass

    def _save(self) -> None:
        s = {"armed": self.armed, "snooze_until": self.snooze.until.isoformat() if self.snooze.until else None,
             "snooze_until_rearmed": self.snooze.until_rearmed}
        try:
            _write_json(self.state_dir / "state.json", s)
        except OSError as e:
            log.error("saving state failed: %s", e)

    def _remember(self, entry: dict) -> None:
        """Add to the history (call with self.lock held). Each entry gets a unique, increasing id."""
        entry["id"] = self._next_id
        self._next_id += 1
        self.history.append(entry)
        self._append_history(entry)

    def _amend(self, entry: dict, **changes) -> None:
        """Change an entry already in the history, in memory and on disk (call with self.lock held)."""
        entry.update(changes)
        if "id" in entry:
            self._append_history({"id": entry["id"], "patch": changes})

    def _append_history(self, line: dict) -> None:
        try:
            with open(self.state_dir / "history.jsonl", "a") as fh:
                fh.write(json.dumps(line) + "\n")
            self._history_lines += 1
            if self._history_lines > HISTORY_MAX * 3 // 2:
                self._history_lines = len(self.history)
                tmp = self.state_dir / "history.jsonl.tmp"
                tmp.write_text("".join(json.dumps(e) + "\n" for e in self.history))
                os.replace(tmp, self.state_dir / "history.jsonl")
        except OSError as e:
            log.error("saving history failed: %s", e)

    # MARK: running

    def start(self) -> None:
        log.info("NotifyMotion %s for Frigate: camera %s, zone %s, line %s, %s", VERSION,
                 self.cfg.frigate.camera or "(all)",
                 self.cfg.zone.name if self.cfg.zone.enabled else "off",
                 f"{self.cfg.line.zone_a}/{self.cfg.line.zone_b} ({self.cfg.line.direction})"
                 if self.cfg.line.enabled else "off",
                 "armed" if self.armed else "disarmed")
        self.player.start()
        self._start_dvr()
        self.mqtt.start()
        if self.cfg.schedule.enabled:
            self._schedule_last = in_window(datetime.now(), self.cfg.schedule.arm_at, self.cfg.schedule.disarm_at)
        threading.Thread(target=self._loop, name="ticks", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        self.mqtt.stop()
        self._stop_dvr()
        self.player.close()

    def _loop(self) -> None:
        next_health = next_shape = 0.0
        while not self._stop.is_set():
            now = time.monotonic()
            if now >= next_shape:
                next_shape = now + ZONE_SHAPE_EVERY
                self._fetch_zone_shape()
            if self._stop.wait(TICK):
                break
            now = time.monotonic()
            with self.lock:
                self.rules.tick(now)
                self._tick_snooze()
                self._tick_schedule()
            if now >= next_health:
                next_health = now + HEALTH_EVERY
                self._check_camera()

    def _fetch_zone_shape(self) -> None:
        """The alarm zone's outline from Frigate's config, for the legs / any rules (feet is Frigate's own)."""
        cfg = self.cfg
        if cfg.zone.rule == "feet":
            return
        try:
            with urllib.request.urlopen(f"{cfg.frigate.api_url}/api/config", timeout=5) as r:
                cams = json.load(r).get("cameras", {})
        except (OSError, ValueError) as e:
            self.zone_shape_error = f"Frigate's config not read: {e}"
            return
        self._only_camera = pick_camera("", cams)
        name = pick_camera(cfg.frigate.camera, cams)
        cam = (cams.get(name) or {}) if name else {}
        det = cam.get("detect") or {}
        w, h = det.get("width") or 0, det.get("height") or 0
        z = (cam.get("zones") or {}).get(cfg.zone.name)
        if not z or not w or not h:
            self.zone_shape_error = f"zone {cfg.zone.name} not found in Frigate: using Frigate's feet test"
            pts = []
        else:
            pts = parse_coords(z.get("coordinates"), w, h)
            self.zone_shape_error = None
        if (pts, w, h) != self.zone_shape:
            log.info("zone %s: %s rule with Frigate's outline (%d points)", cfg.zone.name, cfg.zone.rule, len(pts))
        with self.lock:
            if self.cfg is not cfg:             # the settings changed meanwhile: their own fetch is under way
                return
            self.zone_shape = (pts, w, h)
            if self.rules.zone:
                self.rules.zone.set_shape(pts, w, h)

    def _tick_snooze(self) -> None:
        if self.snooze.until and datetime.now() >= self.snooze.until:
            self.snooze = Snooze(None, self.snooze.until_rearmed)
            log.info("mute ended")
            self._save()

    def _tick_schedule(self) -> None:
        s = self.cfg.schedule
        if not s.enabled:
            return
        want = in_window(datetime.now(), s.arm_at, s.disarm_at)
        if want != self._schedule_last:
            self._schedule_last = want
            log.info("schedule: %s", "arming" if want else "disarming")
            self.set_armed(want, by="schedule")

    # MARK: Frigate

    def on_message(self, topic: str, payload: bytes) -> None:
        p = self.cfg.frigate.topic_prefix
        if topic == f"{p}/available":
            up = payload.decode(errors="replace").strip() == "online"
            if up != self.frigate_available:
                log.info("Frigate is %s", "online" if up else "offline")
            self.frigate_available = up
            return
        if topic != f"{p}/events":
            return
        try:
            msg = json.loads(payload)
        except ValueError:
            log.warning("unreadable event from Frigate")
            return
        with self.lock:
            triggers = self.rules.handle(msg, time.monotonic())
            for t in triggers:
                self._trigger(t)

    # MARK: DVR channel

    def _start_dvr(self) -> None:
        d = self.cfg.dvr
        if not d.enabled:
            return
        self.overlay = DvrOverlay(self)
        self.overlay.start()
        self.watchdog = DvrWatchdog(self)
        self.watchdog.start()
        if d.relay:
            rtsp = RTSPServer(d.relay_port, d.username, d.password)
            try:
                rtsp.start()
            except OSError as e:
                self.dvr_error = f"RTSP port {d.relay_port}: {e.strerror or e}"
                log.error("DVR channel off: %s", self.dvr_error)
                self._stop_dvr()
                return
            self.rtsp = rtsp
            self.relay = RtspRelay(rtsp, f"rtsp://127.0.0.1:{d.rtsp_port}/{d.stream}")
            self.relay.start()
        stream = StreamInfo(rtsp_port=dvr_stream_port(d), rtsp_path="/" + d.stream)
        srv = OnvifServer(d.port, d.username, d.password, stream, self._dvr_snapshot, name="NotifyMotion")
        try:
            srv.start()
        except OSError as e:
            srv.events.stop()
            self.dvr_error = f"port {d.port}: {e.strerror or e}"
            log.error("DVR channel off: %s", self.dvr_error)
            self._stop_dvr()
            return
        self.onvif, self.dvr_error = srv, None

    def _stop_dvr(self) -> None:
        """Stop every part of the DVR channel that runs (at exit, or when one of its ports can't be had)."""
        for part in ("onvif", "overlay", "watchdog", "relay", "rtsp"):
            x = getattr(self, part)
            if x:
                x.stop()
            setattr(self, part, None)

    def _dvr_snapshot(self) -> bytes | None:
        cam = self.cfg.frigate.camera or self._only_camera
        if not cam:                             # all cameras, and Frigate has several (or isn't answering)
            return None
        try:
            with urllib.request.urlopen(f"{self.cfg.frigate.api_url}/api/{cam}/latest.jpg?h=720", timeout=4) as r:
                return r.read()
        except (OSError, urllib.error.URLError):
            return None

    def _send_to_dvr(self, outputs: list[str], entry: dict, now: datetime) -> None:
        """Raise the DVR's alarm when the alarm ticks "dvr" (not while muted; when disarmed, per when_disarmed)."""
        d = self.cfg.dvr
        if not self.onvif or "dvr" not in outputs:
            return
        if not (self.armed or d.when_disarmed):
            entry["dvr"] = "not sent: disarmed"
            return
        if self.snooze.is_active(now):
            entry["dvr"] = "not sent: muted"
            return
        entry["dvr"] = "sent"

        def done(text: str) -> None:
            with self.lock:
                self._amend(entry, dvr=text)
            log.info("DVR: %s", text)
        self.onvif.trigger(done)

    def _sound_for(self, source: str) -> SoundCfg:
        return {"zone": self.cfg.zone.sound, "line": self.cfg.line.sound}.get(source, self.cfg.health.offline_sound)

    def _trigger(self, t: Trigger) -> None:
        now = datetime.now()
        snd = self._sound_for(t.source)
        verdict = decide(t.source, self.armed, self.snooze, now, self.player.playing, self.cfg.audio.one_alarm_at_a_time)
        rang = self.player.play(t.source, snd.sound, snd.volume, snd.mode, snd.outputs) if verdict == "play" else []
        played = bool(rang)
        if verdict == "play" and not played:
            verdict = "DVR only" if "dvr" in snd.outputs else "no speaker"
        where = self.cfg.zone.name if t.source == "zone" else f"line {DIRECTION_TEXT.get(t.direction or '', '')}"
        log.info("%s %s (%.0f%%) %s: %s", t.label, "entered" if t.source == "zone" else "crossed", t.score * 100,
                 where, "alarm" if played else verdict)
        entry = {"time": now.isoformat(timespec="seconds"), "source": t.source, "label": t.label,
                 "kind": t.kind, "event_id": t.event_id, "camera": t.camera, "score": round(t.score, 3),
                 "direction": t.direction, "result": "played" if played else verdict,
                 "speaker": " + ".join(rang) if played else None}
        if self.overlay:
            self.overlay.flash(t.source)
        self._send_to_dvr(snd.outputs, entry, now)
        self._remember(entry)

    def _check_camera(self) -> None:
        cam = self.cfg.frigate.camera
        fps, err = None, None
        try:
            with urllib.request.urlopen(f"{self.cfg.frigate.api_url}/api/stats", timeout=5) as r:
                stats = json.loads(r.read())
            cams = stats.get("cameras", {})
            self._only_camera = pick_camera("", cams)
            vals = [cams.get(cam, {}).get("camera_fps")] if cam else [c.get("camera_fps") for c in cams.values()]
            vals = [float(v) for v in vals if isinstance(v, (int, float))]
            fps = min(vals) if vals else None
            if fps is None:
                err = f"Frigate has no camera named {cam}" if cam else "Frigate has no cameras"
        except (OSError, ValueError, urllib.error.URLError) as e:
            err = f"Frigate is not answering ({getattr(e, 'reason', e)})"
        now = time.monotonic()
        ok = fps is not None and fps > 0
        with self.lock:
            self.camera["fps"] = fps
            self.camera["error"] = err if err else (None if ok else "the camera sends no frames")
            if ok:
                self._camera_ok_at = now
                if self.camera["online"] is not True:
                    if self.camera["online"] is False:
                        log.info("camera is back")
                        self._remember({"time": datetime.now().isoformat(timespec="seconds"), "source": "camera",
                                        "result": "back online"})
                    self.camera["online"] = True
                    self.camera["since"] = datetime.now().isoformat(timespec="seconds")
            elif self.camera["online"] is not False and now - self._camera_ok_at >= self.cfg.health.offline_after_seconds:
                self.camera["online"] = False
                self.camera["since"] = datetime.now().isoformat(timespec="seconds")
                self._camera_offline(self.camera["error"])

    def _camera_offline(self, why: str) -> None:
        log.warning("camera offline: %s", why)
        verdict = "disarmed" if not (self.armed or self.cfg.health.offline_alarm_when_disarmed) else \
            ("muted" if self.snooze.is_active(datetime.now()) else "play")
        s = self.cfg.health.offline_sound
        played = bool(self.player.play("offline", s.sound, s.volume, s.mode, s.outputs)) if verdict == "play" else False
        entry = {"time": datetime.now().isoformat(timespec="seconds"), "source": "camera",
                 "result": f"offline: {why}" + (" (warning played)" if played else "")}
        if verdict == "play":
            self._send_to_dvr(s.outputs, entry, datetime.now())
        self._remember(entry)

    # MARK: settings (from the desktop app)

    def apply_config(self, new: Config) -> bool:
        """Use `new` now. → True when the service must restart for it (MQTT or control-page changes)."""
        old = self.cfg
        new.path = old.path
        restart = (old.frigate.mqtt_host, old.frigate.mqtt_port, old.frigate.mqtt_username,
                   old.frigate.mqtt_password, old.frigate.topic_prefix) != \
                  (new.frigate.mqtt_host, new.frigate.mqtt_port, new.frigate.mqtt_username,
                   new.frigate.mqtt_password, new.frigate.topic_prefix) or old.web != new.web \
            or _dvr_server(old) != _dvr_server(new)
        with self.lock:
            self.cfg = new
            if self.rules.reconfigure(new.zone, new.line, new.frigate.camera):
                self.zone_shape = ([], 0, 0)    # another zone or camera: Frigate's feet test until it's fetched
            elif self.rules.zone:
                self.rules.zone.set_shape(*self.zone_shape)
            self.player.cfg = new.audio
            self._schedule_last = in_window(datetime.now(), new.schedule.arm_at, new.schedule.disarm_at) \
                if new.schedule.enabled else None
            self._camera_ok_at = time.monotonic()
        if self.overlay:
            self.overlay.changed()
        threading.Thread(target=self._fetch_zone_shape, daemon=True).start()
        log.info("settings changed%s", ": restarting" if restart else "")
        return restart

    def history_all(self) -> list[dict]:
        with self.lock:
            return list(self.history)[::-1]

    def test_custom(self, sound: str, volume: float, outputs: list[str]) -> bool:
        return bool(self.player.play("test", sound, volume, "once", outputs))

    # MARK: controls (control page)

    def set_armed(self, on: bool, by: str = "control page") -> None:
        with self.lock:
            self.armed = on
            if on:
                self.snooze = Snooze()
            else:
                self.player.stop()
                self._end_dvr_alarm()
            log.info("%s (%s)", "armed" if on else "disarmed", by)
            self._save()

    def mute(self, minutes: int | None) -> None:
        with self.lock:
            self.snooze = Snooze(until_rearmed=True) if minutes is None else \
                Snooze(until=datetime.now() + timedelta(minutes=minutes))
            self.player.stop()
            self._end_dvr_alarm()
            log.info("muted %s", "until re-armed" if minutes is None else f"for {minutes} min")
            self._save()

    def mute_until_morning(self) -> datetime:
        with self.lock:
            until = next_morning(datetime.now(), self.cfg.schedule)
            self.snooze = Snooze(until=until)
            self.player.stop()
            self._end_dvr_alarm()
            log.info("muted until %s", until.strftime("%a %H:%M"))
            self._save()
            return until

    def unmute(self) -> None:
        with self.lock:
            self.snooze = Snooze()
            log.info("mute off")
            self._save()

    def dvr_test(self) -> str | None:
        """Raise the DVR's motion alarm once; → None, or why it can't."""
        if not self.onvif:
            return self.dvr_error or "the DVR channel is off"
        log.info("DVR: test alarm")
        if self.overlay:
            self.overlay.flash("zone" if "dvr" in self.cfg.zone.sound.outputs else "line")
        self.onvif.trigger(lambda text: log.info("DVR test alarm: %s", text))
        return None

    def _end_dvr_alarm(self) -> None:
        if self.onvif:
            self.onvif.events.end()

    def stop_sound(self) -> None:
        self.player.stop()
        self._end_dvr_alarm()
        log.info("sound stopped")

    def test_sound(self, source: str) -> bool:
        """The alarm's sound on its ticked speakers (the DVR has its own test)."""
        s = self._sound_for(source)
        return bool(self.player.play("test", s.sound, s.volume, "once", s.outputs))

    def status(self) -> dict:
        with self.lock:
            now = datetime.now()
            z, ln = self.cfg.zone, self.cfg.line
            return {
                "version": VERSION,
                "started": self.started_at.isoformat(timespec="microseconds"),
                "armed": self.armed,
                "muted": self.snooze.is_active(now),
                "mute_until": self.snooze.until.isoformat(timespec="minutes") if self.snooze.until else None,
                "mute_until_rearmed": self.snooze.until_rearmed,
                "playing": sorted(self.player.playing),
                "speaker": self.player.speaker_status("usb"),
                "outputs": {"laptop": self.player.speaker_status("laptop"), "usb": self.player.speaker_status("usb")},
                "mqtt": self.mqtt.connected,
                "frigate": self.frigate_available,
                "camera": dict(self.camera, name=self.cfg.frigate.camera or "all"),
                "zone": {"enabled": z.enabled, "name": z.name, "sound": NAMES.get(z.sound.sound), "rule": z.rule,
                         "outputs": z.sound.outputs,
                         "shape_error": self.zone_shape_error if z.rule != "feet" else None},
                "line": {"enabled": ln.enabled, "zones": [ln.zone_a, ln.zone_b], "direction": ln.direction,
                         "sound": NAMES.get(ln.sound.sound), "outputs": ln.sound.outputs},
                "offline_outputs": self.cfg.health.offline_sound.outputs,
                "schedule": {"enabled": self.cfg.schedule.enabled, "arm_at": self.cfg.schedule.arm_at,
                             "disarm_at": self.cfg.schedule.disarm_at},
                "history": list(self.history)[-40:][::-1],
                "frigate_ui": self.cfg.frigate.ui_url,
                "dvr": self._dvr_status(),
            }

    def _dvr_status(self) -> dict:
        d = self.cfg.dvr
        out = {"enabled": d.enabled, "running": self.onvif is not None, "error": self.dvr_error,
               "overlay": d.overlay, "overlay_error": self.overlay.error if self.overlay else None,
               "subscribers": 0, "alarm": False, "problems": [],
               "picture_warning": self.watchdog.warning() if self.watchdog and d.watchdog else None}
        if self.onvif:
            ev = self.onvif.events
            with ev.cond:
                out["subscribers"] = len(ev.subs)
                out["alarm"] = ev.state
            out["problems"] = ev.delivery_problems()
            ip = lan_address() or "<this laptop>"
            out["address"] = ip
            out["onvif"] = f"{ip}:{d.port}"
            out["stream"] = f"rtsp://{ip}:{dvr_stream_port(d)}/{d.stream}"
            if self.rtsp:
                out["viewers"] = self.rtsp.viewer_hosts
                out["relay_error"] = self.relay.error if self.relay and not self.relay.connected else None
        out["warning"] = dvr_warning(out, (datetime.now() - self.started_at).total_seconds())
        return out
