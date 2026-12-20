# SPDX-License-Identifier: GPL-3.0-or-later
"""The alarm library: every alarm the service saw (rang or silent), with Frigate's pictures, filtered by day,
zone / camera, people / vehicles and result; a large view with ← / → and a link to the event in Frigate.
An alarm can be deleted from the large view, or the whole Library cleared (Frigate keeps its own events)."""
from __future__ import annotations

import urllib.parse
from datetime import date, datetime, timedelta

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, GLib, Gtk, Pango  # noqa: E402

from .client import run_async  # noqa: E402
from .window import RESULT_TEXT, event_text  # noqa: E402

PAGE = 120
WHAT = [("all", "Zone alarms"), ("camera", "Camera offline")]
WHO = [("all", "People and vehicles"), ("person", "People"), ("vehicle", "Vehicles")]
RESULT = [("all", "Rang or silent"), ("played", "Rang"), ("silent", "Silent")]


def _day(e: dict) -> date | None:
    try:
        return datetime.fromisoformat(e["time"]).date()
    except (KeyError, TypeError, ValueError):
        return None


def day_label(d: date) -> str:
    today = date.today()
    if d == today:
        return "Today"
    if d == today - timedelta(days=1):
        return "Yesterday"
    return d.strftime("%a %d %b")


class LibraryWindow(Adw.Window):
    def __init__(self, app):
        super().__init__(title="Alarm Library", default_width=1040, default_height=760)
        self.app, self.api = app, app.api
        self.all: list[dict] = []
        self.shown: list[dict] = []
        self.limit = PAGE
        self.thumbs: dict[str, Gdk.Texture | None] = {}
        self.zone_name = ""
        self.detail_index = 0

        self.nav = Adw.NavigationView()
        self.toasts = Adw.ToastOverlay(child=self.nav)
        self.set_content(self.toasts)

        # grid page
        header = Adw.HeaderBar()
        refresh = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="Refresh (F5)")
        refresh.connect("clicked", lambda *_: self.reload())
        header.pack_start(refresh)
        self.clear_b = Gtk.Button(icon_name="user-trash-symbolic", tooltip_text="Clear Library…", sensitive=False)
        self.clear_b.connect("clicked", lambda *_: self._ask_clear())
        header.pack_end(self.clear_b)
        self.count = Gtk.Label(css_classes=["dim-label"])
        header.pack_end(self.count)

        filters = Gtk.Box(spacing=8, margin_start=12, margin_end=12, margin_top=6, margin_bottom=6)
        self.day_dd = Gtk.DropDown(model=Gtk.StringList.new(["All days"]))
        self.days: list[date | None] = [None]
        self._quiet = False                  # True while the day list is rebuilt: filter once, afterwards
        self.what_dd = Gtk.DropDown(model=Gtk.StringList.new([t for _, t in WHAT]))
        self.who_dd = Gtk.DropDown(model=Gtk.StringList.new([t for _, t in WHO]))
        self.res_dd = Gtk.DropDown(model=Gtk.StringList.new([t for _, t in RESULT]))
        for dd in (self.day_dd, self.what_dd, self.who_dd, self.res_dd):
            dd.connect("notify::selected", lambda *_: self._quiet or self.apply_filter())
            filters.append(dd)

        self.flow = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, homogeneous=True, min_children_per_line=2,
                                max_children_per_line=8, row_spacing=12, column_spacing=12, margin_start=14,
                                margin_end=14, margin_top=10, margin_bottom=14, valign=Gtk.Align.START)
        self.more = Gtk.Button(label="Show more", halign=Gtk.Align.CENTER, margin_bottom=16, visible=False,
                               css_classes=["pill"])
        self.more.connect("clicked", lambda *_: self._show_more())
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.append(self.flow)
        box.append(self.more)
        scroll = Gtk.ScrolledWindow(child=box, vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER)
        self.empty = Adw.StatusPage(icon_name="notifymotion-gallery-symbolic", title="No alarms yet",
                                    description="Alarms appear here when someone walks into the zone, also while "
                                                "disarmed or muted.")
        self.body = Gtk.Stack()
        self.body.add_named(scroll, "grid")
        self.body.add_named(self.empty, "empty")
        tv = Adw.ToolbarView()
        tv.add_top_bar(header)
        tv.add_top_bar(filters)
        tv.set_content(self.body)
        self.nav.add(Adw.NavigationPage(child=tv, title="Alarm Library", tag="grid"))

        # detail page
        dh = Adw.HeaderBar()
        self.prev_b = Gtk.Button(icon_name="go-previous-symbolic", tooltip_text="Newer (←)")
        self.prev_b.connect("clicked", lambda *_: self.step(-1))
        self.next_b = Gtk.Button(icon_name="go-next-symbolic", tooltip_text="Older (→)")
        self.next_b.connect("clicked", lambda *_: self.step(1))
        nav_box = Gtk.Box(css_classes=["linked"])
        nav_box.append(self.prev_b)
        nav_box.append(self.next_b)
        dh.pack_end(nav_box)
        self.delete_b = Gtk.Button(icon_name="user-trash-symbolic", tooltip_text="Delete this alarm (Delete)",
                                   css_classes=["destructive-action"])
        self.delete_b.connect("clicked", lambda *_: self._ask_delete())
        dh.pack_end(self.delete_b)
        self.open_b = Gtk.Button(label="Open in Frigate")
        self.open_b.connect("clicked", lambda *_: self._open_frigate())
        dh.pack_end(self.open_b)
        self.big = Gtk.Picture(content_fit=Gtk.ContentFit.CONTAIN, can_shrink=True, hexpand=True, vexpand=True,
                               css_classes=["big-picture"])
        self.big_msg = Gtk.Label(css_classes=["dim-label"], valign=Gtk.Align.CENTER)
        big_overlay = Gtk.Overlay(child=self.big)
        big_overlay.add_overlay(self.big_msg)
        info = Adw.PreferencesGroup()
        self.rows = {}
        for key, title in (("what", "What"), ("when", "When"), ("score", "Score"), ("result", "Alarm"),
                           ("camera", "Camera")):
            r = Adw.ActionRow(title=title, subtitle="", subtitle_selectable=True)
            r.add_css_class("property")
            info.add(r)
            self.rows[key] = r
        side = Gtk.ScrolledWindow(child=info, hscrollbar_policy=Gtk.PolicyType.NEVER, width_request=300,
                                  margin_start=6, margin_end=12, margin_top=12, margin_bottom=12)
        big_box = Gtk.Box(margin_start=12, margin_top=12, margin_bottom=12)
        big_box.append(big_overlay)
        content = Gtk.Box()
        content.append(big_box)
        content.append(side)
        dtv = Adw.ToolbarView()
        dtv.add_top_bar(dh)
        dtv.set_content(content)
        self.detail = Adw.NavigationPage(child=dtv, title="Alarm", tag="detail")

        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._key)
        self.add_controller(keys)
        self.reload()

    # MARK: data

    def reload(self) -> None:
        def load():
            hist = self.api.history()
            try:
                self.zone_name = self.api.config()["zone"]["name"]
            except Exception:  # noqa: BLE001
                pass
            return hist

        def done(hist):
            self.all = hist
            self.clear_b.set_sensitive(bool(hist))
            days = sorted({d for d in map(_day, hist) if d}, reverse=True)
            cur = self.days[self.day_dd.get_selected()] if self.day_dd.get_selected() < len(self.days) else None
            self.days = [None] + days
            self._quiet = True
            try:
                self.day_dd.set_model(Gtk.StringList.new(["All days"] + [day_label(d) for d in days]))
                self.day_dd.set_selected(self.days.index(cur) if cur in self.days else 0)
            finally:
                self._quiet = False
            self.apply_filter()

        def error(e):
            self.empty.set_title("The service isn't answering")
            self.empty.set_description(str(e))
            self.body.set_visible_child_name("empty")
        run_async(load, done=done, error=error)

    def apply_filter(self) -> None:
        day = self.days[self.day_dd.get_selected()] if self.day_dd.get_selected() < len(self.days) else None
        what = WHAT[self.what_dd.get_selected()][0]
        who = WHO[self.who_dd.get_selected()][0]
        res = RESULT[self.res_dd.get_selected()][0]

        def keep(e):
            src = e.get("source")
            if day and _day(e) != day:
                return False
            if what == "all" and src == "camera" or what != "all" and src != what:
                return False
            if who != "all" and src != "camera" and e.get("kind") != who:
                return False
            if res == "played" and e.get("result") != "played" or res == "silent" and e.get("result") == "played":
                return False
            return True
        self.shown = [e for e in self.all if keep(e)]
        self.limit = PAGE
        self.count.set_label(f"{len(self.shown)} alarm{'s' if len(self.shown) != 1 else ''}")
        if not self.shown:
            if self.all:
                self.empty.set_title("Nothing matches")
                self.empty.set_description("Try other filters.")
            self.body.set_visible_child_name("empty")
        else:
            self.body.set_visible_child_name("grid")
        self._fill()

    def _fill(self) -> None:
        self.flow.remove_all()
        for i, e in enumerate(self.shown[:self.limit]):
            self.flow.append(self._card(i, e))
        self.more.set_visible(len(self.shown) > self.limit)

    def _show_more(self) -> None:
        start = self.limit
        self.limit += PAGE
        for i, e in enumerate(self.shown[start:self.limit], start):
            self.flow.append(self._card(i, e))
        self.more.set_visible(len(self.shown) > self.limit)

    def _card(self, i: int, e: dict) -> Gtk.Widget:
        pic = Gtk.Picture(content_fit=Gtk.ContentFit.COVER, can_shrink=True, css_classes=["thumb"])
        pic.set_size_request(200, 132)
        eid = e.get("event_id")
        if e.get("source") == "camera":
            pic_w: Gtk.Widget = Gtk.Image(icon_name="notifymotion-camera-symbolic", pixel_size=48, css_classes=["thumb"])
            pic_w.set_size_request(200, 132)
        else:
            missing = Gtk.Image(icon_name="notifymotion-picture-unavailable-symbolic", pixel_size=48, visible=False,
                                halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER, css_classes=["dim-label"],
                                tooltip_text="Frigate no longer has this picture")
            pic_w = Gtk.Overlay(child=pic)
            pic_w.add_overlay(missing)
            self._thumb(eid, pic, missing)
        title = Gtk.Label(label=event_text(e, self.zone_name), xalign=0, ellipsize=Pango.EllipsizeMode.END,
                          css_classes=["heading", "card-label"])
        t = datetime.fromisoformat(e["time"]).strftime("%d %b %H:%M:%S") if e.get("time") else ""
        sub = Gtk.Label(label=f"{t} · {RESULT_TEXT.get(e.get('result'), e.get('result') or '')}", xalign=0,
                        ellipsize=Pango.EllipsizeMode.END, css_classes=["dim-label", "card-label"])
        if e.get("result") == "played":
            sub.remove_css_class("dim-label")
            sub.add_css_class("error")
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        box.append(pic_w)
        box.append(title)
        box.append(sub)
        b = Gtk.Button(child=box, css_classes=["flat"], tooltip_text="Open")
        b.connect("clicked", lambda *_: self.open_detail(i))
        return b

    def _thumb(self, eid: str | None, pic: Gtk.Picture, missing: Gtk.Widget) -> None:
        """Loads the card's picture; shows `missing` over the black card when there is none."""
        if not eid:
            missing.set_visible(True)
            return
        if eid in self.thumbs:
            if self.thumbs[eid] is not None:
                pic.set_paintable(self.thumbs[eid])
            else:
                missing.set_visible(True)
            return

        def done(data):
            try:
                tex = Gdk.Texture.new_from_bytes(GLib.Bytes.new(data))
            except GLib.Error:
                tex = None
            self.thumbs[eid] = tex
            if tex:
                pic.set_paintable(tex)
            else:
                missing.set_visible(True)

        def error(_err):
            self.thumbs[eid] = None
            missing.set_visible(True)
        run_async(self.api.thumbnail, eid, done=done, error=error)

    # MARK: detail

    def open_first(self) -> None:
        if self.shown:
            self.open_detail(0)

    def open_detail(self, i: int) -> None:
        self.detail_index = i
        self._show_detail()
        if self.nav.get_visible_page() is not self.detail:
            self.nav.push(self.detail)

    def step(self, d: int) -> None:
        i = self.detail_index + d
        if 0 <= i < len(self.shown):
            self.detail_index = i
            self._show_detail()

    def _show_detail(self) -> None:
        e = self.shown[self.detail_index]
        self.detail.set_title(event_text(e, self.zone_name))
        self.prev_b.set_sensitive(self.detail_index > 0)
        self.next_b.set_sensitive(self.detail_index < len(self.shown) - 1)
        eid = e.get("event_id")
        self.open_b.set_visible(bool(eid))
        t = datetime.fromisoformat(e["time"]) if e.get("time") else None
        self.rows["what"].set_subtitle(event_text(e, self.zone_name))
        self.rows["when"].set_subtitle(t.strftime("%A %d %B %Y, %H:%M:%S") if t else "")
        self.rows["score"].set_subtitle(f"{round(e['score'] * 100)} %" if e.get("score") is not None else "—")
        res = RESULT_TEXT.get(e.get("result"), e.get("result") or "")
        if e.get("speaker"):
            res += f" on {e['speaker']}"
        self.rows["result"].set_subtitle(res)
        self.rows["camera"].set_subtitle(e.get("camera") or "—")
        self.big.set_paintable(self.thumbs.get(eid) if eid else None)
        self.big_msg.set_label("Loading…" if eid else "")
        self.big_msg.set_visible(bool(eid))
        if not eid:
            return
        idx = self.detail_index

        def done(data):
            if idx != self.detail_index:
                return
            try:
                self.big.set_paintable(Gdk.Texture.new_from_bytes(GLib.Bytes.new(data)))
                self.big_msg.set_visible(False)
            except GLib.Error:
                self.big_msg.set_label("No picture")

        def error(err):
            if idx == self.detail_index:
                self.big_msg.set_label("Frigate no longer has this picture" if self.big.get_paintable() is None
                                       else "")
                self.big_msg.set_visible(self.big.get_paintable() is None)
        run_async(self.api.snapshot, eid, done=done, error=error)

    def _open_frigate(self) -> None:
        e = self.shown[self.detail_index]
        if e.get("event_id"):
            q = urllib.parse.urlencode({"event_id": e["event_id"]})
            self.app.open_uri(f"{self.api.ui_url()}/explore?{q}")

    def _key(self, c, keyval, keycode, state):
        if keyval == Gdk.KEY_F5:
            self.reload()
            return True
        if self.nav.get_visible_page() is self.detail:
            if keyval == Gdk.KEY_Delete:
                self._ask_delete()
                return True
            if keyval == Gdk.KEY_Left:
                self.step(-1)
                return True
            if keyval == Gdk.KEY_Right:
                self.step(1)
                return True
        return False

    # MARK: deleting

    def _confirm(self, heading: str, body: str, verb: str, then) -> None:
        d = Adw.AlertDialog(heading=heading, body=body)
        d.add_response("cancel", "Cancel")
        d.add_response("delete", verb)
        d.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        d.set_default_response("cancel")
        d.set_close_response("cancel")
        d.connect("response", lambda _d, r: r == "delete" and then())
        d.present(self)

    def _ask_delete(self) -> None:
        if not self.shown or self.nav.get_visible_page() is not self.detail:
            return
        e = self.shown[self.detail_index]
        if not isinstance(e.get("id"), int):
            self._toast("This alarm can't be deleted: restart the service (it's older than this app)")
            return
        when = datetime.fromisoformat(e["time"]).strftime("%d %b %H:%M:%S") if e.get("time") else ""
        self._confirm("Delete this alarm?",
                      f"{event_text(e, self.zone_name)}, {when}, goes from NotifyMotion's Library. "
                      "Frigate keeps its own event, picture and recording.",
                      "Delete", lambda: self._delete([e]))

    def _ask_clear(self) -> None:
        n = len(self.all)
        if not n:
            return
        self._confirm("Clear the Alarm Library?",
                      f"All {n} alarm{'s' if n != 1 else ''} go from NotifyMotion's Library; this can't be undone. "
                      "Frigate keeps its own events, pictures and recordings.",
                      "Clear Library", lambda: self._delete(None))

    def _delete(self, entries: list[dict] | None) -> None:
        """Delete `entries` (None = all) in the service, then show the Library without them."""
        def done(r):
            gone = r.get("deleted", 0)
            if entries is None:
                self.all, ids = [], None
            else:
                ids = {e["id"] for e in entries}
                self.all = [e for e in self.all if e.get("id") not in ids]
            idx = self.detail_index
            self.clear_b.set_sensitive(bool(self.all))
            self.apply_filter()
            if self.nav.get_visible_page() is self.detail:
                if self.shown and ids is not None:
                    self.detail_index = min(idx, len(self.shown) - 1)   # the next older alarm takes its place
                    self._show_detail()
                else:
                    self.nav.pop()
            self._toast("Library cleared" if ids is None else
                        "Alarm deleted" if gone == 1 else f"{gone} alarms deleted")

        def error(err):
            self._toast(f"Could not delete: {err}")
        if entries is None:
            run_async(self.api.clear_history, done=done, error=error)
        else:
            run_async(self.api.delete_history, [e["id"] for e in entries], done=done, error=error)

    def _toast(self, text: str) -> None:
        self.toasts.add_toast(Adw.Toast(title=text, timeout=4))
