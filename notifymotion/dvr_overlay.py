# SPDX-License-Identifier: GPL-3.0-or-later
"""The DVR picture's overlay: NotifyMotion's zone and line (the app's look) as a transparent PNG that Frigate's
go2rtc lays over its annotated picture (Frigate draws the boxes). ffmpeg re-reads the file every frame, so a new
picture shows within ~0.2 s: written again when the shapes change, and blinking for FLASH_SECONDS on an alarm."""
from __future__ import annotations

import json
import logging
import os
import struct
import threading
import time
import urllib.request
import zlib
from pathlib import Path

from .config import pick_camera
from .geometry import parse_coords
from .overlay import render_png

log = logging.getLogger("notifymotion.dvr")

WIDTH, HEIGHT = 1280, 720
FLASH_SECONDS = 4.0
ZONES_EVERY = 30.0


def blank_png(path: Path, w: int = 16, h: int = 16) -> None:
    """A transparent PNG without cairo (so the DVR picture still works if cairo is missing)."""
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    raw = b"".join(b"\x00" + b"\x00" * (w * 4) for _ in range(h))
    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(png)
    os.replace(tmp, path)


class DvrOverlay:
    def __init__(self, app):
        self.app = app
        self._stop = threading.Event()
        self._wake = threading.Event()
        self.zones: dict = {}
        self._zones_at = 0.0
        self._flash: dict[str, float] = {}
        self._drawn = None
        self.error: str | None = None
        self.path = self._path()

    def _path(self) -> Path:
        return Path(os.path.expanduser(self.app.cfg.dvr.overlay_file))

    def start(self) -> None:
        threading.Thread(target=self._run, name="dvr-overlay", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def changed(self) -> None:
        """The settings changed: fetch Frigate's zones again and redraw."""
        self._zones_at = 0.0
        self._wake.set()

    def flash(self, source: str) -> None:
        self._flash[source] = time.monotonic() + FLASH_SECONDS
        self._wake.set()

    def _fetch_zones(self) -> None:
        cfg = self.app.cfg
        try:
            with urllib.request.urlopen(f"{cfg.frigate.api_url}/api/config", timeout=5) as r:
                cams = json.load(r).get("cameras", {})
            name = pick_camera(cfg.frigate.camera, cams)
            c = (cams.get(name) or {}) if name else {}
            det = c.get("detect") or {}
            self.zones = {n: parse_coords(z.get("coordinates"), det.get("width") or 0, det.get("height") or 0)
                          for n, z in (c.get("zones") or {}).items()}
        except (OSError, ValueError) as e:
            log.debug("DVR overlay: Frigate's zones not read: %s", e)

    def _shapes(self, now: float) -> dict:
        cfg = self.app.cfg
        z, ln = cfg.zone, cfg.line
        pts = ln.points
        # on for 0.4 s, off for 0.4 s, starting on at the alarm
        blink = {k: (until > now and int((FLASH_SECONDS - (until - now)) * 2.5) % 2 == 0)
                 for k, until in self._flash.items()}
        return dict(zones=self.zones, alarm_zone=z.name, zone_on=z.enabled, line_names=(ln.zone_a, ln.zone_b),
                    line_points=[(pts[0], pts[1]), (pts[2], pts[3])] if len(pts) == 4 else [],
                    line_strip=ln.strip, line_on=ln.enabled, direction=ln.direction,
                    zone_flash=blink.get("zone", False), line_flash=blink.get("line", False))

    def _draw(self, shapes: dict) -> None:
        path = self._path()
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        if not self.app.cfg.dvr.overlay:
            blank_png(path)
            return
        try:
            render_png(str(path), WIDTH, HEIGHT, **shapes)
            self.error = None
        except ImportError:
            if self.error is None:
                log.warning("DVR overlay off: python3-cairo is not installed")
            self.error = "python3-cairo is not installed"
            blank_png(path)

    def _run(self) -> None:
        while not self._stop.is_set():
            now = time.monotonic()
            if now - self._zones_at >= ZONES_EVERY:
                self._zones_at = now
                self._fetch_zones()
            shapes = self._shapes(now)
            key = (json.dumps(shapes, sort_keys=True, default=str), self.app.cfg.dvr.overlay, str(self._path()))
            if key != self._drawn:
                try:
                    self._draw(shapes)
                    self._drawn = key
                except OSError as e:
                    if self.error != str(e):
                        log.error("DVR overlay not written (%s): %s", self._path(), e)
                    self.error = str(e)
            flashing = any(until > now for until in self._flash.values())
            self._wake.wait(0.2 if flashing else 5.0)
            self._wake.clear()
