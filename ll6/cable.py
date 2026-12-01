# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""LapLink for Windows serial cable link (a COM port with Type=Serial, "Cable";
docs/protocols/laplink-windows.md §2).

A Windows host's Cable COM port does not use the DOS TSRs' AAh frame link but a half-duplex token protocol
(as observed between two LapLink 6.0b peers):

    A0  "I have a frame"     F0  "send it"      frame
    50  ACK, nothing to send       60  ACK, I have a frame too (the peer answers F0 at once)
    90  data CRC bad: send again  (bad header CRC or a timeout: no answer, the sender repeats A0 + frame)

Frame: [type][b1][b2][b3][len BE16][dcrc BE16][hcrc BE16] + len data bytes. dcrc = the link CRC-16 (8408h
reflected, init FFFFh) over the data; hcrc = the same CRC over the 8 header bytes with len and dcrc taken
little-endian (as they sit in memory), sent big-endian.
- type 01 link request, 03 accept (both with the 18-byte parameter block), 02 the requester's confirm,
  08 data, 10h keep-alive (no data; after 5 s without traffic).
- b1: not used. b2: the sender's frame number, mod 256, incremented when a frame is acknowledged: the
  requester's 01 = 0, 02 = 1, data from 2; the responder's 03 = 0, data from 1. The receiver accepts the next
  number, re-acknowledges and drops the previous one. There is no N(R): 50/60 are the acknowledgement.
- b3: opaque to the link (the session layer's flags: 80h first, 40h last part of a message, 02h ...).
- Link set-up: 01 -> 03 -> 02; both sides count the link as up 1 s after the 02; then the
  speed changes to the lower of the two advertised maximum speeds (the link starts at 19200 baud).
- Collision (both send A0): the requester ignores the peer's A0, the responder gives way.
There is no disconnect frame: a peer notices a dead link when its A0s stay unanswered.

The class has Link's interface (poll, send, wait_up, up, stats, resynced) so Session runs over it.
Status: this revision (timers, roles, numbering, the 19200-baud start and the parameter block) runs file
transfer against a 6.0b host on Windows 95 in an emulator (as the responder: the host sends the 01), and
a second connection after a disconnect links up again. The speed switch needs a transport with set_baud
(a real serial port); the DOSBox-X socket ignores the rate.
"""
import logging
import struct
import time

from .link import crc16

log = logging.getLogger("ll6.cable")

REQ, ACK_IDLE, ACK_MORE, GO, NAK = 0xA0, 0x50, 0x60, 0xF0, 0x90
TOKENS = (REQ, ACK_IDLE, ACK_MORE, GO, NAK)
T_LREQ, T_CONFIRM, T_LACK, T_DATA, T_KEEP = 0x01, 0x02, 0x03, 0x08, 0x10
BOM, EOM = 0x80, 0x40
START_BAUD = 19200
BAUD_CODES = {19200: 0xFF18, 38400: 0xFF1B, 57600: 0xFF1F, 115200: 0xFF23}   # Windows CBR codes
MAXDATA = 0x800                     # what this side asks for and sends in one frame (LapLink caps it at 806h)
# port flags: bit 0 enabled, bit 5 cable, bit 3 = no "fast cable" mode (data bits over DTR/RTS, which a
# plain serial port cannot do; with bit 3 from either side both ends send plain bytes)
FLAGS = 0x0029


def params(max_baud=115200, maxdata=MAXDATA, retries=10):
    """The 18-byte block of 01/03: [0] 0C, [1] 10, [2] 01, [3] retries, [4..5] max data length BE, 6 zero
    bytes, [12..13] UART type BE (2 = 16550A), [14..15] port flags BE, [16..17] maximum baud as a CBR code BE."""
    return bytes([0x0C, 0x10, 0x01, retries]) + struct.pack(">H", maxdata) + bytes(6) + \
        struct.pack(">HHH", 2, FLAGS, BAUD_CODES[max_baud])


def parse_params(b):
    if len(b) < 18:
        return None
    maxdata, uart, flags, baud = struct.unpack(">H6xHHH", b[4:18])
    rate = {v: k for k, v in BAUD_CODES.items()}.get(baud)
    return {"retries": b[3], "maxdata": maxdata, "uart": uart, "flags": flags, "baud": rate, "baud_code": baud}


def build_frame(type_, b2=0, b3=0, data=b"", b1=0):
    n = len(data)
    dcrc = crc16(data) if n else 0
    hc = crc16(bytes([type_, b1, b2, b3]) + struct.pack("<HH", n, dcrc))
    return bytes([type_, b1, b2, b3]) + struct.pack(">HHH", n, dcrc, hc) + bytes(data)


class CFrame:
    __slots__ = ("type", "b1", "b2", "b3", "data", "ok", "hok")

    def __repr__(self):
        return "<t%02X %02X %02X %02X len %d%s>" % (self.type, self.b1, self.b2, self.b3, len(self.data),
                                                    "" if self.ok else " bad")


class Parser:
    """Byte stream -> ("tok", byte) and ("frame", CFrame). A frame only comes right after we sent F0
    (expect_frame); elsewhere bytes other than the five tokens are dropped, as LapLink's driver does."""

    def __init__(self):
        self.buf = bytearray()
        self.expect_frame = False
        self.junk = 0

    def feed(self, data):
        self.buf += data
        out = []
        while self.buf:
            if not self.expect_frame:
                b = self.buf.pop(0)
                if b in TOKENS:
                    out.append(("tok", b))
                else:
                    self.junk += 1
                continue
            if len(self.buf) < 10:
                break
            n = (self.buf[4] << 8) | self.buf[5]
            if n > 0x2000:                  # not a header: the peer's frame did not come
                self.expect_frame = False
                continue
            if len(self.buf) < 10 + n:
                break
            h = bytes(self.buf[:10])
            f = CFrame()
            f.type, f.b1, f.b2, f.b3 = h[0], h[1], h[2], h[3]
            f.data = bytes(self.buf[10:10 + n])
            del self.buf[:10 + n]
            dcrc = (h[6] << 8) | h[7]
            f.hok = crc16(h[:4] + h[5:6] + h[4:5] + h[7:8] + h[6:7]) == ((h[8] << 8) | h[9])
            f.ok = f.hok and (n == 0 or crc16(f.data) == dcrc)
            self.expect_frame = False
            out.append(("frame", f))
        return out


class LinkDown(Exception):
    pass


class CableLink:
    REQ_INTERVAL = 0.15             # A0 repeat while unanswered (LapLink: 100 ms)
    REQ_LIMIT = 12.0                # seconds of unanswered A0s before the link counts as lost
    ACK_TIMEOUT = 1.0               # no 50/60 after our frame: A0 and the frame again (LapLink: 342..1368 ms)
    FRAME_TIMEOUT = 1.5             # no frame after our F0
    KEEPALIVE = 5.0
    SETTLE = 1.2                    # both ends count the link up 1 s after the 02 frame
    RETRIES = 10

    def __init__(self, transport, max_baud=115200, maxdata=MAXDATA):
        self.t = transport
        self.max_baud = max_baud
        self.maxdata = maxdata
        self.parser = Parser()
        self.up = False
        self.resynced = False
        self.role = None            # "requester" (sent 01 and 02) or "responder" (sent 03)
        self.got_lreq = False
        self.peer = None            # the peer's parameter block (parse_params)
        self.up_at = None
        self.vs = 0xFF              # number of our last acknowledged frame
        self.vr = None              # number of the peer's last accepted frame
        self.txq = []               # (type, b3, data) waiting
        self.cur = None             # [raw frame, sent time, tries] being sent
        self.state = "idle"         # idle | req (A0 sent) | wait_ack | wait_frame | wait_go
        self.last_req = self.since = self.req_since = 0.0
        self.rx_msg = None
        self.messages = []
        self.last_rx = self.last_tx = self.last_heard = time.monotonic()
        self.stats = {"tx_frames": 0, "rx_frames": 0, "retx": 0, "bad": 0, "dup": 0, "nak": 0}
        self._set_baud(START_BAUD)

    def _set_baud(self, rate):
        f = getattr(self.t, "set_baud", None)
        if f:
            f(rate)

    # ---- queueing
    def send(self, msg):
        """Queue one session message (split into frames with BOM/EOM in b3)."""
        msg = bytes(msg)
        n = min(self.maxdata, (self.peer or {}).get("maxdata") or self.maxdata)
        segs = [msg[i:i + n] for i in range(0, len(msg), n)] or [b""]
        for k, s in enumerate(segs):
            fl = (BOM if k == 0 else 0) | (EOM if k == len(segs) - 1 else 0)
            self.txq.append((T_DATA, fl, s))
        self._kick()

    def _next_raw(self):
        type_, b3, data = self.txq.pop(0)
        b2 = 0 if type_ in (T_LREQ, T_LACK) else (self.vs + 1) & 0xFF
        return build_frame(type_, b2, b3, data)

    def _kick(self):
        if self.state == "idle" and (self.cur or self.txq):
            if self.cur is None:
                self.cur = [self._next_raw(), None, 0]
            self._token(REQ)
            self.state = "req"
            self.last_req = self.since = self.req_since = time.monotonic()

    # ---- wire
    def _token(self, b):
        self.t.write(bytes([b]))
        self.last_tx = time.monotonic()

    def _send_cur(self):
        log.debug("tx frame %s (try %d)", self.cur[0][:10].hex(" "), self.cur[2] + 1)
        self.t.write(self.cur[0])
        self.cur[1] = time.monotonic()
        self.cur[2] += 1
        if self.cur[2] > 1:
            self.stats["retx"] += 1
        self.stats["tx_frames"] += 1
        self.state = "wait_ack"
        self.since = self.last_tx = time.monotonic()

    def _receive(self):
        self._token(GO)
        self.parser.expect_frame = True
        self.state = "wait_frame"
        self.since = time.monotonic()

    def _on_token(self, b):
        now = time.monotonic()
        if b == REQ:
            if self.state == "idle":
                self._receive()
            elif self.state == "req" and self.role != "requester":
                self._receive()             # the responder gives way; our frame waits (we answer 60 then)
            return
        if b == GO:
            if self.state in ("req", "wait_go") and self.cur:
                self._send_cur()
            return
        if b in (ACK_IDLE, ACK_MORE):
            if self.state == "wait_ack":
                self._sent_ok()
                if b == ACK_MORE:
                    self._receive()
                else:
                    self.state = "idle"
                    self._kick()
            return
        if b == NAK and self.state == "wait_ack":
            self.stats["nak"] += 1
            self._retry(now)

    def _retry(self, now):
        if self.cur[2] >= self.RETRIES:
            raise LinkDown("frame not acknowledged after %d tries" % self.cur[2])
        self.state = "req"
        self._token(REQ)
        self.last_req = now

    def _sent_ok(self):
        raw = self.cur[0]
        self.cur = None
        self.vs = raw[2]                # 01 and 03 count too: requester data from 2, responder data from 1
        if raw[0] == T_LREQ:
            self.role = "requester"
        elif raw[0] == T_LACK:
            self.role = "responder"
        elif raw[0] == T_CONFIRM:
            self._settle()

    def _on_frame(self, f):
        self.last_rx = time.monotonic()
        self.stats["rx_frames"] += 1
        if not f.ok:
            self.stats["bad"] += 1
            if f.hok:
                self._token(NAK)
            self.state = "idle"
            return
        if f.type == T_LREQ:
            # a (new) link request: start over as the responder, answer 03
            self._reset()
            self.got_lreq = True
            self.peer = parse_params(f.data)
            self.vr = f.b2
            self.txq.insert(0, (T_LACK, 0, params(self.max_baud, self.maxdata)))
        elif f.type == T_LACK:
            self._reset()
            self.role = "requester"
            self.peer = parse_params(f.data)
            self.vr = f.b2
            self.vs = 0
            self.txq.insert(0, (T_CONFIRM, 0, b""))
        elif f.type in (T_CONFIRM, T_DATA, T_KEEP):
            if self.vr is not None and f.b2 == self.vr:
                self.stats["dup"] += 1          # our ACK got lost: ACK again, drop it
            else:
                self.vr = f.b2
                if f.type == T_CONFIRM:
                    self._settle()
                elif f.type == T_DATA:
                    self._deliver(f)
        else:
            log.info("frame %r ignored", f)
        more = bool(self.cur or self.txq)
        self._token(ACK_MORE if more else ACK_IDLE)
        if more:
            if self.cur is None:
                self.cur = [self._next_raw(), None, 0]
            self.state = "wait_go"
        else:
            self.state = "idle"
        self.since = time.monotonic()

    def _deliver(self, f):
        if not self.up and self.up_at is None:
            # left over from an earlier link (the peer still counts it as up): acknowledged and dropped
            self.stats["stale"] = self.stats.get("stale", 0) + 1
            log.info("data frame %r before the link set-up: dropped", f)
            return
        if f.b3 & BOM:
            self.rx_msg = bytearray()
        if self.rx_msg is None:
            return
        self.rx_msg += f.data
        if f.b3 & EOM:
            self.messages.append(bytes(self.rx_msg))
            self.rx_msg = None

    def _reset(self):
        if self.up:
            log.info("the peer started the link again")
        self.up = False
        self.up_at = None
        self.role = None
        self.vs = 0xFF
        self.vr = None
        self.cur = None
        self.txq = [x for x in self.txq if x[0] == T_DATA]
        self._set_baud(START_BAUD)

    def _settle(self):
        self.up_at = time.monotonic() + self.SETTLE

    def _link_up(self):
        self.up = True
        self.up_at = None
        rate = min(self.max_baud, (self.peer or {}).get("baud") or START_BAUD)
        self._set_baud(rate)
        log.info("cable link up (%s, peer %s, %d baud)", self.role, self.peer, rate)

    # ---- driving
    def poll(self, timeout=0.05):
        """Move bytes and timers; return the session messages completed since the last poll."""
        self._step(timeout)
        out, self.messages = self.messages, []
        return out

    def _step(self, timeout):
        data = self.t.read(timeout)
        if data:
            self.last_heard = time.monotonic()
            for kind, v in self.parser.feed(data):
                if kind == "tok":
                    self._on_token(v)
                else:
                    self._on_frame(v)
        now = time.monotonic()
        if self.up_at is not None and now >= self.up_at:
            self._link_up()
        if self.state == "req" and now - self.last_req > self.REQ_INTERVAL:
            if now - self.req_since > self.REQ_LIMIT:
                raise LinkDown("the peer does not answer A0")
            self._token(REQ)
            self.last_req = now
        elif self.state == "wait_ack" and now - self.since > self.ACK_TIMEOUT:
            self._retry(now)
        elif self.state in ("wait_frame", "wait_go") and now - self.since > self.FRAME_TIMEOUT:
            self.parser.expect_frame = False
            self.state = "idle"
        if self.state == "idle":
            if self.up and not self.txq and self.cur is None and now - max(self.last_tx, self.last_rx) > \
                    self.KEEPALIVE:
                self.txq.append((T_KEEP, 0, b""))
            self._kick()
        # an idle peer only answers our keep-alives with 50 (no frames of its own): any byte counts
        if self.up and now - self.last_heard > 60:
            raise LinkDown("nothing from the peer for 60 s")

    def drain(self, timeout=5.0):
        """Send what is queued (before the transport is closed: there is no disconnect frame)."""
        end = time.monotonic() + timeout
        while (self.txq or self.cur) and time.monotonic() < end:
            self._step(0.05)                # received messages stay queued
        return not (self.txq or self.cur)

    def wait_up(self, timeout=30):
        """Answer the host's link request (it sends A0 while it has its 01 to give); if it stays quiet,
        send our own 01."""
        end = time.monotonic() + timeout
        start = time.monotonic()
        while not self.up:
            if time.monotonic() > end:
                raise LinkDown("no cable link (got the peer's link request: %s)" % self.got_lreq)
            self._step(0.05)                # messages stay queued for the first poll()
            if not self.up and self.up_at is None and not self.got_lreq and self.role is None and \
                    self.state == "idle" and time.monotonic() - start > 2.5 and not self.txq and self.cur is None:
                self.txq.append((T_LREQ, 0, params(self.max_baud, self.maxdata)))
                self._kick()
        return True
