# SPDX-License-Identifier: GPL-3.0-or-later
import base64
import json
import os
import socket
import struct
import tempfile
import threading
import tomllib
import unittest
import urllib.error
import urllib.request
import wave
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from notifymotion import mqtt
from notifymotion.alarm import Snooze, decide, next_play
from notifymotion.app import dvr_warning, in_window, next_morning
from notifymotion.config import ScheduleCfg
from notifymotion.audio import padded, resolve
from notifymotion.config import DEFAULT_TOML, parse, pick_camera


class AlarmPolicy(unittest.TestCase):   # same cases as the Mac app's test_core
    def test_policy_and_schedule(self):
        now = datetime(2026, 1, 1, 12)
        self.assertEqual(decide("z", False, Snooze(), now, set(), False), "disarmed")
        self.assertEqual(decide("z", True, Snooze(until=now + timedelta(minutes=5)), now, set(), False), "muted")
        self.assertEqual(decide("z", True, Snooze(), now, {"z"}, False), "already playing")
        self.assertEqual(decide("z", True, Snooze(), now, {"l"}, True), "another zone is playing")
        self.assertEqual(decide("z", True, Snooze(), now, {"l"}, False), "play")
        self.assertIsNone(next_play("once", 1, 1, 120))
        self.assertEqual(next_play("twice", 1, 1, 120), 1.0)
        self.assertIsNone(next_play("twice", 3, 2, 120))
        self.assertIsNone(next_play("loop", 119.5, 50, 120))
        self.assertEqual(next_play("loop", 10, 5, 120), 1.0)

    def test_pick_camera(self):
        self.assertEqual(pick_camera("", {"porch": {}}), "porch")              # all cameras, Frigate has one
        self.assertIsNone(pick_camera("", {"porch": {}, "yard": {}}))         # several: no guessing
        self.assertIsNone(pick_camera("", {}))
        self.assertEqual(pick_camera("yard", {"porch": {}, "yard": {}}), "yard")
        self.assertIsNone(pick_camera("garage", {"porch": {}}))

    def test_schedule_window(self):
        self.assertTrue(in_window(datetime(2026, 1, 1, 23, 0), "22:00", "06:30"))
        self.assertTrue(in_window(datetime(2026, 1, 1, 6, 29), "22:00", "06:30"))
        self.assertFalse(in_window(datetime(2026, 1, 1, 6, 30), "22:00", "06:30"))
        self.assertTrue(in_window(datetime(2026, 1, 1, 10, 0), "09:00", "17:00"))
        self.assertFalse(in_window(datetime(2026, 1, 1, 18, 0), "09:00", "17:00"))


    def test_next_morning(self):
        off, on = ScheduleCfg(enabled=False), ScheduleCfg(enabled=True, disarm_at="06:30")
        self.assertEqual(next_morning(datetime(2026, 1, 1, 23, 10), off), datetime(2026, 1, 2, 7, 0))
        self.assertEqual(next_morning(datetime(2026, 1, 2, 2, 0), off), datetime(2026, 1, 2, 7, 0))
        self.assertEqual(next_morning(datetime(2026, 1, 2, 7, 0), off), datetime(2026, 1, 3, 7, 0))
        self.assertEqual(next_morning(datetime(2026, 1, 1, 23, 10), on), datetime(2026, 1, 2, 6, 30))

    def test_dvr_warning(self):
        ok = {"enabled": True, "running": True, "subscribers": 1, "problems": [], "overlay": True}
        self.assertIsNone(dvr_warning(ok, 999))
        self.assertIsNone(dvr_warning({"enabled": False, "running": False}, 999))
        self.assertIn("port 8080", dvr_warning(dict(ok, running=False, error="port 8080: in use"), 999))
        self.assertEqual(dvr_warning(dict(ok, problems=["alarms can't reach 192.168.1.20: HTTP 500"]), 999),
                         "Alarms can't reach 192.168.1.20: HTTP 500")
        self.assertIsNone(dvr_warning(dict(ok, subscribers=0), 30))             # just started: give the DVR time
        self.assertIn("No DVR is subscribed", dvr_warning(dict(ok, subscribers=0), 999))
        self.assertIn("python3-cairo", dvr_warning(dict(ok, overlay_error="python3-cairo is not installed"), 999))
        self.assertIsNone(dvr_warning(dict(ok, overlay=False, overlay_error="x"), 999))


class ConfigTests(unittest.TestCase):
    def test_default_file_parses_to_defaults(self):
        c = parse(tomllib.loads(DEFAULT_TOML.replace("@PASSWORD@", "x")))
        self.assertEqual(c.zone.name, "alarm_zone")
        self.assertEqual(c.line.sound.sound, "doorbell")
        self.assertEqual(c.audio.speaker, "usb")
        self.assertEqual(c.web.password, "x")

    def test_bad_values_take_defaults(self):
        c = parse({"zone": {"cooldown_seconds": "x", "sound": {"sound": "nope", "volume": 3, "mode": "loop"}},
                   "line": {"zone_a": "s", "zone_b": "s"}, "schedule": {"arm_at": "25:00"}, "audio": []})
        self.assertEqual(c.zone.cooldown_seconds, 30.0)
        self.assertEqual((c.zone.sound.sound, c.zone.sound.volume, c.zone.sound.mode), ("siren-sweep", 0.8, "loop"))
        self.assertFalse(c.line.enabled)
        self.assertEqual(c.schedule.arm_at, "22:00")
        self.assertEqual(c.zone.rearm_after_empty_seconds, 5.0)
        self.assertEqual(parse({"zone": {"cooldown_seconds": 12}}).zone.cooldown_seconds, 12.0)

    def test_warnings_are_returned_to_their_own_caller_only(self):
        mine, theirs = [], []
        t = threading.Thread(target=lambda: parse({"schedule": {"arm_at": "99:99"}}, theirs))
        t.start()
        parse({"zone": {"cooldown_seconds": "x"}, "line": {"zone_a": "s", "zone_b": "s"}}, mine)
        t.join()
        self.assertEqual(len(mine), 2)
        self.assertTrue(mine[0].startswith("zone.cooldown_seconds = 'x' is not valid"))
        self.assertIn("same zone", mine[1])
        self.assertEqual(len(theirs), 1)
        self.assertIn("arm_at", theirs[0])
        parse({"zone": {"cooldown_seconds": "x"}})      # nobody collecting: only logged
        self.assertEqual(len(mine), 2)


class AudioTests(unittest.TestCase):
    SINKS = [{"name": "alsa_output.pci-0000_00_1f.3.analog-stereo", "description": "Built-in Audio Analog Stereo"},
             {"name": "alsa_output.usb-UGREEN_USB_Audio-00.analog-stereo", "description": "UGREEN USB Audio"}]

    def test_resolve(self):
        self.assertEqual(resolve("usb", self.SINKS)["description"], "UGREEN USB Audio")
        self.assertEqual(resolve("ugreen", self.SINKS)["description"], "UGREEN USB Audio")
        self.assertEqual(resolve(self.SINKS[0]["name"], self.SINKS), self.SINKS[0])
        self.assertIsNone(resolve("usb", self.SINKS[:1]))
        self.assertIsNone(resolve("", self.SINKS))

    def test_lead_in(self):
        src = Path(__file__).resolve().parent.parent / "sounds" / "triple-beep.wav"
        with tempfile.TemporaryDirectory() as d:
            out = padded(src, Path(d), 300)
            with wave.open(str(src)) as a, wave.open(str(out)) as b:
                self.assertEqual(b.getnframes() - a.getnframes(), int(a.getframerate() * 0.3))
                self.assertEqual(b.readframes(10), b"\x00" * 10 * a.getsampwidth() * a.getnchannels())


class MqttTests(unittest.TestCase):
    def test_encoding(self):
        self.assertEqual(mqtt.varint(0), b"\x00")
        self.assertEqual(mqtt.varint(127), b"\x7f")
        self.assertEqual(mqtt.varint(128), b"\x80\x01")
        self.assertEqual(mqtt.varint(16384), b"\x80\x80\x01")
        p = mqtt.connect_packet("id", 30)
        self.assertEqual(p[0], 0x10)
        self.assertIn(b"\x00\x04MQTT\x04\x02\x00\x1e", p)
        topic, payload, pid = mqtt.parse_publish(0, mqtt.mstr("frigate/events") + b"{}")
        self.assertEqual((topic, payload, pid), ("frigate/events", b"{}", None))
        self.assertTrue(mqtt.topic_matches("frigate/#", "frigate/events"))
        self.assertFalse(mqtt.topic_matches("frigate/+", "frigate/a/b"))

    def test_oversized_packet_is_refused(self):
        sub = mqtt.Subscriber("127.0.0.1", 1, ["frigate/events"], lambda t, p: None)
        a, b = socket.socketpair()
        with a, b:
            a.sendall(b"\x30" + mqtt.varint(mqtt.MAX_PACKET + 1))     # a PUBLISH claiming just over the cap
            with self.assertRaises(mqtt.ProtocolError):
                sub._read_packet(b)
            a.sendall(mqtt.packet(0x30, b"ok"))
            self.assertEqual(sub._read_packet(b), (0x30, b"ok"))

    def test_against_a_fake_broker(self):
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        got, ready = [], threading.Event()

        def broker():
            c, _ = srv.accept()
            c.recv(1024)                                  # CONNECT
            c.sendall(b"\x20\x02\x00\x00")                # CONNACK ok
            c.recv(1024)                                  # SUBSCRIBE
            c.sendall(b"\x90\x03\x00\x01\x00")            # SUBACK
            body = mqtt.mstr("frigate/events") + json.dumps({"type": "new"}).encode() * 20
            c.sendall(mqtt.packet(0x30, body))
            ready.wait(5)
            c.close()

        threading.Thread(target=broker, daemon=True).start()
        sub = mqtt.Subscriber("127.0.0.1", port, ["frigate/events"],
                              lambda t, p: (got.append((t, len(p))), ready.set()))
        sub.start()
        self.assertTrue(ready.wait(5))
        sub.stop()
        self.assertEqual(got[0][0], "frigate/events")
        self.assertEqual(got[0][1], len(json.dumps({"type": "new"})) * 20)
        srv.close()


class WebTests(unittest.TestCase):
    def setUp(self):
        from notifymotion.config import Config
        from notifymotion.web import serve
        self.cfg = Config()
        self.cfg.web.listen, self.cfg.web.port, self.cfg.web.password = "127.0.0.1", 0, "pw"

        class FakeApp:
            cfg = self.cfg
            armed = True
            calls = []

            def status(s):
                return {"armed": s.armed, "frigate_ui": ""}

            def set_armed(s, on):
                s.armed = on

            def mute(s, m):
                s.calls.append(("mute", m))

        self.app = FakeApp()
        self.srv = serve(self.app)
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def req(self, path, body=None, auth=("admin", "pw"), ctype="application/json"):
        r = urllib.request.Request(self.base + path, data=None if body is None else json.dumps(body).encode())
        if body is not None:
            r.add_header("Content-Type", ctype)
        if auth:
            r.add_header("Authorization", "Basic " + base64.b64encode(":".join(auth).encode()).decode())
        return urllib.request.urlopen(r, timeout=5)

    def test_needs_password(self):
        with self.assertRaises(urllib.error.HTTPError) as e:
            self.req("/api/status", auth=None)
        self.assertEqual(e.exception.code, 401)
        e.exception.close()
        with mock.patch("notifymotion.web.time.sleep"), self.assertRaises(urllib.error.HTTPError) as e:
            self.req("/api/status", auth=("admin", "nope"))
        self.assertEqual(e.exception.code, 401)
        e.exception.close()

    def test_actions(self):
        self.assertIn(b"NotifyMotion", self.req("/").read())
        self.assertEqual(json.loads(self.req("/api/arm", {"on": False}).read())["armed"], False)
        self.assertFalse(self.app.armed)
        self.assertEqual(json.loads(self.req("/api/arm?from=phone", {"on": True}).read())["armed"], True)
        self.req("/api/arm", {"on": False})
        self.req("/api/mute", {"for": "rearm"})
        self.assertEqual(self.app.calls, [("mute", None)])
        with self.assertRaises(urllib.error.HTTPError) as e:
            self.req("/api/arm", {"on": True}, ctype="text/plain")   # a cross-site form can't do this
        self.assertEqual(e.exception.code, 415)
        e.exception.close()
        with self.assertRaises(urllib.error.HTTPError) as e:
            self.req("/api/thumb/..%2Fconfig")
        self.assertEqual(e.exception.code, 404)
        e.exception.close()


if __name__ == "__main__":
    unittest.main()


class OutputsTests(unittest.TestCase):
    """The three outputs: old configs carry over; the USB card falls back to the laptop; one playback per sink."""

    def test_old_config_carries_over(self):
        from notifymotion.config import parse
        c = parse({"audio": {"speaker": "usb"},
                   "zone": {"sound": {"sound": "doorbell", "speaker": ""}},
                   "line": {"sound": {"sound": "doorbell", "speaker": "alsa_output.pci-0000_00_1f.3"}},
                   "health": {"offline_sound": {"speaker": "usb"}},
                   "dvr": {"send_zone": True, "send_line": False}})
        self.assertEqual(c.zone.sound.outputs, ["usb", "dvr"])
        self.assertEqual(c.line.sound.outputs, ["laptop"])
        self.assertEqual(c.health.offline_sound.outputs, ["usb"])

    def test_new_config_and_bad_outputs(self):
        from notifymotion.config import parse
        warn: list[str] = []
        c = parse({"zone": {"sound": {"outputs": ["dvr", "laptop"]}},
                   "line": {"sound": {"outputs": ["usb", "speaker9"]}},
                   "health": {"offline_sound": {"outputs": []}}}, warn)
        self.assertEqual(c.zone.sound.outputs, ["laptop", "dvr"])
        self.assertEqual(c.line.sound.outputs, ["usb", "dvr"])    # the default
        self.assertEqual(c.health.offline_sound.outputs, [])
        self.assertTrue(any("line.sound.outputs" in w for w in warn))

    def player(self, sinks, **audio):
        from notifymotion.audio import SoundPlayer
        from notifymotion.config import AudioCfg
        with mock.patch("notifymotion.audio.list_sinks", return_value=sinks):
            p = SoundPlayer(AudioCfg(**audio), Path(tempfile.mkdtemp()))
        return p

    LAPTOP = {"name": "alsa_output.pci-0000_00_1f.3.analog-stereo", "description": "Built-in", "state": "", "mute": False}
    USB = {"name": "alsa_output.usb-C-Media.analog-stereo", "description": "UGREEN", "state": "", "mute": False}

    def test_targets_and_fallback(self):
        from notifymotion.audio import NOWHERE
        p = self.player([self.LAPTOP, self.USB])
        self.assertEqual(p.target_for("usb"), self.USB["name"])
        self.assertEqual(p.target_for("laptop"), self.LAPTOP["name"])
        p.sinks = [self.LAPTOP]                                    # unplugged
        self.assertEqual(p.target_for("usb"), self.LAPTOP["name"])
        self.assertIs(p.target_for("usb", ("laptop", "usb")), NOWHERE)   # the laptop rings it already
        p.cfg.usb_fallback = False
        self.assertIs(p.target_for("usb"), NOWHERE)
        self.assertFalse(p.speaker_status("usb")["connected"])

    def test_play_on_both_and_stop(self):
        p = self.player([self.LAPTOP, self.USB], lead_in_ms=0)
        with mock.patch("notifymotion.audio._Playback.start"):
            names = p.play("zone", "doorbell", 0.5, "once", ["laptop", "usb", "dvr"])
            self.assertEqual(sorted(names), ["Built-in", "UGREEN"])
            self.assertEqual(p.playing, {"zone"})
            p.sinks = [self.LAPTOP]                                # unplugged: only one playback, on the laptop
            self.assertEqual(p.play("line", "doorbell", 0.5, "once", ["laptop", "usb"]), ["Built-in"])
            self.assertEqual(p.play("test", "doorbell", 0.5, "once", ["dvr"]), [])
        with mock.patch("notifymotion.audio._Playback.stop") as stop:
            p.stop()
        self.assertEqual(stop.call_count, 3)
        self.assertEqual(p.playing, set())

    def test_laptop_volume_put_back(self):
        p = self.player([self.LAPTOP, self.USB], laptop_volume=80)
        calls = []

        def run(args, timeout=5.0):
            calls.append(args)
            if args[1] == "get-sink-volume":
                return "Volume: front-left: 26214 /  40% / -23.88 dB"
            if args[1] == "get-sink-mute":
                return "Mute: yes"
            return ""
        with mock.patch("notifymotion.audio._run", side_effect=run):
            p.prepare(self.LAPTOP["name"])
            p.prepare(self.USB["name"])
            self.assertIn(["pactl", "set-sink-volume", self.LAPTOP["name"], "80%"], calls)
            self.assertIn(["pactl", "set-sink-volume", self.USB["name"], "100%"], calls)
            p._give_back(self.LAPTOP["name"])
        self.assertIn(["pactl", "set-sink-volume", self.LAPTOP["name"], "26214"], calls)
        self.assertEqual(calls[-1], ["pactl", "set-sink-mute", self.LAPTOP["name"], "1"])
