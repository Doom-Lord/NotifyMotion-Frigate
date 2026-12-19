# SPDX-License-Identifier: GPL-3.0-or-later
import unittest

from notifymotion.config import LineCfg, ZoneCfg
from notifymotion.rules import Rules


def ev(kind, eid, zones=(), entered=None, label="person", score=0.8, fp=False, stationary=False, camera="hikvision"):
    return {"type": kind, "after": {
        "id": eid, "camera": camera, "label": label, "score": score, "top_score": score,
        "current_zones": list(zones), "entered_zones": list(entered if entered is not None else zones),
        "false_positive": fp, "stationary": stationary}}


def rules(zone=None, line=None, camera="hikvision"):
    return Rules(zone or ZoneCfg(), line or LineCfg(enabled=False), camera)


class ZoneTests(unittest.TestCase):
    def test_enter_rings_once_per_object(self):
        r = rules()
        self.assertEqual(r.handle(ev("new", "a"), 0), [])
        t = r.handle(ev("update", "a", ["alarm_zone"]), 1)
        self.assertEqual([(x.source, x.label, x.event_id) for x in t], [("zone", "person", "a")])
        self.assertEqual(r.handle(ev("update", "a", ["alarm_zone"]), 50), [])
        r.handle(ev("update", "a", []), 51)
        self.assertEqual(r.handle(ev("update", "a", ["alarm_zone"]), 120), [])   # same person, never again

    def test_cooldown_then_rearm_when_empty(self):
        r = rules(ZoneCfg(cooldown_seconds=30, rearm_after_empty_seconds=5))
        self.assertTrue(r.handle(ev("new", "a", ["alarm_zone"]), 0))
        self.assertEqual(r.handle(ev("new", "b", ["alarm_zone"]), 2), [])       # cooldown
        r.handle(ev("end", "a"), 3)
        r.handle(ev("end", "b"), 3)
        r.tick(9)                                                                 # empty 6 s: re-armed
        self.assertTrue(r.handle(ev("new", "c", ["alarm_zone"]), 10))

    def test_person_entering_in_cooldown_rings_after_it_if_still_inside(self):
        r = rules(ZoneCfg(cooldown_seconds=30, rearm_after_empty_seconds=0))
        r.handle(ev("new", "a", ["alarm_zone"]), 0)
        self.assertEqual(r.handle(ev("new", "b", ["alarm_zone"]), 5), [])
        self.assertTrue(r.handle(ev("update", "b", ["alarm_zone"]), 31))

    def test_no_early_rearm_while_occupied(self):
        r = rules(ZoneCfg(cooldown_seconds=30, rearm_after_empty_seconds=5))
        r.handle(ev("new", "a", ["alarm_zone"]), 0)
        r.tick(20)
        self.assertEqual(r.handle(ev("new", "b", ["alarm_zone"]), 20), [])

    def test_false_positive_stops_holding_the_zone(self):
        r = rules(ZoneCfg(cooldown_seconds=300, rearm_after_empty_seconds=5))
        self.assertTrue(r.handle(ev("new", "a", ["alarm_zone"]), 0))
        r.handle(ev("update", "a", ["alarm_zone"], fp=True), 2)                 # Frigate drops it, no "end" yet
        r.tick(8)                                                                 # empty 6 s: re-armed
        self.assertTrue(r.handle(ev("new", "b", ["alarm_zone"]), 9))

    def test_parked_car_neither_rings_nor_blocks_rearm(self):
        r = rules(ZoneCfg(objects=["person", "vehicle"], cooldown_seconds=60, rearm_after_empty_seconds=5))
        self.assertEqual(r.handle(ev("new", "p", ["alarm_zone"], label="car", stationary=True), 0), [])
        t = r.handle(ev("new", "c", ["alarm_zone"], label="car"), 1)
        self.assertEqual(t[0].kind, "vehicle")
        r.handle(ev("update", "c", ["alarm_zone"], label="car", stationary=True), 5)   # it parks
        r.tick(11)
        self.assertTrue(r.handle(ev("new", "d", ["alarm_zone"], label="truck"), 12))

    def test_people_and_vehicles_have_separate_cooldowns(self):
        r = rules(ZoneCfg(objects=["person", "vehicle"]))
        self.assertTrue(r.handle(ev("new", "a", ["alarm_zone"]), 0))
        self.assertTrue(r.handle(ev("new", "b", ["alarm_zone"], label="car"), 1))

    def test_filters(self):
        r = rules(ZoneCfg(min_score=0.7))
        self.assertEqual(r.handle(ev("new", "a", ["alarm_zone"], fp=True), 0), [])
        self.assertEqual(r.handle(ev("new", "b", ["alarm_zone"], label="car"), 0), [])
        self.assertEqual(r.handle(ev("new", "c", ["alarm_zone"], label="dog"), 0), [])
        self.assertEqual(r.handle(ev("new", "d", ["alarm_zone"], camera="other"), 0), [])
        self.assertEqual(r.handle(ev("new", "e", ["alarm_zone"], score=0.6), 0), [])
        self.assertTrue(r.handle(ev("update", "e", ["alarm_zone"], score=0.75), 1))
        self.assertTrue(r.handle(ev("update", "a", ["alarm_zone"], fp=False), 0) == [])   # in cooldown now

    def test_confirmed_later_still_rings(self):
        r = rules()
        self.assertEqual(r.handle(ev("new", "a", ["alarm_zone"], fp=True), 0), [])
        self.assertTrue(r.handle(ev("update", "a", ["alarm_zone"]), 1))

    def test_bad_messages_are_ignored(self):
        r = rules()
        for m in (None, [], {}, {"type": "new"}, {"type": "new", "after": "x"}, {"type": "bogus", "after": {}}):
            self.assertEqual(r.handle(m, 0), [])


class ZoneRuleTests(unittest.TestCase):
    """feet / legs / any, as in the Mac app. Zone: the right half of a 1000x1000 frame below y=500."""
    SQUARE = [(0.5, 0.5), (1.0, 0.5), (1.0, 1.0), (0.5, 1.0)]

    def make(self, rule):
        r = rules(ZoneCfg(rule=rule, cooldown_seconds=0))
        r.zone.set_shape(self.SQUARE, 1000, 1000)
        return r

    def box(self, eid, x1, y1, x2, y2, zones=()):
        m = ev("update", eid, zones)
        m["after"]["box"] = [x1, y1, x2, y2]
        return m

    def test_feet_follows_frigate(self):
        r = self.make("feet")
        self.assertEqual(r.handle(self.box("a", 400, 300, 600, 700), 0), [])          # Frigate: not in the zone
        self.assertEqual(len(r.handle(self.box("a", 400, 300, 600, 700, ["alarm_zone"]), 1)), 1)

    def test_legs_ring_when_the_lower_part_touches(self):
        r = self.make("legs")
        # feet at (450, 700): outside; legs (y 540..700, x 300..520) reach into the zone (x >= 500)
        self.assertEqual(len(r.handle(self.box("a", 300, 300, 520, 700), 0)), 1)

    def test_legs_ignore_the_upper_body(self):
        r = self.make("legs")
        # only the head / shoulders (y < 540) overlap: the zone starts at y=500 but legs are y 620..700 here
        self.assertEqual(r.handle(self.box("a", 600, 300, 700, 480), 0), [])          # all above the zone
        self.assertEqual(r.handle(self.box("b", 300, 500, 520, 700), 0)[0].event_id, "b")
        r2 = self.make("legs")
        self.assertEqual(r2.handle(self.box("c", 520, 100, 900, 460), 0), [])         # box ends above y=500

    def test_any_overlap(self):
        r = self.make("any")
        self.assertEqual(len(r.handle(self.box("a", 100, 100, 510, 520), 0)), 1)      # one corner touches

    def test_without_the_outline_falls_back_to_frigate(self):
        r = rules(ZoneCfg(rule="legs"))
        self.assertEqual(r.handle(self.box("a", 300, 300, 520, 700), 0), [])
        self.assertEqual(len(r.handle(self.box("a", 300, 300, 520, 700, ["alarm_zone"]), 1)), 1)

    def test_stationary_still_ignored(self):
        r = self.make("legs")
        m = self.box("a", 300, 300, 520, 700)
        m["after"]["stationary"] = True
        self.assertEqual(r.handle(m, 0), [])


class LineTests(unittest.TestCase):
    def line(self, **kw):
        return rules(ZoneCfg(enabled=False), LineCfg(**kw))

    def test_a_then_b(self):
        r = self.line()
        self.assertEqual(r.handle(ev("new", "a", ["line_a"]), 0), [])
        t = r.handle(ev("update", "a", ["line_b"], entered=["line_a", "line_b"]), 1)
        self.assertEqual([(x.source, x.direction) for x in t], [("line", "a_to_b")])

    def test_direction_filter(self):
        r = self.line(direction="a_to_b")
        r.handle(ev("new", "a", ["line_b"]), 0)
        self.assertEqual(r.handle(ev("update", "a", ["line_a"], entered=["line_b", "line_a"]), 1), [])
        self.assertEqual(r.handle(ev("update", "a", ["line_b"], entered=["line_b", "line_a"]), 2)[0].direction,
                         "a_to_b")

    def test_zone_passed_between_updates_is_caught_by_entered_zones(self):
        r = self.line()
        r.handle(ev("new", "a", []), 0)
        t = r.handle(ev("update", "a", ["line_b"], entered=["line_a", "line_b"]), 1)
        self.assertEqual(t[0].direction, "a_to_b")

    def test_both_zones_overlapping(self):
        r = self.line()
        r.handle(ev("new", "a", ["line_a"]), 0)
        r.handle(ev("update", "a", ["line_a", "line_b"], entered=["line_a", "line_b"]), 1)
        self.assertEqual(r.handle(ev("update", "a", ["line_b"], entered=["line_a", "line_b"]), 2), [])

    def test_two_people_crossing_together_both_count(self):
        r = self.line(cooldown_seconds=0)
        r.handle(ev("new", "a", ["line_a"]), 0)
        r.handle(ev("new", "b", ["line_b"]), 0)
        t1 = r.handle(ev("update", "a", ["line_b"], entered=["line_a", "line_b"]), 1)
        t2 = r.handle(ev("update", "b", ["line_a"], entered=["line_b", "line_a"]), 1)
        self.assertEqual((t1[0].direction, t2[0].direction), ("a_to_b", "b_to_a"))

    def test_once_per_direction_and_cooldown(self):
        r = self.line(cooldown_seconds=10)
        r.handle(ev("new", "a", ["line_a"]), 0)
        self.assertTrue(r.handle(ev("update", "a", ["line_b"], entered=["line_a", "line_b"]), 1))
        self.assertEqual(r.handle(ev("update", "a", ["line_a"], entered=["line_a", "line_b"]), 3), [])  # cooldown
        r.handle(ev("update", "a", ["line_b"], entered=["line_a", "line_b"]), 20)
        self.assertTrue(r.handle(ev("update", "a", ["line_a"], entered=["line_a", "line_b"]), 25))     # B → A
        r.handle(ev("update", "a", ["line_b"], entered=["line_a", "line_b"]), 40)
        self.assertEqual(r.handle(ev("update", "a", ["line_a"], entered=["line_a", "line_b"]), 50), [])  # done

    def test_end_forgets(self):
        r = self.line()
        r.handle(ev("new", "a", ["line_a"]), 0)
        r.handle(ev("end", "a", ["line_a"]), 1)
        self.assertEqual(r.handle(ev("new", "a", ["line_b"]), 2), [])


class ReconfigureTests(unittest.TestCase):
    def test_unrelated_change_keeps_cooldowns_and_takes_new_values(self):
        r = rules(ZoneCfg(cooldown_seconds=60, rearm_after_empty_seconds=0), LineCfg())
        zone = r.zone
        r.zone.set_shape([(0, 0), (1, 0), (1, 1)], 100, 100)
        self.assertTrue(r.handle(ev("new", "a", ["alarm_zone"]), 0))
        z2 = ZoneCfg(cooldown_seconds=60, rearm_after_empty_seconds=0, min_score=0.1)
        z2.sound.volume = 0.2
        self.assertFalse(r.reconfigure(z2, LineCfg(direction="a_to_b"), "hikvision"))
        self.assertIs(r.zone, zone)
        self.assertEqual(r.zone.cfg.min_score, 0.1)
        self.assertEqual(r.line.cfg.direction, "a_to_b")
        self.assertEqual(len(r.zone.polygon), 3)
        self.assertEqual(r.handle(ev("new", "b", ["alarm_zone"]), 5), [])         # still cooling down

    def test_another_zone_or_camera_starts_afresh(self):
        r = rules(ZoneCfg(cooldown_seconds=60))
        r.zone.set_shape([(0, 0), (1, 0), (1, 1)], 100, 100)
        r.handle(ev("new", "a", ["alarm_zone"]), 0)
        self.assertTrue(r.reconfigure(ZoneCfg(name="yard", cooldown_seconds=60), LineCfg(enabled=False), "hikvision"))
        self.assertEqual(r.zone.polygon, [])                                     # the old outline isn't used
        self.assertTrue(r.handle(ev("new", "b", ["yard"]), 1))
        self.assertTrue(r.reconfigure(ZoneCfg(name="yard"), LineCfg(enabled=False), "garage"))
        self.assertTrue(r.handle(ev("new", "c", ["yard"], camera="garage"), 2))

    def test_new_objects_keep_the_outline(self):
        r = rules()
        r.zone.set_shape([(0, 0), (1, 0), (1, 1)], 100, 100)
        self.assertFalse(r.reconfigure(ZoneCfg(objects=["person", "vehicle"]), LineCfg(enabled=False), "hikvision"))
        self.assertEqual((len(r.zone.polygon), r.zone.frame), (3, (100, 100)))


if __name__ == "__main__":
    unittest.main()
