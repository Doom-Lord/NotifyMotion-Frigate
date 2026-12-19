# SPDX-License-Identifier: GPL-3.0-or-later
"""Frigate's tracked-object events -> zone and line triggers. Pure (no I/O, time passed in).

Frigate does the detecting and tracking; this keeps the Mac app's alarm rules on top of it:
- Zone: a confirmed, moving person (or vehicle) entering the zone rings, once per tracked object. A cooldown
  per kind follows; it ends early when the zone has been empty for `rearm_after_empty_seconds`. Parked
  (stationary) objects neither ring nor keep the zone "occupied".
- Line: two thin zones A and B side by side. Entering A then B is a crossing A -> B (and B then A the other
  way). Each tracked object rings once per direction; a cooldown per kind follows. Two people crossing
  together each count (Frigate tracks them separately).
People and vehicles keep separate cooldowns, as in the Mac app."""
from __future__ import annotations

from dataclasses import dataclass, field

from .config import VEHICLES, LineCfg, ZoneCfg
from .geometry import box_in_zone

FORGET_AFTER = 3600.0   # an object Frigate never ended (restart) is forgotten after an hour without news


def kind_of(label: str) -> str:
    return "vehicle" if label in VEHICLES else label


def watches(objects: list[str], label: str) -> bool:
    return label in objects or (label in VEHICLES and "vehicle" in objects)


def score_of(obj: dict) -> float:
    vals = [obj.get(k) for k in ("score", "top_score")]
    return max([float(v) for v in vals if isinstance(v, (int, float))] or [0.0])


@dataclass
class Trigger:
    source: str            # "zone" | "line"
    kind: str              # "person" | "vehicle" | other label
    label: str
    event_id: str
    camera: str
    score: float
    at: float
    direction: str | None = None   # line: "a_to_b" | "b_to_a"


@dataclass
class _Cooldown:
    until: float | None = None
    empty_since: float | None = None

    def active(self, now: float) -> bool:
        return self.until is not None and now < self.until


class ZoneRule:
    def __init__(self, cfg: ZoneCfg):
        self.cfg = cfg
        self.occupants: dict[str, str] = {}      # event id -> kind (confirmed, moving, inside)
        self.fired: set[str] = set()
        self.cool: dict[str, _Cooldown] = {}
        self.last_seen: dict[str, float] = {}
        self.polygon: list = []                  # the zone's outline in 0..1 (from Frigate's config)
        self.frame = (0, 0)                      # Frigate's detect size: boxes come in its pixels

    def set_shape(self, polygon, width: int, height: int) -> None:
        self.polygon, self.frame = list(polygon or []), (width, height)

    def inside(self, obj: dict) -> bool:
        """Frigate's own zone test is the feet; legs / any test the box against the zone here."""
        frigate_says = self.cfg.name in (obj.get("current_zones") or [])
        box, (w, h) = obj.get("box"), self.frame
        if self.cfg.rule == "feet" or len(self.polygon) < 3 or not w or not h \
                or not isinstance(box, (list, tuple)) or len(box) != 4:
            return frigate_says
        try:
            x1, y1, x2, y2 = (float(box[0]) / w, float(box[1]) / h, float(box[2]) / w, float(box[3]) / h)
        except (TypeError, ValueError):
            return frigate_says
        return frigate_says or box_in_zone(self.cfg.rule, (x1, y1, x2, y2), self.polygon)

    def _state(self, kind: str) -> _Cooldown:
        return self.cool.setdefault(kind, _Cooldown())

    def _refresh(self, kind: str, now: float) -> None:
        st = self._state(kind)
        occupied = any(k == kind for k in self.occupants.values())
        if occupied:
            st.empty_since = None
        elif st.empty_since is None:
            st.empty_since = now
        if st.until is not None:
            rearm = self.cfg.rearm_after_empty_seconds
            empty_long = rearm > 0 and st.empty_since is not None and now - st.empty_since >= rearm
            if now >= st.until or empty_long:
                st.until = None

    def tick(self, now: float) -> None:
        for eid in [e for e, t in self.last_seen.items() if now - t > FORGET_AFTER]:
            self._forget(eid)
        for kind in list(self.cool):
            self._refresh(kind, now)

    def _forget(self, eid: str) -> None:
        self.occupants.pop(eid, None)
        self.fired.discard(eid)
        self.last_seen.pop(eid, None)

    def handle(self, kind_msg: str, obj: dict, now: float) -> Trigger | None:
        eid, label = str(obj.get("id", "")), str(obj.get("label", ""))
        if not eid or not watches(self.cfg.objects, label):
            return None
        kind = kind_of(label)
        if kind_msg == "end":
            self._forget(eid)
            self._refresh(kind, now)
            return None
        if obj.get("false_positive"):
            if self.occupants.pop(eid, None) is not None:   # no longer holds the zone "occupied"
                self._refresh(kind, now)
            return None
        self.last_seen[eid] = now
        inside = self.inside(obj)
        moving = not obj.get("stationary")
        if inside and moving:
            self.occupants[eid] = kind
        else:
            self.occupants.pop(eid, None)
        self._refresh(kind, now)
        if not inside or not moving or eid in self.fired:
            return None
        score = score_of(obj)
        if score < self.cfg.min_score:
            return None
        st = self._state(kind)
        if st.active(now):
            return None          # not marked: it may still ring after the cooldown if it is still inside
        self.fired.add(eid)
        st.until = now + self.cfg.cooldown_seconds
        st.empty_since = None
        return Trigger("zone", kind, label, eid, str(obj.get("camera", "")), score, now)


@dataclass
class _Track:
    prev: set = field(default_factory=set)
    entered_seen: int = 0
    last: str | None = None
    fired: set = field(default_factory=set)
    last_seen: float = 0.0


class LineRule:
    def __init__(self, cfg: LineCfg):
        self.cfg = cfg
        self.tracks: dict[str, _Track] = {}
        self.cool: dict[str, _Cooldown] = {}

    def tick(self, now: float) -> None:
        for eid in [e for e, t in self.tracks.items() if now - t.last_seen > FORGET_AFTER]:
            del self.tracks[eid]

    def handle(self, kind_msg: str, obj: dict, now: float) -> list[Trigger]:
        eid, label = str(obj.get("id", "")), str(obj.get("label", ""))
        if not eid or not watches(self.cfg.objects, label):
            return []
        if kind_msg == "end":
            self.tracks.pop(eid, None)
            return []
        if obj.get("false_positive"):
            return []
        a, b = self.cfg.zone_a, self.cfg.zone_b
        t = self.tracks.setdefault(eid, _Track())
        t.last_seen = now
        cur = {z for z in (obj.get("current_zones") or []) if z in (a, b)}
        # Frigate's entered_zones keeps the order zones were first entered: it catches a zone passed between
        # two updates; current_zones catches going back and forth.
        entered = [z for z in (obj.get("entered_zones") or []) if z in (a, b)]
        seq = entered[t.entered_seen:]
        t.entered_seen = len(entered)
        extra = sorted(cur - t.prev - set(seq))
        if len(extra) == 2:            # both appeared at once: only the one we weren't in is news
            extra = [z for z in extra if z != t.last]
        seq += extra
        t.prev = cur
        out: list[Trigger] = []
        kind = kind_of(label)
        for z in seq:
            if t.last is not None and z != t.last:
                crossing = "a_to_b" if t.last == a else "b_to_a"
                trig = self._fire(t, crossing, kind, label, eid, obj, now)
                if trig:
                    out.append(trig)
            t.last = z
        return out

    def _fire(self, t: _Track, crossing: str, kind: str, label: str, eid: str, obj: dict,
              now: float) -> Trigger | None:
        if self.cfg.direction not in ("both", crossing) or crossing in t.fired:
            return None
        score = score_of(obj)
        if score < self.cfg.min_score:
            return None
        st = self.cool.setdefault(kind, _Cooldown())
        if st.active(now):
            return None
        t.fired.add(crossing)
        st.until = now + self.cfg.cooldown_seconds
        return Trigger("line", kind, label, eid, str(obj.get("camera", "")), score, now, crossing)


class Rules:
    """Feed it every message from <prefix>/events (already parsed JSON)."""

    def __init__(self, zone: ZoneCfg, line: LineCfg, camera: str = ""):
        self.camera = camera
        self.zone = ZoneRule(zone) if zone.enabled else None
        self.line = LineRule(line) if line.enabled else None

    def reconfigure(self, zone: ZoneCfg, line: LineCfg, camera: str = "") -> bool:
        """Take new settings, keeping cooldowns and tracked objects unless what they mean changed (another camera,
        zone or watched objects). → True when the zone's outline no longer applies (another camera or zone)."""
        new_cam = camera != self.camera
        self.camera = camera
        old_z = self.zone.cfg if self.zone else None
        shape_gone = new_cam or old_z is None or old_z.name != zone.name
        if not zone.enabled:
            self.zone = None
        elif shape_gone or old_z.objects != zone.objects:
            polygon, frame = (self.zone.polygon, self.zone.frame) if self.zone else ([], (0, 0))
            self.zone = ZoneRule(zone)
            if not shape_gone:
                self.zone.set_shape(polygon, *frame)
        else:
            self.zone.cfg = zone
        old_l = self.line.cfg if self.line else None
        if not line.enabled:
            self.line = None
        elif new_cam or old_l is None or (old_l.zone_a, old_l.zone_b) != (line.zone_a, line.zone_b):
            self.line = LineRule(line)
        else:
            self.line.cfg = line
        return shape_gone

    def handle(self, msg: dict, now: float) -> list[Trigger]:
        if not isinstance(msg, dict):
            return []
        kind_msg = msg.get("type")
        obj = msg.get("after") or {}
        if kind_msg not in ("new", "update", "end") or not isinstance(obj, dict):
            return []
        if self.camera and obj.get("camera") != self.camera:
            return []
        out: list[Trigger] = []
        if self.zone:
            trig = self.zone.handle(kind_msg, obj, now)
            if trig:
                out.append(trig)
        if self.line:
            out += self.line.handle(kind_msg, obj, now)
        return out

    def tick(self, now: float) -> None:
        if self.zone:
            self.zone.tick(now)
        if self.line:
            self.line.tick(now)
