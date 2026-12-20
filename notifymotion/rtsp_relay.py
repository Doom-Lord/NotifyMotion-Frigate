# SPDX-License-Identifier: GPL-3.0-or-later
"""Feeds NotifyMotion's RTSP server (rtsp_server) from Frigate's go2rtc stream: an RTSP client (stdlib only,
RTP over TCP) that turns go2rtc's RTP back into whole access units. go2rtc packs SPS and PPS into STAP-A packets
and starts a new viewer mid-GOP; here every NAL is unpacked, and the parameter sets go in front of each keyframe.

It connects only while a DVR wants the picture (a viewer playing, or a DESCRIBE in the last IDLE_AFTER s), so
go2rtc's ffmpeg isn't kept running for nobody. Reconnects with backoff when go2rtc goes away."""
from __future__ import annotations

import base64
import logging
import re
import socket
import struct
import threading
import time

log = logging.getLogger("notifymotion.dvr")

USER_AGENT = "NotifyMotion relay"
IDLE_AFTER = 30.0          # s without a viewer before the relay lets go of go2rtc
READ_TIMEOUT = 10.0        # s without data: go2rtc's stream is gone
KEEPALIVE = 20.0           # s between GET_PARAMETERs (go2rtc's session timeout is 60 s)
BACKOFF = (1, 2, 5, 10)    # s between reconnects
OUTAGE_WARN = 60.0         # s go2rtc's stream may be away before it's a warning (Frigate restarts in ~20 s)
MAX_AU = 4 << 20           # bytes: a broken stream doesn't grow one access unit forever


def nal_type(nal: bytes) -> int:
    return nal[0] & 0x1F


def parse_sprop(sdp: str) -> tuple[bytes, bytes] | None:
    """SPS and PPS from an SDP's sprop-parameter-sets, if there."""
    m = re.search(r"sprop-parameter-sets=([A-Za-z0-9+/=]+),([A-Za-z0-9+/=]+)", sdp)
    if not m:
        return None
    try:
        sps, pps = base64.b64decode(m.group(1)), base64.b64decode(m.group(2))
    except ValueError:
        return None
    return (sps, pps) if sps and pps and nal_type(sps) == 7 and nal_type(pps) == 8 else None


def track_url(base: str, sdp: str) -> str:
    """The video track's control URL (absolute, or relative to the stream's URL)."""
    video = sdp.split("m=video", 1)[-1].split("\nm=", 1)[0]
    m = re.search(r"a=control:(\S+)", video)
    ctrl = m.group(1) if m else ""
    if not ctrl or ctrl == "*":
        return base
    return ctrl if ctrl.startswith("rtsp://") else base.rstrip("/") + "/" + ctrl


class Depacketizer:
    """RTP (RFC 6184: single NAL, STAP-A, FU-A) → access units. `push` returns finished (nals, rtp_ts) pairs; an
    access unit ends at the marker bit or when the timestamp changes. A lost packet drops the access unit."""

    def __init__(self):
        self.nals: list[bytes] = []
        self.ts: int | None = None
        self.fu: bytearray | None = None
        self.seq: int | None = None
        self.broken = False
        self.size = 0

    def push(self, pkt: bytes) -> list[tuple[list[bytes], int]]:
        if len(pkt) < 13 or pkt[0] >> 6 != 2:
            return []
        cc, ext, pad = pkt[0] & 0x0F, pkt[0] & 0x10, pkt[0] & 0x20
        marker = bool(pkt[1] & 0x80)
        seq, ts = struct.unpack("!HI", pkt[2:8])
        off = 12 + 4 * cc
        if ext:
            if len(pkt) < off + 4:
                return []
            off += 4 + 4 * struct.unpack("!H", pkt[off + 2:off + 4])[0]
        end = len(pkt) - (pkt[-1] if pad else 0)
        payload = pkt[off:end]
        out = []
        if self.ts is not None and ts != self.ts:
            out += self._finish()
        if self.seq is not None and seq != (self.seq + 1) & 0xFFFF:
            self.broken = True                  # a packet is missing: this access unit can't be decoded
            self.fu = None
        self.seq, self.ts = seq, ts
        if payload:
            self._payload(payload)
        if marker:
            out += self._finish()
        return out

    def _add(self, nal: bytes) -> None:
        if nal:
            self.nals.append(nal)
            self.size += len(nal)
            if self.size > MAX_AU:
                self.broken = True

    def _payload(self, p: bytes) -> None:
        t = nal_type(p)
        if 1 <= t <= 23:
            self._add(bytes(p))
        elif t == 24:                           # STAP-A: 16-bit size, NAL, …
            i = 1
            while i + 2 <= len(p):
                n = struct.unpack("!H", p[i:i + 2])[0]
                if i + 2 + n > len(p):          # a NAL cut short: this access unit can't be decoded
                    self.broken = True
                    break
                self._add(bytes(p[i + 2:i + 2 + n]))
                i += 2 + n
        elif t == 28 and len(p) >= 2:           # FU-A
            start, stop = p[1] & 0x80, p[1] & 0x40
            if start:
                self.fu = bytearray([(p[0] & 0xE0) | (p[1] & 0x1F)]) + p[2:]
            elif self.fu is not None:
                self.fu += p[2:]
            if stop and self.fu is not None:
                self._add(bytes(self.fu))
                self.fu = None

    def _finish(self) -> list[tuple[list[bytes], int]]:
        nals, ts, broken = self.nals, self.ts, self.broken
        self.nals, self.fu, self.broken, self.size = [], None, False, 0
        if broken or not nals or ts is None:
            return []
        return [(nals, ts)]


class ParamSets:
    """Keeps the newest SPS/PPS and puts them in front of every keyframe that comes without them."""

    def __init__(self, params: tuple[bytes, bytes] | None = None):
        self.sps, self.pps = params if params else (None, None)

    def fix(self, nals: list[bytes]) -> list[bytes]:
        for n in nals:
            if nal_type(n) == 7:
                self.sps = n
            elif nal_type(n) == 8:
                self.pps = n
        types = [nal_type(n) for n in nals]
        if 5 not in types or self.sps is None or self.pps is None:
            return nals
        body = [n for n in nals if nal_type(n) not in (7, 8, 9)]   # AUD, SPS, PPS go in front, in order
        aud = [n for n in nals if nal_type(n) == 9][:1]
        return aud + [self.sps, self.pps] + body


class RtspRelay:
    def __init__(self, server, source_url: str):
        self.server = server
        self.url = source_url
        self._stop = threading.Event()
        self._sock: socket.socket | None = None
        self.connected = False
        self.error: str | None = None
        self._down_since: float | None = None   # monotonic time the current outage began
        self._warned = False                    # its warning is out

    def start(self) -> None:
        threading.Thread(target=self._run, name="rtsp-relay", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        s = self._sock
        if s is not None:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def wanted(self) -> bool:
        return self.server.viewers > 0 or time.monotonic() - self.server.wanted_at < IDLE_AFTER

    def _run(self) -> None:
        failures = 0
        while not self._stop.is_set():
            if not self.wanted():
                self._down_since, self._warned = None, False
                self._stop.wait(0.2)
                continue
            try:
                self._session()
                failures = 0
            except (OSError, ValueError) as e:
                if self._stop.is_set():
                    break
                self.error = str(e) or type(e).__name__
                wait = BACKOFF[min(failures, len(BACKOFF) - 1)]
                failures += 1
                self._failed(wait)
                self._stop.wait(wait)
            finally:
                self.connected = False
                self.server.clear_params()

    def _failed(self, wait: int) -> None:
        """Log a failed attempt: info while go2rtc may just be restarting (with Frigate), one warning once the
        outage has lasted OUTAGE_WARN, then info again until it's back."""
        now = time.monotonic()
        if self._down_since is None:
            self._down_since = now
        down = now - self._down_since
        if down >= OUTAGE_WARN and not self._warned:
            self._warned = True
            log.warning("DVR relay: go2rtc stream %s away for %d s: %s (trying every %d s)", self.url, down,
                        self.error, BACKOFF[-1])
        else:
            log.info("DVR relay: go2rtc stream %s: %s (again in %d s)", self.url, self.error, wait)

    # MARK: one RTSP session with go2rtc

    def _session(self) -> None:
        m = re.match(r"rtsp://([^/:]+)(?::(\d+))?", self.url)
        if not m:
            raise ValueError(f"not an rtsp:// URL: {self.url}")
        host, port = m.group(1), int(m.group(2) or 554)
        with socket.create_connection((host, port), timeout=READ_TIMEOUT) as s:
            self._sock = s
            self._cseq, self._buf = 0, b""
            _, sdp = self._request(s, "DESCRIBE", self.url, ["Accept: application/sdp"])
            params = parse_sprop(sdp)
            if params:
                self.server.set_params(*params)
            hdrs, _ = self._request(s, "SETUP", track_url(self.url, sdp),
                                    ["Transport: RTP/AVP/TCP;unicast;interleaved=0-1"])
            session = hdrs.get("session", "").split(";")[0].strip()
            if not session:
                raise ValueError("go2rtc gave no session")
            self._request(s, "PLAY", self.url, [f"Session: {session}", "Range: npt=0.000-"])
            self.connected, self.error = True, None
            if self._down_since is not None:
                log.info("DVR relay: connected to %s (away for %d s)", self.url, time.monotonic() - self._down_since)
            else:
                log.info("DVR relay: connected to %s", self.url)
            self._down_since, self._warned = None, False
            self._pump(s, session, params)
        log.info("DVR relay: let go of %s (no DVR watching)", self.url)

    def _pump(self, s: socket.socket, session: str, params) -> None:
        depack, fixer = Depacketizer(), ParamSets(params)
        ts0: int | None = None
        next_keepalive = time.monotonic() + KEEPALIVE
        while not self._stop.is_set():
            now = time.monotonic()
            if not self.wanted():
                try:
                    self._send(s, "TEARDOWN", self.url, [f"Session: {session}"])
                except OSError:
                    pass
                return
            if now >= next_keepalive:
                next_keepalive = now + KEEPALIVE
                self._send(s, "GET_PARAMETER", self.url, [f"Session: {session}"])
            kind, ch, data = self._read(s)
            if kind != "rtp" or ch != 0:
                continue                         # RTCP, or a reply to our keep-alive
            for nals, ts in depack.push(data):
                nals = fixer.fix(nals)
                if fixer.sps and fixer.pps and self.server._params != (fixer.sps, fixer.pps):
                    self.server.set_params(fixer.sps, fixer.pps)
                if ts0 is None:
                    ts0 = ts
                self.server.send_au(nals, (ts - ts0) & 0xFFFFFFFF)

    # MARK: RTSP plumbing

    def _send(self, s: socket.socket, method: str, url: str, headers: list[str]) -> int:
        self._cseq += 1
        lines = [f"{method} {url} RTSP/1.0", f"CSeq: {self._cseq}", f"User-Agent: {USER_AGENT}", *headers]
        s.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        return self._cseq

    def _request(self, s: socket.socket, method: str, url: str, headers: list[str]) -> tuple[dict, str]:
        cseq = self._send(s, method, url, headers)
        while True:
            kind, hdrs, body = self._read(s)
            if kind == "reply" and hdrs.get("cseq") == str(cseq):
                status = hdrs.get(":status", "")
                if not status.startswith("200"):
                    raise ValueError(f"{method}: {status or 'no answer'}")
                return hdrs, body

    def _fill(self, s: socket.socket, n: int) -> None:
        while len(self._buf) < n:
            chunk = s.recv(65536)
            if not chunk:
                raise ConnectionError("go2rtc closed the connection")
            self._buf += chunk

    def _read(self, s: socket.socket):
        """The next thing from go2rtc: ("rtp", channel, packet) or ("reply", headers, body)."""
        self._fill(s, 1)
        if self._buf[:1] == b"$":
            self._fill(s, 4)
            ch, n = self._buf[1], struct.unpack("!H", self._buf[2:4])[0]
            self._fill(s, 4 + n)
            pkt, self._buf = self._buf[4:4 + n], self._buf[4 + n:]
            return "rtp", ch, pkt
        while b"\r\n\r\n" not in self._buf:
            if len(self._buf) > 65536:
                raise ValueError("garbage from go2rtc")
            self._fill(s, len(self._buf) + 1)
        head, self._buf = self._buf.split(b"\r\n\r\n", 1)
        lines = head.decode(errors="replace").split("\r\n")
        hdrs = {":status": lines[0].split(" ", 1)[1] if " " in lines[0] else ""}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                hdrs[k.strip().lower()] = v.strip()
        n = int(hdrs.get("content-length", "0") or 0)
        if not 0 <= n <= 65536:
            raise ValueError(f"bad Content-Length from go2rtc: {n}")
        self._fill(s, n)
        body, self._buf = self._buf[:n], self._buf[n:]
        return "reply", hdrs, body.decode(errors="replace")
