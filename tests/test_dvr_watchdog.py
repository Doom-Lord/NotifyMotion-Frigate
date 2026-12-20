# SPDX-License-Identifier: GPL-3.0-or-later
"""The DVR picture watchdog: a frozen stream is spotted and restarted, never the real Frigate or docker."""
import re
import subprocess
import tomllib
import unittest
from types import SimpleNamespace
from unittest import mock

from notifymotion import dvr_watchdog as wd
from notifymotion.app import dvr_warning
from notifymotion.config import DEFAULT_TOML, Config, parse

URL = "http://127.0.0.1:5000/api/hikvision?height=720&fps=5&bbox=1"
WATCHED = {"producers": [{"url": URL}], "consumers": [{"user_agent": "HIKVISION player NVR V4.30.301"}]}
FRAME = 64 * 36


def frame(n: int) -> bytes:
    return bytes([100 + n % 100]) * FRAME                 # bright enough to judge (see wd.DARK)


class Helpers(unittest.TestCase):
    def test_ere_escape_matches_literally(self):
        pat = wd.ere_escape(URL)
        self.assertIsNotNone(re.search(pat, f"ffmpeg -f mpjpeg -i {URL} -re"))
        self.assertIsNone(re.search(pat, URL.replace("?", "X")))
        self.assertIsNone(re.search(pat, URL.replace(".", "X", 1)))

    def test_ffmpeg_command(self):
        self.assertEqual(wd.ffmpeg_command({"source": "exec:/usr/lib/ffmpeg/8.0/bin/ffmpeg -hide_banner -i x"}),
                         ["/usr/lib/ffmpeg/8.0/bin/ffmpeg"])
        self.assertEqual(wd.ffmpeg_command({"url": URL}), wd.NEWEST_FFMPEG)
        self.assertEqual(wd.ffmpeg_command({"source": "exec:/x/ffmpeg;rm -rf / -i"}), wd.NEWEST_FFMPEG)

    def test_detector(self):
        d = wd.FreezeDetector(keep=3)
        self.assertFalse(d.add("a"))
        self.assertFalse(d.add("b"))
        self.assertTrue(d.add("a"))           # a stuck ffmpeg cycling through a few pictures
        d.reset()
        self.assertFalse(d.add("a"))

    def test_config(self):
        c = parse(tomllib.loads(DEFAULT_TOML.replace("@PASSWORD@", "x")))
        self.assertTrue(c.dvr.watchdog)
        self.assertEqual(c.dvr.frigate_container, "frigate")
        self.assertEqual(parse({"dvr": {"frigate_container": "bad name; rm"}}).dvr.frigate_container, "frigate")

    def test_warning_reaches_dvr_warning(self):
        ok = {"enabled": True, "running": True, "subscribers": 1, "problems": [], "overlay": True}
        self.assertEqual(dvr_warning(dict(ok, picture_warning="The DVR picture is frozen (since 15:50)"), 999),
                         "The DVR picture is frozen (since 15:50)")
        self.assertIsNone(dvr_warning(dict(ok, picture_warning=None), 999))


class WatchdogChecks(unittest.TestCase):
    def setUp(self):
        cfg = Config()
        cfg.dvr.enabled = True
        cfg.frigate.api_url = "http://127.0.0.1:9"
        self.w = wd.DvrWatchdog(SimpleNamespace(cfg=cfg))
        self.info = WATCHED
        self.frames = []
        self.calls = []
        self.kill_rc = 0
        self.w._stream_info = lambda stream: self.info
        patcher = mock.patch.object(wd.subprocess, "run", side_effect=self.run_cmd)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_cmd(self, cmd, **kw):
        self.calls.append(cmd)
        if "pkill" in cmd:
            return subprocess.CompletedProcess(cmd, self.kill_rc, b"", b"")
        return subprocess.CompletedProcess(cmd, 0, self.frames.pop(0), b"")

    def kills(self):
        return [c for c in self.calls if "pkill" in c]

    def test_moving_picture_is_left_alone(self):
        self.frames = [frame(i) for i in range(10)]
        for _ in range(10):
            self.w.check()
        self.assertEqual(self.kills(), [])
        self.assertIsNone(self.w.warning())

    def test_a_dark_picture_is_not_called_frozen(self):
        self.frames = [bytes([3]) * FRAME] * 5
        for _ in range(5):
            self.w.check()
        self.assertEqual(self.kills(), [])
        self.assertIsNone(self.w.frozen_at)

    def test_frozen_picture_is_restarted(self):
        self.frames = [frame(1), frame(2), frame(1), frame(3)]
        self.w.check()
        self.w.check()
        self.assertEqual(self.kills(), [])
        self.w.check()                                    # frame 1 again: frozen
        self.assertEqual(len(self.kills()), 1)
        kill = self.kills()[0]
        self.assertEqual(kill[:5], ["docker", "exec", "frigate", "pkill", "-f"])
        self.assertIsNotNone(re.search(kill[5], f"ffmpeg -i {URL} -c:v h264_vaapi"))
        self.assertIn("restarted at", self.w.warning())    # shown for a while after the restart
        self.w.check()
        self.assertIsNone(self.w.frozen_at)

    def test_restarts_back_off(self):
        self.frames = [frame(1)] * 8
        with mock.patch.object(wd.time, "time", return_value=1000.0):
            self.w.check()
            self.w.check()                                # frozen → restart at once
            self.w.check()
            self.w.check()                                # frozen again: waits BACKOFF[1]
        self.assertEqual(len(self.kills()), 1)
        self.assertIn("frozen (since", self.w.warning(1000.0))
        with mock.patch.object(wd.time, "time", return_value=1000.0 + wd.BACKOFF[1]):
            self.w.check()
        self.assertEqual(len(self.kills()), 2)

    def test_failed_restart_is_reported(self):
        self.kill_rc = 1
        self.frames = [frame(1), frame(1)]
        self.w.check()
        self.w.check()
        self.assertIn("restarting it failed: no ffmpeg found", self.w.warning())

    def test_nobody_watching_means_no_grab(self):
        self.info = {"producers": [{"url": URL}], "consumers": [{"user_agent": "Lavf/59.27.100"}]}
        self.w.check()
        self.info = {"producers": [], "consumers": None}
        self.w.check()
        self.assertEqual(self.calls, [])

    def test_off_means_nothing(self):
        self.w.app.cfg.dvr.watchdog = False
        self.w.check()
        self.assertEqual(self.calls, [])

    def test_grab_errors(self):
        def fail(cmd, **kw):
            return subprocess.CompletedProcess(cmd, 1, b"", b"permission denied while trying to connect to the "
                                                         b"Docker daemon socket")
        with mock.patch.object(wd.subprocess, "run", side_effect=fail):
            self.w.check()
        self.assertIn("docker group", self.w.warning())
        with mock.patch.object(wd.subprocess, "run", side_effect=subprocess.TimeoutExpired("docker", 20)):
            self.w.check()
        self.assertIn("no picture", self.w.warning())


if __name__ == "__main__":
    unittest.main()
