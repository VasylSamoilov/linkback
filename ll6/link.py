# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""LapLink 6 "Thunderbird" link layer over a serial line (docs/protocols/laplink6-link.md §3-§5).

Frame:  AA  b1  b2  b3  len(BE16)  hcrc(BE16)  [dcrc(BE16)  data]
  b1 = 80h BOM | 40h EOM | receiver's port number; b2 = N(S) (I-frame) or 80h RR, 90h SREJ, C0h link request,
  D0h link accept; b3 = 80h poll | N(R). hcrc over bytes 0..5, dcrc over the data; CRC-16 8408h reflected,
  init FFFFh, no final xor, sent high byte first.

The host also talks to "its modem" on the same line before the link (§3.3): AT lines outside frames are answered
with OK here, so this side plays the modem.

Driven from one thread: poll(timeout) reads, handles frames and timers and returns the messages that completed
(a message is the data of the I-frames from a BOM to an EOM). send(msg) queues one message.
"""
import logging
import time

from llra.link import crc16_8408

log = logging.getLogger("ll6.link")

SYNC = 0xAA
BOM, EOM = 0x80, 0x40
RR, SREJ, LREQ, LACK = 0x80, 0x90, 0xC0, 0xD0
POLL = 0x80
MOD = 32
WINDOW = 8
MAXDATA = 0x206


crc16 = crc16_8408      # the host's link CRC: reflected CRC-16, poly 8408h, init FFFFh, no final inversion


def be16(w):
    return bytes([(w >> 8) & 0xFF, w & 0xFF])


def build_frame(b1, b2, b3, data=None):
    """One serial frame; data None = control frame (8-byte header, no data CRC)."""
    n = len(data) if data is not None else 0
    h = bytes([SYNC, b1, b2, b3]) + be16(n)
    h += be16(crc16(h))
    if data is None:
        return h
    return h + be16(crc16(data)) + bytes(data)


def link_params(port=0, ack_ms=200):
    """C0 data (§4.4): 0D 10 window 0A, max frame BE, ack timer ms BE, 4 zero bytes, sender's port number."""
    return bytes([0x0D, 0x10, WINDOW, 0x0A]) + be16(MAXDATA) + be16(ack_ms) + bytes(4) + bytes([port])


class Frame:
    __slots__ = ("b1", "b2", "b3", "data")

    def __init__(self, b1, b2, b3, data=None):
        self.b1, self.b2, self.b3, self.data = b1, b2, b3, data

    def __repr__(self):
        d = "" if self.data is None else " " + bytes(self.data[:24]).hex(" ") + ("..." if len(self.data) > 24 else "")
        return "<%02X %02X %02X%s>" % (self.b1, self.b2, self.b3, d)


class FrameParser:
    """Byte stream -> frames, like the host's receiver: hunt for AAh, check the header CRC,
    then the data CRC; on any error go back to hunting. Bytes outside frames are passed to on_text."""

    def __init__(self, on_text=None):
        self.buf = bytearray()
        self.on_text = on_text
        self.bad = 0

    def feed(self, data):
        self.buf += data
        out = []
        while True:
            i = self.buf.find(SYNC)
            if i < 0:
                self._text(self.buf)
                self.buf.clear()
                return out
            if i:
                self._text(self.buf[:i])
                del self.buf[:i]
            if len(self.buf) < 8:
                return out
            h = self.buf[:8]
            if crc16(h[:6]) != (h[6] << 8) | h[7]:
                self.bad += 1
                self._text(self.buf[:1])
                del self.buf[:1]
                continue
            n = (h[4] << 8) | h[5]
            if n == 0:
                out.append(Frame(h[1], h[2], h[3]))
                del self.buf[:8]
                continue
            if n > MAXDATA:
                self.bad += 1
                del self.buf[:1]
                continue
            if len(self.buf) < 10 + n:
                return out
            dcrc = (self.buf[8] << 8) | self.buf[9]
            data = bytes(self.buf[10:10 + n])
            if crc16(data) != dcrc:
                self.bad += 1
                del self.buf[:1]
                continue
            out.append(Frame(h[1], h[2], h[3], data))
            del self.buf[:10 + n]

    def _text(self, bs):
        if bs and self.on_text:
            self.on_text(bytes(bs))


class LinkDown(Exception):
    pass


class Link:
    def __init__(self, transport, port=0, ack_ms=200, answer_modem=True):
        self.t = transport
        self.port = port
        self.ack_ms = ack_ms
        self.answer_modem = answer_modem
        self.parser = FrameParser(self._on_text)
        self.text = bytearray()
        self.modem_log = []         # AT lines the host sent
        self.peer = None            # the host's C0 parameters
        self.peer_addr = 0          # b1 address = the host's port number (its C0 byte 12)
        self.messages = []
        self.stats = {"tx_i": 0, "rx_i": 0, "retx": 0, "srej_rx": 0, "srej_tx": 0, "rr_poll_rx": 0}
        self._reset_link()

    def _reset_link(self):
        self.got_lack = False
        self.got_lreq = False
        self.lack_time = 0.0
        self.resync = False         # RR poll sent to rejoin a running link
        self.resynced = False       # we joined the host's running link instead of starting a new one
        self.last_resync = 0.0
        self.up = False
        self.vs = 0                 # last N(S) sent
        self.va = 0                 # last N(S) acked by the peer
        self.vr = 0                 # last N(S) received in sequence
        self.unacked = {}           # N(S) -> [b1, data, last send time, retries]
        self.queue = []             # (b1 flags, data) waiting for window space
        self.ooo = {}               # out-of-order frames kept, N(S) -> Frame
        self.srej_sent = None
        self.need_rr = False
        self.rx_msg = None          # message being reassembled
        self.last_rx = time.monotonic()
        self.last_c0 = 0.0
        self.c0_count = 0

    # ---- modem
    def _on_text(self, bs):
        for b in bs:
            if b in (13, 10):
                if self.text:
                    line = bytes(self.text)
                    self.text.clear()
                    self._modem_line(line)
            else:
                self.text.append(b)
                if len(self.text) > 200:
                    del self.text[:100]

    def _modem_line(self, line):
        if b"AT" not in line.upper():
            return
        log.info("modem: host sent %r", line)
        self.modem_log.append(line)
        if self.answer_modem:
            self.t.write(b"\r\nOK\r\n")
        if self.up or self.got_lack:
            # the host resets its modem only after it has dropped the link: start again from scratch
            log.info("the host reset its modem: its link is down")
            self._reset_link()

    @property
    def nr(self):
        """Our N(R). Unknown right after a resync, until the host's first I-frame: then 0, which the host
        ignores as out of its window."""
        return 0 if self.vr is None else self.vr

    # ---- sending
    def _write(self, raw):
        self.t.write(raw)

    def _ctl(self, code, b3):
        self._write(build_frame(self.peer_addr, code, b3))

    def send_lreq(self, repeat=False):
        self._write(build_frame(0, LREQ, POLL if repeat else 0, link_params(self.port, self.ack_ms)))
        self.last_c0 = time.monotonic()
        self.c0_count += 1

    def send(self, msg):
        """Queue one message (cut into frames of at most MAXDATA bytes, BOM on the first, EOM on the last)."""
        msg = bytes(msg)
        segs = [msg[i:i + MAXDATA] for i in range(0, len(msg), MAXDATA)] or [b""]
        for k, s in enumerate(segs):
            fl = (BOM if k == 0 else 0) | (EOM if k == len(segs) - 1 else 0)
            self.queue.append((fl, s))
        self._pump_tx()

    def _outstanding(self):
        return (self.vs - self.va) % MOD

    def _pump_tx(self):
        if not self.up:
            return
        while self.queue and self._outstanding() < WINDOW:
            fl, data = self.queue.pop(0)
            self.vs = (self.vs + 1) % MOD
            b1 = fl | self.peer_addr
            raw = build_frame(b1, self.vs, self.nr, data)
            self.unacked[self.vs] = [b1, data, time.monotonic(), 0]
            self._write(raw)
            self.need_rr = False            # the frame carries our N(R)
            self.stats["tx_i"] += 1

    def _resend(self, ns):
        e = self.unacked.get(ns)
        if not e:
            return
        b1, data, _, n = e
        self._write(build_frame(b1, ns, POLL | self.nr, data))
        e[2] = time.monotonic()
        e[3] = n + 1
        self.stats["retx"] += 1
        if e[3] > 10:
            raise LinkDown("frame %d not acknowledged after 10 retries" % ns)

    def _ack_to(self, nr):
        """The peer has everything up to and including nr."""
        if (nr - self.va) % MOD > self._outstanding():
            return                          # stale or bogus
        while self.va != nr:
            self.va = (self.va + 1) % MOD
            self.unacked.pop(self.va, None)

    # ---- receiving
    def _frame(self, f):
        self.last_rx = time.monotonic()
        code = f.b2
        if code == LREQ and f.data is not None:
            self.peer = f.data
            if len(f.data) >= 13:
                self.peer_addr = f.data[12] & 0x3F
            self._write(build_frame(self.peer_addr, LACK, 0))     # S4 answers a repeat too, no reset
            self.got_lreq = True
            self._check_up()
            return
        if code == LACK:
            if not self.got_lack:
                self.lack_time = time.monotonic()
            self.got_lack = True
            self._check_up()
            return
        if not self.up:
            if self.resync and code & 0xF0 == RR:
                # the host's link was still up (it answered our C0 with D0 but sent no C0 of its own,
                # S4 at ds:41A): take its N(R) as our sequence base, and its next N(S) as in sequence
                nr = f.b3 & 0x7F
                self.vs = self.va = nr
                self.vr = None
                self.up = True
                self.resynced = True
                log.info("link resynchronised to the host's running link (its N(R) %d)", nr)
            return
        if code & 0x80 == 0:
            self._iframe(f)
        elif code & 0xF0 == RR:
            self._ack_to(f.b3 & 0x7F)
            if f.b3 & POLL:
                self.stats["rr_poll_rx"] += 1
                self._ctl(RR, self.nr)
                self.need_rr = False
        elif code & 0xF0 == SREJ:
            self.stats["srej_rx"] += 1
            nr = f.b3 & 0x7F
            self._ack_to((nr - 1) % MOD)
            self._resend(nr)
        self._pump_tx()

    def _reset_seq(self):
        self.vs = self.va = self.vr = 0
        self.unacked.clear()
        self.ooo.clear()
        self.rx_msg = None

    def _check_up(self):
        if not self.up and self.got_lreq and self.got_lack:
            self.up = True
            self._reset_seq()
            log.info("link up; host parameters %s", self.peer.hex(" ") if self.peer else None)

    def _iframe(self, f):
        self._ack_to(f.b3 & 0x7F)
        ns = f.b2 & 0x1F
        if f.b3 & POLL:
            self.need_rr = True
        if self.vr is None:                 # first frame after a resync
            self.vr = (ns - 1) % MOD
        nxt = (self.vr + 1) % MOD
        if ns == nxt:
            self._deliver(f)
            self.srej_sent = None
            while (self.vr + 1) % MOD in self.ooo:
                self._deliver(self.ooo.pop((self.vr + 1) % MOD))
            self.need_rr = True
        elif 0 < (ns - self.vr) % MOD <= WINDOW:
            self.ooo[ns] = f
            if self.srej_sent != nxt:
                self._ctl(SREJ, nxt)
                self.srej_sent = nxt
                self.stats["srej_tx"] += 1
        else:
            self.need_rr = True             # duplicate: ack again

    def _deliver(self, f):
        self.vr = f.b2 & 0x1F
        self.stats["rx_i"] += 1
        if f.b1 & BOM:
            self.rx_msg = bytearray()
        if self.rx_msg is None:
            return                          # continuation without a start
        self.rx_msg += f.data or b""
        if f.b1 & EOM:
            self.messages.append(bytes(self.rx_msg))
            self.rx_msg = None

    # ---- driving
    def poll(self, timeout=0.05):
        """Read for up to timeout, run timers; return the list of completed messages."""
        data = self.t.read(timeout)
        if data:
            for f in self.parser.feed(data):
                self._frame(f)
        now = time.monotonic()
        if not self.got_lack and now - self.last_c0 > 2.0:
            self.send_lreq(repeat=self.c0_count > 0)
        if self.got_lack and not self.got_lreq and not self.up and now - self.lack_time > 1.5 \
                and now - self.last_resync > 2.0:
            self.resync = True
            self.last_resync = now
            self._ctl(RR, POLL)             # the host answers an RR poll at once with its N(R)
        if self.up:
            for ns, e in list(self.unacked.items()):
                if now - e[2] > max(0.6, 3 * self.ack_ms / 1000):
                    self._resend(ns)
                    break                   # oldest only (SREJ-capable link, §5)
            if self.need_rr and not self.queue:
                self._ctl(RR, self.nr)
                self.need_rr = False
            if now - self.last_rx > 20:
                raise LinkDown("no frames from the host for 20 s")
        out, self.messages = self.messages, []
        return out

    def wait_up(self, timeout=30):
        end = time.monotonic() + timeout
        while not self.up:
            if time.monotonic() > end:
                raise LinkDown("no link: AT lines %r, host C0 %s, D0 %s" % (
                    self.modem_log, self.got_lreq, self.got_lack))
            self.messages += self.poll(0.05)
        return True
