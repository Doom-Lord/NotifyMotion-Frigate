# SPDX-License-Identifier: GPL-3.0-or-later
"""The tray icon (Cinnamon's XApp status icon, GTK 3: its own small process, since the app is GTK 4).
Shows armed / disarmed / muted / ringing / service down; left click opens NotifyMotion; right click: arm, stop the
sound, mute, open the library or settings. A desktop notification for every alarm that rings.

  python3 -m nmapp.tray
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("XApp", "1.0")
from gi.repository import GLib, Gtk, XApp  # noqa: E402

try:
    gi.require_version("Notify", "0.7")
    from gi.repository import Notify  # noqa: E402
except (ValueError, ImportError):
    Notify = None

from . import APP_ID  # noqa: E402
from .client import Api, run_async  # noqa: E402

APP_DIR = Path(__file__).resolve().parent.parent
DIRECTION_TEXT = {"a_to_b": "A → B", "b_to_a": "B → A"}


def open_app(*args: str) -> None:
    subprocess.Popen([sys.executable, "-m", "nmapp", *args], cwd=APP_DIR, start_new_session=True,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _key(e: dict) -> str:
    """Tells history entries apart: the service's id (newer services), else what the entry says."""
    if isinstance(e.get("id"), int):
        return f"#{e['id']}"
    return "|".join(str(e.get(k) or "") for k in ("time", "event_id", "source", "direction", "result"))


class Tray:
    def __init__(self):
        self.api = Api()
        self.status: dict | None = None
        self._seen: str | None = None          # newest history entry already notified
        self._blink = False
        self._busy = False
        if Notify:
            Notify.init("NotifyMotion")

        self.icon = XApp.StatusIcon()
        self.icon.set_name("notifymotion")
        self.icon.set_icon_name("notifymotion-idle-symbolic")
        self.icon.set_tooltip_text("NotifyMotion: connecting…")
        self.icon.connect("activate", self._activate)
        self.menu = self._build_menu()
        self.icon.set_secondary_menu(self.menu)
        GLib.timeout_add(2000, self._poll)
        GLib.timeout_add(600, self._blink_tick)
        self._poll()

    def _item(self, menu, label, cb=None, **kw):
        it = Gtk.MenuItem(label=label, **kw)
        if cb:
            it.connect("activate", lambda *_: cb())
        menu.append(it)
        return it

    def _build_menu(self) -> Gtk.Menu:
        m = Gtk.Menu()
        self.head = self._item(m, "NotifyMotion", sensitive=False)
        m.append(Gtk.SeparatorMenuItem())
        self.armed_item = Gtk.CheckMenuItem(label="Armed")
        self._armed_handler = self.armed_item.connect("toggled", lambda w: self._call(self.api.arm, w.get_active()))
        m.append(self.armed_item)
        self.stop_item = self._item(m, "Stop the Sound", lambda: self._call(self.api.stop))
        mute = Gtk.Menu()
        for label, key in (("For 15 minutes", "15"), ("For 1 hour", "60"), ("Until morning", "morning"),
                           ("Until armed again", "rearm")):
            self._item(mute, label, lambda k=key: self._call(self.api.mute, k))
        self._item(m, "Mute").set_submenu(mute)
        self.unmute_item = self._item(m, "Unmute", lambda: self._call(self.api.unmute))
        m.append(Gtk.SeparatorMenuItem())
        self._item(m, "Open NotifyMotion", lambda: open_app())
        self._item(m, "Alarm Library", lambda: open_app("--library"))
        self._item(m, "Settings", lambda: open_app("--settings"))
        m.append(Gtk.SeparatorMenuItem())
        self._item(m, "Hide the Tray Icon", Gtk.main_quit)
        m.show_all()
        return m

    def _activate(self, icon, button, time):
        if button == 1:
            open_app()

    def _call(self, fn, *args):
        run_async(fn, *args, done=self._update, error=lambda e: self._notify("NotifyMotion", f"The service: {e}"))

    def _poll(self) -> bool:
        if not self._busy:
            self._busy = True
            run_async(self.api.status, done=self._got, error=lambda e: self._got(None))
        return True

    def _got(self, st):
        self._busy = False
        if st is None:
            self.api.reload()      # the password or port may have changed
        self._update(st)

    def _update(self, st) -> None:
        if st is not None and "armed" not in st:
            return
        self.status = st
        if st is None:
            icon, tip, head = "dialog-error-symbolic", "NotifyMotion: the service isn't answering", "Service not answering"
        elif st["playing"]:
            icon, tip, head = "notifymotion-alarm-symbolic", "NotifyMotion: ALARM", "Alarm ringing"
        elif not st["armed"]:
            icon, tip, head = "notifymotion-disarmed-symbolic", "NotifyMotion: disarmed", "Disarmed"
        elif st["muted"]:
            until = "" if st.get("mute_until_rearmed") or not st.get("mute_until") else f" until {st['mute_until'][11:16]}"
            icon, tip, head = "notifymotion-muted-symbolic", f"NotifyMotion: muted{until}", f"Armed, muted{until}"
        else:
            icon, tip, head = "notifymotion-armed-symbolic", "NotifyMotion: armed", "Armed"
        if st and not st["speaker"]["connected"]:
            tip += f"\nSpeaker missing: playing on {st['speaker']['name']}"
        if st and (st.get("dvr") or {}).get("warning"):
            tip += f"\nDVR: {st['dvr']['warning']}"
        if st and st["camera"].get("online") is False:
            tip += f"\nCamera {st['camera']['name']} offline"
            icon = "dialog-warning-symbolic" if st["armed"] else icon
        if not (st and st["playing"]):
            self.icon.set_icon_name(icon)
        self.icon.set_tooltip_text(tip)
        self.head.set_label(head)
        with self.armed_item.handler_block(self._armed_handler):
            self.armed_item.set_active(bool(st and st["armed"]))
        self.armed_item.set_sensitive(st is not None)
        self.stop_item.set_sensitive(bool(st and st["playing"]))
        self.unmute_item.set_visible(bool(st and st["muted"]))
        if st:
            self._notify_new(st.get("history", []), st)

    def _blink_tick(self) -> bool:
        if self.status and self.status["playing"]:
            self._blink = not self._blink
            self.icon.set_icon_name("notifymotion-alarm-symbolic" if self._blink else "notifymotion-idle-symbolic")
        return True

    def _notify_new(self, history: list[dict], st: dict) -> None:
        if not history:
            return
        newest = _key(history[0])
        if self._seen is None:          # first look: don't announce old alarms
            self._seen = newest
            return
        fresh = []
        for e in history:
            if _key(e) == self._seen:
                break
            fresh.append(e)
        self._seen = newest
        for e in reversed(fresh[:5]):
            if e.get("source") == "camera":
                self._notify("Camera", e.get("result", ""), "camera-web-symbolic")
            elif e.get("result") == "played":
                what = (f"{e.get('label')} crossed the line {DIRECTION_TEXT.get(e.get('direction') or '', '')}"
                        if e.get("source") == "line" else f"{e.get('label')} in {st['zone']['name']}")
                self._notify(f"Alarm: {what}", f"{e.get('time', '')[11:16]} · rang on {e.get('speaker') or 'the speaker'}",
                             "dialog-warning-symbolic", urgent=True)

    def _notify(self, title: str, body: str, icon: str = APP_ID, urgent: bool = False) -> None:
        if not Notify:
            return
        n = Notify.Notification.new(title, body, icon)
        n.set_urgency(Notify.Urgency.NORMAL)
        n.set_timeout(15000 if urgent else 8000)
        try:
            n.show()
        except GLib.Error:
            pass


def main() -> int:
    if os.environ.get("XDG_SESSION_TYPE") == "tty":
        return 0
    # XApp names the icon's D-Bus service after the program: "tray.py" is already Linux Mint's report tray
    GLib.set_prgname("notifymotion-tray")
    GLib.set_application_name("NotifyMotion")
    Tray()
    Gtk.main()
    return 0


if __name__ == "__main__":
    sys.exit(main())
