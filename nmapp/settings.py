# SPDX-License-Identifier: GPL-3.0-or-later
"""Settings: General, Camera, Detection, Alarm, DVR, Phone. Edits a copy of the service's config; each tab's
Save button sends that tab's changes to the service (which applies them at once, or restarts itself for MQTT /
control-page changes)."""
from __future__ import annotations

import copy
import socket
import subprocess
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, GLib, Gtk  # noqa: E402

from notifymotion.audio import NAMES  # noqa: E402
from notifymotion.config import SOUNDS  # noqa: E402

from .client import run_async  # noqa: E402

AUTOSTART = Path(GLib.get_user_config_dir()) / "autostart"
TRAY_DESKTOP = AUTOSTART / "notifymotion-tray.desktop"
APP_DESKTOP = AUTOSTART / "notifymotion-app.desktop"
MODES = [("once", "Play once"), ("twice", "Play twice"), ("loop", "Loop until Stop")]
DIRECTIONS = [("both", "Both ways"), ("a_to_b", "A → B"), ("b_to_a", "B → A")]
OUTPUT_TICKS = [("laptop", "Laptop"), ("usb", "UGREEN USB"), ("dvr", "DVR Beep")]
ZONE_RULES = [("feet", "Feet inside"), ("legs", "Legs inside"), ("any", "Any overlap")]
PAGES = [("general", "General", "notifymotion-general-symbolic"), ("camera", "Camera", "notifymotion-camera-symbolic"),
         ("detection", "Detection", "notifymotion-detection-symbolic"), ("alarm", "Alarm", "notifymotion-siren-symbolic"),
         ("dvr", "DVR", "notifymotion-dvr-symbolic"),
         ("web", "Phone", "notifymotion-phone-symbolic")]


def lan_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))     # no packet is sent; picks the outgoing interface
            return s.getsockname()[0]
    except OSError:
        return "this-laptop"


def autostart_file(path: Path, exec_line: str, name: str) -> str:
    return (f"[Desktop Entry]\nType=Application\nName={name}\nExec={exec_line}\nIcon=com.doomlord.NotifyMotion\n"
            "X-GNOME-Autostart-enabled=true\nNoDisplay=false\n")


class SettingsWindow(Adw.Window):
    def __init__(self, app):
        super().__init__(title="NotifyMotion Settings", default_width=1180, default_height=820)
        self.app, self.api = app, app.api
        self.saved: dict | None = None
        self.cfg: dict | None = None
        self.speakers: dict = {"sinks": []}
        self.frigate_cfg: dict | None = None
        self._loading = False
        self._building: str | None = None              # the page being built: _get records its paths
        self.page_paths: dict[str, list[tuple]] = {}   # page -> the config paths its rows edit
        self.save_btns: dict[str, Gtk.Button] = {}

        header = Adw.HeaderBar()
        self.stack = Adw.ViewStack(vexpand=True)
        header.set_title_widget(Adw.ViewSwitcher(stack=self.stack, policy=Adw.ViewSwitcherPolicy.WIDE))
        self.revert_btn = Gtk.Button(label="Revert", sensitive=False)
        self.revert_btn.connect("clicked", lambda *_: self.revert())
        header.pack_start(self.revert_btn)
        self.toasts = Adw.ToastOverlay(child=self.stack)
        tv = Adw.ToolbarView()
        tv.add_top_bar(header)
        tv.set_content(self.toasts)
        self.set_content(tv)
        self.pages: dict[str, Adw.PreferencesPage] = {}
        for name, title, icon in PAGES:
            page = Adw.PreferencesPage()
            self.pages[name] = page
            self.stack.add_titled_with_icon(page, name, title, icon)
        self._want_page = "general"

        keys = Gtk.ShortcutController()
        keys.add_shortcut(Gtk.Shortcut.new(Gtk.ShortcutTrigger.parse_string("<Control>s"),
                                           Gtk.CallbackAction.new(lambda *_: (self._save_shortcut(), True)[1])))
        keys.add_shortcut(Gtk.Shortcut.new(Gtk.ShortcutTrigger.parse_string("Escape"),
                                           Gtk.CallbackAction.new(lambda *_: (self.close(), True)[1])))
        self.add_controller(keys)
        self.connect("close-request", self._closing)
        self.reload()

    # MARK: data

    def reload(self) -> None:
        def load():
            cfg = self.api.config()
            try:
                spk = self.api.speakers()
            except Exception:  # noqa: BLE001
                spk = {"sinks": []}
            try:
                fc = self.api.frigate_config()
            except Exception:  # noqa: BLE001
                fc = None
            return cfg, spk, fc

        def done(r):
            self.saved, self.speakers, self.frigate_cfg = r
            self.cfg = copy.deepcopy(self.saved)
            self.build()

        def error(e):
            self.toast(f"The NotifyMotion service isn't answering: {e}")
        run_async(load, done=done, error=error)

    def toast(self, text: str, timeout: int = 4) -> None:
        self.toasts.add_toast(Adw.Toast(title=text, timeout=timeout, use_markup=False))

    def show_page(self, name: str) -> None:
        self._want_page = name if name in self.pages else "general"
        self.stack.set_visible_child_name(self._want_page)

    @staticmethod
    def _at(d, path):
        for k in path:
            d = d[k]
        return d

    def _page_dirty(self, name: str) -> bool:
        if not self.cfg or not self.saved:
            return False
        for path in self.page_paths.get(name, []):
            try:
                if self._at(self.cfg, path) != self._at(self.saved, path):
                    return True
            except (KeyError, TypeError):
                return True
        return False

    def _dirty(self) -> None:
        if self._loading:
            return
        self.revert_btn.set_sensitive(self.cfg != self.saved)
        for name, btn in self.save_btns.items():
            dirty = self._page_dirty(name)
            btn.set_sensitive(dirty)
            self.stack.get_page(self.pages[name]).set_needs_attention(dirty)   # a dot on tabs with unsaved changes

    def revert(self) -> None:
        self.cfg = copy.deepcopy(self.saved)
        self.build()

    def _save_shortcut(self) -> None:
        """Ctrl+S: the visible tab's changes; on a tab without any (always so on General), every tab's."""
        page = self.stack.get_visible_child_name()
        self.save(page if self._page_dirty(page) else None)

    def save(self, page: str | None = None, close_after: bool = False) -> None:
        """Save one tab's changes (page), or all of them (page None); with close_after, close the window once they
        are saved (not when that fails). Unsaved changes on the other tabs stay unsaved."""
        if not self.cfg or self.cfg == self.saved or (page and not self._page_dirty(page)):
            if close_after:
                self.close()
            return
        if page is None:
            cfg = copy.deepcopy(self.cfg)
        else:
            cfg = copy.deepcopy(self.saved)
            for path in self.page_paths.get(page, []):
                parent = self._at(cfg, path[:-1])
                parent[path[-1]] = copy.deepcopy(self._at(self.cfg, path))
        for btn in self.save_btns.values():
            btn.set_sensitive(False)

        def done(r):
            self.saved = cfg
            self._dirty()
            msg = "Saved"
            if r.get("warnings"):
                msg += ". Not used: " + "; ".join(r["warnings"])
            if r.get("restart"):
                msg += ". The service is restarting…"
            if close_after:
                self.app.toast(msg)         # the main window's toast: this one is closing
                self.close()
            else:
                self.toast(msg, 8 if r.get("warnings") else 4)
            if r.get("restart"):
                self.app.after_restart(r.get("started"))
            else:
                self.app.config_changed()

        def error(e):
            self._dirty()
            self.toast(f"Not saved: {e}", 8)
        run_async(self.api.save_config, cfg, done=done, error=error)

    def _closing(self, *_):
        if self.cfg is None or self.cfg == self.saved:
            return False
        d = Adw.AlertDialog(heading="Save the changes?", body="Your settings changes haven't been saved.")
        d.add_response("discard", "Discard")
        d.add_response("cancel", "Cancel")
        d.add_response("save", "Save")
        d.set_response_appearance("discard", Adw.ResponseAppearance.DESTRUCTIVE)
        d.set_response_appearance("save", Adw.ResponseAppearance.SUGGESTED)
        d.set_default_response("save")

        def answered(dlg, resp):
            if resp == "discard":
                self.saved = self.cfg
                self.close()
            elif resp == "save":
                self.save(None, close_after=True)
        d.connect("response", answered)
        d.present(self)
        return True

    # MARK: row helpers (bound to a path in self.cfg)

    def _get(self, path):
        if self._building and tuple(path) not in self.page_paths[self._building]:
            self.page_paths[self._building].append(tuple(path))
        d = self.cfg
        for k in path:
            d = d[k]
        return d

    def _set(self, path, value) -> None:
        d = self.cfg
        for k in path[:-1]:
            d = d[k]
        d[path[-1]] = value
        self._dirty()

    def switch(self, grp, title, path, subtitle=None):
        r = Adw.SwitchRow(title=title, subtitle=subtitle or "", active=bool(self._get(path)))
        r.connect("notify::active", lambda w, _p: self._set(path, w.get_active()))
        grp.add(r)
        return r

    def spin(self, grp, title, path, lo, hi, step, digits=0, subtitle=None, scale=1.0, as_int=False):
        r = Adw.SpinRow.new_with_range(lo, hi, step)
        r.set_title(title)
        r.set_subtitle(subtitle or "")
        r.set_digits(digits)
        r.set_value(self._get(path) * scale)

        def changed(w, _p):
            v = w.get_value() / scale
            self._set(path, int(round(v)) if as_int else round(v, 4))
        r.connect("notify::value", changed)
        grp.add(r)
        return r

    def combo(self, grp, title, path, options, subtitle=None):
        cur = self._get(path)
        opts = list(options)
        if cur not in [v for v, _ in opts]:
            opts.append((cur, f"{cur} (not found)"))
        model = Gtk.StringList.new([label for _, label in opts])
        r = Adw.ComboRow(title=title, subtitle=subtitle or "", model=model,
                         selected=[v for v, _ in opts].index(cur))
        r.connect("notify::selected", lambda w, _p: self._set(path, opts[w.get_selected()][0]))
        grp.add(r)
        return r

    def entry(self, grp, title, path, password=False):
        r = (Adw.PasswordEntryRow if password else Adw.EntryRow)(title=title)
        r.set_text(str(self._get(path)))
        r.connect("changed", lambda w: self._set(path, w.get_text().strip()))
        grp.add(r)
        return r

    def volume(self, grp, title, path):
        r = Adw.ActionRow(title=title)
        s = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 100, 1)
        s.set_value(self._get(path) * 100)
        s.set_size_request(220, -1)
        s.set_valign(Gtk.Align.CENTER)
        s.set_draw_value(True)
        s.set_value_pos(Gtk.PositionType.LEFT)
        s.connect("value-changed", lambda w: self._set(path, round(w.get_value() / 100, 2)))
        r.add_suffix(s)
        grp.add(r)
        return r

    def objects(self, grp, path):
        for label, title in (("person", "People"), ("vehicle", "Vehicles (car, motorcycle, bus, truck)")):
            r = Adw.SwitchRow(title=title, active=label in self._get(path))

            def toggled(w, _p, label=label):
                objs = [o for o in self._get(path) if o != label]
                if w.get_active():
                    objs.append(label)
                if not objs:
                    self.toast("Keep at least one: people or vehicles")
                    w.set_active(True)
                    return
                self._set(path, sorted(objs, key=lambda o: o != "person"))
            r.connect("notify::active", toggled)
            grp.add(r)

    def button_row(self, grp, title, callback, icon="document-edit-symbolic"):
        r = Adw.ButtonRow(title=title, start_icon_name=icon)
        r.connect("activated", lambda *_: callback())
        grp.add(r)

    def speaker_options(self, default_label: str):
        opts = [("", default_label)]
        for s in self.speakers.get("sinks", []):
            opts.append((s["name"], s["description"] or s["name"]))
        return opts

    def sink_combo(self, grp, title, path, default_label, resolved_key):
        """A sound-card choice; a setting that is part of a name (like "usb") shows what it matches now."""
        spk = self.speakers
        cur = self._get(path)
        opts = self.speaker_options(default_label)
        if cur and cur not in [v for v, _ in opts]:
            match = next((x["description"] for x in spk.get("sinks", []) if x["name"] == spk.get(resolved_key)), None)
            opts.append((cur, f"Name containing “{cur}”" + (f": {match}" if match else ": not connected")))
        return self.combo(grp, title, path, opts)

    def test_output(self, grp, output):
        b = Gtk.Button(label="Test", valign=Gtk.Align.CENTER, css_classes=["flat"])
        if output == "dvr":
            b.connect("clicked", lambda *_: run_async(self.api.dvr_test,
                                                      done=lambda _r: self.toast("Test alarm sent to the DVR"),
                                                      error=lambda e: self.toast(f"Not sent: {e}", 6)))
        else:
            b.connect("clicked", lambda *_: run_async(self.api.test, None, "bell-ding", 0.8, [output],
                                                      error=lambda e: self.toast(f"Could not play: {e}")))
        grp.set_header_suffix(b)

    def output_ticks(self, grp, path):
        """Rings on: [ ] Laptop [ ] UGREEN USB [ ] DVR Beep, for the alarm whose outputs are at `path`."""
        row = Adw.ActionRow(title="Rings on")
        chosen = set(self._get(path))

        def note():
            row.set_subtitle("" if self._get(path) else "Nothing ticked: the alarm is only logged")
        for key, label in OUTPUT_TICKS:
            c = Gtk.CheckButton(label=label, active=key in chosen, valign=Gtk.Align.CENTER)

            def toggled(w, key=key):
                on = set(self._get(path)) - {key} | ({key} if w.get_active() else set())
                self._set(path, [k for k, _ in OUTPUT_TICKS if k in on])
                note()
            c.connect("toggled", toggled)
            row.add_suffix(c)
        note()
        grp.add(row)
        return row

    # MARK: pages

    def build(self) -> None:
        if not self.cfg:
            return
        self._loading = True
        visible = self.stack.get_visible_child_name() or self._want_page
        self.save_btns.clear()
        for name, page in self.pages.items():
            fresh = Adw.PreferencesPage()
            self._building, self.page_paths[name] = name, []
            getattr(self, f"_page_{name}")(fresh)
            self._building = None
            self._add_save_button(fresh, name)
            self.stack.remove(page)
            title, icon = next((t, i) for n, t, i in PAGES if n == name)
            self.stack.add_titled_with_icon(fresh, name, title, icon)
            self.pages[name] = fresh
        self.stack.set_visible_child_name(visible)
        self._loading = False
        self._dirty()

    def _add_save_button(self, page: Adw.PreferencesPage, name: str) -> None:
        """The tab's own Save button, below its settings."""
        title = next(t for n, t, _ in PAGES if n == name)
        btn = Gtk.Button(label=f"Save {title} Settings", sensitive=False, halign=Gtk.Align.END,
                         css_classes=["suggested-action", "pill"], tooltip_text="Save this tab (Ctrl+S)")
        btn.connect("clicked", lambda *_: self.save(name))
        g = Adw.PreferencesGroup()
        g.add(btn)
        page.add(g)
        self.save_btns[name] = btn

    def _cameras(self) -> list[str]:
        return list((self.frigate_cfg or {}).get("cameras", {}))

    def _zones(self) -> list[str]:
        cams = (self.frigate_cfg or {}).get("cameras", {})
        cam = self.cfg["frigate"]["camera"]
        names: list[str] = []
        for n, c in cams.items():
            if not cam or n == cam:
                names += [z for z in (c.get("zones") or {}) if z not in names]
        return names

    def _page_general(self, page):
        g = Adw.PreferencesGroup(title="Alarm service",
                                 description="Rings the alarms in the background, also with this window closed and "
                                             "when nobody is logged in.")
        page.add(g)
        st = self.app.status
        row = Adw.ActionRow(title="NotifyMotion service",
                            subtitle=f"Running, version {st['version']}" if st else "Not answering")
        b = Gtk.Button(label="Restart", valign=Gtk.Align.CENTER)
        b.connect("clicked", lambda *_: (subprocess.Popen(["systemctl", "--user", "restart", "notifymotion"]),
                                         self.toast("Restarting the service…")))
        row.add_suffix(b)
        g.add(row)
        logs = Adw.ActionRow(title="Logs", subtitle="journalctl --user -u notifymotion -f", subtitle_selectable=True)
        g.add(logs)

        d = Adw.PreferencesGroup(title="Desktop")
        page.add(d)
        tray = Adw.SwitchRow(title="Tray icon", subtitle="A camera in the panel: arm, mute, stop the sound, open "
                                                         "this app. Starts at login.", active=TRAY_DESKTOP.exists())
        tray.connect("notify::active", lambda w, _p: self._set_tray(w.get_active()))
        d.add(tray)
        login = Adw.SwitchRow(title="Open NotifyMotion at login", active=APP_DESKTOP.exists())
        login.connect("notify::active", lambda w, _p: self._set_app_login(w.get_active()))
        d.add(login)

    def _set_tray(self, on: bool) -> None:
        exe = Path.home() / ".local/bin/notifymotion-tray"
        if on:
            AUTOSTART.mkdir(parents=True, exist_ok=True)
            TRAY_DESKTOP.write_text(autostart_file(TRAY_DESKTOP, str(exe), "NotifyMotion tray icon"))
            subprocess.Popen([str(exe)], start_new_session=True) if exe.exists() else None
        else:
            TRAY_DESKTOP.unlink(missing_ok=True)
            subprocess.run(["pkill", "-f", "python3 -m nmapp.tray"], check=False)

    def _set_app_login(self, on: bool) -> None:
        if on:
            AUTOSTART.mkdir(parents=True, exist_ok=True)
            APP_DESKTOP.write_text(autostart_file(APP_DESKTOP, str(Path.home() / ".local/bin/notifymotion-app"),
                                                  "NotifyMotion"))
        else:
            APP_DESKTOP.unlink(missing_ok=True)

    def _page_camera(self, page):
        g = Adw.PreferencesGroup(title="Camera", description="The Frigate camera whose zone and line ring the alarm.")
        page.add(g)
        self.combo(g, "Alarm camera", ["frigate", "camera"],
                   [("", "All cameras")] + [(c, c) for c in self._cameras()])
        f = Adw.PreferencesGroup(title="Frigate")
        page.add(f)
        self.entry(f, "Frigate API (local)", ["frigate", "api_url"])
        self.entry(f, "Frigate web page (empty = https://this-laptop:8971)", ["frigate", "ui_url"])
        self.entry(f, "MQTT broker", ["frigate", "mqtt_host"])
        self.spin(f, "MQTT port", ["frigate", "mqtt_port"], 1, 65535, 1, as_int=True)
        h = Adw.PreferencesGroup(title="Camera offline",
                                 description="When Frigate gets no frames for this long, a warning tone plays.")
        page.add(h)
        self.spin(h, "Offline after", ["health", "offline_after_seconds"], 15, 3600, 5, subtitle="seconds")
        self.switch(h, "Warn also when disarmed", ["health", "offline_alarm_when_disarmed"])
        self._sound_rows(h, ["health", "offline_sound"])

    def _page_detection(self, page):
        line = self.cfg["line"]
        zone_opts = [(z, z) for z in self._zones() if z not in (line["zone_a"], line["zone_b"])]
        z = Adw.PreferencesGroup(title="Zone", description="Rings when a person (or vehicle) walks into this Frigate "
                                                           "zone: once per person, then a cooldown.")
        page.add(z)
        self.switch(z, "Zone alarm", ["zone", "enabled"])
        self.combo(z, "Frigate zone", ["zone", "name"], zone_opts)
        self.combo(z, "Rings when", ["zone", "rule"], ZONE_RULES,
                   subtitle="Feet: the bottom middle of the box is inside (Frigate's test). Legs: the lower 40 % "
                            "of the box touches the zone. Any: any part of the box touches it.")
        self.objects(z, ["zone", "objects"])
        self.spin(z, "Minimum score", ["zone", "min_score"], 0, 100, 5, subtitle="% (0 = Frigate's own threshold)",
                  scale=100)
        self.spin(z, "Cooldown", ["zone", "cooldown_seconds"], 0, 3600, 5, subtitle="seconds")
        self.spin(z, "Re-arm when empty for", ["zone", "rearm_after_empty_seconds"], 0, 600, 1,
                  subtitle="seconds: ends the cooldown early (0 = off)")
        self.button_row(z, "Draw the Zone on the Live Picture…", lambda: (self.app.draw("zone"), self.close()),
                        icon="notifymotion-zone-symbolic")

        ln = Adw.PreferencesGroup(title="Crossing line",
                                  description="Two thin Frigate zones side by side; walking from A into B is A → B.")
        page.add(ln)
        self.switch(ln, "Line alarm", ["line", "enabled"])
        self.combo(ln, "Direction", ["line", "direction"], DIRECTIONS)
        self.objects(ln, ["line", "objects"])
        self.spin(ln, "Minimum score", ["line", "min_score"], 0, 100, 5, subtitle="%", scale=100)
        self.spin(ln, "Cooldown", ["line", "cooldown_seconds"], 0, 3600, 5, subtitle="seconds")
        self.entry(ln, "Frigate zone for side A", ["line", "zone_a"])
        self.entry(ln, "Frigate zone for side B", ["line", "zone_b"])
        self.button_row(ln, "Draw the Line on the Live Picture…", lambda: (self.app.draw("line"), self.close()),
                        icon="notifymotion-line-symbolic")

    def _sound_rows(self, grp, path):
        sound = Adw.ComboRow(title="Sound", model=Gtk.StringList.new([NAMES[s] for s in SOUNDS]),
                             selected=list(SOUNDS).index(self._get(path + ["sound"])))
        sound.connect("notify::selected", lambda w, _p: self._set(path + ["sound"], SOUNDS[w.get_selected()]))
        test = Gtk.Button(icon_name="media-playback-start-symbolic", valign=Gtk.Align.CENTER,
                          tooltip_text="Play it now on its ticked speakers", css_classes=["flat"])

        def play(*_):
            s = self._get(path)
            speakers = [o for o in s["outputs"] if o != "dvr"]
            if not speakers:
                self.toast("Tick Laptop or UGREEN USB to hear it")
                return
            run_async(self.api.test, None, s["sound"], s["volume"], speakers,
                      error=lambda e: self.toast(f"Could not play: {e}"))
        test.connect("clicked", play)
        sound.add_suffix(test)
        grp.add(sound)
        self.volume(grp, "Volume", path + ["volume"])
        self.combo(grp, "Play", path + ["mode"], MODES)
        self.output_ticks(grp, path + ["outputs"])

    def _page_alarm(self, page):
        # the three outputs: what each is and its settings; each alarm below ticks which of them it rings on
        usb = Adw.PreferencesGroup(title="Output 1 · UGREEN USB", description=self._output_state("usb"))
        page.add(usb)
        self.test_output(usb, "usb")
        self.sink_combo(usb, "Sound card", ["audio", "speaker"], "System default output", "resolved")
        self.spin(usb, "Volume", ["audio", "sink_volume"], 0, 150, 5,
                  subtitle="% set before every alarm (0 = leave it alone)", as_int=True)
        self.switch(usb, "If it is unplugged, ring on the laptop instead", ["audio", "usb_fallback"],
                    subtitle="Otherwise its alarms are silent while it is unplugged")

        lap = Adw.PreferencesGroup(title="Output 2 · Laptop Speakers", description=self._output_state("laptop"))
        page.add(lap)
        self.test_output(lap, "laptop")
        self.sink_combo(lap, "Sound card", ["audio", "laptop_speaker"], "System default output", "laptop")
        self.spin(lap, "Volume during an alarm", ["audio", "laptop_volume"], 0, 150, 5,
                  subtitle="%, unmuted, then put back as it was (0 = leave the volume alone)", as_int=True)

        d = (self.app.status or {}).get("dvr") or {}
        if not (self.cfg.get("dvr") or {}).get("enabled"):
            text = "Off: turn on the DVR channel on the DVR tab"
        elif d.get("running"):
            n = d.get("subscribers", 0)
            text = f"{n} DVR subscribed" if n else "Running; no DVR has subscribed yet"
        else:
            text = "Set up on the DVR tab"
        dvr = Adw.PreferencesGroup(title="Output 3 · DVR Beep", description=text)
        page.add(dvr)
        self.test_output(dvr, "dvr")

        for key, title in (("zone", "Zone alarm"), ("line", "Line alarm")):
            g = Adw.PreferencesGroup(title=title)
            page.add(g)
            self._sound_rows(g, [key, "sound"])
        s = Adw.PreferencesGroup(title="Playing")
        page.add(s)
        self.spin(s, "Silent lead-in", ["audio", "lead_in_ms"], 0, 3000, 50,
                  subtitle="ms, so a sleeping USB card doesn't cut off the start", as_int=True)
        self.switch(s, "One alarm at a time", ["audio", "one_alarm_at_a_time"])
        self.spin(s, "Loop stops after", ["audio", "loop_max_seconds"], 5, 3600, 5, subtitle="seconds (safety limit)")

    def _output_state(self, output: str) -> str:
        st = ((self.app.status or {}).get("outputs") or {}).get(output)
        if not st:
            return ""
        if output == "usb" and not st["connected"]:
            return f"Unplugged: its alarms ring on {st['name']}"
        return st["name"]

    def _page_dvr(self, page):
        d = self.cfg.get("dvr")
        if d is None:
            g = Adw.PreferencesGroup(title="DVR channel",
                                     description="The alarm service is older than this app: run install.sh again.")
            page.add(g)
            return
        ip = lan_ip()
        g = Adw.PreferencesGroup(title="DVR channel",
                                 description="Your DVR adds this laptop as an ONVIF IP camera. Its Motion alarm "
                                             "(the DVR's beep, popup, recording) follows NotifyMotion's alarms.")
        page.add(g)
        self.switch(g, "DVR channel", ["dvr", "enabled"],
                    subtitle="A password is made for you when you turn it on and save")
        addr = Adw.ActionRow(title="Camera address for the DVR", subtitle=f"{ip}   ·   port {d['port']}   ·   ONVIF",
                             subtitle_selectable=True)
        copy_b = Gtk.Button(icon_name="edit-copy-symbolic", valign=Gtk.Align.CENTER, css_classes=["flat"],
                            tooltip_text="Copy the IP address")
        copy_b.connect("clicked", lambda *_: (self.get_clipboard().set_content(Gdk.ContentProvider.new_for_value(ip)),
                                               self.toast("IP address copied")))
        addr.add_suffix(copy_b)
        g.add(addr)
        self.spin(g, "Port (the DVR's “management port”)", ["dvr", "port"], 1024, 65535, 1, as_int=True)
        self.entry(g, "User name", ["dvr", "username"])
        self.entry(g, "Password", ["dvr", "password"], password=True)

        s = Adw.PreferencesGroup(title="DVR Beep",
                                 description="The alarms with DVR Beep ticked (Alarm tab, and Camera offline on the "
                                             "Camera tab) raise the DVR's alarm. Mute and Stop end it.")
        page.add(s)
        self.switch(s, "Also when NotifyMotion is disarmed", ["dvr", "when_disarmed"],
                    subtitle="The DVR's own arming schedule then decides whether it beeps")

        st = Adw.PreferencesGroup(title="Now")
        page.add(st)
        state = Adw.ActionRow(title="DVR channel", subtitle="…")
        test = Gtk.Button(label="Send Test Alarm", valign=Gtk.Align.CENTER, sensitive=False)
        state.add_suffix(test)
        st.add(state)
        self.switch(st, "Draw the zone and the line on the DVR's picture", ["dvr", "overlay"],
                    subtitle="Frigate draws the boxes around people and vehicles; the shapes blink on an alarm")
        self.switch(st, "Restart the picture if it freezes", ["dvr", "watchdog"],
                    subtitle="Checks the picture every 30 s while a DVR watches; restarts Frigate's stream if stuck")
        pic = Adw.ActionRow(title="Picture sent to the DVR",
                            subtitle=f"rtsp://{ip}:{d['relay_port'] if d.get('relay', True) else d['rtsp_port']}/{d['stream']}",
                            subtitle_selectable=True)
        st.add(pic)

        def show(r):
            v = (r or {}).get("dvr") or {}
            if not v.get("enabled"):
                text = "Off"
            elif not v.get("running"):
                text = f"Not running: {v.get('error') or 'save to start it'}"
            else:
                n = v.get("subscribers", 0)
                text = (f"{n} DVR subscription{'s' if n != 1 else ''} to the alarm" if n else
                        "Running; no DVR has subscribed to its alarm yet")
                if v.get("alarm"):
                    text += " · alarm ON"
                if v.get("problems"):
                    text += " · " + "; ".join(v["problems"])
            state.set_subtitle(text)
            test.set_sensitive(bool(v.get("running")))

        def tested(_r):
            self.toast("Test alarm sent: the DVR should beep now (if its Motion action is set)")
            GLib.timeout_add(1500, lambda: (run_async(self.api.status, done=show), False)[1])
        test.connect("clicked", lambda *_: run_async(self.api.dvr_test, done=tested,
                                                       error=lambda e: self.toast(f"Not sent: {e}", 6)))
        run_async(self.api.status, done=show, error=lambda e: state.set_subtitle(f"Service not answering: {e}"))

        h = Adw.PreferencesGroup(title="On a Hikvision DVR",
                                 description=f"1. Camera → IP Camera → Custom Add: Protocol ONVIF, IP address {ip}, "
                                             f"Management Port {d['port']}, the user name and password above, "
                                             "Transfer Protocol TCP.\n"
                                             "2. Event → Basic Event → Motion: pick the new channel, enable it, "
                                             "and under Linkage Action tick Audible Warning (and whatever else "
                                             "you want). Arming schedule: all day.\n"
                                             "3. Press Send Test Alarm above: the DVR beeps.\n"
                                             "Hikvision takes line crossing / intrusion only from its own cameras, "
                                             "so NotifyMotion's alarms arrive as Motion. Keep this laptop's "
                                             "address fixed (a reservation in your router).")
        page.add(h)

    def _page_web(self, page):
        g = Adw.PreferencesGroup(title="Control page",
                                 description="For a phone on the home Wi-Fi: arm, mute, stop the sound, see alarms. "
                                             "This app uses it too, so keep it on.")
        page.add(g)
        url = f"http://{lan_ip()}:{self.cfg['web']['port']}"
        addr = Adw.ActionRow(title="Address", subtitle=url, subtitle_selectable=True)
        copy_b = Gtk.Button(icon_name="edit-copy-symbolic", valign=Gtk.Align.CENTER, css_classes=["flat"],
                            tooltip_text="Copy")
        copy_b.connect("clicked", lambda *_: (self.get_clipboard().set_content(Gdk.ContentProvider.new_for_value(url)),
                                               self.toast("Address copied")))
        addr.add_suffix(copy_b)
        g.add(addr)
        self.switch(g, "Control page", ["web", "enabled"],
                    subtitle="Off also cuts this app and the tray icon off from the service")
        self.spin(g, "Port", ["web", "port"], 1024, 65535, 1, as_int=True)
        self.entry(g, "User name", ["web", "username"])
        self.entry(g, "Password", ["web", "password"], password=True)
