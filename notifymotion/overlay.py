# SPDX-License-Identifier: GPL-3.0-or-later
"""The zone overlay, drawn with cairo on the app's live picture.
Coordinates are 0..1 of the camera frame; `rect` is where that frame sits on the cairo surface."""
from __future__ import annotations

from .geometry import Point

ZONE_RGB = (0.93, 0.27, 0.27)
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


def centre(pts) -> Point:
    return sum(x for x, _ in pts) / len(pts), sum(y for _, y in pts) / len(pts)


def paint(p: Painter, zones: dict, alarm_zone: str, zone_on: bool, edit_mode: str | None = None, edit=None,
          zone_flash: bool = False) -> None:
    """Other zones dashed white, the alarm zone red. `edit_mode` "zone" draws `edit` in place of the saved zone;
    a flash fills brighter (alarm)."""
    editing_zone = edit_mode == "zone"
    for name, pts in zones.items():
        if name == alarm_zone or len(pts) < 3:
            continue
        p.polygon(pts, (0, 0, 0), 0.0, 0.45, 4.0)                  # dark halo: visible on bright pictures
        p.polygon(pts, OTHER_RGB, 0.08, 0.95, 2.0, dash=True)
        p.label(name, centre(pts), OTHER_RGB, 11)

    zpts = edit if editing_zone else zones.get(alarm_zone, [])
    if zpts and (zone_on or editing_zone):
        fill = 0.45 if zone_flash else (0.22 if editing_zone else 0.16)
        p.polygon(zpts, ZONE_RGB, fill, 0.95, 4.0 if zone_flash else 2.5, close=len(zpts) > 2)   # no name on it
