# SPDX-License-Identifier: GPL-3.0-or-later
"""The live picture (Frigate's latest frame with its boxes) with the alarm zone and the crossing line drawn on top,
and the drawing mode: click to add points, drag them, right-click a point to remove it, Backspace = undo."""
from __future__ import annotations

import math

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gtk  # noqa: E402

from notifymotion.overlay import Painter, paint  # noqa: E402

from .geometry import Point, contain_rect, nearest  # noqa: E402
HANDLE = 7.0
HIT = 16.0
MAX_ZONE_POINTS = 24


class LiveView(Gtk.Overlay):
    def __init__(self):
        super().__init__()
        self.picture = Gtk.Picture(content_fit=Gtk.ContentFit.CONTAIN, can_shrink=True, hexpand=True, vexpand=True)
        self.picture.add_css_class("live-picture")
        self.set_child(self.picture)
        self.area = Gtk.DrawingArea(hexpand=True, vexpand=True)
        self.area.set_draw_func(self._draw)
        self.add_overlay(self.area)
        self.message = Gtk.Label(css_classes=["title-2", "live-message"], wrap=True, justify=Gtk.Justification.CENTER)
        self.message.set_halign(Gtk.Align.CENTER)
        self.message.set_valign(Gtk.Align.CENTER)
        self.add_overlay(self.message)

        self.img_size = (16, 9)
        self.has_frame = False
        self.zones: dict[str, list[Point]] = {}      # every Frigate zone of this camera
        self.alarm_zone = ""
        self.zone_on = True
        self.line_names = ("line_a", "line_b")
        self.line_points: list[Point] = []           # as drawn in the app (from the service config)
        self.line_strip = 0.04
        self.line_on = True
        self.direction = "both"

        self.mode: str | None = None                 # None | "zone" | "line"
        self.edit: list[Point] = []
        self.undo: list[list[Point]] = []
        self.on_edit_changed = lambda: None
        self._drag_idx: int | None = None
        self._drag_start: Point = (0.0, 0.0)

        drag = Gtk.GestureDrag(button=Gdk.BUTTON_PRIMARY)
        drag.connect("drag-begin", self._drag_begin)
        drag.connect("drag-update", self._drag_update)
        drag.connect("drag-end", self._drag_end)
        self.area.add_controller(drag)
        right = Gtk.GestureClick(button=Gdk.BUTTON_SECONDARY)
        right.connect("pressed", self._right_click)
        self.area.add_controller(right)
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self._hover)
        self.area.add_controller(motion)

    # MARK: content

    def set_frame(self, texture: Gdk.Texture) -> None:
        self.picture.set_paintable(texture)
        self.img_size = (texture.get_width(), texture.get_height())
        if not self.has_frame:
            self.has_frame = True
            self.message.set_visible(False)
        self.area.queue_draw()

    def set_message(self, text: str | None) -> None:
        self.message.set_label(text or "")
        self.message.set_visible(bool(text))

    def clear_frame(self, text: str) -> None:
        self.picture.set_paintable(None)
        self.has_frame = False
        self.set_message(text)
        self.area.queue_draw()

    def set_overlays(self, zones, alarm_zone, zone_on, line_names, line_points, line_strip, line_on, direction):
        self.zones, self.alarm_zone, self.zone_on = zones, alarm_zone, zone_on
        self.line_names, self.line_points, self.line_strip = line_names, line_points, line_strip
        self.line_on, self.direction = line_on, direction
        self.area.queue_draw()

    @property
    def aspect(self) -> float:
        return self.img_size[0] / max(self.img_size[1], 1)

    def _rect(self):
        return contain_rect(self.area.get_width(), self.area.get_height(), *self.img_size)

    def _to_norm(self, x: float, y: float) -> Point:
        rx, ry, rw, rh = self._rect()
        return (min(max((x - rx) / max(rw, 1), 0.0), 1.0), min(max((y - ry) / max(rh, 1), 0.0), 1.0))

    # MARK: editing

    def begin(self, mode: str, points: list[Point]) -> None:
        self.mode, self.edit, self.undo = mode, list(points), []
        self.area.set_cursor(Gdk.Cursor.new_from_name("crosshair"))
        self.area.queue_draw()
        self.on_edit_changed()

    def end(self) -> None:
        self.mode, self.edit, self.undo = None, [], []
        self.area.set_cursor(None)
        self.area.queue_draw()
        self.on_edit_changed()

    def _push_undo(self) -> None:
        self.undo.append(list(self.edit))
        del self.undo[:-50]

    def undo_last(self) -> None:
        if self.undo:
            self.edit = self.undo.pop()
        elif self.edit:
            self.edit.pop()
        self.area.queue_draw()
        self.on_edit_changed()

    def clear_edit(self) -> None:
        self._push_undo()
        self.edit = []
        self.area.queue_draw()
        self.on_edit_changed()

    def _hit(self, x: float, y: float) -> int | None:
        rx, ry, rw, rh = self._rect()
        if rw <= 0:
            return None
        return nearest(self.edit, self._to_norm(x, y), HIT / rh, rw / rh)

    def _drag_begin(self, g, x, y):
        if not self.mode:
            return
        idx = self._hit(x, y)
        limit = 2 if self.mode == "line" else MAX_ZONE_POINTS
        self._push_undo()
        if idx is None:
            if len(self.edit) >= limit:
                self.undo.pop()
                self._drag_idx = None
                return
            self.edit.append(self._to_norm(x, y))
            idx = len(self.edit) - 1
        self._drag_idx = idx
        self._drag_start = (x, y)
        self.area.queue_draw()
        self.on_edit_changed()

    def _drag_update(self, g, dx, dy):
        if self.mode and self._drag_idx is not None and self._drag_idx < len(self.edit):
            self.edit[self._drag_idx] = self._to_norm(self._drag_start[0] + dx, self._drag_start[1] + dy)
            self.area.queue_draw()

    def _drag_end(self, g, dx, dy):
        if self._drag_idx is not None:
            self._drag_idx = None
            self.on_edit_changed()

    def _right_click(self, g, n, x, y):
        if not self.mode:
            return
        idx = self._hit(x, y)
        if idx is not None:
            self._push_undo()
            del self.edit[idx]
            self.area.queue_draw()
            self.on_edit_changed()

    def _hover(self, c, x, y):
        if self.mode:
            self.area.set_cursor(Gdk.Cursor.new_from_name("grab" if self._hit(x, y) is not None else "crosshair"))

    # MARK: drawing

    def _draw(self, area, cr, w, h):
        if not self.has_frame and not self.mode:
            return
        rx, ry, rw, rh = self._rect()

        painter = Painter(cr, (rx, ry, rw, rh))
        px = painter.px
        label = painter.label
        editing_line = self.mode == "line"
        paint(painter, self.aspect, self.zones, self.alarm_zone, self.zone_on, self.line_names, self.line_points,
              self.line_strip, self.line_on, self.direction, edit_mode=self.mode, edit=self.edit)

        # handles
        if self.mode:
            for i, p in enumerate(self.edit):
                x, y = px(p)
                cr.arc(x, y, HANDLE, 0, 2 * math.pi)
                cr.set_source_rgba(1, 1, 1, 1)
                cr.fill_preserve()
                cr.set_source_rgba(0.1, 0.1, 0.1, 1)
                cr.set_line_width(2)
                cr.stroke()
                if editing_line:
                    label(("1", "2")[i], (p[0], max(p[1] - 0.04, 0.02)), (1, 1, 1), 11)
