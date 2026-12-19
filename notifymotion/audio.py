# SPDX-License-Identifier: GPL-3.0-or-later
"""Alarm sounds on PipeWire (the Mac app's sound.py without Qt): the 8 bundled tones, played once, twice (1 s gap)
or looped until Stop (safety stop after loop_max_seconds), on the chosen speaker (the UGREEN USB card) or, when
that is unplugged, the default output. When the speaker comes back (or goes), a playing alarm moves to it.
Before each alarm the speaker is unmuted and set to audio.sink_volume (USB cards come back muted or quiet after
a replug). Each tone gets a short silent lead-in, so a USB card that PipeWire suspended doesn't clip its start."""
from __future__ import annotations

import json
import logging
import subprocess
import threading
import time
import wave
from pathlib import Path

from .alarm import next_play
from .config import SOUNDS, AudioCfg

log = logging.getLogger("notifymotion.audio")

SOUND_DIR = Path(__file__).resolve().parent.parent / "sounds"
NAMES = {"soft-chime": "Soft chime", "doorbell": "Two-tone doorbell", "triple-beep": "Triple beep",
         "urgent-beep": "Urgent beep", "siren-sweep": "Siren sweep", "bell-ding": "Bell ding",
         "gentle-ping": "Gentle ping", "modern-buzzer": "Modern buzzer"}
POLL = 2.0


def _run(args: list[str], timeout: float = 5.0) -> str | None:
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        log.debug("%s: %s", args[0], e)
        return None
    return r.stdout if r.returncode == 0 else None


def list_sinks() -> list[dict]:
    out = _run(["pactl", "-f", "json", "list", "sinks"])
    try:
        sinks = json.loads(out) if out else []
    except json.JSONDecodeError:
        return []
    return [{"name": s.get("name", ""), "description": s.get("description", ""), "state": s.get("state", ""),
             "mute": bool(s.get("mute"))} for s in sinks if isinstance(s, dict)]


def default_sink() -> str | None:
    out = _run(["pactl", "get-default-sink"])
    return out.strip() if out else None


def resolve(spec: str, sinks: list[dict]) -> dict | None:
    """The sink `spec` names (exact name first, then part of name or description, case ignored), or None."""
    if not spec:
        return None
    for s in sinks:
        if s["name"] == spec:
            return s
    low = spec.casefold()
    for s in sinks:
        if low in s["name"].casefold() or low in s["description"].casefold():
            return s
    return None


def padded(src: Path, dst_dir: Path, lead_in_ms: int) -> Path:
    """A copy of the tone with `lead_in_ms` of silence in front (16-bit PCM WAV)."""
    if lead_in_ms <= 0:
        return src
    dst = dst_dir / f"{src.stem}-{lead_in_ms}ms.wav"
    if dst.exists() and dst.stat().st_mtime >= src.stat().st_mtime:
        return dst
    dst_dir.mkdir(parents=True, exist_ok=True)
    with wave.open(str(src)) as r:
        params, frames = r.getparams(), r.readframes(r.getnframes())
    silence = b"\x00" * (int(params.framerate * lead_in_ms / 1000) * params.sampwidth * params.nchannels)
    tmp = dst.with_suffix(".tmp")
    with wave.open(str(tmp), "wb") as w:
        w.setparams(params)
        w.writeframes(silence + frames)
    tmp.replace(dst)
    return dst


class _Playback(threading.Thread):
    def __init__(self, player: "SoundPlayer", key: str, path: Path, speaker: str, volume: float, mode: str):
        super().__init__(name=f"sound-{key}", daemon=True)
        self.player, self.key, self.path = player, key, path
        self.speaker, self.volume, self.mode = speaker, volume, mode
        self._stop = threading.Event()
        self._move = threading.Event()
        self._lock = threading.Lock()
        self.proc: subprocess.Popen | None = None
        self.target: str | None = None

    def run(self) -> None:
        started, plays, failures = time.monotonic(), 0, 0
        try:
            while not self._stop.is_set():
                target = self.player.target_for(self.speaker)
                self.target = target
                self.player.prepare(target)
                args = ["pw-play"] + (["--target", target] if target else []) + \
                       ["--volume", f"{self.volume:.3f}", str(self.path)]
                with self._lock:
                    if self._stop.is_set():
                        break
                    try:
                        self.proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                    except OSError as e:
                        log.error("pw-play could not start: %s", e)
                        break
                _, err = self.proc.communicate()
                if self._stop.is_set():
                    break
                if self._move.is_set():          # moved to another speaker: play this one again there
                    self._move.clear()
                    continue
                if self.proc.returncode != 0:
                    failures += 1
                    log.error("pw-play failed (%s): %s", self.proc.returncode, (err or b"").decode(errors="replace")[:200])
                    if failures >= 2:
                        break
                    continue
                failures = 0
                plays += 1
                gap = next_play(self.mode, time.monotonic() - started, plays, self.player.cfg.loop_max_seconds)
                if gap is None or self._stop.wait(gap):
                    break
        finally:
            self.player._finished(self)

    def _kill(self) -> None:
        with self._lock:
            if self.proc and self.proc.poll() is None:
                self.proc.terminate()

    def stop(self) -> None:
        self._stop.set()
        self._kill()

    def retarget(self) -> None:
        if self.player.target_for(self.speaker) != self.target and self.proc and self.proc.poll() is None:
            log.info("alarm moves to %s", self.player.target_for(self.speaker) or "the default output")
            self._move.set()
            self._kill()


class SoundPlayer:
    """At most one playback per key ("zone", "line", "offline", "test")."""

    def __init__(self, cfg: AudioCfg, cache_dir: Path):
        self.cfg, self.cache_dir = cfg, cache_dir
        self._active: dict[str, _Playback] = {}
        self._lock = threading.Lock()
        self.sinks: list[dict] = list_sinks()
        self._stop = threading.Event()
        self._monitor = threading.Thread(target=self._watch, name="sinks", daemon=True)

    def start(self) -> None:
        names = ", ".join(s["description"] or s["name"] for s in self.sinks) or "none"
        log.info("audio outputs: %s", names)
        if self.cfg.speaker and not resolve(self.cfg.speaker, self.sinks):
            log.warning("speaker %r is not connected: alarms play on the default output", self.cfg.speaker)
        self._monitor.start()

    def close(self) -> None:
        self._stop.set()
        self.stop()

    def _watch(self) -> None:
        while not self._stop.wait(POLL):
            sinks = list_sinks()
            before = {s["name"] for s in self.sinks}
            after = {s["name"] for s in sinks}
            if after != before:                  # PipeWire may list the same outputs in another order
                for s in sinks:
                    if s["name"] not in before:
                        log.info("audio output connected: %s", s["description"] or s["name"])
                for s in self.sinks:
                    if s["name"] not in after:
                        log.warning("audio output disconnected: %s", s["description"] or s["name"])
                self.sinks = sinks
                with self._lock:
                    playing = list(self._active.values())
                for p in playing:
                    p.retarget()

    # MARK: speakers

    def target_for(self, speaker: str) -> str | None:
        """The sink to play on: the configured one if connected, else None (= PipeWire's default output)."""
        s = resolve(speaker or self.cfg.speaker, self.sinks)
        return s["name"] if s else None

    def speaker_status(self, speaker: str = "") -> dict:
        spec = speaker or self.cfg.speaker
        s = resolve(spec, self.sinks)
        if s:
            return {"configured": spec, "connected": True, "name": s["description"] or s["name"]}
        d = default_sink()
        dd = next((x for x in self.sinks if x["name"] == d), None)
        return {"configured": spec, "connected": not spec, "name": (dd["description"] if dd else d) or "none"}

    def prepare(self, target: str | None) -> None:
        """Unmute the output; set the alarm speaker's volume (never the fallback's: that is the laptop's own)."""
        _run(["pactl", "set-sink-mute", target or "@DEFAULT_SINK@", "0"])
        if target and self.cfg.sink_volume > 0:
            _run(["pactl", "set-sink-volume", target, f"{self.cfg.sink_volume}%"])

    # MARK: playing

    @property
    def playing(self) -> set[str]:
        with self._lock:
            return set(self._active)

    def play(self, key: str, sound: str, volume: float, mode: str, speaker: str = "") -> bool:
        if sound not in SOUNDS or not (SOUND_DIR / f"{sound}.wav").exists():
            log.error("sound %s not found", sound)
            return False
        try:
            path = padded(SOUND_DIR / f"{sound}.wav", self.cache_dir, self.cfg.lead_in_ms)
        except (OSError, wave.Error) as e:
            log.warning("lead-in copy failed (%s): playing the tone as it is", e)
            path = SOUND_DIR / f"{sound}.wav"
        self.stop(key)
        p = _Playback(self, key, path, speaker, volume, mode)
        with self._lock:
            self._active[key] = p
        p.start()
        return True

    def _finished(self, p: _Playback) -> None:
        with self._lock:
            if self._active.get(p.key) is p:
                del self._active[p.key]

    def stop(self, key: str | None = None) -> None:
        with self._lock:
            keys = [key] if key else list(self._active)
            ps = [self._active.pop(k) for k in keys if k in self._active]
        for p in ps:
            p.stop()
