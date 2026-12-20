# SPDX-License-Identifier: GPL-3.0-or-later
"""Desktop-app pieces without a display: geometry, and saving settings through the service API."""
import base64
import json
import tempfile
import tomllib
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from nmapp.geometry import contain_rect, coords_str, line_strips, nearest, offset_from_line, parse_coords
from notifymotion.app import App
from notifymotion.config import Config, load, save, to_dict, write_default
from notifymotion.web import serve


class GeometryTests(unittest.TestCase):
    def test_contain(self):
        self.assertEqual(contain_rect(200, 100, 16, 9)[2:], (16 * 100 / 9, 100))
        x, y, w, h = contain_rect(100, 200, 16, 9)
        self.assertAlmostEqual(w, 100)
        self.assertAlmostEqual(y, (200 - h) / 2)

    def test_coords(self):
        self.assertEqual(parse_coords("0.1,0.2,0.3,0.4"), [(0.1, 0.2), (0.3, 0.4)])
        self.assertEqual(parse_coords(["0.1,0.2", "0.3,0.4"]), [(0.1, 0.2), (0.3, 0.4)])
        self.assertEqual(parse_coords("640,360,1280,720", 1280, 720), [(0.5, 0.5), (1.0, 1.0)])
        self.assertEqual(parse_coords("bad"), [])
        self.assertEqual(coords_str([(0.25, 0.5), (0, 1)]), "0.25,0.5,0,1")

    def test_strips_are_on_both_sides(self):
        # horizontal line left → right: on screen (y down) the left side is up, so A is above, B below
        a, b = line_strips((0.2, 0.5), (0.8, 0.5), 0.05, 16 / 9)
        self.assertTrue(all(y <= 0.5 for _, y in a) and min(y for _, y in a) < 0.5)
        self.assertTrue(all(y >= 0.5 for _, y in b) and max(y for _, y in b) > 0.5)
        self.assertAlmostEqual(min(y for _, y in a), 0.45)
        pa = offset_from_line((0.2, 0.5), (0.8, 0.5), 0.5, 0.1, 16 / 9)
        self.assertAlmostEqual(pa[0], 0.5)
        self.assertAlmostEqual(pa[1], 0.4)
        self.assertEqual(line_strips((0.5, 0.5), (0.5, 0.5), 0.05, 1.0), ([], []))

    def test_nearest(self):
        self.assertEqual(nearest([(0.1, 0.1), (0.5, 0.5)], (0.49, 0.5), 0.05), 1)
        self.assertIsNone(nearest([(0.1, 0.1)], (0.5, 0.5), 0.05))


class SettingsApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        write_default(d / "config.toml")
        cfg = load(d / "config.toml")
        cfg.web.listen, cfg.web.password = "127.0.0.1", "pw"
        save(cfg, d / "config.toml")
        self.cfg = load(d / "config.toml")
        with mock.patch("notifymotion.audio.list_sinks", return_value=[]):
            self.app = App(self.cfg, d / "state")
        self.app.cfg.web.port = 0                 # the test server takes any free port…
        self.srv = serve(self.app)
        self.app.cfg.web.port = 8090              # …while the settings keep the real one
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()

    def call(self, path, body=None):
        r = urllib.request.Request(self.base + path, data=None if body is None else json.dumps(body).encode())
        r.add_header("Authorization", "Basic " + base64.b64encode(b"admin:pw").decode())
        if body is not None:
            r.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(r, timeout=5) as resp:
            return json.loads(resp.read())

    def test_save_applies_and_writes(self):
        cfg = self.call("/api/config")
        cfg["zone"]["name"] = "outside_shop"
        cfg["zone"]["cooldown_seconds"] = 45
        cfg["line"]["points"] = [0.1, 0.2, 0.8, 0.6]
        cfg["schedule"]["arm_at"] = "99:99"
        r = self.call("/api/config", cfg)
        self.assertTrue(r["ok"])
        self.assertFalse(r["restart"])
        self.assertTrue(any("arm_at" in w for w in r["warnings"]))
        self.assertEqual(self.app.cfg.zone.name, "outside_shop")
        self.assertEqual(self.app.rules.zone.cfg.cooldown_seconds, 45)
        with open(self.cfg.path, "rb") as fh:
            disk = tomllib.load(fh)
        self.assertEqual(disk["zone"]["name"], "outside_shop")
        self.assertEqual(disk["line"]["points"], [0.1, 0.2, 0.8, 0.6])
        self.assertEqual(disk["schedule"]["arm_at"], "22:00")
        self.assertEqual(Path(self.cfg.path).stat().st_mode & 0o777, 0o600)

    def test_mute_until_morning(self):
        from datetime import datetime
        st = self.call("/api/mute", {"for": "morning"})
        self.assertTrue(st["muted"] and not st["mute_until_rearmed"])
        until = datetime.fromisoformat(st["mute_until"])
        self.assertTrue(0 < (until - datetime.now()).total_seconds() <= 24 * 3600)
        self.assertEqual((until.hour, until.minute),
                         (6, 30) if self.app.cfg.schedule.enabled else (7, 0))
        self.assertIn("warning", st["dvr"])

    def test_control_page_change_restarts(self):
        cfg = to_dict(self.app.cfg)
        cfg["web"]["username"] = "me"
        with mock.patch("notifymotion.web.threading.Timer") as timer:
            r = self.call("/api/config", cfg)
        self.assertTrue(r["restart"])
        timer.assert_called_once()

    def test_empty_password_refused(self):
        cfg = to_dict(self.app.cfg)
        cfg["web"]["password"] = ""
        with self.assertRaises(urllib.error.HTTPError) as e:
            self.call("/api/config", cfg)
        self.assertEqual(e.exception.code, 400)
        e.exception.close()

    def test_dvr_gets_a_password_and_restarts(self):
        cfg = to_dict(self.app.cfg)
        cfg["dvr"]["enabled"] = True
        with mock.patch("notifymotion.web.threading.Timer") as timer:
            r = self.call("/api/config", cfg)
        self.assertTrue(r["restart"])
        timer.assert_called_once()
        saved = tomllib.loads(self.app.cfg.path.read_text())["dvr"]
        self.assertTrue(saved["enabled"])
        self.assertGreaterEqual(len(saved["password"]), 8)

    def test_dvr_port_clash_refused(self):
        cfg = to_dict(self.app.cfg)
        cfg["dvr"].update(enabled=True, password="x", port=8090)
        with self.assertRaises(urllib.error.HTTPError) as e:
            self.call("/api/config", cfg)
        self.assertEqual(e.exception.code, 400)
        e.exception.close()

    def test_dvr_relay_port_clash_refused(self):
        cfg = to_dict(self.app.cfg)
        cfg["dvr"].update(enabled=True, password="x", relay_port=cfg["dvr"]["port"])
        with self.assertRaises(urllib.error.HTTPError) as e:
            self.call("/api/config", cfg)
        self.assertEqual(e.exception.code, 400)
        e.exception.close()

    def test_send_choice_needs_no_restart(self):
        cfg = to_dict(self.app.cfg)
        cfg["zone"]["sound"]["outputs"] = ["laptop", "dvr"]
        r = self.call("/api/config", cfg)
        self.assertFalse(r["restart"])


class DvrStartFailureTests(unittest.TestCase):
    """A DVR port that's taken turns the whole DVR channel off, not just its last part."""

    def test_a_taken_port_stops_what_had_started(self):
        import socket
        for which in ("port", "relay_port"):
            with self.subTest(which=which), tempfile.TemporaryDirectory() as tmp, socket.socket() as taken:
                taken.bind(("0.0.0.0", 0))
                taken.listen()
                cfg = Config()
                cfg.dvr.enabled, cfg.dvr.password, cfg.dvr.port, cfg.dvr.relay_port = True, "pw", 0, 0
                setattr(cfg.dvr, which, taken.getsockname()[1])
                cfg.frigate.api_url = "http://127.0.0.1:9"
                cfg.dvr.overlay_file = str(Path(tmp) / "dvr_overlay.png")
                with mock.patch("notifymotion.audio.list_sinks", return_value=[]):
                    app = App(cfg, Path(tmp))
                app._start_dvr()
                self.assertTrue(app.dvr_error)
                self.assertEqual([app.onvif, app.overlay, app.watchdog, app.relay, app.rtsp], [None] * 5)


class DvrChannelTests(unittest.TestCase):
    """A line crossing raises the ONVIF motion alarm; the zone only when asked; disarmed per when_disarmed."""

    def setUp(self):
        from notifymotion import onvif
        self.onvif = onvif
        self.tmp = tempfile.TemporaryDirectory()
        cfg = Config()
        cfg.dvr.enabled, cfg.dvr.password, cfg.dvr.port = True, "pw", 0
        cfg.dvr.relay_port = 0                               # never the live service's RTSP port
        cfg.frigate.api_url = "http://127.0.0.1:9"          # never the real Frigate
        cfg.dvr.overlay_file = str(Path(self.tmp.name) / "dvr_overlay.png")  # never the live overlay
        with mock.patch("notifymotion.audio.list_sinks", return_value=[]):
            self.app = App(cfg, Path(self.tmp.name))
        self.app.player.play = lambda *a, **k: False
        self.app._start_dvr()
        self.assertIsNotNone(self.app.onvif)
        self.pull = self.app.onvif.events.subscribe(9e9)
        self.app.onvif.events.pull(self.pull.id, 0, 10)  # the "Initialized" message

    def tearDown(self):
        self.app.onvif.stop()
        if self.app.overlay:
            self.app.overlay.stop()
        self.tmp.cleanup()

    def fire(self, source):
        from notifymotion.rules import Trigger
        t = Trigger(source=source, kind="person", label="person", event_id="e1", camera="hikvision", score=0.9, at=0.0,
                    direction="a_to_b" if source == "line" else None)
        self.app._trigger(t)
        return self.app.history[-1]

    def test_line_raises_the_dvr_alarm(self):
        e = self.fire("line")
        self.assertTrue(self.app.onvif.events.state)
        self.assertIn("sent", e["dvr"])
        msgs = self.app.onvif.events.pull(self.pull.id, 1, 10)
        self.assertTrue(any('Name="IsMotion" Value="true"' in m for m in msgs))
        st = self.app.status()["dvr"]
        self.assertTrue(st["running"] and st["alarm"])
        self.assertEqual(st["subscribers"], 1)

    def test_the_dvr_answer_is_kept_across_a_restart(self):
        import socket
        import time
        with socket.socket() as s:                      # a port nothing listens on: the push fails
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        self.app.onvif.events.subscribe(9e9, f"http://127.0.0.1:{port}/notify")
        e = self.fire("line")
        for _ in range(100):
            if "not delivered" in e["dvr"]:
                break
            time.sleep(0.05)
        self.assertIn("not delivered", e["dvr"])
        with mock.patch("notifymotion.audio.list_sinks", return_value=[]):
            again = App(Config(), Path(self.tmp.name))
        (old,) = [x for x in again.history if x.get("id") == e["id"]]
        self.assertEqual(old["dvr"], e["dvr"])
        self.assertEqual(again._next_id, e["id"] + 1)

    def test_zone_not_sent_by_default(self):
        e = self.fire("zone")
        self.assertFalse(self.app.onvif.events.state)
        self.assertNotIn("dvr", e)

    def test_zone_sent_when_ticked(self):
        self.app.cfg.zone.sound.outputs = ["usb", "dvr"]
        e = self.fire("zone")
        self.assertTrue(self.app.onvif.events.state)
        self.assertIn("sent", e["dvr"])

    def test_line_not_sent_when_unticked(self):
        self.app.cfg.line.sound.outputs = ["usb"]
        e = self.fire("line")
        self.assertFalse(self.app.onvif.events.state)
        self.assertNotIn("dvr", e)

    def test_dvr_only_and_stop_ends_it(self):
        self.app.cfg.line.sound.outputs = ["dvr"]
        e = self.fire("line")
        self.assertEqual(e["result"], "DVR only")
        self.assertTrue(self.app.onvif.events.state)
        self.app.stop_sound()
        self.assertFalse(self.app.onvif.events.state)

    def test_muted_not_sent(self):
        self.app.mute(15)
        e = self.fire("line")
        self.assertFalse(self.app.onvif.events.state)
        self.assertEqual(e["dvr"], "not sent: muted")

    def test_disarmed(self):
        self.app.armed = False
        self.app.cfg.dvr.when_disarmed = False
        e = self.fire("line")
        self.assertFalse(self.app.onvif.events.state)
        self.assertEqual(e["dvr"], "not sent: disarmed")


class DvrOverlayTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        cfg = Config()
        cfg.frigate.api_url = "http://127.0.0.1:9"          # no Frigate: zones come from the test
        cfg.dvr.overlay_file = str(Path(self.tmp.name) / "o" / "dvr_overlay.png")
        cfg.zone.name = "shop"
        with mock.patch("notifymotion.audio.list_sinks", return_value=[]):
            self.app = App(cfg, Path(self.tmp.name))
        from notifymotion.dvr_overlay import DvrOverlay
        self.ov = DvrOverlay(self.app)
        self.ov._zones_at = 9e18                              # don't ask Frigate
        self.ov.zones = {"shop": [(0.1, 0.1), (0.5, 0.1), (0.5, 0.5), (0.1, 0.5)]}

    def tearDown(self):
        self.ov.stop()
        self.tmp.cleanup()

    def pixel(self, x, y):
        import cairo
        s = cairo.ImageSurface.create_from_png(str(self.ov.path))
        self.assertEqual((s.get_width(), s.get_height()), (1280, 720))
        d = s.get_data()
        i = y * s.get_stride() + x * 4
        return d[i + 2], d[i + 1], d[i], d[i + 3]               # r g b a (premultiplied)

    def test_zone_drawn_and_flash_is_brighter(self):
        import time
        self.ov._draw(self.ov._shapes(time.monotonic()))
        r, g, b, a = self.pixel(192, 300)                     # inside the zone, off its label
        self.assertGreater(a, 0)
        self.assertGreater(r, g)
        self.assertEqual(self.pixel(1100, 650)[3], 0)         # outside: transparent
        self.ov.flash("zone")
        self.ov._draw(self.ov._shapes(time.monotonic()))
        self.assertGreater(self.pixel(192, 300)[3], a)

    def test_overlay_off_writes_a_transparent_png(self):
        self.app.cfg.dvr.overlay = False
        self.ov._draw(self.ov._shapes(0))
        self.assertTrue(self.ov.path.read_bytes().startswith(b"\x89PNG"))
        import cairo
        cairo.ImageSurface.create_from_png(str(self.ov.path))  # readable

    def test_thread_writes_the_file(self):
        import time
        self.ov.start()
        for _ in range(50):
            if self.ov.path.exists():
                break
            time.sleep(0.05)
        self.assertTrue(self.ov.path.exists())


if __name__ == "__main__":
    unittest.main()
