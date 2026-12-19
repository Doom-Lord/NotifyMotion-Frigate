# SPDX-License-Identifier: GPL-3.0-or-later
"""A minimal MQTT 3.1.1 subscriber (QoS 0, standard library only), enough to follow Frigate's topics.
Reconnects forever with a growing pause (1 s .. 30 s); keeps the link alive with PINGREQ."""
from __future__ import annotations

import logging
import os
import select
import socket
import struct
import threading
import time

log = logging.getLogger("notifymotion.mqtt")


MAX_PACKET = 1024 * 1024   # Frigate's event messages are a few kB; MQTT itself allows 256 MB


class ProtocolError(Exception):
    pass


def varint(n: int) -> bytes:
    out = bytearray()
    while True:
        byte, n = n % 128, n // 128
        out.append(byte | (0x80 if n else 0))
        if not n:
            return bytes(out)


def mstr(s: str) -> bytes:
    b = s.encode()
    return struct.pack("!H", len(b)) + b


def packet(first: int, body: bytes) -> bytes:
    return bytes([first]) + varint(len(body)) + body


def connect_packet(client_id: str, keepalive: int, username: str = "", password: str = "") -> bytes:
    flags = 0x02 | (0x80 if username else 0) | (0x40 if username and password else 0)
    body = mstr("MQTT") + bytes([4, flags]) + struct.pack("!H", keepalive) + mstr(client_id)
    if username:
        body += mstr(username)
        if password:
            body += mstr(password)
    return packet(0x10, body)


def subscribe_packet(packet_id: int, topics: list[str]) -> bytes:
    body = struct.pack("!H", packet_id) + b"".join(mstr(t) + b"\x00" for t in topics)
    return packet(0x82, body)


def parse_publish(flags: int, body: bytes) -> tuple[str, bytes, int | None]:
    """→ (topic, payload, packet id when QoS > 0)."""
    if len(body) < 2:
        raise ProtocolError("short PUBLISH")
    n = struct.unpack("!H", body[:2])[0]
    topic = body[2:2 + n].decode(errors="replace")
    rest = body[2 + n:]
    qos = (flags >> 1) & 3
    pid = None
    if qos:
        pid = struct.unpack("!H", rest[:2])[0]
        rest = rest[2:]
    return topic, rest, pid


def topic_matches(pattern: str, topic: str) -> bool:
    p, t = pattern.split("/"), topic.split("/")
    for i, part in enumerate(p):
        if part == "#":
            return True
        if i >= len(t) or (part != "+" and part != t[i]):
            return False
    return len(p) == len(t)


class Subscriber(threading.Thread):
    def __init__(self, host: str, port: int, topics: list[str], on_message, on_state=None,
                 username: str = "", password: str = "", keepalive: int = 30):
        super().__init__(name="mqtt", daemon=True)
        self.host, self.port, self.topics = host, port, topics
        self.on_message, self.on_state = on_message, on_state or (lambda up: None)
        self.username, self.password, self.keepalive = username, password, keepalive
        self.client_id = f"notifymotion-{os.getpid()}"
        self._stop = threading.Event()
        self.connected = False

    def stop(self) -> None:
        self._stop.set()

    def _set(self, up: bool) -> None:
        if up != self.connected:
            self.connected = up
            log.info("MQTT %s (%s:%d)", "connected" if up else "disconnected", self.host, self.port)
            self.on_state(up)

    def run(self) -> None:
        pause = 1.0
        while not self._stop.is_set():
            started = time.monotonic()
            try:
                self._session()
            except (OSError, ProtocolError) as e:
                if self.connected or pause == 1.0:
                    log.warning("MQTT: %s", e)
            self._set(False)
            if time.monotonic() - started > 60:
                pause = 1.0
            if self._stop.wait(pause):
                return
            pause = min(pause * 2, 30.0)

    def _recv_exact(self, sock: socket.socket, n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk:
                raise ProtocolError("the broker closed the connection")
            buf += chunk
        return bytes(buf)

    def _read_packet(self, sock: socket.socket) -> tuple[int, bytes]:
        first = self._recv_exact(sock, 1)[0]
        mult, length = 1, 0
        for _ in range(4):
            b = self._recv_exact(sock, 1)[0]
            length += (b & 0x7F) * mult
            if not b & 0x80:
                break
            mult *= 128
        else:
            raise ProtocolError("bad packet length")
        if length > MAX_PACKET:
            raise ProtocolError(f"a {length}-byte packet is too big (more than {MAX_PACKET})")
        return first, self._recv_exact(sock, length)

    def _session(self) -> None:
        with socket.create_connection((self.host, self.port), timeout=10) as sock:
            sock.sendall(connect_packet(self.client_id, self.keepalive, self.username, self.password))
            first, body = self._read_packet(sock)
            if first >> 4 != 2 or len(body) < 2:
                raise ProtocolError("no CONNACK")
            if body[1] != 0:
                raise ProtocolError(f"the broker refused the connection (code {body[1]})")
            sock.sendall(subscribe_packet(1, self.topics))
            self._set(True)
            last_tx = last_rx = time.monotonic()
            while not self._stop.is_set():
                ready, _, _ = select.select([sock], [], [], 1.0)
                now = time.monotonic()
                if ready:
                    first, body = self._read_packet(sock)
                    last_rx = now
                    ptype = first >> 4
                    if ptype == 3:
                        topic, payload, pid = parse_publish(first & 0x0F, body)
                        if pid is not None:
                            sock.sendall(packet(0x40, struct.pack("!H", pid)))
                        try:
                            self.on_message(topic, payload)
                        except Exception:  # a bad message must not drop the link
                            log.exception("handling %s failed", topic)
                    elif ptype == 9 and body[2:3] == b"\x80":
                        raise ProtocolError("the broker refused the subscription")
                if now - last_tx >= self.keepalive / 2:
                    sock.sendall(b"\xc0\x00")
                    last_tx = now
                if now - last_rx > self.keepalive * 1.5:
                    raise ProtocolError("the broker stopped answering")
