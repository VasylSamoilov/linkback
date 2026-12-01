# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""A minimal RFC 6455 websocket: the server side of the handshake and frames for llcore's HTTP handler,
and a client (the tests, the CLI and the screenshot tool use it). Text and binary messages, fragments,
ping/pong and close; no extensions."""
import base64
import hashlib
import json
import os
import socket
import struct
import threading
import urllib.parse

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
TEXT, BINARY, CLOSE, PING, PONG, CONT = 1, 2, 8, 9, 10, 0
MAX_MESSAGE = 16 << 20


class Closed(Exception):
    pass


def accept_key(key):
    return base64.b64encode(hashlib.sha1((key + GUID).encode("ascii")).digest()).decode("ascii")


def _read_exact(f, n):
    data = f.read(n)
    if data is None or len(data) < n:
        raise Closed("connection closed")
    return data


def read_frame(f):
    """-> (fin, opcode, payload) from a file object (unmasks)."""
    b0, b1 = _read_exact(f, 2)
    fin, op = bool(b0 & 0x80), b0 & 0x0F
    n = b1 & 0x7F
    if n == 126:
        n = struct.unpack(">H", _read_exact(f, 2))[0]
    elif n == 127:
        n = struct.unpack(">Q", _read_exact(f, 8))[0]
    if n > MAX_MESSAGE:
        raise Closed("frame too long")
    mask = _read_exact(f, 4) if b1 & 0x80 else None
    data = _read_exact(f, n) if n else b""
    if mask:
        data = bytes(b ^ mask[i & 3] for i, b in enumerate(data)) if n < 256 else _unmask(data, mask)
    return fin, op, data


def _unmask(data, mask):
    m = int.from_bytes(mask * ((len(data) + 3) // 4), "big") >> (8 * (-len(data) % 4))
    return (int.from_bytes(data, "big") ^ m).to_bytes(len(data), "big")


def frame(op, payload, mask=False):
    head = bytes([0x80 | op])
    n = len(payload)
    mbit = 0x80 if mask else 0
    if n < 126:
        head += bytes([mbit | n])
    elif n < 65536:
        head += bytes([mbit | 126]) + struct.pack(">H", n)
    else:
        head += bytes([mbit | 127]) + struct.pack(">Q", n)
    if mask:
        key = os.urandom(4)
        return head + key + _unmask(payload, key) if payload else head + key
    return head + payload


class Socket:
    """One websocket over a connected socket (both ends). recv() -> str or bytes; None when closed."""

    def __init__(self, sock, rfile=None, client=False):
        self.sock = sock
        self.rfile = rfile or sock.makefile("rb")
        self.client = client
        self.wlock = threading.Lock()
        self.closed = False

    def _send(self, op, payload):
        data = frame(op, payload, mask=self.client)
        with self.wlock:
            if self.closed and op != CLOSE:
                raise Closed("closed")
            self.sock.sendall(data)

    def send_text(self, text):
        self._send(TEXT, text.encode("utf-8"))

    def send_json(self, obj):
        self.send_text(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))

    def send_bytes(self, data):
        self._send(BINARY, bytes(data))

    def ping(self, data=b""):
        self._send(PING, data)

    def recv(self):
        parts, kind = [], None
        while True:
            try:
                fin, op, data = read_frame(self.rfile)
            except (Closed, OSError, ValueError):
                self.closed = True
                return None
            if op == CLOSE:
                try:
                    self._send(CLOSE, data[:2])
                except OSError:
                    pass
                self.closed = True
                return None
            if op == PING:
                try:
                    self._send(PONG, data)
                except OSError:
                    return None
                continue
            if op == PONG:
                continue
            if op in (TEXT, BINARY):
                kind, parts = op, [data]
            elif op == CONT:
                parts.append(data)
            if fin and kind is not None:
                msg = b"".join(parts)
                return msg.decode("utf-8", "replace") if kind == TEXT else msg

    def recv_json(self):
        m = self.recv()
        return None if m is None else json.loads(m)

    def abort(self):
        """Cut the connection without a close frame and without the write lock (a writer may be stuck in
        sendall to a client that does not read: this unblocks it)."""
        self.closed = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def close(self, code=1000, reason=""):
        if not self.closed:
            try:
                self._send(CLOSE, struct.pack(">H", code) + reason.encode("utf-8")[:120])
            except OSError:
                pass
        self.closed = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


def connect(url, headers=None, timeout=10.0):
    """A client websocket to ws://host:port/path -> Socket. headers: extra request headers."""
    u = urllib.parse.urlsplit(url)
    if u.scheme not in ("ws", "http"):
        raise ValueError("only ws:// (no TLS here)")
    host, port = u.hostname, u.port or 80
    sock = socket.create_connection((host, port), timeout)
    key = base64.b64encode(os.urandom(16)).decode("ascii")
    path = (u.path or "/") + ("?" + u.query if u.query else "")
    hosthdr = "%s:%d" % (host if ":" not in host else "[%s]" % host, port)
    lines = ["GET %s HTTP/1.1" % path, "Host: " + hosthdr, "Upgrade: websocket", "Connection: Upgrade",
             "Sec-WebSocket-Key: " + key, "Sec-WebSocket-Version: 13"]
    for k, v in (headers or {}).items():
        lines.append("%s: %s" % (k, v))
    sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
    rfile = sock.makefile("rb")
    status = rfile.readline().decode("latin-1")
    got = {}
    while True:
        line = rfile.readline().decode("latin-1").strip()
        if not line:
            break
        k, _, v = line.partition(":")
        got[k.strip().lower()] = v.strip()
    if " 101 " not in status:
        sock.close()
        raise ConnectionError("websocket refused: " + status.strip())
    if got.get("sec-websocket-accept") != accept_key(key):
        sock.close()
        raise ConnectionError("websocket: bad accept key")
    sock.settimeout(None)
    return Socket(sock, rfile, client=True)
