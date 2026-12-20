# SPDX-License-Identifier: GPL-3.0-or-later
"""ONVIF DVR channel: the Mac app's tests, run by unittest."""
from __future__ import annotations

import base64
import hashlib
import os
import socket
import threading
import time
import urllib.error
import urllib.request
import inspect
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


from notifymotion import onvif as O
from notifymotion.onvif import NS, OnvifServer, StreamInfo

USER, PW = "admin", "pässword"  # non-ASCII on purpose


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def security(user=USER, pw=PW) -> str:
    nonce = os.urandom(16)
    created = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    digest = base64.b64encode(hashlib.sha1(nonce + created.encode() + pw.encode()).digest()).decode()
    return (f'<s:Header><wsse:Security><wsse:UsernameToken><wsse:Username>{user}</wsse:Username>'
            f'<wsse:Password Type="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0#PasswordDigest">'
            f'{digest}</wsse:Password><wsse:Nonce>{base64.b64encode(nonce).decode()}</wsse:Nonce>'
            f'<wsu:Created>{created}</wsu:Created></wsse:UsernameToken></wsse:Security></s:Header>')


def soap(port, body, path="/onvif/device_service", header=None, timeout=10):
    """→ (HTTP status, parsed Body element)."""
    env = f'<s:Envelope {O.XMLNS}>{security() if header is None else header}<s:Body>{body}</s:Body></s:Envelope>'
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", env.encode(),
                                 {"Content-Type": "application/soap+xml"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            code, data = r.status, r.read()
    except urllib.error.HTTPError as e:
        with e:
            code, data = e.code, e.read()
    return code, ET.fromstring(data).find("s:Body", NS)


def server():
    O.MOTION_HOLD = 0.6
    port = free_port()
    srv = OnvifServer(port, USER, PW, StreamInfo(rtsp_port=8554), snapshot=lambda: b"\xff\xd8JPEG\xff\xd9",
                      host="127.0.0.1")
    srv.start()
    yield srv, port
    srv.stop()


def test_clock_needs_no_login_but_device_info_does(server):
    _, port = server
    code, body = soap(port, "<tds:GetSystemDateAndTime/>", header="")
    assert code == 200 and body.find(".//tt:UTCDateTime/tt:Date/tt:Year", NS).text == str(datetime.now(timezone.utc).year)
    code, body = soap(port, "<tds:GetDeviceInformation/>", header="")
    assert code == 401 and body.find(".//ter:NotAuthorized", NS) is None  # the subcode is text, not an element
    assert "NotAuthorized" in ET.tostring(body).decode()
    code, _ = soap(port, "<tds:GetDeviceInformation/>", header=security(pw="wrong"))
    assert code == 400
    code, body = soap(port, "<tds:GetDeviceInformation/>")
    assert code == 200 and body.findtext(".//tds:Manufacturer", None, NS) == "NotifyMotion"


def test_http_digest_works_instead_of_ws_security(server):
    srv, port = server
    srv.password = "plain-pw"  # urllib's own Digest client is ASCII-only
    mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
    mgr.add_password(None, f"http://127.0.0.1:{port}/", USER, srv.password)
    opener = urllib.request.build_opener(urllib.request.HTTPDigestAuthHandler(mgr))
    env = f'<s:Envelope {O.XMLNS}><s:Body><tds:GetDeviceInformation/></s:Body></s:Envelope>'
    with opener.open(urllib.request.Request(f"http://127.0.0.1:{port}/onvif/device_service", env.encode()), timeout=5) as r:
        assert r.status == 200 and b"NotifyMotion" in r.read()
    with opener.open(f"http://127.0.0.1:{port}/snapshot.jpg", timeout=5) as r:
        assert r.headers["Content-Type"] == "image/jpeg" and r.read().startswith(b"\xff\xd8")
    with _raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(f"http://127.0.0.1:{port}/snapshot.jpg", timeout=5)
    assert e.value.code == 401
    e.value.close()


def test_capabilities_services_profile_and_stream_address(server):
    _, port = server
    _, body = soap(port, '<tds:GetCapabilities><tds:Category>All</tds:Category></tds:GetCapabilities>', header="")
    assert body.findtext(".//tt:Media/tt:XAddr", None, NS) == f"http://127.0.0.1:{port}/onvif/media_service"
    assert body.findtext(".//tt:Events/tt:WSPullPointSupport", None, NS) == "true"
    _, body = soap(port, "<tds:GetServices><tds:IncludeCapability>true</tds:IncludeCapability></tds:GetServices>", header="")
    assert {s.findtext("tds:Namespace", None, NS) for s in body.iter(f"{{{NS['tds']}}}Service")} == {NS["tds"], NS["trt"], NS["tev"]}
    _, body = soap(port, "<trt:GetProfiles/>", "/onvif/media_service")
    prof = body.find(".//trt:Profiles", NS)
    assert prof.get("token") == "profile_1"
    assert prof.findtext(".//tt:Encoding", None, NS) == "H264" and prof.findtext(".//tt:Width", None, NS) == "1280"
    _, body = soap(port, "<trt:GetStreamUri><trt:StreamSetup><tt:Stream>RTP-Unicast</tt:Stream><tt:Transport>"
                         "<tt:Protocol>RTSP</tt:Protocol></tt:Transport></trt:StreamSetup>"
                         "<trt:ProfileToken>profile_1</trt:ProfileToken></trt:GetStreamUri>", "/onvif/media_service")
    assert body.findtext(".//tt:Uri", None, NS) == "rtsp://127.0.0.1:8554/hikvision_dvr"
    code, body = soap(port, "<trt:GetStreamUri><trt:ProfileToken>nope</trt:ProfileToken></trt:GetStreamUri>", "/onvif/media_service")
    assert code == 400 and "NoProfile" in ET.tostring(body).decode()


def test_settings_a_dvr_pushes_are_accepted_and_unknown_requests_fault(server):
    _, port = server
    code, body = soap(port, "<trt:SetVideoEncoderConfiguration/>", "/onvif/media_service")
    assert code == 200 and body.find("trt:SetVideoEncoderConfigurationResponse", NS) is not None
    code, body = soap(port, "<tds:SetSystemDateAndTime/>")
    assert code == 200
    code, body = soap(port, "<tds:GetZeroConfiguration/>")
    assert code == 400 and "ActionNotSupported" in ET.tostring(body).decode()


def test_no_audio_is_answered_the_onvif_way_without_a_warning(server):
    import logging
    _, port = server
    code, body = soap(port, "<trt:GetAudioEncoderConfigurationOptions/>", "/onvif/media_service")
    assert code == 200 and body.find("trt:GetAudioEncoderConfigurationOptionsResponse/trt:Options", NS) is not None
    records = []
    h = logging.Handler(logging.INFO)
    h.emit = records.append
    lg = logging.getLogger("notifymotion.dvr")
    old_level = lg.level
    lg.addHandler(h)
    lg.setLevel(logging.INFO)
    try:
        for _ in range(3):
            code, body = soap(port, "<trt:GetAudioEncoderConfiguration><trt:ConfigurationToken>a</trt:ConfigurationToken>"
                                    "</trt:GetAudioEncoderConfiguration>", "/onvif/media_service")
            assert code == 400
            values = [v.text for v in body.iter(f"{{{NS['s']}}}Value")]
            assert values == ["s:Sender", "ter:InvalidArgVal", "ter:NoConfig"], values
            soap(port, "<trt:GetOSDOptions/>", "/onvif/media_service")
    finally:
        lg.removeHandler(h)
        lg.setLevel(old_level)
    assert not [r for r in records if r.levelno >= logging.WARNING], [r.getMessage() for r in records]
    assert sum("GetOSDOptions not supported" in r.getMessage() for r in records) == 1


def test_a_login_challenge_is_quiet_a_wrong_password_is_not(server):
    import logging
    _, port = server
    records = []
    h = logging.Handler(logging.DEBUG)
    h.emit = records.append
    lg = logging.getLogger("notifymotion.dvr")
    old_level = lg.level
    lg.addHandler(h)
    lg.setLevel(logging.DEBUG)
    try:
        code, _ = soap(port, "<trt:GetProfiles/>", "/onvif/media_service", header="")   # no login: a challenge
        assert code == 401
        loud = [r for r in records if r.levelno >= logging.WARNING]
        assert not loud, [r.getMessage() for r in loud]
        code, _ = soap(port, "<trt:GetProfiles/>", "/onvif/media_service", header=security(pw="nope"))
        assert code == 400
    finally:
        lg.removeHandler(h)
        lg.setLevel(old_level)
    warnings = [r.getMessage() for r in records if r.levelno >= logging.WARNING]
    assert warnings == ["ONVIF: GetProfiles from 127.0.0.1 refused: wrong username or password"], warnings


def test_a_dtd_is_refused(server):
    _, port = server
    req = urllib.request.Request(f"http://127.0.0.1:{port}/onvif/device_service",
                                 b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaa">]><x>&a;</x>')
    with _raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req, timeout=5)
    assert e.value.code == 400
    e.value.close()


def _states(body) -> dict[str, tuple[str, str]]:
    """topic → (PropertyOperation, value) of the newest message per topic."""
    out = {}
    for m in body.iter(f"{{{NS['wsnt']}}}NotificationMessage"):
        topic = m.findtext("wsnt:Topic", None, NS)
        msg = m.find(".//tt:Message", NS)
        out[topic] = (msg.get("PropertyOperation"), msg.find("tt:Data/tt:SimpleItem", NS).get("Value"))
    return out


def test_pull_point_motion_alarm(server):
    srv, port = server
    code, body = soap(port, "<tev:CreatePullPointSubscription><tev:InitialTerminationTime>PT60S"
                            "</tev:InitialTerminationTime></tev:CreatePullPointSubscription>", "/onvif/events_service")
    assert code == 200
    addr = body.findtext(".//wsa:Address", None, NS)
    path = "/" + addr.split("/", 3)[3]
    pull = "<tev:PullMessages><tev:Timeout>PT2S</tev:Timeout><tev:MessageLimit>10</tev:MessageLimit></tev:PullMessages>"
    _, body = soap(port, pull, path)
    assert _states(body) == {O.TOPIC_ALARM: ("Initialized", "false"), O.TOPIC_CELL: ("Initialized", "false")}

    t = time.monotonic()
    _, body = soap(port, pull, path)          # nothing new: waits for its timeout
    assert 1.5 < time.monotonic() - t < 4 and not _states(body)

    threading.Timer(0.3, srv.trigger).start()  # an alarm while the DVR waits
    t = time.monotonic()
    _, body = soap(port, pull, path)
    assert time.monotonic() - t < 1.5
    assert _states(body) == {O.TOPIC_ALARM: ("Changed", "true"), O.TOPIC_CELL: ("Changed", "true")}
    srv.trigger()                              # still on: no second "true"
    _, body = soap(port, pull, path)           # ends MOTION_HOLD after the last trigger
    assert _states(body) == {O.TOPIC_ALARM: ("Changed", "false"), O.TOPIC_CELL: ("Changed", "false")}

    code, body = soap(port, "<wsnt:Renew><wsnt:TerminationTime>PT120S</wsnt:TerminationTime></wsnt:Renew>", path)
    assert code == 200 and body.findtext(".//wsnt:TerminationTime", None, NS)
    code, _ = soap(port, "<wsnt:Unsubscribe/>", path)
    assert code == 200
    code, _ = soap(port, pull, path)
    assert code == 400


def test_a_subscription_from_before_a_restart_is_refused_quietly(server):
    import logging
    _, port = server
    path = "/onvif/subscription/086cfe149e38441da9ccb2ff5f8d4808"     # the old process's: unknown here
    records = []
    h = logging.Handler(logging.INFO)
    h.emit = records.append
    lg = logging.getLogger("notifymotion.dvr")
    old_level = lg.level
    lg.addHandler(h)
    lg.setLevel(logging.INFO)
    try:
        for _ in range(2):
            code, body = soap(port, "<wsnt:Renew><wsnt:TerminationTime>PT60S</wsnt:TerminationTime></wsnt:Renew>", path)
            assert code == 400                 # refused, so the DVR subscribes again
            values = [v.text for v in body.iter(f"{{{NS['s']}}}Value")]
            assert values == ["s:Sender", "ter:InvalidArgVal", "ter:ResourceUnknown"], values
        code, _ = soap(port, "<wsnt:Unsubscribe/>", path)
        assert code == 200                     # already gone: done
    finally:
        lg.removeHandler(h)
        lg.setLevel(old_level)
    assert not [r for r in records if r.levelno >= logging.WARNING], [r.getMessage() for r in records]
    assert sum("is unknown" in r.getMessage() for r in records) == 1


def test_bad_message_limit_is_a_fault_not_a_crash(server):
    _, port = server
    _, body = soap(port, "<tev:CreatePullPointSubscription/>", "/onvif/events_service")
    path = "/" + body.findtext(".//wsa:Address", None, NS).split("/", 3)[3]
    code, body = soap(port, "<tev:PullMessages><tev:Timeout>PT0S</tev:Timeout><tev:MessageLimit>lots"
                            "</tev:MessageLimit></tev:PullMessages>", path)
    assert code == 400 and "MessageLimit" in ET.tostring(body).decode()


def test_bad_content_length_is_refused(server):
    _, port = server
    for value in (b"abc", b"-1"):
        with socket.create_connection(("127.0.0.1", port), timeout=5) as c:
            c.sendall(b"POST /onvif/device_service HTTP/1.1\r\nHost: x\r\nContent-Length: " + value + b"\r\n\r\n")
            assert c.recv(4096).startswith(b"HTTP/1.1 400")


def test_push_consumers_must_be_real_lan_addresses():
    assert O.consumer_allowed("http://192.168.1.20:30960/notify", "192.168.1.20")
    assert O.consumer_allowed("http://192.168.1.21/notify", "192.168.1.20")       # another NIC of the DVR
    assert O.consumer_allowed("http://127.0.0.1:9/notify", "127.0.0.1")             # the subscriber itself
    assert not O.consumer_allowed("http://127.0.0.1:9/notify", "192.168.1.20")
    assert not O.consumer_allowed("http://0.0.0.0/notify", "192.168.1.20")
    assert not O.consumer_allowed("http://169.254.169.254/latest", "192.168.1.20")
    assert not O.consumer_allowed("http://localhost/notify", "192.168.1.20")
    assert not O.consumer_allowed("http://8.8.8.8/notify", "192.168.1.20")             # not on the LAN
    assert O.consumer_allowed("http://10.0.0.5/notify", "192.168.1.20")
    assert "&lt;x&gt;" in O.fault("Sender", "<x>")


def test_subscriptions_expire(server, monkeypatch):
    srv, port = server
    s = srv.events.subscribe(time.time() + 0.3)
    time.sleep(0.9)
    assert s.id not in srv.events.subs


def test_push_subscription_gets_notify(server):
    srv, port = server
    got = []

    class Consumer(BaseHTTPRequestHandler):
        def do_POST(self):
            got.append(self.rfile.read(int(self.headers["Content-Length"])))
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *a):
            pass

    cons = ThreadingHTTPServer(("127.0.0.1", 0), Consumer)
    threading.Thread(target=cons.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{cons.server_address[1]}/events"
        code, _ = soap(port, f"<wsnt:Subscribe><wsnt:ConsumerReference><wsa:Address>{url}</wsa:Address>"
                             "</wsnt:ConsumerReference><wsnt:InitialTerminationTime>PT60S</wsnt:InitialTerminationTime>"
                             "</wsnt:Subscribe>", "/onvif/events_service")
        assert code == 200
        srv.trigger()
        deadline = time.monotonic() + 5
        while len(got) < 3 and time.monotonic() < deadline:  # initial state, on, off
            time.sleep(0.05)
        states = [_states(ET.fromstring(b).find("s:Body", NS))[O.TOPIC_ALARM] for b in got]
        assert states == [("Initialized", "false"), ("Changed", "true"), ("Changed", "false")]
    finally:
        cons.shutdown()
        cons.server_close()


def test_post_notify_counts_a_reset_after_the_reply_as_delivered():
    import struct

    def dvr(reply: bytes) -> int:
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        s.listen()

        def run():
            c, _ = s.accept()
            data = b""
            while not data.endswith(b"<x/>"):  # the whole request, like the DVR
                data += c.recv(65536)
            if reply:
                c.sendall(reply)
            c.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            c.close()  # RST, as the Hikvision DVR does after its 200
            s.close()
        threading.Thread(target=run, daemon=True).start()
        return s.getsockname()[1]

    assert O.post_notify(f"http://127.0.0.1:{dvr(b'HTTP/1.1 200 OK')}/n", b"<x/>") == ""
    assert O.post_notify(f"http://127.0.0.1:{dvr(b'HTTP/1.1 500 Err\r\nContent-Length: 0\r\n\r\n')}/n", b"<x/>") == "HTTP 500"
    closed = free_port()
    assert "refused" in O.post_notify(f"http://127.0.0.1:{closed}/n", b"<x/>")


def test_an_alarm_that_does_not_arrive_shows_in_the_status():
    ev = O.MotionEvents()
    try:
        port = free_port()  # nothing listens: connection refused
        s = ev.subscribe(time.time() + 60, f"http://127.0.0.1:{port}/notify")  # "Initialized" is pushed at once
        deadline = time.monotonic() + 5
        while not ev.delivery_problems() and time.monotonic() < deadline:
            time.sleep(0.05)
        (problem,) = ev.delivery_problems()
        assert problem.startswith("alarms can't reach 127.0.0.1:") and "refused" in problem
        with ev.cond:
            del ev.subs[s.id]
        assert ev.delivery_problems() == []  # a DVR that left isn't reported
    finally:
        ev.stop()
    assert O.delivery_problem("192.168.1.20:30960", "HTTP 500") == "alarms can't reach 192.168.1.20: HTTP 500"


def test_each_alarm_learns_whether_the_dvr_got_it():
    def answer_ok() -> int:
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        s.listen()

        def run():
            while True:
                try:
                    c, _ = s.accept()
                except OSError:
                    return
                with c:
                    c.recv(65536)
                    c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
        threading.Thread(target=run, daemon=True).start()
        return s.getsockname()[1]

    def result_of(ev) -> str:
        got = []
        ev.trigger(got.append)
        deadline = time.monotonic() + 5
        while not got and time.monotonic() < deadline:
            time.sleep(0.02)
        return got[0]

    ev = O.MotionEvents()
    try:
        assert result_of(ev) == "not sent, no DVR is subscribed to alarms"
        assert result_of(ev) == "not sent, no DVR is subscribed to alarms"   # already on: same answer at once
        ev.state = False
        ok = ev.subscribe(time.time() + 60, f"http://127.0.0.1:{answer_ok()}/n")
        assert result_of(ev) == "alarm received"
        assert result_of(ev) == "alarm received"
        with ev.cond:
            ev.state = False
            del ev.subs[ok.id]
        ev.subscribe(time.time() + 60, f"http://127.0.0.1:{free_port()}/n")
        r = result_of(ev)
        assert r.startswith("alarm not delivered (") and "refused" in r
    finally:
        ev.stop()


class _Raised:
    value = None


class _raises:
    def __init__(self, exc):
        self.exc, self.info = exc, _Raised()

    def __enter__(self):
        return self.info

    def __exit__(self, t, v, tb):
        if t is None:
            raise AssertionError(f"{self.exc.__name__} not raised")
        if issubclass(t, self.exc):
            self.info.value = v
            return True
        return False


class OnvifTests(unittest.TestCase):
    pass


def _make(fn):
    params = inspect.signature(fn).parameters

    def run(self):
        hold = O.MOTION_HOLD
        gen = server() if "server" in params else None
        try:
            args = [next(gen)] if gen else []
            if "monkeypatch" in params:
                args.append(None)
            fn(*args)
        finally:
            O.MOTION_HOLD = hold
            if gen:
                next(gen, None)
    return run


for _n, _f in list(globals().items()):
    if _n.startswith("test_") and callable(_f):
        setattr(OnvifTests, _n, _make(_f))
        del globals()[_n]
