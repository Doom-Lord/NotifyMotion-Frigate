# SPDX-License-Identifier: GPL-3.0-or-later
"""Alarm sounds on PipeWire (the Mac app's sound.py without Qt): the 8 bundled tones, played once, twice (1 s gap)
or looped until Stop (safety stop after loop_max_seconds), on each speaker the alarm ticks: the laptop's own
speakers and/or the UGREEN USB card. When the USB card is unplugged its alarms ring on the laptop instead
(audio.usb_fallback), unless the laptop is ringing that alarm already; when it comes back, they move back.
Before each alarm the USB card is unmuted and set to audio.sink_volume (USB cards come back muted or quiet after a
replug); the laptop is unmuted and set to audio.laptop_volume, and put back as it was once its alarms end.
Each tone gets a short silent lead-in, so a USB card that PipeWire suspended doesn't clip its start."""
from __future__ import annotations

import json
import logging
import re
import subprocess
import threading
import time
import wave
from pathlib import Path

from .alarm import next_play
from .config import SOUNDS, SPEAKERS, AudioCfg

log = logging.getLogger("notifymotion.audio")

SOUND_DIR = Path(__file__).resolve().parent.parent / "sounds"
NAMES = {"soft-chime": "Soft chime", "doorbell": "Two-tone doorbell", "triple-beep": "Triple beep",
         "urgent-beep": "Urgent beep", "siren-sweep": "Siren sweep", "bell-ding": "Bell ding",
         "gentle-ping": "Gentle ping", "modern-buzzer": "Modern buzzer"}
POLL = 2.0
NOWHERE = False      # target_for: this output has nowhere to play (the USB card is unplugged, no fallback)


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
    """One alarm on one speaker; `others` are the alarm's other speakers (the USB card's fallback skips the laptop
    when the laptop rings this alarm already)."""

    def __init__(self, player: "SoundPlayer", key: str, path: Path, output: str, others: tuple, volume: float,
                 mode: str):
        super().__init__(name=f"sound-{key}-{output}", daemon=True)
        self.player, self.key, self.path = player, key, path
        self.output, self.others, self.volume, self.mode = output, others, volume, mode
        self._stop = threading.Event()
        self._move = threading.Event()
        self._lock = threading.Lock()
        self.proc: subprocess.Popen | None = None
        self.target: str | None | bool = None
        self.sink: str | None = None          # the sink it plays on, by name (None until known)

    def run(self) -> None:
        started, plays, failures = time.monotonic(), 0, 0
        try:
            while not self._stop.is_set():
                target = self.player.target_for(self.output, self.others)
                self.target = target
                if target is NOWHERE:
                    log.warning("%s alarm: the USB speaker is unplugged and has no fallback: not played", self.key)
                    break
                self.sink = target or default_sink()
                self.player.prepare(self.sink)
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
        new = self.player.target_for(self.output, self.others)
        if new != self.target and self.proc and self.proc.poll() is None:
            log.info("%s alarm (%s) moves to %s", self.key, self.output,
                     "nowhere" if new is NOWHERE else new or "the default output")
            self._move.set()
            self._kill()


class SoundPlayer:
    """At most one alarm per key ("zone", "line", "offline", "test"), on one or both speakers."""

    def __init__(self, cfg: AudioCfg, cache_dir: Path):
        self.cfg, self.cache_dir = cfg, cache_dir
        self._active: dict[str, list[_Playback]] = {}
        self._lock = threading.Lock()
        self._borrowed: dict[str, tuple[str, bool]] = {}   # laptop sink -> (volume, muted) to put back
        self.sinks: list[dict] = list_sinks()
        self._stop = threading.Event()
        self._monitor = threading.Thread(target=self._watch, name="sinks", daemon=True)

    def start(self) -> None:
        names = ", ".join(s["description"] or s["name"] for s in self.sinks) or "none"
        log.info("audio outputs: %s", names)
        if self.cfg.speaker and not resolve(self.cfg.speaker, self.sinks):
            log.warning("USB speaker %r is not connected: its alarms %s", self.cfg.speaker,
                        "ring on the laptop" if self.cfg.usb_fallback else "are silent")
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
                    playing = [p for ps in self._active.values() for p in ps]
                for p in playing:
                    p.retarget()

    # MARK: speakers

    def laptop_target(self) -> str | None:
        s = resolve(self.cfg.laptop_speaker, self.sinks)
        return s["name"] if s else None

    def target_for(self, output: str = "usb", others: tuple = ()) -> str | None | bool:
        """The sink `output` ("laptop" or "usb") plays on: a sink name, None (= PipeWire's default output), or
        NOWHERE (the USB card is unplugged and its fallback is off, or the laptop rings this alarm already)."""
        if output == "laptop":
            return self.laptop_target()
        s = resolve(self.cfg.speaker, self.sinks)
        if s:
            return s["name"]
        if not self.cfg.usb_fallback or "laptop" in others:
            return NOWHERE
        return self.laptop_target()

    def _describe(self, target: str | None) -> str:
        name = target or default_sink()
        s = next((x for x in self.sinks if x["name"] == name), None)
        return (s["description"] or s["name"]) if s else (name or "the default output")

    def speaker_status(self, output: str = "usb") -> dict:
        """configured: the setting; connected: it is plugged in; name: where its alarms ring now."""
        spec = self.cfg.laptop_speaker if output == "laptop" else self.cfg.speaker
        s = resolve(spec, self.sinks)
        if s:
            return {"configured": spec, "connected": True, "name": s["description"] or s["name"]}
        t = self.target_for(output)
        name = "nothing (fallback off)" if t is NOWHERE else self._describe(t)
        return {"configured": spec, "connected": not spec, "name": name}  # not set: the default output is it

    def _sink_state(self, sink: str) -> tuple[str, bool] | None:
        vol = _run(["pactl", "get-sink-volume", sink]) or ""
        mute = _run(["pactl", "get-sink-mute", sink]) or ""
        m = re.search(r"(\d+)\s*/\s*\d+%", vol)
        return (m.group(1), "yes" in mute.casefold()) if m and mute else None

    def prepare(self, sink: str | None) -> None:
        """Unmute the sink and set its alarm volume; the laptop's volume and mute are put back after its alarms."""
        if not sink:
            _run(["pactl", "set-sink-mute", "@DEFAULT_SINK@", "0"])
            return
        laptop = sink == (self.laptop_target() or default_sink())
        if laptop:
            with self._lock:
                if sink not in self._borrowed:
                    state = self._sink_state(sink)
                    if state:
                        self._borrowed[sink] = state
        _run(["pactl", "set-sink-mute", sink, "0"])
        vol = self.cfg.laptop_volume if laptop else self.cfg.sink_volume
        if vol > 0:
            _run(["pactl", "set-sink-volume", sink, f"{vol}%"])

    def _give_back(self, sink: str | None) -> None:
        """Put the laptop's volume and mute back once no alarm plays on it any more."""
        with self._lock:
            if not sink or sink not in self._borrowed or \
                    any(p.sink == sink for ps in self._active.values() for p in ps):
                return
            vol, muted = self._borrowed.pop(sink)
        if self.cfg.laptop_volume > 0:
            _run(["pactl", "set-sink-volume", sink, vol])
        if muted:
            _run(["pactl", "set-sink-mute", sink, "1"])

    # MARK: playing

    @property
    def playing(self) -> set[str]:
        with self._lock:
            return set(self._active)

    def play(self, key: str, sound: str, volume: float, mode: str, outputs) -> list[str]:
        """Play on every speaker in `outputs` (a list of "laptop" / "usb"; others are ignored) → the names of the
        speakers it plays on ([] = nothing played)."""
        if sound not in SOUNDS or not (SOUND_DIR / f"{sound}.wav").exists():
            log.error("sound %s not found", sound)
            return []
        speakers = tuple(o for o in SPEAKERS if o in outputs)
        targets: dict[str | None, str] = {}            # sink -> output; one playback per sink
        for o in speakers:
            t = self.target_for(o, speakers)
            if t is not NOWHERE and t not in targets:
                targets[t] = o
        if not targets:
            if speakers:
                log.warning("%s alarm: no speaker to play on", key)
            return []
        try:
            path = padded(SOUND_DIR / f"{sound}.wav", self.cache_dir, self.cfg.lead_in_ms)
        except (OSError, wave.Error) as e:
            log.warning("lead-in copy failed (%s): playing the tone as it is", e)
            path = SOUND_DIR / f"{sound}.wav"
        self.stop(key)
        ps = []
        for t, o in targets.items():
            p = _Playback(self, key, path, o, speakers, volume, mode)
            p.sink = t or default_sink()        # known before it starts: another alarm ending mustn't give it back
            ps.append(p)
        with self._lock:
            self._active[key] = ps
        for p in ps:
            p.start()
        return [self._describe(t) for t in targets]

    def _finished(self, p: _Playback) -> None:
        with self._lock:
            ps = self._active.get(p.key)
            if ps and p in ps:
                ps.remove(p)
                if not ps:
                    del self._active[p.key]
        self._give_back(p.sink)

    def stop(self, key: str | None = None) -> None:
        with self._lock:
            keys = [key] if key else list(self._active)
            ps = [p for k in keys if k in self._active for p in self._active.pop(k)]
        for p in ps:
            p.stop()
