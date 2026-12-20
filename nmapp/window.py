# SPDX-License-Identifier: GPL-3.0-or-later
"""The main window: live picture with the zone and line, Arm / Stop / Mute in the header bar, problems as a banner,
the drawing bar, and a status line (Frigate, alarm link, speaker, detector, last alarm)."""
from __future__ import annotations

import copy
from datetime import datetime

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango  # noqa: E402

from .client import ApiError, run_async  # noqa: E402
from .geometry import coords_str, parse_coords  # noqa: E402
from .live import LiveView  # noqa: E402

FRAME_EVERY_MS = 250
STATUS_EVERY_MS = 1000
STATS_EVERY_S = 5
FRIGATE_CONFIG_EVERY_S = 60
DIRECTION_TEXT = {"a_to_b": "A → B", "b_to_a": "B → A"}
RESULT_TEXT = {"played": "rang", "disarmed": "silent: disarmed", "muted": "silent: muted",
               "already playing": "already ringing", "another zone is playing": "another alarm ringing"}


def frigate_objects(objects: list[str]) -> list[str]:
    out = []
    for o in objects:
        o = "car" if o == "vehicle" else o
        if o not in out:
            out.append(o)
    return out


def _zone_value(z: dict) -> dict:
    """A zone from Frigate's /api/config, as set_zones writes it back."""
    coords = z.get("coordinates", "")
    if isinstance(coords, list):
        coords = ",".join(str(c) for c in coords)
    out = {"coordinates": coords}
    if z.get("objects"):
        out["objects"] = list(z["objects"])
    return out


def when(iso: str) -> str:
    try:
        t = datetime.fromisoformat(iso)
    except (TypeError, ValueError):
        return ""
    return t.strftime("%H:%M") if t.date() == datetime.now().date() else t.strftime("%d %b %H:%M")


def event_text(e: dict, zone_name: str = "") -> str:
    if e.get("source") == "camera":
        return f"camera {e.get('result', '')}"
    if e.get("source") == "line":
        return f"{e.get('label', '')} crossed {DIRECTION_TEXT.get(e.get('direction') or '', 'the line')}"
    return f"{e.get('label', '')} in {zone_name or 'the zone'}"


class MainWindow(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="NotifyMotion", default_width=1120, default_height=740)
        self.app = app
        self.api = app.api
        self.status: dict | None = None
        self.cfg: dict | None = None
        self.frigate_cfg: dict | None = None
        self.stats: dict | None = None
        self.camera: str | None = None
        self._fetching = False
        self._frame_errors = 0
        self._service_errors = 0
        self._stats_at = 0.0
        self._frigate_cfg_at = 0.0
        self._cameras: list[str] = []

        # header
        header = Adw.HeaderBar()
        self.arm_content = Adw.ButtonContent(icon_name="notifymotion-armed-symbolic", label="Armed")
        self.arm_btn = Gtk.Button(child=self.arm_content, action_name="app.arm",
                                  tooltip_text="Arm or disarm (Ctrl+Shift+A)")
        header.pack_start(self.arm_btn)
        mute_menu = Gio.Menu()
        mute_menu.append("Mute for 15 minutes", "app.mute::15")
        mute_menu.append("Mute for 1 hour", "app.mute::60")
        mute_menu.append("Mute until morning", "app.mute::morning")
        mute_menu.append("Mute until armed again", "app.mute::rearm")
        mute_menu.append("Unmute", "app.unmute")
        header.pack_start(Gtk.MenuButton(icon_name="notifymotion-mute-symbolic", menu_model=mute_menu,
                                         tooltip_text="Mute"))
        self.stop_btn = Gtk.Button(child=Adw.ButtonContent(icon_name="media-playback-stop-symbolic", label="Stop sound"),
                                   action_name="app.stop", visible=False, tooltip_text="Stop the alarm (Ctrl+.)")
        self.stop_btn.add_css_class("destructive-action")
        header.pack_start(self.stop_btn)
        self.title_w = Adw.WindowTitle(title="NotifyMotion", subtitle="connecting…")
        header.set_title_widget(self.title_w)

        menu = Gio.Menu()
        s1 = Gio.Menu()
        s1.append("Draw Zone…", "app.draw-zone")
        s1.append("Draw Line…", "app.draw-line")
        menu.append_section(None, s1)
        s2 = Gio.Menu()
        s2.append("Alarm Library", "app.library")
        s2.append("Settings", "app.settings")
        s2.append("Info", "app.info")
        menu.append_section(None, s2)
        s3 = Gio.Menu()
        s3.append("Open Frigate", "app.open-frigate")
        s3.append("Open Control Page", "app.open-control-page")
        menu.append_section(None, s3)
        s4 = Gio.Menu()
        s4.append("Keyboard Shortcuts", "app.shortcuts")
        s4.append("About NotifyMotion", "app.about")
        menu.append_section(None, s4)
        header.pack_end(Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu, primary=True,
                                       tooltip_text="Main menu"))
        header.pack_end(Gtk.Button(icon_name="emblem-system-symbolic", action_name="app.settings",
                                   tooltip_text="Settings (Ctrl+,)"))
        header.pack_end(Gtk.Button(icon_name="notifymotion-gallery-symbolic", action_name="app.library",
                                   tooltip_text="Alarm library (Ctrl+L)"))
        self.cam_model = Gtk.StringList()
        self.cam_dd = Gtk.DropDown(model=self.cam_model, tooltip_text="Camera shown")
        self.cam_dd.connect("notify::selected", self._camera_chosen)
        header.pack_end(self.cam_dd)

        # content
        self.banner = Adw.Banner(revealed=False, use_markup=False)
        self.banner.connect("button-clicked", self._banner_clicked)
        self._banner_action = None
        self.live = LiveView()
        self.live.on_edit_changed = self._edit_changed
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        content.append(self.banner)
        content.append(self.live)
        self.toasts = Adw.ToastOverlay(child=content)

        # drawing bar
        bar = Gtk.ActionBar()
        self.edit_hint = Gtk.Label(xalign=0, wrap=True, max_width_chars=48, css_classes=["dim-label"])
        bar.pack_start(self.edit_hint)
        self.zone_name = Gtk.Entry(placeholder_text="Frigate zone name", width_chars=14,
                                   tooltip_text="The zone's name in Frigate")
        bar.pack_start(self.zone_name)
        self.dir_group = Adw.ToggleGroup()
        for name, label in (("both", "Both ways"), ("a_to_b", "A → B"), ("b_to_a", "B → A")):
            self.dir_group.add(Adw.Toggle(name=name, label=label))
        self.dir_group.connect("notify::active-name", lambda *_: self._line_props_changed())
        bar.pack_start(self.dir_group)
        self.strip = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0.01, 0.12, 0.005)
        self.strip.set_size_request(140, -1)
        self.strip.set_draw_value(False)
        self.strip.set_tooltip_text("Strip width")
        self.strip.connect("value-changed", lambda *_: self._line_props_changed())
        self.strip_box = Gtk.Box(spacing=6)
        self.strip_box.append(Gtk.Label(label="Width", css_classes=["dim-label"]))
        self.strip_box.append(self.strip)
        bar.pack_start(self.strip_box)
        self.save_btn = Gtk.Button(label="Save", css_classes=["suggested-action"])
        self.save_btn.connect("clicked", lambda *_: self.save_drawing())
        bar.pack_end(self.save_btn)
        cancel = Gtk.Button(label="Cancel")
        cancel.connect("clicked", lambda *_: self.cancel_drawing())
        bar.pack_end(cancel)
        clear = Gtk.Button(icon_name="edit-clear-all-symbolic", tooltip_text="Clear")
        clear.connect("clicked", lambda *_: self.live.clear_edit())
        bar.pack_end(clear)
        undo = Gtk.Button(icon_name="edit-undo-symbolic", tooltip_text="Undo (Ctrl+Z)")
        undo.connect("clicked", lambda *_: self.live.undo_last())
        bar.pack_end(undo)
        self.edit_bar = Gtk.Revealer(child=bar, reveal_child=False,
                                     transition_type=Gtk.RevealerTransitionType.SLIDE_UP)

        # status line
        sb = Gtk.Box(spacing=18, css_classes=["statusbar"])
        self.st_frigate = Gtk.Label(xalign=0)
        self.st_link = Gtk.Label(xalign=0)
        self.st_speaker = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END, max_width_chars=40)
        self.st_detector = Gtk.Label(xalign=0)
        self.st_last = Gtk.Label(xalign=1, hexpand=True, ellipsize=Pango.EllipsizeMode.START)
        for w in (self.st_frigate, self.st_link, self.st_speaker, self.st_detector, self.st_last):
            sb.append(w)

        tv = Adw.ToolbarView()
        tv.add_top_bar(header)
        tv.set_content(self.toasts)
        tv.add_bottom_bar(self.edit_bar)
        tv.add_bottom_bar(sb)
        self.set_content(tv)

        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._key)
        self.add_controller(keys)

        self.live.set_message("Connecting to NotifyMotion…")
        GLib.timeout_add(FRAME_EVERY_MS, self._tick_frame)
        GLib.timeout_add(STATUS_EVERY_MS, self._tick_status)
        self.reload_config()
        self.reload_frigate()
        self._tick_status()

    # MARK: loading

    def toast(self, text: str, timeout: int = 4) -> None:
        self.toasts.add_toast(Adw.Toast(title=text, timeout=timeout, use_markup=False))

    def reload_config(self, then=None) -> None:
        def done(cfg):
            self.cfg = cfg
            self._apply_overlays()
            if then:
                then()
        run_async(self.api.config, done=done, error=lambda e: None)

    def reload_frigate(self) -> None:
        self._frigate_cfg_at = GLib.get_monotonic_time() / 1e6

        def done(fc):
            self.frigate_cfg = fc
            cams = [n for n, c in fc.get("cameras", {}).items() if c.get("enabled", True)]
            if cams != self._cameras:
                self._cameras = cams
                want = self.camera or (self.cfg or {}).get("frigate", {}).get("camera") or (cams[0] if cams else None)
                self.cam_model.splice(0, self.cam_model.get_n_items(), cams)
                if want in cams:
                    self.cam_dd.set_selected(cams.index(want))
                self.camera = self._selected_camera()
            self._apply_overlays()
        run_async(self.api.frigate_config, done=done, error=lambda e: self.live.clear_frame(
            f"Frigate is not answering\n{e}") if not self.live.has_frame else None)

    def _selected_camera(self) -> str | None:
        i = self.cam_dd.get_selected()
        return self._cameras[i] if 0 <= i < len(self._cameras) else None

    def _camera_chosen(self, *_):
        cam = self._selected_camera()
        if cam and cam != self.camera:
            if self.live.mode:
                self.cancel_drawing()
            self.camera = cam
            self.live.clear_frame(f"Loading {cam}…")
            self._apply_overlays()

    def camera_zones(self, cam: str | None = None) -> dict:
        cam = cam or self.camera
        c = (self.frigate_cfg or {}).get("cameras", {}).get(cam or "", {})
        det = c.get("detect", {})
        w, h = det.get("width") or 0, det.get("height") or 0
        return {n: parse_coords(z.get("coordinates"), w, h) for n, z in (c.get("zones") or {}).items()}

    def watches_camera(self) -> bool:
        alarm_cam = (self.cfg or {}).get("frigate", {}).get("camera", "")
        return not alarm_cam or alarm_cam == self.camera

    def _apply_overlays(self) -> None:
        if not self.cfg or not self.camera:
            return
        z, ln = self.cfg["zone"], self.cfg["line"]
        watched = self.watches_camera()
        pts = ln.get("points") or []
        line_pts = [(pts[0], pts[1]), (pts[2], pts[3])] if len(pts) == 4 and watched else []
        self.live.set_overlays(self.camera_zones(), z["name"], z["enabled"] and watched,
                               (ln["zone_a"], ln["zone_b"]), line_pts, ln.get("strip", 0.04),
                               ln["enabled"] and watched, ln["direction"])

    # MARK: polling

    def _tick_frame(self) -> bool:
        if self._fetching or not self.camera or not self.get_visible() or self.is_suspended():
            return True
        self._fetching = True
        cam = self.camera

        def done(data: bytes):
            self._fetching = False
            if cam != self.camera:
                return
            try:
                tex = Gdk.Texture.new_from_bytes(GLib.Bytes.new(data))
            except GLib.Error:
                return
            self._frame_errors = 0
            self.live.set_frame(tex)

        def error(e):
            self._fetching = False
            self._frame_errors += 1
            if self._frame_errors == 8:
                self.live.clear_frame(f"No picture from Frigate for {cam}\n{e}")
        run_async(self.api.latest, cam, done=done, error=error)
        return True

    def _tick_status(self) -> bool:
        def done(st):
            self._service_errors = 0
            self.status = st
            self.app.status = st
            self._render_status()

        def error(e):
            self._service_errors += 1
            if self._service_errors >= 2:
                self.status = None
                self.app.status = None
                self._render_status(str(e))
        run_async(self.api.status, done=done, error=error)
        now = GLib.get_monotonic_time() / 1e6
        if now - self._stats_at >= STATS_EVERY_S:
            self._stats_at = now
            run_async(self.api.frigate_stats, done=self._got_stats, error=lambda e: None)
        if now - self._frigate_cfg_at >= FRIGATE_CONFIG_EVERY_S and not self.live.mode:
            self.reload_frigate()
        return True

    def _got_stats(self, stats):
        self.stats = stats
        self._render_status()

    def _render_status(self, service_error: str | None = None) -> None:
        st = self.status
        for c in ("armed", "muted"):
            self.arm_btn.remove_css_class(c)
        if st is None:
            self.arm_content.set_label("Service?")
            self.arm_content.set_icon_name("dialog-error-symbolic")
            self.stop_btn.set_visible(False)
        elif not st["armed"]:
            self.arm_content.set_label("Disarmed")
            self.arm_content.set_icon_name("notifymotion-disarmed-symbolic")
        elif st["muted"]:
            self.arm_content.set_label("Muted" + ("" if st.get("mute_until_rearmed") or not st.get("mute_until")
                                                  else f" until {when(st['mute_until'])}"))
            self.arm_content.set_icon_name("notifymotion-muted-symbolic")
            self.arm_btn.add_css_class("muted")
        else:
            self.arm_content.set_label("Armed")
            self.arm_content.set_icon_name("notifymotion-armed-symbolic")
            self.arm_btn.add_css_class("armed")
        if st:
            self.stop_btn.set_visible(bool(st["playing"]))

        cam_stats = (self.stats or {}).get("cameras", {}).get(self.camera or "", {})
        fps = cam_stats.get("camera_fps")
        sub = self.camera or ""
        if fps is not None:
            sub += f" · {fps:.1f} fps"
        if self.camera and self.cfg and not self.watches_camera():
            sub += " · not watched for alarms"
        self.title_w.set_subtitle(sub)

        def dot(label: Gtk.Label, text: str, ok: bool | None):
            label.set_label(("● " if ok is not None else "") + text)
            for c in ("success", "error", "dim-label"):
                label.remove_css_class(c)
            label.add_css_class("success" if ok else "error" if ok is False else "dim-label")

        if st:
            dot(self.st_frigate, "Frigate", st.get("frigate") is not False and st["camera"].get("online") is not False)
            dot(self.st_link, "Alarm link", bool(st.get("mqtt")))
            sp = st["speaker"]
            dot(self.st_speaker, f"Speaker: {sp['name']}" if sp["connected"] else f"Speaker missing → {sp['name']}",
                sp["connected"])
            hist = [e for e in st.get("history", []) if e.get("source") != "camera"]
            if hist:
                e = hist[0]
                self.st_last.set_label(f"Last: {event_text(e, self.cfg['zone']['name'] if self.cfg else '')}, "
                                       f"{when(e.get('time'))} ({RESULT_TEXT.get(e.get('result'), e.get('result'))})")
            else:
                self.st_last.set_label("No alarms yet")
        else:
            dot(self.st_frigate, "Frigate", None)
            dot(self.st_link, "Alarm service not answering", False)
            self.st_speaker.set_label("")
            self.st_last.set_label("")
        det = next(iter((self.stats or {}).get("detectors", {}).values()), None)
        self.st_detector.set_label(f"Detector {det['inference_speed']:.0f} ms" if det else "")
        self.st_detector.add_css_class("dim-label")
        self._render_banner(service_error)

    def _render_banner(self, service_error: str | None) -> None:
        st, text, button, action = self.status, None, None, None
        alarm_cam = (self.cfg["frigate"]["camera"] or self.camera) if self.cfg else None
        zones = self.camera_zones(alarm_cam) if self.cfg else {}
        if st is None:
            text, button, action = "The NotifyMotion service isn't answering: alarms may not ring.", "Start", "start"
        elif st["camera"].get("online") is False:
            text = f"Camera {st['camera']['name']} is offline: {st['camera'].get('error') or 'no frames'}"
        elif not st["speaker"]["connected"]:
            text, button, action = (f"Alarm speaker “{st['speaker']['configured']}” is not connected: alarms play on "
                                    f"{st['speaker']['name']}."), "Settings", "settings"
        elif self.cfg and self.frigate_cfg and self.cfg["zone"]["enabled"] and self.cfg["zone"]["name"] not in zones:
            text, button, action = (f"Frigate has no zone “{self.cfg['zone']['name']}” on camera {alarm_cam}: the zone "
                                    f"can't ring."), "Choose Zone", "settings-detection"
        elif self.cfg and self.frigate_cfg and self.cfg["line"]["enabled"] and \
                not {self.cfg["line"]["zone_a"], self.cfg["line"]["zone_b"]} <= set(zones):
            text, button, action = "The crossing line isn't drawn yet: it can't ring.", "Draw Line", "draw-line"
        elif (st.get("dvr") or {}).get("warning"):
            text, button, action = st["dvr"]["warning"], "DVR Settings", "settings-dvr"
        self._banner_action = action
        if text:
            self.banner.set_title(text)
            self.banner.set_button_label(button)
        self.banner.set_revealed(bool(text) and not self.live.mode)

    def _banner_clicked(self, *_):
        a = self._banner_action
        if a == "start":
            self.app.start_service()
        elif a == "settings":
            self.app.open_settings("alarm")
        elif a == "settings-detection":
            self.app.open_settings("detection")
        elif a == "settings-dvr":
            self.app.open_settings("dvr")
        elif a == "draw-line":
            self.start_drawing("line")

    # MARK: drawing

    def start_drawing(self, kind: str) -> None:
        if not self.cfg or not self.camera:
            self.toast("Still connecting: try again in a moment")
            return
        if not self.watches_camera():
            self.toast(f"Alarms only watch {self.cfg['frigate']['camera']}: switch to it, or change "
                       f"Settings → Camera")
            return
        zones = self.camera_zones()
        if kind == "zone":
            name = self.cfg["zone"]["name"]
            self.zone_name.set_text(name)
            pts = zones.get(name, [])
            self.edit_hint.set_label("Click to add points, drag to move, right-click a point to remove it.")
        else:
            p = self.cfg["line"].get("points") or []
            pts = [(p[0], p[1]), (p[2], p[3])] if len(p) == 4 else []
            self.strip.set_value(self.cfg["line"].get("strip", 0.04))
            self.dir_group.set_active_name(self.cfg["line"]["direction"])
            self.edit_hint.set_label("Click the line's two ends. Walking from A into B is a crossing A → B.")
        self.zone_name.set_visible(kind == "zone")
        self.dir_group.set_visible(kind == "line")
        self.strip_box.set_visible(kind == "line")
        self.live.begin(kind, pts)
        self.edit_bar.set_reveal_child(True)
        self.banner.set_revealed(False)

    def _line_props_changed(self) -> None:
        if self.live.mode == "line":
            self.live.line_strip = self.strip.get_value()
            self.live.direction = self.dir_group.get_active_name() or "both"
            self.live.area.queue_draw()

    def _edit_changed(self) -> None:
        n = len(self.live.edit)
        ok = (self.live.mode == "zone" and n >= 3) or (self.live.mode == "line" and n == 2)
        self.save_btn.set_sensitive(ok)

    def cancel_drawing(self) -> None:
        self.live.end()
        self.edit_bar.set_reveal_child(False)
        self._apply_overlays()
        self._render_banner(None)

    def save_drawing(self) -> None:
        kind, pts, cam = self.live.mode, list(self.live.edit), self.camera
        if not kind or not self.cfg or not cam:
            return
        cfg = copy.deepcopy(self.cfg)
        if kind == "zone":
            name = self.zone_name.get_text().strip()
            if not name or not all(ch.isalnum() or ch in "_-" for ch in name):
                self.toast("Zone name: letters, digits, _ or - only")
                return
            if name in (cfg["line"]["zone_a"], cfg["line"]["zone_b"]):
                self.toast("That name is used by the crossing line")
                return
            zones = {name: {"coordinates": coords_str(pts), "objects": frigate_objects(cfg["zone"]["objects"])}}
            cfg["zone"]["name"], cfg["zone"]["enabled"] = name, True
        else:
            from .geometry import line_strips
            strip = round(self.strip.get_value(), 3)
            a, b = line_strips(pts[0], pts[1], strip, self.live.aspect)
            objs = frigate_objects(cfg["line"]["objects"])
            zones = {cfg["line"]["zone_a"]: {"coordinates": coords_str(a), "objects": objs},
                     cfg["line"]["zone_b"]: {"coordinates": coords_str(b), "objects": objs}}
            cfg["line"].update(points=[round(v, 4) for p in pts for v in p], strip=strip, enabled=True,
                               direction=self.dir_group.get_active_name() or "both")
        self.save_btn.set_sensitive(False)

        def write():
            """Frigate first (it checks the zone), then NotifyMotion; if that fails, put Frigate's zones back."""
            try:
                before = (self.api.frigate_config().get("cameras", {}).get(cam, {}).get("zones") or {})
            except Exception:  # noqa: BLE001 - without it there is just no undo
                before = None
            self.api.set_zones(cam, zones)
            try:
                return self.api.save_config(cfg)
            except Exception as e:
                undo = {n: _zone_value(before[n]) for n in zones if n in (before or {})}
                if before is not None and not undo:     # new zone names: unused until saved here
                    raise ApiError(f"{e}. Frigate has the new {kind}, unused until it's saved here") from e
                try:
                    if before is None:
                        raise ApiError("Frigate's old zones weren't read")
                    self.api.set_zones(cam, undo)
                except Exception as e2:  # noqa: BLE001
                    raise ApiError(f"{e}. Frigate keeps the new {kind} ({e2}): save again to match them") from e
                raise ApiError(f"{e}. Frigate's zones were put back") from e

        def done(r):
            self.live.end()
            self.edit_bar.set_reveal_child(False)
            self.toast(("Zone" if kind == "zone" else "Line") + " saved to Frigate")
            self.app.config_changed()
            self.reload_frigate()

        def error(e):
            self.save_btn.set_sensitive(True)
            self.toast(f"Could not save: {e}", 8)
        run_async(write, done=done, error=error)

    def _key(self, c, keyval, keycode, state):
        if not self.live.mode:
            return False
        if keyval == Gdk.KEY_Escape:
            self.cancel_drawing()
            return True
        if keyval == Gdk.KEY_BackSpace or (keyval == Gdk.KEY_z and state & Gdk.ModifierType.CONTROL_MASK):
            self.live.undo_last()
            return True
        if keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter) and self.save_btn.get_sensitive() \
                and not self.zone_name.has_focus():
            self.save_drawing()
            return True
        return False
