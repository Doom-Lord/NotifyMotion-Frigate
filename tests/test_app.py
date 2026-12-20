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
        self.assertNotIn("dvr", st)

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

    def test_send_choice_needs_no_restart(self):
        cfg = to_dict(self.app.cfg)
        cfg["zone"]["sound"]["outputs"] = ["laptop"]
        r = self.call("/api/config", cfg)
        self.assertFalse(r["restart"])
        self.assertEqual(self.app.cfg.zone.sound.outputs, ["laptop"])

    def test_old_dvr_settings_are_dropped(self):
        cfg = to_dict(self.app.cfg)
        cfg["zone"]["sound"]["outputs"] = ["laptop", "dvr"]
        cfg["dvr"] = {"enabled": True, "password": "x", "port": 8080}
        r = self.call("/api/config", cfg)
        self.assertEqual(r["warnings"], [])
        self.assertEqual(self.app.cfg.zone.sound.outputs, ["laptop"])
        disk = tomllib.loads(self.app.cfg.path.read_text())
        self.assertNotIn("dvr", disk)
        self.assertEqual(disk["zone"]["sound"]["outputs"], ["laptop"])


if __name__ == "__main__":
    unittest.main()
