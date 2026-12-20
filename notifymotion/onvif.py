# SPDX-License-Identifier: GPL-3.0-or-later
"""ONVIF for the DVR channel: enough of Profile S for a DVR/NVR to add NotifyMotion as an IP camera and take
its alarms (Python stdlib only: http.server + ElementTree). Ported from the Mac app. The picture is Frigate's
go2rtc H.264 copy of the camera (rtsp://<laptop>:8554/<camera>_dvr); the snapshot is Frigate's latest.jpg.

Device service: clock, capabilities, services, device info, network interface. Media service: one profile
(1280×720 H.264, 15 fps) and its RTSP address; a snapshot (JPEG over HTTP). Events: a motion alarm under
both topics DVRs listen for (tns1:VideoSource/MotionAlarm and tns1:RuleEngine/CellMotionDetector/Motion),
by pull-point (CreatePullPointSubscription + PullMessages) or push (Subscribe → Notify). "Motion" here is a
NotifyMotion trigger (zone or line, after the second look); it ends MOTION_HOLD seconds after the last one.

Every request needs the username and password (WS-Security UsernameToken, digest or text, or HTTP
Digest/Basic) except the few ONVIF allows before login (clock, capabilities, services). Setting requests a DVR
sends (time, encoder settings) are answered as done and ignored: the stream is fixed. The password is never
logged."""
from __future__ import annotations

import base64
import hmac
import hashlib
import ipaddress
import logging
import os
import re
import socket
import threading
import time
import http.client
import urllib.parse
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import VERSION

log = logging.getLogger("notifymotion.dvr")

REALM = "NotifyMotion"


def _md5(s: str) -> str:
    return hashlib.md5(s.encode()).hexdigest()

def _auth_params(value: str) -> dict[str, str]:
    return {k.lower(): (v1 if v1 else v2) for k, v1, v2 in re.findall(r'(\w+)=(?:"([^"]*)"|([^\s,]*))', value)}

def same(a: str, b: str) -> bool:
    """Constant-time compare that also takes non-ASCII text."""
    return hmac.compare_digest(a.encode(), b.encode())

def http_authorized(method: str, header: str, username: str, password: str, nonce: str) -> bool:
    """An Authorization header (Basic, or Digest against our nonce) with this username and password."""
    if not header:
        return False
    scheme, _, value = header.partition(" ")
    if scheme.lower() == "basic":
        try:
            user, _, pw = base64.b64decode(value.strip()).decode().partition(":")
        except (ValueError, UnicodeDecodeError):
            return False
        return same(user, username) and same(pw, password)
    if scheme.lower() == "digest":
        p = _auth_params(value)
        if not same(p.get("username", ""), username) or p.get("nonce") != nonce:
            return False
        ha1 = _md5(f"{username}:{REALM}:{password}")
        ha2 = _md5(f"{method}:{p.get('uri', '')}")
        if p.get("qop"):
            want = _md5(f"{ha1}:{nonce}:{p.get('nc', '')}:{p.get('cnonce', '')}:{p['qop']}:{ha2}")
        else:
            want = _md5(f"{ha1}:{nonce}:{ha2}")
        return same(want, p.get("response", ""))
    return False


MOTION_HOLD = 5.0          # s the alarm stays on after the last trigger
DEFAULT_TERMINATION = 60   # s a subscription lives without Renew
MAX_TERMINATION = 3600
MAX_SUBSCRIPTIONS = 16
MAX_PULL_WAIT = 30.0       # s a PullMessages may wait for an event
MAX_BODY = 256 * 1024
MAX_MESSAGE_LIMIT = 100  # messages one PullMessages may take

NS = {
    "s": "http://www.w3.org/2003/05/soap-envelope",
    "tds": "http://www.onvif.org/ver10/device/wsdl",
    "trt": "http://www.onvif.org/ver10/media/wsdl",
    "tev": "http://www.onvif.org/ver10/events/wsdl",
    "tt": "http://www.onvif.org/ver10/schema",
    "wsnt": "http://docs.oasis-open.org/wsn/b-2",
    "wsa": "http://www.w3.org/2005/08/addressing",
    "wstop": "http://docs.oasis-open.org/wsn/t-1",
    "tns1": "http://www.onvif.org/ver10/topics",
    "ter": "http://www.onvif.org/ver10/error",
    "wsse": "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd",
    "wsu": "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd",
}
XMLNS = " ".join(f'xmlns:{k}="{v}"' for k, v in NS.items())
PRE_AUTH = {"GetSystemDateAndTime", "GetCapabilities", "GetServices", "GetServiceCapabilities", "GetWsdlUrl",
            "GetHostname", "GetEndpointReference"}
IGNORED_SETS = {"SetSystemDateAndTime", "SetNTP", "SetVideoEncoderConfiguration", "SetVideoSourceConfiguration",
                "SetHostname", "SetDNS", "SetSynchronizationPoint", "SetScopes", "SetImagingSettings"}

PROFILE, VSOURCE, VSC, VEC, VAC = "profile_1", "vs", "vsc", "vec", "vac"
TOPIC_ALARM = "tns1:VideoSource/MotionAlarm"
TOPIC_CELL = "tns1:RuleEngine/CellMotionDetector/Motion"
DIALECT = "http://www.onvif.org/ver10/tev/topicExpression/ConcreteSet"


@dataclass
class StreamInfo:
    width: int = 1280
    height: int = 720
    fps: int = 15
    bitrate_kbps: int = 2500
    rtsp_port: int = 8554
    rtsp_path: str = "/hikvision_dvr"


# MARK: - Helpers


def utc(t: float | None = None) -> str:
    return datetime.fromtimestamp(time.time() if t is None else t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_duration(text: str | None) -> float | None:
    """xs:duration (PT10S, PT1M, PT1H, P1D) → seconds; None if it isn't one."""
    m = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(\d+(?:\.\d+)?S)?)?", (text or "").strip())
    if not m or not any(m.groups()):
        return None
    d, h, mi, se = (float(g.rstrip("S")) if g else 0.0 for g in m.groups())
    return d * 86400 + h * 3600 + mi * 60 + se


def parse_termination(text: str | None, now: float) -> float:
    """InitialTerminationTime / TerminationTime: a duration or an absolute time → seconds since the epoch,
    kept between 10 s and MAX_TERMINATION from now."""
    secs = DEFAULT_TERMINATION
    s = (text or "").strip()
    dur = parse_duration(s)
    if dur is not None:
        secs = dur
    elif s:
        try:
            secs = datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp() - now
        except ValueError:
            pass
    return now + min(max(secs, 10), MAX_TERMINATION)


def ws_security_ok(header: ET.Element | None, username: str, password: str) -> bool | None:
    """WS-Security UsernameToken → True/False; None when the request has none."""
    if header is None:
        return None
    tok = header.find(".//wsse:UsernameToken", NS)
    if tok is None:
        return None
    user = (tok.findtext("wsse:Username", "", NS) or "").strip()
    pw = tok.find("wsse:Password", NS)
    given = (pw.text or "").strip() if pw is not None else ""
    if not same(user, username):
        return False
    if pw is not None and pw.get("Type", "").endswith("#PasswordText"):
        return same(given, password)
    try:
        nonce = base64.b64decode(tok.findtext("wsse:Nonce", "", NS) or "")
    except ValueError:
        return False
    created = tok.findtext("wsu:Created", "", NS) or ""
    want = base64.b64encode(hashlib.sha1(nonce + created.encode() + password.encode()).digest()).decode()
    return same(given, want)


def lan_address() -> str:
    """This laptop's address on the LAN (the interface of the default route); "" without a network. A UDP connect
    sends nothing: it only asks the routing table."""
    for probe in ("192.168.0.1", "10.0.0.1", "8.8.8.8"):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect((probe, 9))
                ip = s.getsockname()[0]
                if ip and not ip.startswith("127.") and ip != "0.0.0.0":
                    return ip
        except OSError:
            continue
    return ""


def local_mac() -> str:
    n = uuid.getnode()
    return ":".join(f"{(n >> s) & 0xFF:02x}" for s in range(40, -1, -8))


def posix_tz() -> str:
    off = -time.timezone if not time.localtime().tm_isdst else -time.altzone  # seconds east of UTC
    sign = "-" if off >= 0 else "+"  # POSIX TZ counts west as positive
    off = abs(off)
    return f"LOC{sign}{off // 3600}" + (f":{off % 3600 // 60:02d}" if off % 3600 else "")


# MARK: - Motion events


@dataclass
class Subscription:
    id: str
    expires: float
    consumer: str | None = None          # push (Subscribe): where Notify goes; None = pull point
    queue: list = field(default_factory=list)


@dataclass
class Episode:
    """One "alarm on": how its Notify fared at each push subscriber, for the snapshots it belongs to."""
    pending: int = 0
    delivered: int = 0
    pulls: int = 0
    errors: list = field(default_factory=list)
    result: str | None = None
    callbacks: list = field(default_factory=list)

    def outcome(self) -> str:
        if self.delivered:
            return "alarm received"
        if self.errors:
            return f"alarm not delivered ({short_reason(self.errors[0])})"
        if self.pulls:
            return "alarm sent (the DVR picks it up)"
        return "not sent, no DVR is subscribed to alarms"


class MotionEvents:
    """The alarm state and its subscribers. `trigger()` from the UI thread; pulls wait on `cond`."""

    def __init__(self):
        self.cond = threading.Condition()
        self.state = False
        self.since = time.time()
        self._off_at = 0.0
        self.subs: dict[str, Subscription] = {}
        self._stop = threading.Event()
        self._push_q: list[tuple[str, bytes]] = []
        self._episode = Episode(result="not sent, no DVR is subscribed to alarms")
        self.undelivered: dict[str, str] = {}  # DVR host:port → why its last alarm didn't get there
        self._push_wake = threading.Event()
        threading.Thread(target=self._timer, name="onvif-motion", daemon=True).start()
        threading.Thread(target=self._pusher, name="onvif-push", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        self._push_wake.set()
        with self.cond:
            self.cond.notify_all()

    def trigger(self, on_result=None) -> None:
        """`on_result(text)` (any thread) learns whether the DVR got this alarm: once every push subscriber has
        answered, or at once when the alarm was already on and that is known."""
        with self.cond:
            self._off_at = time.monotonic() + MOTION_HOLD
            if not self.state:
                self._set(True)
            ep = self._episode
            if on_result is not None and ep.result is None:
                ep.callbacks.append(on_result)
                on_result = None
        if on_result is not None:
            on_result(ep.result)

    def end(self) -> None:
        """End the motion alarm now (Stop / Mute), not MOTION_HOLD seconds after the last trigger."""
        with self.cond:
            if self.state:
                self._set(False)

    def _timer(self) -> None:
        while not self._stop.wait(0.25):
            with self.cond:
                if self.state and time.monotonic() >= self._off_at:
                    self._set(False)
                now = time.time()
                for sid in [k for k, s in self.subs.items() if s.expires < now]:
                    del self.subs[sid]
                    log.info("ONVIF subscription %s expired", sid[:8])

    def _set(self, on: bool) -> None:  # with cond held
        self.state, self.since = on, time.time()
        log.info("ONVIF motion alarm %s", "on" if on else "off")
        ep = Episode() if on else None
        for s in self.subs.values():
            self._deliver(s, "Changed", ep)
        if ep is not None:
            if ep.pending == 0:
                ep.result = ep.outcome()
            self._episode = ep
        self.cond.notify_all()

    def _deliver(self, s: Subscription, op: str, ep: Episode | None = None) -> None:  # with cond held
        msgs = notification_messages(self.state, self.since, op)
        if s.consumer:
            self._push_q.append((s.consumer, notify_envelope(msgs).encode(), ep))
            self._push_wake.set()
            if ep is not None:
                ep.pending += 1
        else:
            s.queue.append(msgs)
            if ep is not None:
                ep.pulls += 1

    def subscribe(self, termination: float, consumer: str | None = None) -> Subscription | None:
        with self.cond:
            if len(self.subs) >= MAX_SUBSCRIPTIONS:
                oldest = min(self.subs.values(), key=lambda x: x.expires)
                del self.subs[oldest.id]
            s = Subscription(uuid.uuid4().hex, termination, consumer)
            self.subs[s.id] = s
            self._deliver(s, "Initialized")  # ONVIF: a new subscriber is told the current state
            return s

    def resync(self, sid: str) -> None:
        with self.cond:
            if sid in self.subs:
                self._deliver(self.subs[sid], "Initialized")

    def pull(self, sid: str, wait: float, limit: int) -> list[str] | None:
        """Messages for a pull point (waits up to `wait` s for one); None when the subscription is unknown."""
        deadline = time.monotonic() + min(max(wait, 0), MAX_PULL_WAIT)
        with self.cond:
            while True:
                s = self.subs.get(sid)
                if s is None:
                    return None
                if s.queue or self._stop.is_set():
                    break
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                self.cond.wait(left)
            out, s.queue = s.queue[:max(limit, 1)], s.queue[max(limit, 1):]
            return out

    def _pusher(self) -> None:
        last_error: dict[str, str] = {}  # per DVR: log a failure once, and when it works again
        while not self._stop.is_set():
            self._push_wake.wait(1.0)
            self._push_wake.clear()
            with self.cond:
                q, self._push_q = self._push_q, []
            for url, body, ep in q:
                host = urllib.parse.urlsplit(url).netloc
                err = post_notify(url, body)
                if err and last_error.get(host) != err:
                    log.warning("ONVIF alarm to %s not delivered: %s", host, err)
                elif not err and last_error.get(host):
                    log.info("ONVIF alarm to %s delivered again", host)
                last_error[host] = err
                done = []
                with self.cond:
                    if err:
                        self.undelivered[host] = err
                    else:
                        self.undelivered.pop(host, None)
                    if ep is not None:
                        ep.pending -= 1
                        if err:
                            ep.errors.append(err)
                        else:
                            ep.delivered += 1
                        if ep.pending == 0:
                            ep.result = ep.outcome()
                            done, ep.callbacks = ep.callbacks, []
                for cb in done:
                    try:
                        cb(ep.result)
                    except Exception:  # noqa: BLE001
                        log.exception("alarm result callback failed")

    def delivery_problems(self) -> list[str]:
        """Why alarms don't reach a DVR that is still subscribed, one line per DVR (empty when all is well)."""
        with self.cond:
            hosts = {urllib.parse.urlsplit(s.consumer).netloc for s in self.subs.values() if s.consumer}
            return [delivery_problem(h, e) for h, e in self.undelivered.items() if h in hosts]


def short_reason(err: str) -> str:
    return err


def delivery_problem(host: str, err: str) -> str:
    return f"alarms can't reach {host.rsplit(':', 1)[0]}: {err}"


def post_notify(url: str, body: bytes) -> str:
    """POST a Notify; "" when the DVR took it. A Hikvision DVR answers 200 and then resets the connection
    (curl shows both): a reset once the whole request is sent counts as delivered."""
    parts = urllib.parse.urlsplit(url)
    conn = http.client.HTTPConnection(parts.hostname, parts.port or 80, timeout=3)
    try:
        conn.request("POST", (parts.path or "/") + (f"?{parts.query}" if parts.query else ""), body,
                     {"Content-Type": "application/soap+xml; charset=utf-8"})
        try:
            status = conn.getresponse().status
        except (ConnectionResetError, http.client.RemoteDisconnected):
            return ""
        return "" if 200 <= status < 300 else f"HTTP {status}"
    except OSError as e:
        return str(e)
    finally:
        conn.close()


def notification_messages(state: bool, since: float, op: str) -> str:
    v = "true" if state else "false"
    t = utc(since)
    return (
        f'<wsnt:NotificationMessage><wsnt:Topic Dialect="{DIALECT}">{TOPIC_ALARM}</wsnt:Topic><wsnt:Message>'
        f'<tt:Message UtcTime="{t}" PropertyOperation="{op}"><tt:Source><tt:SimpleItem Name="Source" Value="{VSOURCE}"/>'
        f'</tt:Source><tt:Data><tt:SimpleItem Name="State" Value="{v}"/></tt:Data></tt:Message></wsnt:Message>'
        f'</wsnt:NotificationMessage>'
        f'<wsnt:NotificationMessage><wsnt:Topic Dialect="{DIALECT}">{TOPIC_CELL}</wsnt:Topic><wsnt:Message>'
        f'<tt:Message UtcTime="{t}" PropertyOperation="{op}"><tt:Source>'
        f'<tt:SimpleItem Name="VideoSourceConfigurationToken" Value="{VSC}"/>'
        f'<tt:SimpleItem Name="VideoAnalyticsConfigurationToken" Value="{VAC}"/>'
        f'<tt:SimpleItem Name="Rule" Value="MyMotionDetectorRule"/></tt:Source>'
        f'<tt:Data><tt:SimpleItem Name="IsMotion" Value="{v}"/></tt:Data></tt:Message></wsnt:Message>'
        f'</wsnt:NotificationMessage>')


def envelope(body: str, action: str = "") -> str:
    head = f"<s:Header><wsa:Action>{action}</wsa:Action></s:Header>" if action else ""
    return f'<?xml version="1.0" encoding="UTF-8"?>\n<s:Envelope {XMLNS}>{head}<s:Body>{body}</s:Body></s:Envelope>'


def notify_envelope(msgs: str) -> str:
    return envelope(f"<wsnt:Notify>{msgs}</wsnt:Notify>", "http://docs.oasis-open.org/wsn/bw-2/NotificationConsumer/Notify")


def fault(code: str, reason: str, sub: str = "ter:ActionNotSupported") -> str:
    """A SOAP fault; `sub` may nest subcodes, outer first: "ter:InvalidArgVal/ter:NoConfig"."""
    subs = sub.split("/")
    nested = "".join(f"<s:Subcode><s:Value>{x}</s:Value>" for x in subs) + "</s:Subcode>" * len(subs)
    return envelope(f"<s:Fault><s:Code><s:Value>s:{code}</s:Value>{nested}"
                    f"</s:Code><s:Reason><s:Text xml:lang=\"en\">{_xml(reason)}</s:Text></s:Reason></s:Fault>")


# MARK: - Server


class OnvifServer:
    def __init__(self, port: int, username: str, password: str, stream: StreamInfo, snapshot=None,
                 host: str = "0.0.0.0", name: str = "NotifyMotion"):
        self.port, self.host = port, host
        self.username, self.password = username, password
        self.stream = stream
        self.snapshot = snapshot                # () -> JPEG bytes or None
        self.name = name
        self.events = MotionEvents()
        self.clients: set[str] = set()          # addresses seen, to log each DVR's first request once
        self.unsupported: set[str] = set()      # operations asked for that we don't have, logged once each
        self.unknown_subs: set[str] = set()     # subscription ids asked for that don't exist, logged once each
        self._nonce = os.urandom(16).hex()
        self._httpd: ThreadingHTTPServer | None = None
        self.serial = hashlib.sha1(local_mac().encode()).hexdigest()[:12].upper()

    def start(self) -> None:
        """Raises OSError when the port is taken."""
        server = self

        class Handler(_Handler):
            onvif = server

        self._httpd = ThreadingHTTPServer((self.host, self.port), Handler)
        self._httpd.daemon_threads = True
        threading.Thread(target=self._httpd.serve_forever, kwargs={"poll_interval": 0.5}, name="onvif-http",
                         daemon=True).start()
        log.info("DVR channel: ONVIF on port %d", self.port)

    def stop(self) -> None:
        self.events.stop()
        if self._httpd:
            self._httpd.shutdown()
            self._httpd.server_close()

    def trigger(self, on_result=None) -> None:
        self.events.trigger(on_result)

    # MARK: - Requests

    def handle(self, path: str, body: bytes, http_auth: str, local_ip: str, client_ip: str = "") -> tuple[int, str]:
        if b"<!DOCTYPE" in body or b"<!ENTITY" in body:
            return 400, fault("Sender", "DTDs are not accepted", "ter:InvalidArgVal")
        try:
            root = ET.fromstring(body)
        except ET.ParseError:
            return 400, fault("Sender", "Not a SOAP request", "ter:InvalidArgVal")
        req = root.find("s:Body", NS)
        req = req[0] if req is not None and len(req) else None
        if req is None:
            return 400, fault("Sender", "Empty body", "ter:InvalidArgVal")
        ns, _, op = req.tag[1:].partition("}") if req.tag.startswith("{") else ("", "", req.tag)
        if op not in PRE_AUTH:
            ws = ws_security_ok(root.find("s:Header", NS), self.username, self.password)
            if ws is False or (ws is None and not http_authorized("POST", http_auth, self.username, self.password, self._nonce)):
                if ws is None and not http_auth:    # no login at all: the first step of an HTTP Digest login
                    log.debug("ONVIF: %s from %s without a login: asked for one", op, client_ip)
                else:
                    log.warning("ONVIF: %s from %s refused: wrong username or password", op, client_ip)
                return (401 if ws is None else 400), fault("Sender", "Sender not Authorized", "ter:NotAuthorized")
        base = f"http://{local_ip}:{self.port}"
        try:
            return 200, envelope(self._dispatch(ns, op, req, path, base, local_ip, client_ip))
        except _Fault as f:
            return 400, fault("Sender", f.args[0], f.args[1] if len(f.args) > 1 else "ter:InvalidArgVal")

    def _dispatch(self, ns: str, op: str, req: ET.Element, path: str, base: str, ip: str, client: str = "") -> str:
        if op in IGNORED_SETS and op != "SetSynchronizationPoint":
            pfx = {NS["tds"]: "tds", NS["trt"]: "trt"}.get(ns, "tds")
            return f"<{pfx}:{op}Response/>"
        fn = getattr(self, f"op_{op}", None)
        if fn is None:
            if op not in self.unsupported:      # DVRs ask for these at every connect: say so once
                self.unsupported.add(op)
                log.info("ONVIF: %s not supported", op)
            raise _Fault(f"{op} is not supported", "ter:ActionNotSupported")
        return fn(req=req, ns=ns, path=path, base=base, ip=ip, client=client)

    # Device

    def op_GetSystemDateAndTime(self, **_) -> str:
        now = time.time()
        u, l = datetime.fromtimestamp(now, timezone.utc), datetime.fromtimestamp(now)

        def dt(x):
            return (f"<tt:Time><tt:Hour>{x.hour}</tt:Hour><tt:Minute>{x.minute}</tt:Minute><tt:Second>{x.second}</tt:Second>"
                    f"</tt:Time><tt:Date><tt:Year>{x.year}</tt:Year><tt:Month>{x.month}</tt:Month><tt:Day>{x.day}</tt:Day></tt:Date>")
        return ("<tds:GetSystemDateAndTimeResponse><tds:SystemDateAndTime><tt:DateTimeType>NTP</tt:DateTimeType>"
                f"<tt:DaylightSavings>{'true' if time.localtime().tm_isdst else 'false'}</tt:DaylightSavings>"
                f"<tt:TimeZone><tt:TZ>{posix_tz()}</tt:TZ></tt:TimeZone><tt:UTCDateTime>{dt(u)}</tt:UTCDateTime>"
                f"<tt:LocalDateTime>{dt(l)}</tt:LocalDateTime></tds:SystemDateAndTime></tds:GetSystemDateAndTimeResponse>")

    def op_GetCapabilities(self, base, **_) -> str:
        return ("<tds:GetCapabilitiesResponse><tds:Capabilities>"
                f"<tt:Device><tt:XAddr>{base}/onvif/device_service</tt:XAddr>"
                "<tt:Network><tt:IPFilter>false</tt:IPFilter><tt:ZeroConfiguration>false</tt:ZeroConfiguration>"
                "<tt:IPVersion6>false</tt:IPVersion6><tt:DynDNS>false</tt:DynDNS></tt:Network>"
                "<tt:System><tt:DiscoveryResolve>false</tt:DiscoveryResolve><tt:DiscoveryBye>false</tt:DiscoveryBye>"
                "<tt:RemoteDiscovery>false</tt:RemoteDiscovery><tt:SystemBackup>false</tt:SystemBackup>"
                "<tt:SystemLogging>false</tt:SystemLogging><tt:FirmwareUpgrade>false</tt:FirmwareUpgrade>"
                "<tt:SupportedVersions><tt:Major>2</tt:Major><tt:Minor>60</tt:Minor></tt:SupportedVersions></tt:System>"
                "</tt:Device>"
                f"<tt:Events><tt:XAddr>{base}/onvif/events_service</tt:XAddr>"
                "<tt:WSSubscriptionPolicySupport>false</tt:WSSubscriptionPolicySupport>"
                "<tt:WSPullPointSupport>true</tt:WSPullPointSupport>"
                "<tt:WSPausableSubscriptionManagerInterfaceSupport>false</tt:WSPausableSubscriptionManagerInterfaceSupport>"
                "</tt:Events>"
                f"<tt:Media><tt:XAddr>{base}/onvif/media_service</tt:XAddr><tt:StreamingCapabilities>"
                "<tt:RTPMulticast>false</tt:RTPMulticast><tt:RTP_TCP>true</tt:RTP_TCP><tt:RTP_RTSP_TCP>true</tt:RTP_RTSP_TCP>"
                "</tt:StreamingCapabilities></tt:Media>"
                "</tds:Capabilities></tds:GetCapabilitiesResponse>")

    def _service_caps(self, which: str) -> str:
        if which == "tds":
            return ('<tds:Capabilities><tds:Network IPFilter="false" ZeroConfiguration="false" IPVersion6="false" '
                    'DynDNS="false" NTP="0" HostnameFromDHCP="false"/><tds:Security UsernameToken="true" '
                    'HttpDigest="true"/><tds:System DiscoveryResolve="false" DiscoveryBye="false" '
                    'RemoteDiscovery="false" SystemBackup="false" SystemLogging="false" FirmwareUpgrade="false"/>'
                    '</tds:Capabilities>')
        if which == "trt":
            return ('<trt:Capabilities SnapshotUri="true" Rotation="false"><trt:ProfileCapabilities '
                    'MaximumNumberOfProfiles="1"/><trt:StreamingCapabilities RTPMulticast="false" RTP_TCP="true" '
                    'RTP_RTSP_TCP="true" NonAggregateControl="false"/></trt:Capabilities>')
        return ('<tev:Capabilities WSSubscriptionPolicySupport="false" WSPausableSubscriptionManagerInterfaceSupport='
                f'"false" MaxNotificationProducers="{MAX_SUBSCRIPTIONS}" MaxPullPoints="{MAX_SUBSCRIPTIONS}" '
                'PersistentNotificationStorage="false"/>')

    def op_GetServices(self, req, base, **_) -> str:
        caps = (req.findtext("tds:IncludeCapability", "false", NS) or "").strip().lower() == "true"
        out = []
        for pfx, path in (("tds", "device_service"), ("trt", "media_service"), ("tev", "events_service")):
            out.append(f"<tds:Service><tds:Namespace>{NS[pfx]}</tds:Namespace>"
                       f"<tds:XAddr>{base}/onvif/{path}</tds:XAddr>"
                       + (self._service_caps(pfx) if caps else "")
                       + "<tds:Version><tt:Major>2</tt:Major><tt:Minor>60</tt:Minor></tds:Version></tds:Service>")
        return "<tds:GetServicesResponse>" + "".join(out) + "</tds:GetServicesResponse>"

    def op_GetServiceCapabilities(self, ns, **_) -> str:
        pfx = {NS["trt"]: "trt", NS["tev"]: "tev"}.get(ns, "tds")
        return f"<{pfx}:GetServiceCapabilitiesResponse>{self._service_caps(pfx)}</{pfx}:GetServiceCapabilitiesResponse>"

    def op_GetDeviceInformation(self, **_) -> str:
        return ("<tds:GetDeviceInformationResponse><tds:Manufacturer>NotifyMotion</tds:Manufacturer>"
                f"<tds:Model>NotifyMotion DVR channel</tds:Model><tds:FirmwareVersion>{VERSION}</tds:FirmwareVersion>"
                f"<tds:SerialNumber>{self.serial}</tds:SerialNumber><tds:HardwareId>1</tds:HardwareId>"
                "</tds:GetDeviceInformationResponse>")

    def op_GetHostname(self, **_) -> str:
        return (f"<tds:GetHostnameResponse><tds:HostnameInformation><tt:FromDHCP>false</tt:FromDHCP>"
                f"<tt:Name>{_xml(socket.gethostname().split('.')[0])}</tt:Name></tds:HostnameInformation></tds:GetHostnameResponse>")

    def op_GetScopes(self, **_) -> str:
        scopes = ["onvif://www.onvif.org/type/video_encoder", "onvif://www.onvif.org/Profile/Streaming",
                  f"onvif://www.onvif.org/name/{_xml(self.name.replace(' ', '_'))}", "onvif://www.onvif.org/hardware/NotifyMotion"]
        return ("<tds:GetScopesResponse>" + "".join(
            f"<tds:Scopes><tt:ScopeDef>Fixed</tt:ScopeDef><tt:ScopeItem>{s}</tt:ScopeItem></tds:Scopes>" for s in scopes)
            + "</tds:GetScopesResponse>")

    def op_GetNetworkInterfaces(self, ip, **_) -> str:
        return ('<tds:GetNetworkInterfacesResponse><tds:NetworkInterfaces token="eth0"><tt:Enabled>true</tt:Enabled>'
                f"<tt:Info><tt:Name>eth0</tt:Name><tt:HwAddress>{local_mac()}</tt:HwAddress><tt:MTU>1500</tt:MTU></tt:Info>"
                "<tt:IPv4><tt:Enabled>true</tt:Enabled><tt:Config><tt:Manual><tt:Address>"
                f"{ip}</tt:Address><tt:PrefixLength>24</tt:PrefixLength></tt:Manual><tt:DHCP>false</tt:DHCP></tt:Config>"
                "</tt:IPv4></tds:NetworkInterfaces></tds:GetNetworkInterfacesResponse>")

    def op_GetDNS(self, **_) -> str:
        return "<tds:GetDNSResponse><tds:DNSInformation><tt:FromDHCP>true</tt:FromDHCP></tds:DNSInformation></tds:GetDNSResponse>"

    def op_GetNTP(self, **_) -> str:
        return "<tds:GetNTPResponse><tds:NTPInformation><tt:FromDHCP>false</tt:FromDHCP></tds:NTPInformation></tds:GetNTPResponse>"

    def op_GetNetworkProtocols(self, **_) -> str:
        return ("<tds:GetNetworkProtocolsResponse>"
                f"<tds:NetworkProtocols><tt:Name>HTTP</tt:Name><tt:Enabled>true</tt:Enabled><tt:Port>{self.port}</tt:Port></tds:NetworkProtocols>"
                f"<tds:NetworkProtocols><tt:Name>RTSP</tt:Name><tt:Enabled>true</tt:Enabled><tt:Port>{self.stream.rtsp_port}</tt:Port></tds:NetworkProtocols>"
                "</tds:GetNetworkProtocolsResponse>")

    def op_GetRelayOutputs(self, **_) -> str:
        return "<tds:GetRelayOutputsResponse/>"

    def op_GetUsers(self, **_) -> str:
        return (f"<tds:GetUsersResponse><tds:User><tt:Username>{_xml(self.username)}</tt:Username>"
                "<tt:UserLevel>Administrator</tt:UserLevel></tds:User></tds:GetUsersResponse>")

    def op_SystemReboot(self, **_) -> str:
        return "<tds:SystemRebootResponse><tds:Message>Not rebooting: NotifyMotion is a service</tds:Message></tds:SystemRebootResponse>"

    # Media

    def _vsc(self, tag: str = "tt:VideoSourceConfiguration") -> str:
        s = self.stream
        return (f'<{tag} token="{VSC}"><tt:Name>VideoSource</tt:Name><tt:UseCount>1</tt:UseCount>'
                f'<tt:SourceToken>{VSOURCE}</tt:SourceToken><tt:Bounds x="0" y="0" width="{s.width}" height="{s.height}"/></{tag}>')

    def _vec(self, tag: str = "tt:VideoEncoderConfiguration") -> str:
        s = self.stream
        return (f'<{tag} token="{VEC}"><tt:Name>MainStream</tt:Name><tt:UseCount>1</tt:UseCount><tt:Encoding>H264</tt:Encoding>'
                f"<tt:Resolution><tt:Width>{s.width}</tt:Width><tt:Height>{s.height}</tt:Height></tt:Resolution>"
                f"<tt:Quality>5</tt:Quality><tt:RateControl><tt:FrameRateLimit>{s.fps}</tt:FrameRateLimit>"
                f"<tt:EncodingInterval>1</tt:EncodingInterval><tt:BitrateLimit>{s.bitrate_kbps}</tt:BitrateLimit></tt:RateControl>"
                f"<tt:H264><tt:GovLength>{s.fps}</tt:GovLength><tt:H264Profile>Main</tt:H264Profile></tt:H264>"
                "<tt:Multicast><tt:Address><tt:Type>IPv4</tt:Type><tt:IPv4Address>0.0.0.0</tt:IPv4Address></tt:Address>"
                "<tt:Port>0</tt:Port><tt:TTL>0</tt:TTL><tt:AutoStart>false</tt:AutoStart></tt:Multicast>"
                f"<tt:SessionTimeout>PT60S</tt:SessionTimeout></{tag}>")

    def _profile(self, tag: str) -> str:
        return (f'<{tag} token="{PROFILE}" fixed="true"><tt:Name>MainStream</tt:Name>{self._vsc()}{self._vec()}</{tag}>')

    def _check_profile(self, req) -> None:
        tok = (req.findtext("trt:ProfileToken", "", NS) or "").strip()
        if tok and tok != PROFILE:
            raise _Fault("No such profile", "ter:NoProfile")

    def op_GetProfiles(self, **_) -> str:
        return f"<trt:GetProfilesResponse>{self._profile('trt:Profiles')}</trt:GetProfilesResponse>"

    def op_GetProfile(self, req, **_) -> str:
        self._check_profile(req)
        return f"<trt:GetProfileResponse>{self._profile('trt:Profile')}</trt:GetProfileResponse>"

    def op_GetVideoSources(self, **_) -> str:
        s = self.stream
        return (f'<trt:GetVideoSourcesResponse><trt:VideoSources token="{VSOURCE}"><tt:Framerate>{s.fps}</tt:Framerate>'
                f"<tt:Resolution><tt:Width>{s.width}</tt:Width><tt:Height>{s.height}</tt:Height></tt:Resolution>"
                "</trt:VideoSources></trt:GetVideoSourcesResponse>")

    def op_GetVideoSourceConfigurations(self, **_) -> str:
        return f"<trt:GetVideoSourceConfigurationsResponse>{self._vsc('trt:Configurations')}</trt:GetVideoSourceConfigurationsResponse>"

    def op_GetVideoSourceConfiguration(self, **_) -> str:
        return f"<trt:GetVideoSourceConfigurationResponse>{self._vsc('trt:Configuration')}</trt:GetVideoSourceConfigurationResponse>"

    def op_GetCompatibleVideoSourceConfigurations(self, **_) -> str:
        return (f"<trt:GetCompatibleVideoSourceConfigurationsResponse>{self._vsc('trt:Configurations')}"
                "</trt:GetCompatibleVideoSourceConfigurationsResponse>")

    def op_GetVideoEncoderConfigurations(self, **_) -> str:
        return f"<trt:GetVideoEncoderConfigurationsResponse>{self._vec('trt:Configurations')}</trt:GetVideoEncoderConfigurationsResponse>"

    def op_GetVideoEncoderConfiguration(self, **_) -> str:
        return f"<trt:GetVideoEncoderConfigurationResponse>{self._vec('trt:Configuration')}</trt:GetVideoEncoderConfigurationResponse>"

    def op_GetCompatibleVideoEncoderConfigurations(self, **_) -> str:
        return (f"<trt:GetCompatibleVideoEncoderConfigurationsResponse>{self._vec('trt:Configurations')}"
                "</trt:GetCompatibleVideoEncoderConfigurationsResponse>")

    def op_GetVideoEncoderConfigurationOptions(self, **_) -> str:
        s = self.stream
        return ("<trt:GetVideoEncoderConfigurationOptionsResponse><trt:Options>"
                "<tt:QualityRange><tt:Min>1</tt:Min><tt:Max>5</tt:Max></tt:QualityRange><tt:H264>"
                f"<tt:ResolutionsAvailable><tt:Width>{s.width}</tt:Width><tt:Height>{s.height}</tt:Height></tt:ResolutionsAvailable>"
                f"<tt:GovLengthRange><tt:Min>{s.fps}</tt:Min><tt:Max>{s.fps}</tt:Max></tt:GovLengthRange>"
                f"<tt:FrameRateRange><tt:Min>{s.fps}</tt:Min><tt:Max>{s.fps}</tt:Max></tt:FrameRateRange>"
                "<tt:EncodingIntervalRange><tt:Min>1</tt:Min><tt:Max>1</tt:Max></tt:EncodingIntervalRange>"
                "<tt:H264ProfilesSupported>Main</tt:H264ProfilesSupported></tt:H264>"
                "</trt:Options></trt:GetVideoEncoderConfigurationOptionsResponse>")

    def op_GetAudioSources(self, **_) -> str:
        return "<trt:GetAudioSourcesResponse/>"

    def op_GetAudioEncoderConfigurations(self, **_) -> str:
        return "<trt:GetAudioEncoderConfigurationsResponse/>"

    def op_GetAudioEncoderConfiguration(self, **_) -> str:
        raise _Fault("No audio: there is no audio encoder configuration", "ter:InvalidArgVal/ter:NoConfig")

    def op_GetAudioEncoderConfigurationOptions(self, **_) -> str:
        return "<trt:GetAudioEncoderConfigurationOptionsResponse><trt:Options/></trt:GetAudioEncoderConfigurationOptionsResponse>"

    def op_GetAudioSourceConfigurations(self, **_) -> str:
        return "<trt:GetAudioSourceConfigurationsResponse/>"

    def op_GetStreamUri(self, req, ip, **_) -> str:
        self._check_profile(req)
        s = self.stream
        return (f"<trt:GetStreamUriResponse><trt:MediaUri><tt:Uri>rtsp://{ip}:{s.rtsp_port}{s.rtsp_path}</tt:Uri>"
                "<tt:InvalidAfterConnect>false</tt:InvalidAfterConnect><tt:InvalidAfterReboot>false</tt:InvalidAfterReboot>"
                "<tt:Timeout>PT0S</tt:Timeout></trt:MediaUri></trt:GetStreamUriResponse>")

    def op_GetSnapshotUri(self, req, base, **_) -> str:
        self._check_profile(req)
        return (f"<trt:GetSnapshotUriResponse><trt:MediaUri><tt:Uri>{base}/snapshot.jpg</tt:Uri>"
                "<tt:InvalidAfterConnect>false</tt:InvalidAfterConnect><tt:InvalidAfterReboot>false</tt:InvalidAfterReboot>"
                "<tt:Timeout>PT0S</tt:Timeout></trt:MediaUri></trt:GetSnapshotUriResponse>")

    # Events

    def op_GetEventProperties(self, **_) -> str:
        bool_item = '<tt:SimpleItemDescription Name="{n}" Type="xs:boolean"/>'
        tok = '<tt:SimpleItemDescription Name="{n}" Type="tt:ReferenceToken"/>'
        return ("<tev:GetEventPropertiesResponse>"
                "<tev:TopicNamespaceLocation>http://www.onvif.org/onvif/ver10/topics/topicns.xml</tev:TopicNamespaceLocation>"
                "<wsnt:FixedTopicSet>true</wsnt:FixedTopicSet><wstop:TopicSet>"
                '<tns1:VideoSource><MotionAlarm wstop:topic="true"><tt:MessageDescription IsProperty="true">'
                f"<tt:Source>{tok.format(n='Source')}</tt:Source><tt:Data>{bool_item.format(n='State')}</tt:Data>"
                "</tt:MessageDescription></MotionAlarm></tns1:VideoSource>"
                '<tns1:RuleEngine><CellMotionDetector><Motion wstop:topic="true"><tt:MessageDescription IsProperty="true">'
                f"<tt:Source>{tok.format(n='VideoSourceConfigurationToken')}{tok.format(n='VideoAnalyticsConfigurationToken')}"
                '<tt:SimpleItemDescription Name="Rule" Type="xs:string"/></tt:Source>'
                f"<tt:Data>{bool_item.format(n='IsMotion')}</tt:Data></tt:MessageDescription></Motion></CellMotionDetector>"
                "</tns1:RuleEngine></wstop:TopicSet>"
                f"<wsnt:TopicExpressionDialect>{DIALECT}</wsnt:TopicExpressionDialect>"
                "<wsnt:TopicExpressionDialect>http://docs.oasis-open.org/wsn/t-1/TopicExpression/Concrete</wsnt:TopicExpressionDialect>"
                "<tev:MessageContentFilterDialect>http://www.onvif.org/ver10/tev/messageContentFilter/ItemFilter</tev:MessageContentFilterDialect>"
                "<tev:MessageContentSchemaLocation>http://www.onvif.org/onvif/ver10/schema/onvif.xsd</tev:MessageContentSchemaLocation>"
                "</tev:GetEventPropertiesResponse>")

    def op_CreatePullPointSubscription(self, req, base, **_) -> str:
        now = time.time()
        s = self.events.subscribe(parse_termination(req.findtext("tev:InitialTerminationTime", "", NS), now))
        log.info("ONVIF pull-point subscription %s", s.id[:8])
        return ("<tev:CreatePullPointSubscriptionResponse><tev:SubscriptionReference>"
                f"<wsa:Address>{base}/onvif/subscription/{s.id}</wsa:Address></tev:SubscriptionReference>"
                f"<wsnt:CurrentTime>{utc(now)}</wsnt:CurrentTime><wsnt:TerminationTime>{utc(s.expires)}</wsnt:TerminationTime>"
                "</tev:CreatePullPointSubscriptionResponse>")

    def op_Subscribe(self, req, base, client="", **_) -> str:
        consumer = (req.findtext("wsnt:ConsumerReference/wsa:Address", "", NS) or "").strip()
        if not consumer.lower().startswith("http://"):
            raise _Fault("ConsumerReference must be an http:// address", "ter:InvalidArgVal")
        if not consumer_allowed(consumer, client):
            log.warning("ONVIF: push subscription to %s from %s refused", consumer, client or "?")
            raise _Fault("ConsumerReference must be the subscriber's own LAN address", "ter:InvalidArgVal")
        now = time.time()
        s = self.events.subscribe(parse_termination(req.findtext("wsnt:InitialTerminationTime", "", NS), now), consumer)
        log.info("ONVIF push subscription %s", s.id[:8])
        return ("<wsnt:SubscribeResponse><wsnt:SubscriptionReference>"
                f"<wsa:Address>{base}/onvif/subscription/{s.id}</wsa:Address></wsnt:SubscriptionReference>"
                f"<wsnt:CurrentTime>{utc(now)}</wsnt:CurrentTime><wsnt:TerminationTime>{utc(s.expires)}</wsnt:TerminationTime>"
                "</wsnt:SubscribeResponse>")

    def _sub(self, path: str) -> Subscription:
        sid = path.rstrip("/").rsplit("/", 1)[-1]
        with self.events.cond:
            s = self.events.subs.get(sid) if "/subscription/" in path else None
        if s is None:
            # Usually one from before a restart (the DVR then subscribes again) or one that expired: say it once
            if sid not in self.unknown_subs:
                if len(self.unknown_subs) > 64:
                    self.unknown_subs.clear()
                self.unknown_subs.add(sid)
                log.info("ONVIF: subscription %s is unknown (from before a restart, or expired): the DVR should "
                         "subscribe again", sid[:8])
            raise _Fault("No such subscription", "ter:InvalidArgVal/ter:ResourceUnknown")
        return s

    def op_PullMessages(self, req, path, **_) -> str:
        s = self._sub(path)
        wait = parse_duration(req.findtext("tev:Timeout", "", NS))
        wait = 10.0 if wait is None else wait
        try:
            limit = int((req.findtext("tev:MessageLimit", "10", NS) or "10").strip() or 10)
        except ValueError:
            raise _Fault("MessageLimit must be a whole number", "ter:InvalidArgVal") from None
        limit = min(max(limit, 1), MAX_MESSAGE_LIMIT)
        with self.events.cond:
            s.expires = max(s.expires, time.time() + DEFAULT_TERMINATION)  # a pulling DVR is alive
        msgs = self.events.pull(s.id, min(wait, MAX_PULL_WAIT), limit)
        if msgs is None:
            raise _Fault("No such subscription", "ter:InvalidArgVal")
        now = time.time()
        return (f"<tev:PullMessagesResponse><tev:CurrentTime>{utc(now)}</tev:CurrentTime>"
                f"<tev:TerminationTime>{utc(s.expires)}</tev:TerminationTime>{''.join(msgs)}</tev:PullMessagesResponse>")

    def op_Renew(self, req, path, **_) -> str:
        s = self._sub(path)
        now = time.time()
        expires = parse_termination(req.findtext("wsnt:TerminationTime", "", NS), now)
        with self.events.cond:
            s.expires = expires
        return (f"<wsnt:RenewResponse><wsnt:TerminationTime>{utc(s.expires)}</wsnt:TerminationTime>"
                f"<wsnt:CurrentTime>{utc(now)}</wsnt:CurrentTime></wsnt:RenewResponse>")

    def op_Unsubscribe(self, path, **_) -> str:
        try:
            s = self._sub(path)
        except _Fault:                          # already gone (a restart, or expired): what was asked for is done
            return "<wsnt:UnsubscribeResponse/>"
        with self.events.cond:
            self.events.subs.pop(s.id, None)
            self.events.cond.notify_all()
        log.info("ONVIF subscription %s ended", s.id[:8])
        return "<wsnt:UnsubscribeResponse/>"

    def op_SetSynchronizationPoint(self, path, **_) -> str:
        if "/subscription/" in path:
            self.events.resync(self._sub(path).id)
        return "<tev:SetSynchronizationPointResponse/>"


class _Fault(Exception):
    pass


# Faults that are the right answer, not a problem: an operation we don't have (no OSD), a configuration that
# doesn't exist (no audio), a subscription from before a restart; and a refused login, which handle() logs
# itself (a wrong password) or which is the normal first step of a Digest login. Not worth an "-> HTTP" warning.
EXPECTED_FAULTS = re.compile(r"<s:Value>ter:(?:ActionNotSupported|NoConfig|ResourceUnknown|NotAuthorized)</s:Value>")


def consumer_allowed(url: str, client: str) -> bool:
    """Push alarms only to the subscriber itself, or to another private LAN address (some DVRs announce another
    interface's address): never to public, loopback, unspecified, multicast or link-local addresses, nor to names."""
    host = urllib.parse.urlsplit(url).hostname or ""
    if client and host == client:
        return True
    try:
        a = ipaddress.ip_address(host)
    except ValueError:
        return False
    return a.is_private and not (a.is_loopback or a.is_unspecified or a.is_multicast or a.is_link_local or a.is_reserved)


def _xml(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


class _Handler(BaseHTTPRequestHandler):
    onvif: OnvifServer
    protocol_version = "HTTP/1.1"
    server_version = "NotifyMotion"
    sys_version = ""

    def log_message(self, fmt, *args) -> None:  # http.server's own access log: off
        pass

    def _send(self, code: int, body: bytes, ctype: str, extra=()) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _challenge(self) -> list[tuple[str, str]]:
        o = self.onvif
        return [("WWW-Authenticate", f'Digest realm="{REALM}", nonce="{o._nonce}", qop="auth"')]

    def do_POST(self) -> None:
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        if n < 0:
            self._send(400, b"", "text/plain")
            self.close_connection = True
            return
        if n > MAX_BODY:
            self._send(413, b"", "text/plain")
            self.close_connection = True
            return
        body = self.rfile.read(n)
        ip = self.client_address[0]
        op = re.search(rb"<(?:[\w.-]+:)?Body[^>]*>\s*<(?:[\w.-]+:)?(\w+)", body)
        op = op.group(1).decode() if op else "?"
        if ip not in self.onvif.clients:
            self.onvif.clients.add(ip)
            log.info("ONVIF: first request from %s (%s %s)", ip, op, self.path)
        try:
            code, text = self.onvif.handle(self.path, body, self.headers.get("Authorization", ""),
                                           self.connection.getsockname()[0], ip)
        except Exception:  # noqa: BLE001  a bug must not look like a network problem to the DVR
            log.exception("ONVIF: %s from %s failed", op, ip)
            code, text = 500, fault("Receiver", "Internal error", "ter:Action")
        if code != 200 and not EXPECTED_FAULTS.search(text):
            log.warning("ONVIF: %s from %s -> HTTP %d", op, ip, code)
        self._send(code, text.encode(), "application/soap+xml; charset=utf-8",
                   self._challenge() if code == 401 else ())

    def do_GET(self) -> None:
        o = self.onvif
        if self.path.split("?")[0] != "/snapshot.jpg" or o.snapshot is None:
            self._send(404, b"", "text/plain")
            return
        if not http_authorized("GET", self.headers.get("Authorization", ""), o.username, o.password, o._nonce):
            self._send(401, b"", "text/plain", self._challenge())
            return
        jpeg = o.snapshot()
        if jpeg is None:
            self._send(503, b"", "text/plain")
            return
        self._send(200, jpeg, "image/jpeg")
