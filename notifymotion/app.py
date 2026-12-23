# SPDX-License-Identifier: GPL-3.0-or-later
"""Wires it together: MQTT -> rules -> alarm policy -> sound, plus armed / mute state (kept across restarts),
the alarm history and Frigate / camera health."""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path

from . import VERSION
from .alarm import Snooze, decide
from .audio import SoundPlayer
from .config import NAMES, Config, SoundCfg, pick_camera
from .mqtt import Subscriber
from .geometry import parse_coords
from .rules import Rules, Trigger

log = logging.getLogger("notifymotion")

HISTORY_MAX = 2000
HEALTH_EVERY = 15.0
TICK = 5.0
ZONE_SHAPE_EVERY = 60.0
EVENT_ID = re.compile(r"[A-Za-z0-9.\-]{1,64}")     # it names a file and goes into URLs: nothing else in it


def _write_json(path: Path, data) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w") as fh:
        json.dump(data, fh)
    os.replace(tmp, path)


MORNING = "07:00"     # when "mute until morning" ends


def next_morning(now: datetime) -> datetime:
    """When "until morning" ends: the next MORNING after `now` (tonight's mute ends tomorrow, an early-morning
    mute ends today)."""
    h, m = MORNING.split(":")
    t = now.replace(hour=int(h), minute=int(m), second=0, microsecond=0)
    return t if t > now else t + timedelta(days=1)


class App:
    def __init__(self, cfg: Config, state_dir: Path):
        self.cfg = cfg
        self.state_dir = state_dir
        state_dir.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.pictures = state_dir / "pictures"  # the camera at each alarm, for events Frigate doesn't keep
        self.pictures.mkdir(exist_ok=True)
        self.rules = Rules(cfg.zone, cfg.frigate.camera)
        self.zone_shape: tuple = ([], 0, 0)     # the alarm zone's outline (0..1) and Frigate's detect size
        self.zone_shape_error: str | None = None
        self.player = SoundPlayer(cfg.audio, state_dir / "sounds-cache")
        self.armed = True
        self.snooze = Snooze()
        self.history: deque[dict] = deque(maxlen=HISTORY_MAX)
        self.frigate_available: bool | None = None
        self.camera = {"online": None, "fps": None, "since": None, "error": None}
        self._camera_ok_at = time.monotonic()
        self._stop = threading.Event()
        self.started_at = datetime.now()
        self._load()
        p = cfg.frigate.topic_prefix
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
            for line in lines[-HISTORY_MAX:]:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(e, dict):
                    continue
                self.history.append(e)
                if isinstance(e.get("id"), int):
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

    def _append_history(self, line: dict) -> None:
        try:
            with open(self.state_dir / "history.jsonl", "a") as fh:
                fh.write(json.dumps(line) + "\n")
            self._history_lines += 1
            if self._history_lines > HISTORY_MAX * 3 // 2:
                self._rewrite_history()
        except OSError as e:
            log.error("saving history failed: %s", e)

    def _rewrite_history(self) -> None:
        """The history file from memory, written atomically (call with self.lock held). Raises OSError."""
        tmp = self.state_dir / "history.jsonl.tmp"
        tmp.write_text("".join(json.dumps(e) + "\n" for e in self.history))
        os.replace(tmp, self.state_dir / "history.jsonl")
        self._history_lines = len(self.history)
        self._prune_pictures()

    # MARK: pictures

    def picture_path(self, event_id: str) -> Path | None:
        return self.pictures / f"{event_id}.jpg" if EVENT_ID.fullmatch(event_id) else None

    def _save_picture(self, event_id: str, camera: str) -> None:
        """Keep the camera's picture of this moment. Frigate drops the event (and its picture) of someone who
        hardly moved while it tracked them, so the Library can't count on Frigate's own."""
        path = self.picture_path(event_id)
        if path is None or not camera:
            return
        url = f"{self.cfg.frigate.api_url}/api/{urllib.parse.quote(camera, safe='')}/latest.jpg?bbox=1&quality=80"
        tmp = path.with_suffix(".tmp")
        try:
            with urllib.request.urlopen(url, timeout=5) as r:
                data = r.read(8_000_000)
            if not data.startswith(b"\xff\xd8"):
                raise ValueError("not a JPEG")
            tmp.write_bytes(data)
            os.replace(tmp, path)
        except (OSError, ValueError) as e:
            log.warning("no backup picture for this alarm: %s", e)

    def _prune_pictures(self) -> None:
        """Remove the pictures of alarms no longer in the history (call with self.lock held)."""
        keep = {f"{e.get('event_id')}.jpg" for e in self.history}
        try:
            for p in self.pictures.glob("*.jpg"):
                if p.name not in keep:
                    p.unlink(missing_ok=True)
        except OSError as e:
            log.warning("removing old pictures failed: %s", e)

    def delete_history(self, ids: set[int] | None) -> int:
        """Remove these alarms and their backup pictures from the Library (None = all of them); → how many
        went. Frigate's own events, pictures and recordings are not touched."""
        with self.lock:
            keep = [] if ids is None else [e for e in self.history if e.get("id") not in ids]
            gone = len(self.history) - len(keep)
            if gone:
                self.history = deque(keep, maxlen=HISTORY_MAX)
                self._rewrite_history()
                log.info("Library: %s", "cleared" if ids is None else f"{gone} alarm{'s' if gone != 1 else ''} deleted")
            return gone

    # MARK: running

    def start(self) -> None:
        log.info("NotifyMotion %s for Frigate: camera %s, zone %s, %s", VERSION,
                 self.cfg.frigate.camera or "(all)",
                 self.cfg.zone.name if self.cfg.zone.enabled else "off",
                 "armed" if self.armed else "disarmed")
        self.player.start()
        self.mqtt.start()
        threading.Thread(target=self._loop, name="ticks", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        self.mqtt.stop()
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

    def _sound_for(self, source: str) -> SoundCfg:
        return self.cfg.zone.sound if source == "zone" else self.cfg.health.offline_sound

    def _trigger(self, t: Trigger) -> None:
        now = datetime.now()
        snd = self._sound_for(t.source)
        verdict = decide(t.source, self.armed, self.snooze, now, self.player.playing, self.cfg.audio.one_alarm_at_a_time)
        rang = self.player.play(t.source, snd.sound, snd.volume, snd.mode, snd.outputs) if verdict == "play" else []
        played = bool(rang)
        if verdict == "play" and not played:
            verdict = "no speaker"
        log.info("%s entered (%.0f%%) %s: %s", t.label, t.score * 100, self.cfg.zone.name,
                 "alarm" if played else verdict)
        entry = {"time": now.isoformat(timespec="seconds"), "source": t.source, "label": t.label,
                 "kind": t.kind, "event_id": t.event_id, "camera": t.camera, "score": round(t.score, 3),
                 "result": "played" if played else verdict,
                 "speaker": " + ".join(rang) if played else None}
        self._remember(entry)
        threading.Thread(target=self._save_picture, args=(t.event_id, t.camera), name="picture", daemon=True).start()

    def _check_camera(self) -> None:
        cam = self.cfg.frigate.camera
        fps, err = None, None
        try:
            with urllib.request.urlopen(f"{self.cfg.frigate.api_url}/api/stats", timeout=5) as r:
                stats = json.loads(r.read())
            cams = stats.get("cameras", {})
            vals = [cams.get(cam, {}).get("camera_fps")] if cam else [c.get("camera_fps") for c in cams.values()]
            vals = [float(v) for v in vals if isinstance(v, (int, float))]
            fps = min(vals) if vals else None
            if fps is None:
                err = f"Frigate has no camera named {cam}" if cam else "Frigate has no cameras"
        except (OSError, ValueError) as e:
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
        self._remember(entry)

    # MARK: settings (from the desktop app)

    def apply_config(self, new: Config) -> bool:
        """Use `new` now. → True when the service must restart for it (MQTT or control-page changes)."""
        old = self.cfg
        new.path = old.path
        restart = (old.frigate.mqtt_host, old.frigate.mqtt_port, old.frigate.mqtt_username,
                   old.frigate.mqtt_password, old.frigate.topic_prefix) != \
                  (new.frigate.mqtt_host, new.frigate.mqtt_port, new.frigate.mqtt_username,
                   new.frigate.mqtt_password, new.frigate.topic_prefix) or old.web != new.web
        with self.lock:
            self.cfg = new
            if self.rules.reconfigure(new.zone, new.frigate.camera):
                self.zone_shape = ([], 0, 0)    # another zone or camera: Frigate's feet test until it's fetched
            elif self.rules.zone:
                self.rules.zone.set_shape(*self.zone_shape)
            self.player.cfg = new.audio
            self._camera_ok_at = time.monotonic()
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
            log.info("%s (%s)", "armed" if on else "disarmed", by)
            self._save()

    def mute(self, minutes: int | None) -> None:
        with self.lock:
            self.snooze = Snooze(until_rearmed=True) if minutes is None else \
                Snooze(until=datetime.now() + timedelta(minutes=minutes))
            self.player.stop()
            log.info("muted %s", "until re-armed" if minutes is None else f"for {minutes} min")
            self._save()

    def mute_until_morning(self) -> datetime:
        with self.lock:
            until = next_morning(datetime.now())
            self.snooze = Snooze(until=until)
            self.player.stop()
            log.info("muted until %s", until.strftime("%a %H:%M"))
            self._save()
            return until

    def unmute(self) -> None:
        with self.lock:
            self.snooze = Snooze()
            log.info("mute off")
            self._save()

    def stop_sound(self) -> None:
        self.player.stop()
        log.info("sound stopped")

    def test_sound(self, source: str) -> bool:
        """The alarm's sound on its ticked speakers."""
        s = self._sound_for(source)
        return bool(self.player.play("test", s.sound, s.volume, "once", s.outputs))

    def status(self) -> dict:
        with self.lock:
            now = datetime.now()
            z = self.cfg.zone
            return {
                "version": VERSION,
                "started": self.started_at.isoformat(timespec="microseconds"),
                "armed": self.armed,
                "muted": self.snooze.is_active(now),
                "mute_until": self.snooze.until.isoformat(timespec="minutes") if self.snooze.until else None,
                "mute_until_rearmed": self.snooze.until_rearmed,
                "playing": sorted(self.player.playing),
                "outputs": {"laptop": self.player.speaker_status("laptop"), "usb": self.player.speaker_status("usb")},
                "mqtt": self.mqtt.connected,
                "frigate": self.frigate_available,
                "camera": dict(self.camera, name=self.cfg.frigate.camera or "all"),
                "zone": {"enabled": z.enabled, "name": z.name, "sound": NAMES.get(z.sound.sound), "rule": z.rule,
                         "outputs": z.sound.outputs,
                         "shape_error": self.zone_shape_error if z.rule != "feet" else None},
                "offline_outputs": self.cfg.health.offline_sound.outputs,
                "history": list(self.history)[-40:][::-1],
                "frigate_ui": self.cfg.frigate.ui_url,
            }
