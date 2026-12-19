# SPDX-License-Identifier: GPL-3.0-or-later
"""Picture fitting, zone coordinates and the crossing line's two strips. Pure; points are (x, y) in 0..1."""
from __future__ import annotations

import math

Point = tuple[float, float]


def contain_rect(ww: float, wh: float, iw: float, ih: float) -> tuple[float, float, float, float]:
    """Where a picture iw x ih sits when fitted (letterboxed) into a widget ww x wh: x, y, w, h."""
    if iw <= 0 or ih <= 0 or ww <= 0 or wh <= 0:
        return 0.0, 0.0, max(ww, 0.0), max(wh, 0.0)
    s = min(ww / iw, wh / ih)
    w, h = iw * s, ih * s
    return (ww - w) / 2, (wh - h) / 2, w, h


def parse_coords(value, frame_w: int = 0, frame_h: int = 0) -> list[Point]:
    """Frigate's zone coordinates ("x1,y1,x2,y2,..." or a list of such) → points in 0..1.
    Old configs use pixels: those are divided by the detect size."""
    if isinstance(value, list):
        value = ",".join(str(v) for v in value)
    try:
        nums = [float(v) for v in str(value or "").replace(" ", "").split(",") if v != ""]
    except ValueError:
        return []
    pts = list(zip(nums[0::2], nums[1::2]))
    if pts and any(x > 1.0 or y > 1.0 for x, y in pts) and frame_w > 0 and frame_h > 0:
        pts = [(x / frame_w, y / frame_h) for x, y in pts]
    return [(clamp01(x), clamp01(y)) for x, y in pts]


def coords_str(points: list[Point]) -> str:
    return ",".join(f"{clamp01(v):.4f}".rstrip("0").rstrip(".") if v not in (0, 1) else str(int(v))
                    for p in points for v in p)


def clamp01(v: float) -> float:
    return min(max(float(v), 0.0), 1.0)


def line_strips(p1: Point, p2: Point, strip: float, aspect: float) -> tuple[list[Point], list[Point]]:
    """The crossing line p1 → p2 as two strips `strip` wide (fraction of the picture height), A on one side and
    B on the other. Walking from A into B is a crossing A → B. aspect = picture width / height.
    A is on the left of p1 → p2 as seen on screen (y down)."""
    ax, ay = p1[0] * aspect, p1[1]
    bx, by = p2[0] * aspect, p2[1]
    dx, dy = bx - ax, by - ay
    n = math.hypot(dx, dy)
    if n < 1e-9:
        return [], []
    nx, ny = dy / n * strip, -dx / n * strip       # left normal on screen (y grows downwards)

    def poly(sign: float) -> list[Point]:
        pts = [(ax, ay), (bx, by), (bx + sign * nx, by + sign * ny), (ax + sign * nx, ay + sign * ny)]
        return [(clamp01(x / aspect), clamp01(y)) for x, y in pts]
    return poly(1.0), poly(-1.0)


def offset_from_line(p1: Point, p2: Point, t: float, dist: float, aspect: float) -> Point:
    """The point `t` of the way along p1 → p2, moved `dist` (fraction of the picture height) to the A side
    (negative = B side)."""
    ax, ay, bx, by = p1[0] * aspect, p1[1], p2[0] * aspect, p2[1]
    dx, dy = bx - ax, by - ay
    n = math.hypot(dx, dy) or 1.0
    x, y = ax + dx * t + dy / n * dist, ay + dy * t - dx / n * dist
    return clamp01(x / aspect), clamp01(y)


def side_label_points(p1: Point, p2: Point, strip: float, aspect: float) -> tuple[Point, Point]:
    """Where to write "A" and "B": a fifth of the way along the line, just outside each strip."""
    d = strip + 0.03
    return offset_from_line(p1, p2, 0.2, d, aspect), offset_from_line(p1, p2, 0.2, -d, aspect)


def nearest(points: list[Point], pos: Point, max_dist: float, aspect: float = 1.0) -> int | None:
    best, idx = max_dist, None
    for i, (x, y) in enumerate(points):
        d = math.hypot((x - pos[0]) * aspect, y - pos[1])
        if d <= best:
            best, idx = d, i
    return idx


# MARK: - Box vs zone (the Mac app's rules)

LEGS_FRACTION = 0.4          # "legs" = the bottom 40 % of the box
ZONE_RULES = ("feet", "legs", "any")


def point_in_polygon(p: Point, polygon: list[Point]) -> bool:
    """Even-odd ray casting."""
    if len(polygon) < 3:
        return False
    inside, j = False, len(polygon) - 1
    for i in range(len(polygon)):
        a, b = polygon[i], polygon[j]
        if (a[1] > p[1]) != (b[1] > p[1]):
            if p[0] < a[0] + (p[1] - a[1]) / (b[1] - a[1]) * (b[0] - a[0]):
                inside = not inside
        j = i
    return inside


def _segments_cross(p1: Point, p2: Point, p3: Point, p4: Point) -> bool:
    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])
    d1, d2, d3, d4 = cross(p3, p4, p1), cross(p3, p4, p2), cross(p1, p2, p3), cross(p1, p2, p4)
    return ((d1 > 0 > d2) or (d1 < 0 < d2)) and ((d3 > 0 > d4) or (d3 < 0 < d4))


def rect_overlaps_polygon(rect: tuple[float, float, float, float], polygon: list[Point]) -> bool:
    """(x1, y1, x2, y2) and the polygon share any area."""
    x1, y1, x2, y2 = rect
    if len(polygon) < 3 or x2 <= x1 or y2 <= y1:
        return False
    xs, ys = [p[0] for p in polygon], [p[1] for p in polygon]
    if x2 <= min(xs) or x1 >= max(xs) or y2 <= min(ys) or y1 >= max(ys):
        return False
    if any(x1 <= px < x2 and y1 <= py < y2 for px, py in polygon):
        return True
    corners = [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]
    if any(point_in_polygon(c, polygon) for c in corners):
        return True
    n = len(polygon)
    return any(_segments_cross(polygon[i], polygon[(i + 1) % n], corners[k], corners[(k + 1) % 4])
               for i in range(n) for k in range(4))


def box_in_zone(rule: str, box: tuple[float, float, float, float], polygon: list[Point]) -> bool:
    """box = (x1, y1, x2, y2) in 0..1. feet: the middle of the bottom edge is inside; legs: the bottom 40 % of
    the box overlaps the zone; any: any part of the box overlaps it."""
    x1, y1, x2, y2 = box
    if rule == "legs":
        return rect_overlaps_polygon((x1, y2 - (y2 - y1) * LEGS_FRACTION, x2, y2), polygon)
    if rule == "any":
        return rect_overlaps_polygon(box, polygon)
    edge = 1.0 - 1e-6   # feet on the picture's bottom edge count as just inside it
    return point_in_polygon((min((x1 + x2) / 2, edge), min(y2, edge)), polygon)
