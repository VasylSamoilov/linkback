# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""LapLink 6 connection layer above the link (docs/protocols/laplink6-link.md §6).

Every link message starts with a session header: [6][sender's conn id][receiver's conn id][code][arg BE16],
then data for codes with bit 5 set (B0h connect, 27h data).

    caller                                   listener
    B0h connect (connect data)    ------->
                                  <-------   91h accept (arg 0100h) | D2h reject (arg = reason)
    D3h confirm                   ------->
    16h credit n                  <------>   (each side: n more reads posted)
    27h data (one per credit)     <------>
    14h disconnect                ------->
                                  <-------   55h disconnect confirm
"""
import logging
import struct
import time

log = logging.getLogger("ll6.session")

CONNECT, ACCEPT, REJECT, CONFIRM = 0xB0, 0x91, 0xD2, 0xD3
DISC, DISC_ACK, CREDIT, DATA = 0x14, 0x55, 0x16, 0x27
NAMES = {CONNECT: "connect", ACCEPT: "accept", REJECT: "reject", CONFIRM: "confirm", DISC: "disc",
         DISC_ACK: "disc-ack", CREDIT: "credit", DATA: "data"}
CM_ID = 0                   # CMDOS listens on connection id 0 (§6.4)


def header(src, dst, code, arg=0):
    return bytes([6, src, dst, code]) + struct.pack(">H", arg)


def parse(msg):
    """-> (src, dst, code, arg, data) or None."""
    if len(msg) < 6 or msg[0] < 6:
        return None
    n = msg[0]
    src, dst, code = msg[1], msg[2], msg[3]
    arg = struct.unpack(">H", msg[4:6])[0]
    return src, dst, code, arg, bytes(msg[n:])


def connect_data(machine, user, password, access):
    """B0h data, 3Eh bytes (§8.1): machine name 21, user 21, password 11 (plain text), access type, 8 zero."""
    def f(s, n):
        b = s.encode("cp437", "replace")[:n - 1]
        return b + bytes(n - len(b))
    return f(machine, 21) + f(user, 21) + f(password, 11) + bytes([access]) + bytes(8)


class SessionError(Exception):
    pass


class Connection:
    def __init__(self, sess, local, peer):
        self.s = sess
        self.local = local
        self.peer = peer
        self.state = "connecting"
        self.reason = None
        self.credit = 0             # writes the peer allows us
        self.rx = []                # received data messages
        self.tx = []                # data waiting for credit
        self.posted = 0             # credits we granted and that are not used yet

    def write(self, data):
        self.tx.append(bytes(data))
        self.s._flush(self)

    def read(self, timeout=5.0):
        end = time.monotonic() + timeout
        while not self.rx:
            if self.state != "open" or time.monotonic() > end:
                return None
            self.s.poll(0.05)
        return self.rx.pop(0)

    def flush(self, timeout=10.0):
        """Wait until the data waiting for credit has gone out; True when it has."""
        end = time.monotonic() + timeout
        while self.tx and self.state == "open" and time.monotonic() < end:
            self.s.poll(0.05)
        return not self.tx

    def close(self, timeout=3.0):
        if self.state == "open":
            self.flush()
            self.s._send(self, DISC)
            self.state = "closing"
            end = time.monotonic() + timeout
            while self.state == "closing" and time.monotonic() < end:
                self.s.poll(0.05)
        self.state = "closed"


class Session:
    """Connections over one link. poll() must be called to move data."""

    READS = 3                   # reads we keep posted (the host posts at most 3, §6.3)

    def __init__(self, link):
        self.link = link
        self.conns = {}
        self.next_id = 2
        self.unrouted = []

    def poll(self, timeout=0.05):
        for m in self.link.poll(timeout):
            self._msg(m)

    def _send(self, c, code, arg=0, data=b""):
        log.debug("tx %s %d->%d arg %04X %s", NAMES.get(code, hex(code)), c.local, c.peer, arg, data[:32].hex(" "))
        self.link.send(header(c.local, c.peer, code, arg) + data)

    def _flush(self, c):
        while c.tx and c.credit > 0 and c.state == "open":
            d = c.tx.pop(0)
            c.credit -= 1
            self._send(c, DATA, len(d), d)

    def _grant(self, c, n):
        c.posted += n
        self._send(c, CREDIT, n)

    def _msg(self, m):
        p = parse(m)
        if p is None:
            log.warning("bad session message %s", m[:16].hex(" "))
            return
        src, dst, code, arg, data = p
        log.debug("rx %s %d->%d arg %04X %s", NAMES.get(code, hex(code)), src, dst, arg, data[:32].hex(" "))
        c = self.conns.get(dst)
        if c is None:
            self.unrouted.append(p)
            return
        if code == ACCEPT:
            c.peer = src
            if arg == 0x0100:
                self._send(c, CONFIRM)
                c.state = "open"
                self._grant(c, self.READS)
            else:
                c.state, c.reason = "rejected", arg
        elif code == REJECT:
            c.state, c.reason = "rejected", arg
        elif code == CREDIT:
            c.credit += arg
            self._flush(c)
        elif code == DATA:
            c.rx.append(data)
            c.posted -= 1
            if c.posted < self.READS:
                self._grant(c, self.READS - c.posted)
        elif code == DISC:
            self._send(c, DISC_ACK)
            c.state = "closed"
        elif code == DISC_ACK:
            c.state = "closed"
        else:
            log.info("unhandled %02X arg %04X", code, arg)

    def kick(self, pairs=((3, 2), (2, 0)), wait=3.0):
        """Send 14h disconnects for connections an earlier viewer left open on the host: (its id, host id)
        pairs; this client's own first connections are 2 -> 0 (CMDOS) and 3 -> 2 (RCDOS). The host routes
        by its own id (header byte 2). Returns the pairs that were confirmed with 55h."""
        done = []
        for src, dst in pairs:
            c = Connection(self, src, dst)
            c.state = "closing"
            self.conns[src] = c
            self._send(c, DISC)
        end = time.monotonic() + wait
        while time.monotonic() < end and any(self.conns[s].state == "closing" for s, _ in pairs):
            self.poll(0.05)
        for src, dst in pairs:
            if self.conns.pop(src).state == "closed":
                done.append((src, dst))
        log.info("disconnects confirmed for %s", done)
        return done

    def connect(self, dest, data, timeout=35.0):
        local = self.next_id
        self.next_id = 2 + (self.next_id - 1) % 200
        c = Connection(self, local, dest)
        self.conns[local] = c
        self._send(c, CONNECT, len(data), data)
        end = time.monotonic() + timeout
        while c.state == "connecting":
            if time.monotonic() > end:
                raise SessionError("no answer to connect (to id %d)" % dest)
            self.poll(0.05)
        if c.state != "open":
            raise SessionError("connect to id %d refused, reason %04X" % (dest, c.reason or 0))
        return c
