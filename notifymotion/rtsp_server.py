# SPDX-License-Identifier: GPL-3.0-or-later
"""NotifyMotion's own RTSP server for the DVR (Python stdlib only), from the Mac app, where this DVR showed the
picture: one live H.264 stream, any number of viewers, the DVR's username and password (Digest or Basic), RTP
over the RTSP TCP connection or over UDP. The picture comes from Frigate's go2rtc (rtsp_relay); with go2rtc's
own RTSP the Hikvision DVR's monitor said "No Link" (it still recorded it and passed it to Hik-Connect).

The relay calls `send_au` with each access unit (NALs without start codes) and its 90 kHz time; every playing
viewer gets it from its own queue and thread, so a slow viewer never holds up the others (its queue overflows →
frames are dropped until the next keyframe). A new viewer starts at a keyframe, with SPS and PPS in front of it,
each NAL in its own packet (single NAL or FU-A: no STAP-A). The password is never logged."""
from __future__ import annotations

import base64
import logging
import os
import queue
import random
import re
import socket
import struct
import threading
import time

from .onvif import REALM, http_authorized

log = logging.getLogger("notifymotion.dvr")

PAYLOAD_TYPE = 96
MAX_PAYLOAD = 1400
QUEUE_FRAMES = 30       # ~2 s at 15 fps; beyond that a viewer skips to the next keyframe
SR_INTERVAL = 5.0       # RTCP sender report, per viewer
DESCRIBE_WAIT = 8.0     # s a DESCRIBE waits for the stream's parameter sets (go2rtc starting its ffmpeg)
MAX_BODY = 65536        # largest request body (RTSP requests from a DVR have none, or a few bytes)
MAX_CONNECTIONS = 32    # RTSP connections at once; DVRs use one or two each


def split_annexb(data: bytes) -> list[bytes]:
    """Annex-B byte stream → NAL units without start codes."""
    out, i, start, n = [], 0, None, len(data)
    while i + 2 < n:
        if data[i] == 0 and data[i + 1] == 0 and data[i + 2] == 1:
            if start is not None:
                out.append(data[start:i].rstrip(b"\x00"))
            i += 3
            start = i
        else:
            i += 1
    if start is not None:
        out.append(data[start:])
    return [x for x in out if x]


def packetize(nal: bytes):
    """RTP payloads for one H.264 NAL (RFC 6184: single NAL unit or FU-A fragments)."""
    if len(nal) <= MAX_PAYLOAD:
        yield nal
        return
    ind, t = (nal[0] & 0xE0) | 28, nal[0] & 0x1F
    body, first = nal[1:], True
    while body:
        chunk, body = body[:MAX_PAYLOAD], body[MAX_PAYLOAD:]
        yield bytes([ind, (0x80 if first else 0) | (0x40 if not body else 0) | t]) + chunk
        first = False


def is_keyframe(nals: list[bytes]) -> bool:
    return any(n[0] & 0x1F == 5 for n in nals)


class Viewer:
    """One SETUP'd session. Sends from its own thread; `push` never blocks."""

    def __init__(self, conn: socket.socket, addr, send_lock: threading.Lock):
        self.conn, self.addr, self.send_lock = conn, addr, send_lock
        self.id = "%08X" % random.getrandbits(32)
        self.ssrc = random.getrandbits(32)
        self.seq = random.getrandbits(16)
        self.ts_base = random.getrandbits(32)
        self.udp: socket.socket | None = None
        self.udp_dest: tuple[str, int] | None = None
        self.interleaved = (0, 1)
        self.q: queue.Queue = queue.Queue(QUEUE_FRAMES)
        self.need_key = True
        self.playing = False
        self.alive = True
        self.packets = 0
        self.octets = 0
        self._last_sr = 0.0
        self._last_ts = 0

    def push(self, nals: list[bytes], ts: int, key: bool) -> None:
        if not self.playing:
            return
        if self.need_key and not key:
            return
        self.need_key = False
        try:
            self.q.put_nowait((nals, ts))
        except queue.Full:  # too slow (Wi-Fi, a busy DVR): drop what's queued and wait for a keyframe
            self._drain()
            self.need_key = True

    def _drain(self) -> None:
        try:
            while True:
                self.q.get_nowait()
        except queue.Empty:
            pass

    def run(self) -> None:
        while self.alive:
            try:
                item = self.q.get(timeout=1.0)
            except queue.Empty:
                continue
            if item is None:
                break
            nals, ts = item
            try:
                self._send_au(nals, ts)
            except OSError as e:
                log.info("viewer %s: send failed (%s)", self.addr[0], e)
                self.close()
                return

    def _send_au(self, nals: list[bytes], ts: int) -> None:
        rtp_ts = (self.ts_base + ts) & 0xFFFFFFFF
        self._last_ts = rtp_ts
        for k, nal in enumerate(nals):
            pieces = list(packetize(nal))
            for j, payload in enumerate(pieces):
                marker = k == len(nals) - 1 and j == len(pieces) - 1
                hdr = struct.pack("!BBHII", 0x80, (0x80 if marker else 0) | PAYLOAD_TYPE, self.seq & 0xFFFF, rtp_ts, self.ssrc)
                self.seq += 1
                self._send(hdr + payload, rtcp=False)
                self.packets += 1
                self.octets += len(payload)
        now = time.monotonic()
        if now - self._last_sr >= SR_INTERVAL:
            self._last_sr = now
            self._send(self._sender_report(), rtcp=True)

    def _sender_report(self) -> bytes:
        ntp = time.time() + 2208988800
        sec = int(ntp)
        frac = int((ntp - sec) * (1 << 32)) & 0xFFFFFFFF
        return struct.pack("!BBHIIIIII", 0x80, 200, 6, self.ssrc, sec & 0xFFFFFFFF, frac, self._last_ts,
                           self.packets & 0xFFFFFFFF, self.octets & 0xFFFFFFFF)

    def _send(self, pkt: bytes, rtcp: bool) -> None:
        if self.udp is not None and self.udp_dest is not None:
            host, port = self.udp_dest
            self.udp.sendto(pkt, (host, port + (1 if rtcp else 0)))
            return
        ch = self.interleaved[1 if rtcp else 0]
        with self.send_lock:
            self.conn.sendall(b"$" + bytes([ch]) + struct.pack("!H", len(pkt)) + pkt)

    def close(self) -> None:
        self.alive = False
        self.playing = False
        self._drain()
        try:
            self.q.put_nowait(None)
        except queue.Full:
            pass
        if self.udp is not None:
            self.udp.close()


class RTSPServer:
    def __init__(self, port: int, username: str, password: str, host: str = "0.0.0.0", on_viewers=None, fps: int = 15):
        self.port, self.host, self.fps = port, host, fps
        self.username, self.password = username, password
        self.on_viewers = on_viewers or (lambda n: None)
        self._sock: socket.socket | None = None
        self._lock = threading.Lock()
        self._viewers: list[Viewer] = []
        self._conns: set[socket.socket] = set()
        self._stop = threading.Event()
        self._params: tuple[bytes, bytes] | None = None  # SPS, PPS
        self._nonce = os.urandom(16).hex()
        self.wanted_at = 0.0                 # monotonic time of the last DESCRIBE: the relay connects on demand

    # MARK: - Encoder side

    @property
    def viewers(self) -> int:
        with self._lock:
            return sum(1 for v in self._viewers if v.playing)

    @property
    def viewer_hosts(self) -> list[str]:
        with self._lock:
            return sorted({v.addr[0] for v in self._viewers if v.playing})

    @property
    def has_params(self) -> bool:
        return self._params is not None

    def set_params(self, sps: bytes, pps: bytes) -> None:
        self._params = (sps, pps)

    def clear_params(self) -> None:
        """The source went away: the next DESCRIBE waits for fresh parameter sets."""
        self._params = None

    def send_au(self, nals: list[bytes], ts90k: int) -> None:
        sps = next((n for n in nals if n[0] & 0x1F == 7), None)
        pps = next((n for n in nals if n[0] & 0x1F == 8), None)
        if sps and pps:
            self._params = (sps, pps)
        key = is_keyframe(nals)
        with self._lock:
            viewers = list(self._viewers)
        for v in viewers:
            v.push(nals, ts90k, key)

    # MARK: - Life

    def start(self) -> None:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((self.host, self.port))  # OSError (port in use) goes to the caller
        s.listen(8)
        s.settimeout(0.5)
        self._sock = s
        threading.Thread(target=self._accept_loop, name="rtsp-accept", daemon=True).start()
        log.info("DVR channel: RTSP on port %d", self.port)

    def stop(self) -> None:
        self._stop.set()
        if self._sock:
            self._sock.close()
        with self._lock:
            viewers, conns = list(self._viewers), list(self._conns)
            self._viewers.clear()
        for v in viewers:
            v.close()
        for c in conns:
            try:
                c.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            c.close()

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, addr = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with self._lock:
                full = len(self._conns) >= MAX_CONNECTIONS
                if not full:
                    self._conns.add(conn)
            if full:
                log.warning("DVR RTSP: %s refused: already %d connections", addr[0], MAX_CONNECTIONS)
                conn.close()
                continue
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            threading.Thread(target=self._client, args=(conn, addr), name="rtsp-client", daemon=True).start()

    def _changed(self) -> None:
        self.on_viewers(self.viewers)

    # MARK: - Auth

    def _authorized(self, method: str, header: str) -> bool:
        return http_authorized(method, header, self.username, self.password, self._nonce)

    # MARK: - One client connection

    def _client(self, conn: socket.socket, addr) -> None:
        send_lock = threading.Lock()
        viewer: Viewer | None = None
        buf = b""
        log.info("DVR RTSP: %s connected", addr[0])

        def reply(cseq, code, reason, headers=(), body=b""):
            lines = [f"RTSP/1.0 {code} {reason}", f"CSeq: {cseq}", "Server: NotifyMotion",
                     "Date: " + time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime())]
            lines += list(headers)
            if body:
                lines.append(f"Content-Length: {len(body)}")
            with send_lock:
                conn.sendall(("\r\n".join(lines) + "\r\n\r\n").encode() + body)

        try:
            while not self._stop.is_set():
                while buf[:1] == b"$":  # interleaved RTCP from the client: skip
                    if len(buf) < 4 or len(buf) < 4 + struct.unpack("!H", buf[2:4])[0]:
                        break
                    buf = buf[4 + struct.unpack("!H", buf[2:4])[0]:]
                if buf[:1] == b"$" or b"\r\n\r\n" not in buf:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
                    if len(buf) > 1 << 20:
                        break
                    continue
                head, buf = buf.split(b"\r\n\r\n", 1)
                lines = head.decode(errors="replace").split("\r\n")
                parts = lines[0].split(" ")
                if len(parts) < 3:
                    break
                method, url = parts[0], parts[1]
                hdrs = {}
                for l in lines[1:]:
                    if ":" in l:
                        k, v = l.split(":", 1)
                        hdrs[k.strip().lower()] = v.strip()
                clen = int(hdrs.get("content-length", "0") or 0)
                if not 0 <= clen <= MAX_BODY:
                    reply(hdrs.get("cseq", "0"), 400, "Bad Request")
                    break
                while len(buf) < clen:
                    chunk = conn.recv(65536)
                    if not chunk:
                        return
                    buf += chunk
                buf = buf[clen:]
                cseq = hdrs.get("cseq", "0")

                if method == "OPTIONS":
                    reply(cseq, 200, "OK", ["Public: OPTIONS, DESCRIBE, SETUP, PLAY, PAUSE, TEARDOWN, GET_PARAMETER"])
                    continue
                if not self._authorized(method, hdrs.get("authorization", "")):
                    if hdrs.get("authorization"):
                        log.warning("DVR RTSP: %s gave a wrong username or password", addr[0])
                    reply(cseq, 401, "Unauthorized",
                          [f'WWW-Authenticate: Digest realm="{REALM}", nonce="{self._nonce}"',
                           f'WWW-Authenticate: Basic realm="{REALM}"'])
                    continue

                if method == "DESCRIBE":
                    self.wanted_at = time.monotonic()
                    deadline = time.monotonic() + DESCRIBE_WAIT  # the relay is connecting to go2rtc
                    while self._params is None and time.monotonic() < deadline and not self._stop.is_set():
                        time.sleep(0.05)
                    if self._params is None:
                        reply(cseq, 503, "Service Unavailable")  # go2rtc's stream isn't there
                        continue
                    sps, pps = self._params
                    b64 = lambda n: base64.b64encode(n).decode()
                    local = conn.getsockname()[0]
                    sdp = (f"v=0\r\no=- {int(time.time())} 1 IN IP4 {local}\r\ns=NotifyMotion\r\nc=IN IP4 0.0.0.0\r\n"
                           "t=0 0\r\na=control:*\r\na=range:npt=0-\r\n"
                           f"m=video 0 RTP/AVP {PAYLOAD_TYPE}\r\na=rtpmap:{PAYLOAD_TYPE} H264/90000\r\n"
                           f"a=fmtp:{PAYLOAD_TYPE} packetization-mode=1;profile-level-id={sps[1:4].hex()};"
                           f"sprop-parameter-sets={b64(sps)},{b64(pps)}\r\n"
                           f"a=framerate:{self.fps}\r\na=control:trackID=1\r\n")
                    base = url if url.endswith("/") else url + "/"
                    reply(cseq, 200, "OK", ["Content-Type: application/sdp", f"Content-Base: {base}"], sdp.encode())
                elif method == "SETUP":
                    tr = hdrs.get("transport", "")
                    if viewer is None:
                        viewer = Viewer(conn, addr, send_lock)
                    if "TCP" in tr.upper():
                        m = re.search(r"interleaved=(\d+)-(\d+)", tr)
                        viewer.interleaved = (int(m.group(1)), int(m.group(2))) if m else (0, 1)
                        a, b = viewer.interleaved
                        transport = f"RTP/AVP/TCP;unicast;interleaved={a}-{b}"
                    else:
                        m = re.search(r"client_port=(\d+)(?:-(\d+))?", tr)
                        if not m:
                            reply(cseq, 461, "Unsupported Transport")
                            continue
                        cp = int(m.group(1))
                        udp = viewer.udp                # SETUP again: keep its socket (its thread may send on it)
                        if udp is None:
                            udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                            udp.bind((conn.getsockname()[0], 0))
                        sp = udp.getsockname()[1]
                        viewer.udp, viewer.udp_dest = udp, (addr[0], cp)
                        conn.settimeout(120)  # UDP: a DVR that vanished stops sending keep-alives; end the session
                        transport = f"RTP/AVP;unicast;client_port={cp}-{cp + 1};server_port={sp}-{sp + 1}"
                    transport += f";ssrc={viewer.ssrc:08X}"
                    reply(cseq, 200, "OK", [f"Transport: {transport}", f"Session: {viewer.id};timeout=60"])
                elif method == "PLAY":
                    if viewer is None:
                        reply(cseq, 455, "Method Not Valid In This State")
                        continue
                    reply(cseq, 200, "OK", [f"Session: {viewer.id}", "Range: npt=0.000-",
                                            f"RTP-Info: url={url.rstrip('/')}/trackID=1;seq={viewer.seq & 0xFFFF};"
                                            f"rtptime={viewer.ts_base & 0xFFFFFFFF}"])
                    if not viewer.playing:
                        viewer.playing, viewer.need_key = True, True
                        with self._lock:
                            self._viewers.append(viewer)
                        threading.Thread(target=viewer.run, name="rtsp-viewer", daemon=True).start()
                        log.info("DVR RTSP: %s playing (%s)", addr[0], "UDP" if viewer.udp else "TCP")
                        self._changed()
                elif method == "PAUSE":
                    reply(cseq, 200, "OK", [f"Session: {viewer.id}" if viewer else "X: y"])
                elif method == "GET_PARAMETER" or method == "SET_PARAMETER":
                    reply(cseq, 200, "OK", [f"Session: {viewer.id}" if viewer else "X: y"])
                elif method == "TEARDOWN":
                    reply(cseq, 200, "OK")
                    break
                else:
                    reply(cseq, 501, "Not Implemented")
        except (OSError, ValueError) as e:
            log.info("DVR RTSP: %s: %s", addr[0], e)
        finally:
            if viewer is not None:
                viewer.close()
                with self._lock:
                    if viewer in self._viewers:
                        self._viewers.remove(viewer)
            with self._lock:
                self._conns.discard(conn)
            try:
                conn.close()
            except OSError:
                pass
            log.info("DVR RTSP: %s disconnected", addr[0])
            self._changed()
