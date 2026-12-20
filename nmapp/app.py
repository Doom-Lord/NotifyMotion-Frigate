# SPDX-License-Identifier: GPL-3.0-or-later
"""NotifyMotion desktop app: one instance (a second launch, e.g. from the tray, opens the asked window in the first).

  notifymotion-app [--library | --settings [PAGE] | --draw zone|line] [--camera NAME]
"""
from __future__ import annotations

import argparse
import subprocess
import sys
import time
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Graphene", "1.0")
from gi.repository import Adw, Gio, GLib, Graphene, Gtk  # noqa: E402

from notifymotion import VERSION  # noqa: E402

from . import APP_ID  # noqa: E402

ICONS = Path(__file__).resolve().parent.parent / "assets" / "icons"   # our own icons, never the theme's
from .client import Api, run_async  # noqa: E402

CSS = """
.live-picture { background-color: #000; }
.live-message { color: #fff; background-color: rgba(0,0,0,0.55); padding: 14px 22px; border-radius: 14px; }
.statusbar { padding: 5px 14px; font-size: 0.9em; }
button.armed { background-color: rgba(38,162,105,0.28); color: #57e389; }
button.muted { background-color: rgba(229,165,10,0.28); color: #f8e45c; }
.thumb { border-radius: 10px; background-color: #000; }
.card-label { font-size: 0.9em; }
.big-picture { background-color: #000; border-radius: 12px; }
"""

SHORTCUTS = [("Arm / disarm", "<Control><Shift>a"), ("Stop the sound", "<Control>period"),
             ("Alarm library", "<Control>l"), ("Settings", "<Control>comma"), ("Draw the zone", "<Control>d"),
             ("Draw the line", "<Control><Shift>d"), ("Info", "<Control>i"), ("Quit", "<Control>q")]


class Application(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE)
        self.api = Api()
        self.status: dict | None = None
        self.window = None
        self.settings_win = None
        self.library_win = None

    def do_startup(self):
        Adw.Application.do_startup(self)
        Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.PREFER_DARK)
        css = Gtk.CssProvider()
        css.load_from_string(CSS)
        display = __import__("gi.repository.Gdk", fromlist=["Display"]).Display.get_default()
        Gtk.StyleContext.add_provider_for_display(display, css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        Gtk.IconTheme.get_for_display(display).add_search_path(str(ICONS))
        acts = {
            "arm": (self.toggle_arm, None, "<Control><Shift>a"),
            "stop": (lambda *_: self._call(self.api.stop), None, "<Control>period"),
            "mute": (lambda a, p: self._call(self.api.mute, p.get_string()), "s", None),
            "unmute": (lambda *_: self._call(self.api.unmute), None, None),
            "library": (lambda *_: self.open_library(), None, "<Control>l"),
            "settings": (lambda *_: self.open_settings(), None, "<Control>comma"),
            "draw-zone": (lambda *_: self.draw("zone"), None, "<Control>d"),
            "draw-line": (lambda *_: self.draw("line"), None, "<Control><Shift>d"),
            "open-frigate": (lambda *_: self.open_uri(self.api.ui_url()), None, None),
            "open-control-page": (lambda *_: self.open_uri(self.api.base), None, None),
            "info": (lambda *_: self.show_info(), None, "<Control>i"),
            "shortcuts": (lambda *_: self.show_shortcuts(), None, "<Control>question"),
            "about": (lambda *_: self.show_about(), None, None),
            "quit": (lambda *_: self.quit(), None, "<Control>q"),
        }
        for name, (fn, ptype, accel) in acts.items():
            a = Gio.SimpleAction.new(name, GLib.VariantType.new(ptype) if ptype else None)
            a.connect("activate", fn)
            self.add_action(a)
            if accel:
                self.set_accels_for_action(f"app.{name}", [accel])

    # MARK: command line

    def do_command_line(self, cmdline):
        ap = argparse.ArgumentParser(prog="notifymotion-app", add_help=False)
        ap.add_argument("--library", action="store_true")
        ap.add_argument("--settings", nargs="?", const="general")
        ap.add_argument("--draw", choices=("zone", "line"))
        ap.add_argument("--camera")
        ap.add_argument("--screenshot")          # development: save the window as PNG after a few seconds
        ap.add_argument("--screenshot-of", default="main", choices=("main", "settings", "library", "detail", "draw-demo"))
        ap.add_argument("--screenshot-delay", type=float, default=5.0)
        try:
            args, _ = ap.parse_known_args(cmdline.get_arguments()[1:])
        except SystemExit:
            return 2
        self.present_main(args.camera)
        if args.library:
            self.open_library()
        if args.settings:
            self.open_settings(args.settings)
        if args.draw:
            GLib.timeout_add(1500, lambda: (self.draw(args.draw), False)[1])
        if args.screenshot:
            if args.screenshot_of == "draw-demo":
                def demo():
                    self.window.start_drawing("line")
                    self.window.live.edit = [(0.33, 0.78), (0.74, 0.52)]
                    self.window._edit_changed()
                    self.window.live.area.queue_draw()
                    return False
                GLib.timeout_add(int(args.screenshot_delay * 700), demo)
            if args.screenshot_of == "settings":
                self.open_settings(args.settings or "alarm")
            elif args.screenshot_of in ("library", "detail"):
                self.open_library()
                if args.screenshot_of == "detail":
                    GLib.timeout_add(int(args.screenshot_delay * 600), lambda: (self.library_win.open_first(),
                                                                                 False)[1])
            GLib.timeout_add(int(args.screenshot_delay * 1000), self._screenshot, args.screenshot, args.screenshot_of)
        return 0

    def _screenshot(self, path: str, which: str) -> bool:
        win = {"settings": self.settings_win, "library": self.library_win, "detail": self.library_win}.get(
            which, self.window)
        w, h = win.get_width(), win.get_height()
        paintable = Gtk.WidgetPaintable.new(win)
        snap = Gtk.Snapshot()
        paintable.snapshot(snap, w, h)
        node = snap.to_node()
        if node is not None:
            tex = win.get_native().get_renderer().render_texture(node, Graphene.Rect().init(0, 0, w, h))
            tex.save_to_png(path)
            print("screenshot", path, w, h, flush=True)
        self.quit()
        return False

    # MARK: windows

    def present_main(self, camera: str | None = None):
        from .window import MainWindow
        if self.window is None:
            self.window = MainWindow(self)
            self.window.connect("close-request", self._main_closed)
        if camera:
            self.window.camera = camera
        self.window.present()

    def _main_closed(self, *_):
        self.window = None
        for w in (self.settings_win, self.library_win):
            if w:
                w.close()
        return False

    def open_settings(self, page: str = "general"):
        from .settings import SettingsWindow
        if self.settings_win is None:
            self.settings_win = SettingsWindow(self)
            self.settings_win.connect("close-request", lambda *_: setattr(self, "settings_win", None) or False)
        self.settings_win.show_page(page)
        self.settings_win.present()

    def open_library(self):
        from .library import LibraryWindow
        if self.library_win is None:
            self.library_win = LibraryWindow(self)
            self.library_win.connect("close-request", lambda *_: setattr(self, "library_win", None) or False)
        self.library_win.present()

    def draw(self, kind: str):
        self.present_main()
        self.window.start_drawing(kind)

    def config_changed(self):
        """The service's settings were saved (here or by drawing): everything reloads them."""
        self.api.reload()
        if self.window:
            self.window.reload_config()
        if self.settings_win:
            self.settings_win.reload()

    def after_restart(self, old_started: str | None, then=None, timeout: float = 20.0):
        """The service is restarting: once the new one answers (or after `timeout` s), reload everything and call
        then(ok). `old_started` is the old service's "started" (None: any answer after the first second counts)."""
        deadline, first = time.monotonic() + timeout, time.monotonic() + 1.0

        def poll():
            self.api.reload()                   # the control page's port or password may have changed
            run_async(self.api.status, done=answered, error=lambda e: retry())
            return False

        def answered(st):
            new = st.get("started") if isinstance(st, dict) else None
            back = (new != old_started) if old_started and new else time.monotonic() >= first
            if back:
                finish(True)
            else:
                retry()

        def retry():
            if time.monotonic() >= deadline:
                finish(False)
            else:
                GLib.timeout_add(500, poll)

        def finish(ok):
            self.config_changed()
            if not ok:
                self.toast("The service hasn't come back after its restart: check it with "
                           "“systemctl --user status notifymotion”")
            if then:
                then(ok)
        GLib.timeout_add(500, poll)

    # MARK: actions

    def toast(self, text: str):
        if self.window:
            self.window.toast(text)

    def _call(self, fn, *args):
        run_async(fn, *args, done=lambda st: self._after(st), error=lambda e: self.toast(f"The service: {e}"))

    def _after(self, st):
        if isinstance(st, dict) and "armed" in st:
            self.status = st
            if self.window:
                self.window.status = st
                self.window._render_status()

    def toggle_arm(self, *_):
        armed = bool(self.status and self.status.get("armed"))
        self._call(self.api.arm, not armed)

    def start_service(self):
        subprocess.Popen(["systemctl", "--user", "start", "notifymotion.service"])
        self.toast("Starting the NotifyMotion service…")

    def open_uri(self, uri: str):
        Gtk.UriLauncher.new(uri).launch(self.window, None, None, None)

    def show_about(self):
        d = Adw.AboutDialog(application_name="NotifyMotion", application_icon=APP_ID, version=VERSION,
                            comments="Alarm sounds for Frigate zones and lines, on the speaker you choose.",
                            license_type=Gtk.License.GPL_3_0, developer_name="doomlord")
        d.add_credit_section("Built on", ["Frigate NVR", "YOLOv9 (WongKinYiu)", "GTK and libadwaita"])
        d.present(self.window)

    def show_shortcuts(self):
        d = Adw.ShortcutsDialog()
        sec = Adw.ShortcutsSection(title="NotifyMotion")
        for title, accel in SHORTCUTS:
            sec.add(Adw.ShortcutsItem(title=title, accelerator=accel))
        draw = Adw.ShortcutsSection(title="While drawing")
        for title, accel in (("Undo", "<Control>z"), ("Remove the last point", "BackSpace"), ("Save", "Return"),
                             ("Cancel", "Escape")):
            draw.add(Adw.ShortcutsItem(title=title, accelerator=accel))
        d.add(sec)
        d.add(draw)
        d.present(self.window)

    def show_info(self):
        d = Adw.Dialog(title="Info", content_width=460)
        page = Adw.PreferencesPage()
        grp = Adw.PreferencesGroup()
        page.add(grp)
        tv = Adw.ToolbarView()
        tv.add_top_bar(Adw.HeaderBar())
        tv.set_content(page)
        d.set_child(tv)
        rows = {}
        for key, title in (("service", "NotifyMotion service"), ("frigate", "Frigate"), ("model", "Detector model"),
                           ("detector", "Detector speed"), ("cameras", "Cameras"), ("speaker", "Alarm speaker"),
                           ("link", "Alarm link (MQTT)")):
            r = Adw.ActionRow(title=title, subtitle="…", subtitle_selectable=True)
            r.add_css_class("property")
            grp.add(r)
            rows[key] = r
        d.present(self.window)

        def fill(data):
            st, stats, fc, ver = data
            rows["service"].set_subtitle(f"{st['version']} · running" if st else "not answering")
            rows["frigate"].set_subtitle(ver or "not answering")
            m = (fc or {}).get("model", {})
            rows["model"].set_subtitle(f"{(m.get('path') or '').rsplit('/', 1)[-1]} · {m.get('width')}×{m.get('height')}"
                                       if m else "—")
            det = next(iter((stats or {}).get("detectors", {}).items()), None)
            rows["detector"].set_subtitle(f"{det[0]}: {det[1]['inference_speed']:.1f} ms per detection" if det else "—")
            cams = (stats or {}).get("cameras", {})
            rows["cameras"].set_subtitle(", ".join(f"{n} {c.get('camera_fps', 0):.1f} fps, "
                                                   f"{c.get('detection_fps', 0):.1f} detections/s"
                                                   for n, c in cams.items()) or "—")
            rows["speaker"].set_subtitle(st["speaker"]["name"] + ("" if st["speaker"]["connected"] else " (missing)")
                                         if st else "—")
            rows["link"].set_subtitle(("connected" if st.get("mqtt") else "disconnected") if st else "—")

        def load():
            def safe(fn):
                try:
                    return fn()
                except Exception:  # noqa: BLE001
                    return None
            ver = safe(lambda: self.api.frigate("/api/version").decode().strip())
            return safe(self.api.status), safe(self.api.frigate_stats), safe(self.api.frigate_config), ver
        run_async(load, done=fill)


def main() -> int:
    GLib.set_prgname(APP_ID)              # window class = the .desktop file, so the panel shows the icon
    GLib.set_application_name("NotifyMotion")
    return Application().run(sys.argv)
