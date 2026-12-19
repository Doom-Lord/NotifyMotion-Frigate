# SPDX-License-Identifier: GPL-3.0-or-later
"""The zone / line overlay, drawn with cairo: on the app's live picture and on the DVR's picture (the same look).
Coordinates are 0..1 of the camera frame; `rect` is where that frame sits on the cairo surface."""
from __future__ import annotations

import math

from .geometry import Point, line_strips, offset_from_line, side_label_points

ZONE_RGB = (0.93, 0.27, 0.27)
A_RGB = (0.24, 0.56, 0.97)
B_RGB = (0.96, 0.62, 0.16)
OTHER_RGB = (0.95, 0.96, 0.98)


class Painter:
    def __init__(self, cr, rect, scale: float = 1.0):
        self.cr, self.rect, self.s = cr, rect, scale

    def px(self, p: Point):
        rx, ry, rw, rh = self.rect
        return rx + p[0] * rw, ry + p[1] * rh

    def polygon(self, points, rgb, fill_alpha, line_alpha=0.95, width=2.0, dash=False, close=True):
        cr = self.cr
        if len(points) < 2:
            return
        cr.new_path()
        for i, p in enumerate(points):
            (cr.move_to if i == 0 else cr.line_to)(*self.px(p))
        if close and len(points) > 2:
            cr.close_path()
            cr.set_source_rgba(*rgb, fill_alpha)
            cr.fill_preserve()
        cr.set_source_rgba(*rgb, line_alpha)
        cr.set_line_width(width * self.s)
        cr.set_dash([6.0 * self.s, 4.0 * self.s] if dash else [])
        cr.stroke()
        cr.set_dash([])

    def label(self, text, p, rgb, size=13.0):
        cr = self.cr
        x, y = self.px(p)
        cr.select_font_face("Sans", 0, 1)
        cr.set_font_size(size * self.s)
        ext = cr.text_extents(text)
        pad = 4 * self.s
        cr.set_source_rgba(0, 0, 0, 0.6)
        cr.rectangle(x - ext.width / 2 - pad, y - ext.height / 2 - pad, ext.width + 2 * pad, ext.height + 2 * pad)
        cr.fill()
        cr.set_source_rgba(*rgb, 1)
        cr.move_to(x - ext.width / 2 - ext.x_bearing, y - ext.height / 2 - ext.y_bearing)
        cr.show_text(text)

    def arrow(self, a: Point, b: Point, rgb):
        cr = self.cr
        (x1, y1), (x2, y2) = self.px(a), self.px(b)
        ang = math.atan2(y2 - y1, x2 - x1)
        head = 13 * self.s
        for color, width in (((0, 0, 0, 0.55), 6), ((*rgb, 1), 3)):   # dark halo, then the arrow
            cr.set_source_rgba(*color)
            cr.set_line_width(width * self.s)
            cr.set_line_cap(1)
            cr.move_to(x1, y1)
            cr.line_to(x2, y2)
            for sgn in (-1, 1):
                cr.move_to(x2, y2)
                cr.line_to(x2 - head * math.cos(ang + sgn * 0.45), y2 - head * math.sin(ang + sgn * 0.45))
            cr.stroke()


def centre(pts) -> Point:
    return sum(x for x, _ in pts) / len(pts), sum(y for _, y in pts) / len(pts)


def paint(p: Painter, aspect: float, zones: dict, alarm_zone: str, zone_on: bool, line_names, line_points,
          line_strip: float, line_on: bool, direction: str, edit_mode: str | None = None, edit=None,
          zone_flash: bool = False, line_flash: bool = False) -> None:
    """Other zones dashed white, the alarm zone red, the line as A (blue) / B (orange) strips with arrows.
    `edit_mode` "zone"/"line" draws `edit` in place of the saved shape; a flash fills brighter (alarm)."""
    editing_zone, editing_line = edit_mode == "zone", edit_mode == "line"
    for name, pts in zones.items():
        if name in (alarm_zone, *line_names) or len(pts) < 3:
            continue
        p.polygon(pts, (0, 0, 0), 0.0, 0.45, 4.0)                  # dark halo: visible on bright pictures
        p.polygon(pts, OTHER_RGB, 0.08, 0.95, 2.0, dash=True)
        p.label(name, centre(pts), OTHER_RGB, 11)

    zpts = edit if editing_zone else zones.get(alarm_zone, [])
    if zpts and (zone_on or editing_zone):
        fill = 0.45 if zone_flash else (0.22 if editing_zone else 0.16)
        p.polygon(zpts, ZONE_RGB, fill, 0.95, 4.0 if zone_flash else 2.5, close=len(zpts) > 2)
        if not editing_zone and len(zpts) > 2:
            p.label(alarm_zone, centre(zpts), (1, 0.85, 0.85))

    lpts = edit if editing_line else line_points
    if editing_line or line_on:
        strip_fill = 0.5 if line_flash else 0.25
        if len(lpts) == 2:
            a, b = line_strips(lpts[0], lpts[1], line_strip, aspect)
            p.polygon(a, A_RGB, strip_fill, 0.9, 1.5)
            p.polygon(b, B_RGB, strip_fill, 0.9, 1.5)
            p.polygon(lpts, (1, 0.3, 0.3) if line_flash else (1, 1, 1), 0, 1, 4 if line_flash else 3, close=False)
            ca, cb = side_label_points(lpts[0], lpts[1], line_strip, aspect)
            p.label("A", ca, A_RGB)
            p.label("B", cb, B_RGB)
            reach = line_strip + 0.05
            if direction in ("both", "a_to_b"):
                p.arrow(offset_from_line(lpts[0], lpts[1], 0.5, reach, aspect),
                        offset_from_line(lpts[0], lpts[1], 0.5, -reach, aspect), (1, 1, 1))
            if direction in ("both", "b_to_a"):
                p.arrow(offset_from_line(lpts[0], lpts[1], 0.62, -reach, aspect),
                        offset_from_line(lpts[0], lpts[1], 0.62, reach, aspect), (1, 1, 1))
        elif not editing_line:
            for name, rgb in zip(line_names, (A_RGB, B_RGB)):
                pts = zones.get(name, [])
                if len(pts) > 2:
                    p.polygon(pts, rgb, strip_fill, 0.9, 1.5)


def render_png(path, width: int, height: int, **shapes) -> None:
    """The overlay alone on a transparent picture, written atomically (a reader never sees half a file)."""
    import os

    import cairo
    surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, width, height)
    cr = cairo.Context(surf)
    paint(Painter(cr, (0, 0, width, height), scale=height / 720), width / height, **shapes)
    tmp = f"{path}.tmp.png"
    surf.write_to_png(tmp)
    os.replace(tmp, path)
