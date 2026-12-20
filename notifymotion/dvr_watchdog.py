# SPDX-License-Identifier: GPL-3.0-or-later
"""Keeps the DVR picture moving. go2rtc's ffmpeg (Frigate's annotated picture + the overlay → H.264) can get stuck
and go on sending the same few frames for hours: the DVRs stay connected and record a still picture.

While a DVR is watching the stream, a frame is taken from it every CHECK_EVERY seconds (through `docker exec`
into Frigate's container, which has ffmpeg) and shrunk to a tiny grey picture. A live camera never gives exactly
the same picture twice (the camera's clock, sensor noise); a stuck ffmpeg does. When a frame matches one of the
earlier ones, the stream's ffmpeg is stopped and go2rtc starts a fresh one right away, the DVRs staying
connected. If it freezes again soon after, the next restart waits longer (BACKOFF). A nearly black picture
(covered lens, night without IR) is skipped: it can be the same twice without anything being stuck."""
from __future__ import annotations

import hashlib
import json
import logging
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from datetime import datetime

log = logging.getLogger("notifymotion.dvr")

CHECK_EVERY = 30.0          # s between two frames
KEEP = 20                   # frames remembered (10 min): a stuck ffmpeg may cycle through several pictures
BACKOFF = (0, 60, 300, 900)  # s to wait before restarting again, after 0, 1, 2, 3+ restarts that didn't last
LASTED = 1800.0             # s a restart has to hold for the count to start again
SHOW_FOR = 600.0            # s an automatic restart stays in the DVR warning
GRAB_TIMEOUT = 20.0
DARK = 16                   # mean grey (0-255) below which a picture is too dark to judge
INTERNAL_RTSP = 8554        # go2rtc's RTSP port inside Frigate's container
OWN_AGENT = "Lavf"          # our own frame grab, as go2rtc lists it
# Frigate's ffmpeg isn't on the container's PATH: the newest under /usr/lib/ffmpeg when go2rtc doesn't say
NEWEST_FFMPEG = ["sh", "-c", 'f=$(ls /usr/lib/ffmpeg/*/bin/ffmpeg 2>/dev/null | sort -V | tail -n 1); '
                 'exec "${f:-ffmpeg}" "$@"', "ffmpeg"]


def ffmpeg_command(producer: dict) -> list[str]:
    """The ffmpeg go2rtc runs for this stream (`exec:/usr/lib/ffmpeg/8.0/bin/ffmpeg …`), else the newest."""
    m = re.match(r"exec:(/[\w./-]+/ffmpeg)\s", str(producer.get("source") or ""))
    return [m.group(1)] if m else list(NEWEST_FFMPEG)


def ere_escape(text: str) -> str:
    """`text` as a POSIX extended regex matching it literally (for pkill -f)."""
    return "".join("\\" + c if c in "\\.[]()*+?{}|^$" else c for c in text)


def too_dark(raw: bytes) -> bool:
    return bool(raw) and sum(raw) / len(raw) < DARK


def fingerprint(raw: bytes) -> str | None:
    return hashlib.sha1(raw).hexdigest() if raw else None


class FreezeDetector:
    """Frame fingerprints in, a verdict out: is the picture stuck?"""

    def __init__(self, keep: int = KEEP):
        self.seen: deque[str] = deque(maxlen=keep)

    def add(self, fp: str) -> bool:
        """True when `fp` is a picture seen before."""
        stuck = fp in self.seen
        self.seen.append(fp)
        return stuck

    def reset(self) -> None:
        self.seen.clear()


class DvrWatchdog:
    def __init__(self, app):
        self.app = app
        self._stop = threading.Event()
        self.detector = FreezeDetector()
        self.frozen_at: str | None = None        # local time the freeze was seen
        self.restarted_at: float | None = None   # time.time() of the last restart
        self.restart_text: str | None = None     # "froze at 15:50, restarted at 15:51"
        self.failed_restarts = 0                 # restarts that didn't last LASTED
        self.error: str | None = None            # the watchdog can't check the picture
        self.restart_error: str | None = None    # the last restart didn't work

    def start(self) -> None:
        threading.Thread(target=self._run, name="dvr-watchdog", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()

    # MARK: status

    def warning(self, now: float | None = None) -> str | None:
        """One line for the DVR warning, or None."""
        now = time.time() if now is None else now
        if self.frozen_at:
            why = self.restart_error and f"restarting it failed: {self.restart_error}"
            return f"The DVR picture is frozen (since {self.frozen_at})" + (f"; {why}" if why else "")
        if self.error:
            return f"The DVR picture can't be checked: {self.error}"
        if self.restart_text and self.restarted_at and now - self.restarted_at < SHOW_FOR:
            return f"The DVR picture {self.restart_text}"
        return None

    # MARK: the checks

    def _run(self) -> None:
        while not self._stop.wait(CHECK_EVERY):
            try:
                self.check()
            except Exception:  # noqa: BLE001  (the watchdog must keep going)
                log.exception("DVR watchdog check failed")

    def check(self) -> None:
        d = self.app.cfg.dvr
        if not (d.enabled and d.watchdog):
            self._idle()
            return
        info = self._stream_info(d.stream)
        if info is None:
            return
        viewers = [c for c in info.get("consumers") or [] if not str(c.get("user_agent", "")).startswith(OWN_AGENT)]
        producers = [p for p in info.get("producers") or [] if p.get("url")]
        if not viewers or not producers:
            self._idle()                        # nobody watching: don't start the stream just to look at it
            return
        raw, err = self._grab(d.frigate_container, d.stream, ffmpeg_command(producers[0]))
        if raw is None:
            self.error = err
            return
        self.error = None
        if too_dark(raw):                       # black is black every time: no verdict, and start afresh
            self._idle()
            return
        fp = fingerprint(raw)
        if not self.detector.add(fp):
            if self.frozen_at:
                log.info("DVR picture is moving again")
            self.frozen_at = self.restart_error = None
            if self.restarted_at and time.time() - self.restarted_at >= LASTED:
                self.failed_restarts = 0
            return
        now = time.time()
        if not self.frozen_at:
            self.frozen_at = datetime.now().strftime("%H:%M")
            log.warning("DVR picture is frozen: the same picture again from stream %s", d.stream)
        wait = BACKOFF[min(self.failed_restarts, len(BACKOFF) - 1)]
        if self.restarted_at and now - self.restarted_at < wait:
            return
        self._restart(d.frigate_container, producers[0]["url"])

    def _idle(self) -> None:
        self.detector.reset()
        self.frozen_at = self.error = self.restart_error = None

    def _stream_info(self, stream: str) -> dict | None:
        url = f"{self.app.cfg.frigate.api_url}/api/go2rtc/streams/{urllib.parse.quote(stream)}"
        try:
            with urllib.request.urlopen(url, timeout=5) as r:
                return json.loads(r.read())
        except (OSError, ValueError, urllib.error.URLError) as e:
            log.debug("DVR watchdog: go2rtc stream %s not read: %s", stream, e)
            return None

    def _grab(self, container: str, stream: str, ffmpeg: list[str]) -> tuple[bytes | None, str | None]:
        """One frame of the stream as a 64×36 grey picture; (None, why) when it can't be had."""
        cmd = ["docker", "exec", container, *ffmpeg, "-v", "error", "-rtsp_transport", "tcp",
               "-timeout", "10000000", "-i", f"rtsp://127.0.0.1:{INTERNAL_RTSP}/{stream}",
               "-frames:v", "1", "-vf", "scale=64:36", "-pix_fmt", "gray", "-f", "rawvideo", "-"]
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=GRAB_TIMEOUT)
        except FileNotFoundError:
            return None, "docker is not installed"
        except subprocess.TimeoutExpired:
            return None, "no picture from the stream in 20 s"
        if r.returncode != 0 or len(r.stdout) != 64 * 36:
            text = r.stderr.decode(errors="replace").strip().splitlines()
            why = text[-1] if text else f"ffmpeg exit {r.returncode}"
            if "permission denied" in why.lower() and "docker" in why.lower():
                why = "no access to docker (add this user to the docker group)"
            return None, why[:200]
        return r.stdout, None

    def _restart(self, container: str, source_url: str) -> None:
        """Stop the stream's ffmpeg; go2rtc starts a new one for the DVRs still connected."""
        cmd = ["docker", "exec", container, "pkill", "-f", ere_escape(source_url)]
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=GRAB_TIMEOUT)
            ok = r.returncode == 0
            why = r.stderr.decode(errors="replace").strip() or ("no ffmpeg found for the stream" if r.returncode == 1
                                                                 else f"pkill exit {r.returncode}")
        except (FileNotFoundError, subprocess.TimeoutExpired) as e:
            ok, why = False, str(e)
        self.restarted_at = time.time()
        self.failed_restarts += 1               # until it has held for LASTED
        if not ok:
            self.restart_error = why[:200]
            log.error("DVR picture frozen; restarting the stream failed: %s", why)
            return
        self.detector.reset()                   # the frames from before are no evidence any more
        self.restart_error = None
        self.restart_text = f"froze at {self.frozen_at}, restarted at {datetime.now().strftime('%H:%M')}"
        log.warning("DVR picture %s", self.restart_text)
        self.frozen_at = None
