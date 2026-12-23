# SPDX-License-Identifier: GPL-3.0-or-later
"""Talking to the NotifyMotion service (its HTTP API, with the control-page login from config.toml) and to
Frigate's local API (pictures, cameras, zones, stats). No GTK here: the tray (GTK 3) and the app (GTK 4) share it.
Blocking calls run on a small thread pool; results come back on the GLib main loop."""
from __future__ import annotations

import base64
import json
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from gi.repository import GLib

from notifymotion.config import Config, config_dir, load

_pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="nmapp")


def run_async(fn, *args, done=None, error=None):
    """fn(*args) on the pool; done(result) or error(exception) on the main loop."""
    def work():
        try:
            r = fn(*args)
        except Exception as e:  # noqa: BLE001 - every failure goes to the UI
            if error:
                GLib.idle_add(lambda e=e: (error(e), False)[1])   # e=e: Python unbinds e when the except ends
            return
        if done:
            GLib.idle_add(lambda: (done(r), False)[1])
    _pool.submit(work)


class ApiError(Exception):
    pass


def _message(e: Exception) -> str:
    if isinstance(e, urllib.error.HTTPError):
        try:
            body = json.loads(e.read() or b"{}")
            return body.get("error") or body.get("message") or f"HTTP {e.code}"
        except ValueError:
            return f"HTTP {e.code}"
    if isinstance(e, urllib.error.URLError):
        return str(e.reason)
    return str(e)


class Api:
    def __init__(self, path: Path | None = None):
        self.path = path or config_dir() / "config.toml"
        self.reload()

    def reload(self) -> None:
        try:
            cfg = load(self.path)       # the service's own reading: same defaults, disabled without a password
        except (OSError, ValueError):
            cfg = Config()
        web = cfg.web
        host = "127.0.0.1" if web.listen in ("", "0.0.0.0", "::") else web.listen
        if ":" in host:
            host = f"[{host}]"
        self.base = f"http://{host}:{web.port}"
        self.web_enabled = web.enabled and bool(web.password)
        self._auth = "Basic " + base64.b64encode(f"{web.username}:{web.password}".encode()).decode()
        self.frigate_url = cfg.frigate.api_url
        self.frigate_ui = cfg.frigate.ui_url

    # MARK: raw

    def _open(self, req: urllib.request.Request, timeout: float) -> bytes:
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except (urllib.error.URLError, OSError, TimeoutError) as e:
            raise ApiError(_message(e)) from e

    def service(self, path: str, body: dict | None = None, timeout: float = 5.0):
        if not self.web_enabled:
            raise ApiError("the service's control page is turned off (web.enabled / web.password in config.toml)")
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.base + path, data=data, method="GET" if body is None else "POST")
        req.add_header("Authorization", self._auth)
        if body is not None:
            req.add_header("Content-Type", "application/json")
        return json.loads(self._open(req, timeout))

    def _picture(self, event_id: str, frigate_name: str) -> bytes:
        """Frigate's picture of the alarm, or the one the service took when Frigate kept none."""
        eid = urllib.parse.quote(event_id, safe="")
        try:
            return self.frigate(f"/api/events/{eid}/{frigate_name}")
        except ApiError:
            if not self.web_enabled:
                raise
            req = urllib.request.Request(f"{self.base}/api/picture/{eid}", headers={"Authorization": self._auth})
            return self._open(req, 5.0)

    def frigate(self, path: str, timeout: float = 8.0) -> bytes:
        return self._open(urllib.request.Request(self.frigate_url + path), timeout)

    def frigate_json(self, path: str, timeout: float = 8.0):
        return json.loads(self.frigate(path, timeout))

    def frigate_put(self, path: str, body: dict, timeout: float = 15.0):
        req = urllib.request.Request(self.frigate_url + path, data=json.dumps(body).encode(), method="PUT")
        req.add_header("Content-Type", "application/json")
        return json.loads(self._open(req, timeout))

    # MARK: service

    def status(self):
        return self.service("/api/status", timeout=3)

    def config(self):
        return self.service("/api/config")

    def save_config(self, cfg: dict):
        return self.service("/api/config", cfg, timeout=10)

    def history(self):
        return self.service("/api/history")

    def delete_history(self, ids: list[int]):
        return self.service("/api/history/delete", {"ids": ids})

    def clear_history(self):
        return self.service("/api/history/clear", {})

    def speakers(self):
        return self.service("/api/speakers")

    def arm(self, on: bool):
        return self.service("/api/arm", {"on": on})

    def mute(self, key: str):
        return self.service("/api/mute", {"for": key})

    def unmute(self):
        return self.service("/api/unmute", {})

    def stop(self):
        return self.service("/api/stop", {})

    def test(self, source: str | None = None, sound: str | None = None, volume: float = 0.8,
             outputs: list[str] | None = None):
        """An alarm's own test (source), or `sound` on the speakers in `outputs` ("laptop", "usb")."""
        body = {"source": source} if source else {"sound": sound, "volume": volume, "outputs": outputs or ["usb"]}
        return self.service("/api/test", body)

    # MARK: Frigate

    def frigate_config(self):
        return self.frigate_json("/api/config")

    def frigate_stats(self):
        return self.frigate_json("/api/stats", timeout=4)

    def latest(self, camera: str, height: int = 720) -> bytes:
        q = urllib.parse.urlencode({"h": height, "bbox": 1, "quality": 80})
        return self.frigate(f"/api/{urllib.parse.quote(camera)}/latest.jpg?{q}", timeout=4)

    def thumbnail(self, event_id: str) -> bytes:
        return self._picture(event_id, "thumbnail.jpg")

    def snapshot(self, event_id: str) -> bytes:
        return self._picture(event_id, "snapshot.jpg?bbox=1&h=1080")

    def set_zones(self, camera: str, zones: dict[str, dict]):
        """zones: name -> {"coordinates": "x,y,...", "objects": [...]}; applied live (no Frigate restart)."""
        body = {"requires_restart": 0, "update_topic": f"config/cameras/{camera}/zones",
                "config_data": {"cameras": {camera: {"zones": zones}}}}
        r = self.frigate_put("/api/config/set", body)
        if isinstance(r, dict) and r.get("success") is False:
            raise ApiError(r.get("message") or "Frigate refused the zone")
        return r

    def ui_url(self) -> str:
        return self.frigate_ui or "https://127.0.0.1:8971"
