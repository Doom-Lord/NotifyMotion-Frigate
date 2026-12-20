# SPDX-License-Identifier: GPL-3.0-or-later
"""The DVR's RTSP: go2rtc's RTP (STAP-A parameter sets, a viewer started mid-GOP) re-served the way the Mac
app did (SPS and PPS as their own packets in front of each keyframe, a viewer starts at a keyframe)."""
import base64
import socket
import struct
import threading
import time
import unittest
import unittest.mock
from unittest import mock

from notifymotion import rtsp_relay as RL
from notifymotion import rtsp_server as RS

SPS = bytes([0x67, 0x4D, 0x40, 0x1F, 0x95, 0xA0, 0x14, 0x01])
PPS = bytes([0x68, 0xEE, 0x38, 0x80])
IDR = bytes([0x65]) + bytes(range(256)) * 12        # bigger than one packet: FU-A
P = bytes([0x41]) + b"\x11" * 300


def rtp(seq, ts, payload, marker=False):
    return struct.pack("!BBHII", 0x80, (0x80 if marker else 0) | 96, seq & 0xFFFF, ts, 0x1234) + payload


def stap_a(*nals):
    return bytes([0x18]) + b"".join(struct.pack("!H", len(n)) + n for n in nals)


def fu_a(nal, size=1000):
    body, out, first = nal[1:], [], True
    while body:
        chunk, body = body[:size], body[size:]
        out.append(bytes([(nal[0] & 0xE0) | 28, (0x80 if first else 0) | (0x40 if not body else 0) | (nal[0] & 0x1F)])
                   + chunk)
        first = False
    return out


def go2rtc_packets(seq=100, ts=90000):
    """What go2rtc sends a new viewer: a P-frame first, then STAP-A(SPS, PPS) + FU-A IDR, then a P-frame."""
    pkts = [rtp(seq, ts, P, True)]
    seq += 1
    ts += 6000
    pkts.append(rtp(seq, ts, stap_a(SPS, PPS)))
    seq += 1
    frags = fu_a(IDR)
    for i, f in enumerate(frags):
        pkts.append(rtp(seq, ts, f, i == len(frags) - 1))
        seq += 1
    pkts.append(rtp(seq, ts + 6000, P, True))
    return pkts


class Depacketizing(unittest.TestCase):
    def test_access_units_from_go2rtc_packets(self):
        d, aus = RL.Depacketizer(), []
        for p in go2rtc_packets():
            aus += d.push(p)
        self.assertEqual([[RL.nal_type(n) for n in nals] for nals, _ in aus], [[1], [7, 8, 5], [1]])
        self.assertEqual(aus[1][0][2], IDR)                       # FU-A put back together
        self.assertEqual([ts for _, ts in aus], [90000, 96000, 102000])

    def test_timestamp_change_ends_an_access_unit_without_a_marker(self):
        d = RL.Depacketizer()
        self.assertEqual(d.push(rtp(1, 10, P)), [])
        self.assertEqual(d.push(rtp(2, 20, P)), [([P], 10)])

    def test_a_lost_packet_drops_the_access_unit(self):
        d, pkts = RL.Depacketizer(), go2rtc_packets()
        del pkts[3]                                              # a middle FU-A fragment of the IDR
        aus = [au for p in pkts for au in d.push(p)]
        self.assertEqual([[RL.nal_type(n) for n in nals] for nals, _ in aus], [[1], [1]])

    def test_a_cut_short_stap_a_drops_the_access_unit(self):
        d = RL.Depacketizer()
        bad = stap_a(SPS, PPS)[:-2]                              # PPS's length says 4, only 2 bytes follow
        self.assertEqual(d.push(rtp(1, 10, bad, True)), [])
        self.assertEqual(d.push(rtp(2, 20, P, True)), [([P], 20)])

    def test_param_sets_go_in_front_of_every_keyframe(self):
        f = RL.ParamSets((SPS, PPS))
        self.assertEqual(f.fix([IDR]), [SPS, PPS, IDR])
        self.assertEqual(f.fix([P]), [P])
        aud = bytes([0x09, 0xF0])
        self.assertEqual(f.fix([aud, PPS, SPS, IDR]), [aud, SPS, PPS, IDR])
        self.assertEqual(RL.ParamSets().fix([IDR]), [IDR])       # none known yet: as it came

    def test_sdp_helpers(self):
        sdp = (f"v=0\r\nm=video 0 RTP/AVP 96\r\na=fmtp:96 packetization-mode=1; sprop-parameter-sets="
               f"{base64.b64encode(SPS).decode()},{base64.b64encode(PPS).decode()}; profile-level-id=4D401F\r\n"
               "a=control:trackID=0\r\n")
        self.assertEqual(RL.parse_sprop(sdp), (SPS, PPS))
        self.assertIsNone(RL.parse_sprop("v=0\r\n"))
        self.assertEqual(RL.track_url("rtsp://h:8554/s", sdp), "rtsp://h:8554/s/trackID=0")
        self.assertEqual(RL.track_url("rtsp://h:8554/s", sdp.replace("trackID=0", "rtsp://x/y")), "rtsp://x/y")
        self.assertEqual(RL.track_url("rtsp://h:8554/s", "m=video 0\r\n"), "rtsp://h:8554/s")


class OutageLogging(unittest.TestCase):
    """A Frigate restart (go2rtc away ~20 s) is info; a stream away for a minute is one warning."""

    def test_short_outage_is_info_long_one_warns_once(self):
        r = RL.RtspRelay(None, "rtsp://127.0.0.1:8554/x")
        r.error = "DESCRIBE: 404 Not Found"
        clock = [1000.0]
        with mock.patch.object(RL.time, "monotonic", lambda: clock[0]), \
                self.assertLogs("notifymotion.dvr", "INFO") as logs:
            for t in (0, 1, 3, 8, 18, 30, 50):              # back after ~20 s in a Frigate restart: all info
                clock[0] = 1000.0 + t
                r._failed(1)
            self.assertFalse(r._warned)
            for t in (60, 70, 80):
                clock[0] = 1000.0 + t
                r._failed(10)
        levels = [x.split(":", 1)[0] for x in logs.output]
        self.assertEqual(levels.count("WARNING"), 1)
        self.assertIn("away for 60 s", next(x for x in logs.output if x.startswith("WARNING")))


class FakeGo2rtc:
    """Answers DESCRIBE / SETUP / PLAY like go2rtc, then sends `go2rtc_packets` in a loop."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(2)
        self.port = self.sock.getsockname()[1]
        self.agents = []
        self.stop = threading.Event()
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while not self.stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._client, args=(conn,), daemon=True).start()

    def _client(self, conn):
        buf = b""
        sprop = f"{base64.b64encode(SPS).decode()},{base64.b64encode(PPS).decode()}"
        sdp = ("v=0\r\no=- 1 1 IN IP4 0.0.0.0\r\ns=go2rtc/1.9.14\r\nc=IN IP4 0.0.0.0\r\nt=0 0\r\n"
               "m=video 0 RTP/AVP 96\r\na=rtpmap:96 H264/90000\r\n"
               f"a=fmtp:96 packetization-mode=1; sprop-parameter-sets={sprop}; profile-level-id=4D401F\r\n"
               "a=recvonly\r\na=control:trackID=0\r\n").encode()
        try:
            while not self.stop.is_set():
                while b"\r\n\r\n" not in buf:
                    chunk = conn.recv(4096)
                    if not chunk:
                        return
                    buf += chunk
                head, buf = buf.split(b"\r\n\r\n", 1)
                lines = head.decode().split("\r\n")
                method = lines[0].split(" ")[0]
                h = {l.split(":", 1)[0].lower(): l.split(":", 1)[1].strip() for l in lines[1:] if ":" in l}
                self.agents.append(h.get("user-agent"))
                base = f"RTSP/1.0 200 OK\r\nCSeq: {h['cseq']}\r\n"
                if method == "DESCRIBE":
                    conn.sendall((base + f"Content-Type: application/sdp\r\nContent-Length: {len(sdp)}\r\n\r\n").encode() + sdp)
                elif method == "SETUP":
                    conn.sendall((base + "Session: 777;timeout=60\r\nTransport: RTP/AVP/TCP;unicast;interleaved=0-1\r\n\r\n").encode())
                elif method == "PLAY":
                    conn.sendall((base + "Session: 777\r\n\r\n").encode())
                    seq, ts = 100, 90000
                    while not self.stop.is_set():
                        for p in go2rtc_packets(seq, ts):
                            conn.sendall(b"$\x00" + struct.pack("!H", len(p)) + p)
                        seq, ts = seq + 2 + len(fu_a(IDR)) + 1, ts + 18000
                        time.sleep(0.05)
                else:
                    conn.sendall((base + "\r\n").encode())
        except OSError:
            pass
        finally:
            conn.close()

    def close(self):
        self.stop.set()
        self.sock.close()


class DvrClient:
    """A DVR playing NotifyMotion's RTSP over TCP with a Basic login."""

    def __init__(self, port, user="admin", pw="pw"):
        self.s = socket.create_connection(("127.0.0.1", port), 10)
        self.auth = "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()
        self.buf, self.cseq = b"", 0

    def request(self, method, url, extra=""):
        self.cseq += 1
        self.s.sendall(f"{method} {url} RTSP/1.0\r\nCSeq: {self.cseq}\r\nAuthorization: {self.auth}\r\n{extra}\r\n".encode())
        while b"\r\n\r\n" not in self.buf:
            self.buf += self.s.recv(65536)
        head, self.buf = self.buf.split(b"\r\n\r\n", 1)
        n = next((int(l.split(":")[1]) for l in head.decode().split("\r\n") if l.lower().startswith("content-length")), 0)
        while len(self.buf) < n:
            self.buf += self.s.recv(65536)
        body, self.buf = self.buf[:n], self.buf[n:]
        return head.decode(), body.decode()

    def packets(self, count):
        out = []
        while len(out) < count:
            while len(self.buf) < 4:
                self.buf += self.s.recv(65536)
            n = struct.unpack("!H", self.buf[2:4])[0]
            while len(self.buf) < 4 + n:
                self.buf += self.s.recv(65536)
            ch, pkt, self.buf = self.buf[1], self.buf[4:4 + n], self.buf[4 + n:]
            if ch == 0:
                out.append(pkt)
        return out


class EndToEnd(unittest.TestCase):
    def setUp(self):
        self.go2rtc = FakeGo2rtc()
        self.server = RS.RTSPServer(0, "admin", "pw", host="127.0.0.1")
        self.server.start()
        self.port = self.server._sock.getsockname()[1]
        self.relay = RL.RtspRelay(self.server, f"rtsp://127.0.0.1:{self.go2rtc.port}/hikvision_dvr")
        self.relay.start()

    def tearDown(self):
        self.relay.stop()
        self.server.stop()
        self.go2rtc.close()

    def test_dvr_gets_separate_param_sets_and_starts_at_a_keyframe(self):
        self.assertFalse(self.relay.connected)                   # nobody asked: go2rtc left alone
        url = f"rtsp://127.0.0.1:{self.port}/hikvision_dvr"
        c = DvrClient(self.port)
        self.addCleanup(c.s.close)
        head, sdp = c.request("DESCRIBE", url, "Accept: application/sdp\r\n")
        self.assertIn("200 OK", head)
        self.assertIn("a=framerate:15", sdp)
        self.assertIn(f"sprop-parameter-sets={base64.b64encode(SPS).decode()},{base64.b64encode(PPS).decode()}", sdp)
        self.assertNotIn("recvonly", sdp)
        head, _ = c.request("SETUP", url + "/trackID=1", "Transport: RTP/AVP/TCP;unicast;interleaved=0-1\r\n")
        session = next(l.split(":", 1)[1].strip().split(";")[0] for l in head.split("\r\n") if l.startswith("Session"))
        head, _ = c.request("PLAY", url, f"Session: {session}\r\n")
        self.assertIn("RTP-Info:", head)
        pkts = c.packets(12)
        types = [p[12] & 0x1F for p in pkts]
        self.assertEqual(types[:3], [7, 8, 28])                  # SPS, PPS, then the keyframe: no P-frame first
        self.assertEqual(pkts[2][13] & 0x1F, 5)
        self.assertNotIn(24, types)                              # no STAP-A
        self.assertEqual(self.go2rtc.agents[0], RL.USER_AGENT)
        self.assertTrue(self.relay.connected)

    def test_a_bad_content_length_ends_the_connection(self):
        for clen in ("-5", "999999999"):
            with self.subTest(clen=clen):
                c = DvrClient(self.port)
                self.addCleanup(c.s.close)
                head, _ = c.request("OPTIONS", f"rtsp://127.0.0.1:{self.port}/x", f"Content-Length: {clen}\r\n")
                self.assertIn("400", head.split("\r\n")[0])
                c.s.settimeout(5)
                self.assertEqual(c.s.recv(100), b"")             # closed

    def test_a_second_udp_setup_keeps_one_socket(self):
        url = f"rtsp://127.0.0.1:{self.port}/hikvision_dvr/trackID=1"
        c = DvrClient(self.port)
        self.addCleanup(c.s.close)
        ports = []
        for _ in range(2):
            head, _ = c.request("SETUP", url, "Transport: RTP/AVP;unicast;client_port=50000-50001\r\n")
            self.assertIn("200 OK", head)
            ports.append(head.split("server_port=")[1].split("-")[0])
        self.assertEqual(ports[0], ports[1])

    def test_connections_are_capped(self):
        with unittest.mock.patch.object(RS, "MAX_CONNECTIONS", 1):
            a = DvrClient(self.port)
            self.addCleanup(a.s.close)
            a.request("OPTIONS", "rtsp://x/")                    # a is in
            b = socket.create_connection(("127.0.0.1", self.port), 5)
            self.addCleanup(b.close)
            b.settimeout(5)
            self.assertEqual(b.recv(100), b"")                   # b is turned away

    def test_wrong_password_is_refused(self):
        c = DvrClient(self.port, pw="nope")
        self.addCleanup(c.s.close)
        head, _ = c.request("DESCRIBE", f"rtsp://127.0.0.1:{self.port}/hikvision_dvr")
        self.assertIn("401", head.split("\r\n")[0])


if __name__ == "__main__":
    unittest.main()
