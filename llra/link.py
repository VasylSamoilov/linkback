# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""LLRA link layer, 3-WIRE mode (docs/protocols/laplink-ra.md §3, §4).

One frame on the wire:
    sender T = type<<4 | chan  ->  receiver R = 80h | chan<<3 | type  (or 80h | type)
    sender h1, len_hi, len_lo, hchk = FFh - h1 - len_hi - len_lo, data, trailer (1 or 2 bytes)
Trailer coverage: h1, len_lo, len_hi, data. Type-3 (hello) frames use (0 - sum) & FFh.

The link is driven from one thread: send() does the T/R handshake and sends the block; poll() takes
one incoming frame. Frames that arrive while send() waits for its R are kept for poll().

The transport moves the bytes. A byte stream (serial, DOSBox) is wrapped in ByteFraming. A transport
with framed = True (the parallel 4-BIT cable, llra/parallel.py) brings its own send_t, send_r,
send_block and read_block, because there T, R and blocks each have their own handshake.
"""
import logging
import random
import struct
import time

log = logging.getLogger("llra.link")

CK_SUM8, CK_FLETCHER, CK_CRC = 0x01, 0x08, 0x10
BASE = 115200


class LinkReset(Exception):
    """The peer sent a hello on an established link: it restarted."""


def crc16_8408(bs, crc=0xFFFF):
    """Reflected CRC-16, polynomial 8408h, no final inversion (LapLink 6's link CRC as it is)."""
    for b in bs:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0x8408 if crc & 1 else crc >> 1
    return crc


def crc16_x25(bs, crc=0xFFFF):
    """CRC-16/X-25: crc16_8408 inverted at the end (LLRA's CRC-16)."""
    return crc16_8408(bs, crc) ^ 0xFFFF


def _add1(a, b):
    s = a + b
    if s > 0xFF:
        s = (s & 0xFF) + 1
    return 0 if s == 0xFF else s


def fletcher(bs):
    s1 = s2 = 0
    for b in bs:
        s1 = _add1(s1, b)
        s2 = _add1(s2, s1)
    c0 = 0xFF - _add1(s1, s2)
    c1 = 0xFF - _add1(c0, s1)
    return bytes([c0, c1])


def trailer(kind, ftype, h1, data):
    cov = bytes([h1, len(data) & 0xFF, len(data) >> 8]) + data
    if ftype == 3:
        s = (-sum(cov)) & 0xFF
        return bytes([s]) if kind == CK_SUM8 else bytes([s, 0xFF if s & 0x80 else 0])
    if kind == CK_CRC:
        c = crc16_x25(cov)
        return bytes([c & 0xFF, c >> 8])
    if kind == CK_FLETCHER:
        return fletcher(cov)
    return bytes([(0xFF - sum(cov)) & 0xFF])


def negotiate_checksum(own_mask, own_pref, peer_mask, peer_pref):
    """The table entry both sides pick (docs/protocols/laplink-ra.md §4.5), as the palmtop picks it."""
    cx = own_mask & peer_mask
    if peer_pref >= own_pref and peer_pref & cx:
        sel = peer_pref
    elif own_pref & cx:
        sel = own_pref
    else:
        sel = cx
    for bit in (CK_CRC, CK_FLETCHER, CK_SUM8):
        if sel & bit:
            return bit
    return CK_SUM8


def build_hello(prefer=CK_CRC, fastest_div=1, slowest_div=6, max_frame=0x800):
    """Our 46-byte hello (§4.5): 3-WIRE only (+1A mask 1, +1C 0), so a stock peer never picks 7-WIRE."""
    p = bytearray(0x2E)
    struct.pack_into("<H", p, 0x00, 1)
    p[0x05] = 3                         # R carries the channel; the peer checks the cc nibble in ACKs
    p[0x06:0x0A] = b"\x00\x01\x03\x01"
    struct.pack_into("<H", p, 0x0A, 0x8000)
    struct.pack_into("<H", p, 0x0C, max_frame)
    p[0x0E] = 1
    struct.pack_into("<H", p, 0x12, CK_SUM8 | CK_FLETCHER | CK_CRC)
    p[0x14] = prefer
    struct.pack_into("<HHHHHHH", p, 0x16, 2, 5, 1, 0, fastest_div, slowest_div, fastest_div)
    return bytes(p)


def build_parallel_hello(prefer=CK_CRC, max_frame=0x1000):
    """The hello for the parallel link (laplink-ra-parallel.md §7, §10): mode mask 1 and +1C = 0
    force 4-BIT on both ends; +20 = 1 and +22 = +24 = FFFFh force a handshake on every nibble both ways.
    +16 mode index 0, +18 two modes, +1E the calibration count 46h as LLRA sends (none of the three is
    read by the peer). +0C = 1000h, the LPT default max payload."""
    p = bytearray(build_hello(prefer, max_frame=max_frame))
    struct.pack_into("<HHHHHHH", p, 0x16, 0, 2, 1, 0, 0x46, 1, 0xFFFF)
    struct.pack_into("<H", p, 0x24, 0xFFFF)
    return bytes(p)


def block_header(h1, n):
    return bytes([h1, n >> 8, n & 0xFF, (0xFF - h1 - (n >> 8) - (n & 0xFF)) & 0xFF])


def header_ok(hdr):
    h1, lh, ll, hc = hdr
    return hc == (0xFF - h1 - lh - ll) & 0xFF


class BlockError(Exception):
    """A block did not arrive whole: timeout or a bad header. The text goes to the trace."""


class ByteFraming:
    """3-WIRE framing over a byte transport: T, R and the block are plain bytes on the line (§4.3)."""

    def __init__(self, tp):
        self.tp = tp

    def send_t(self, t):
        self.tp.write(bytes([t]))
        return True

    def send_r(self, r):
        self.tp.write(bytes([r]))
        return True

    def send_block(self, header, data, tr):
        self.tp.write(header + data + tr)
        return True

    def read_block(self, ntrail):
        """(h1, data, trailer) or BlockError."""
        hdr = []
        for i in range(4):
            b = self.tp.read_byte(0.6 if i == 0 else 0.3)
            if b is None:
                raise BlockError(f"block timeout after {bytes(hdr).hex()}")
            hdr.append(b)
        if not header_ok(hdr):
            raise BlockError(f"header check {bytes(hdr).hex()}")
        ln = hdr[1] << 8 | hdr[2]
        body = bytearray()
        while len(body) < ln + ntrail:
            b = self.tp.read_byte(0.3)
            if b is None:
                raise BlockError(f"data timeout {len(body)}/{ln + ntrail}")
            body.append(b)
        return hdr[0], bytes(body[:ln]), bytes(body[ln:])


class Link:
    def __init__(self, transport, prefer=CK_CRC, max_baud=115200, trace=None):
        self.tp = transport
        self.fr = transport if getattr(transport, "framed", False) else ByteFraming(transport)
        self.parallel = getattr(transport, "parallel", False)     # no baud, no BREAK, no speed hunt
        self.prefer = prefer
        self.fastest_div = max(1, BASE // max_baud)
        self.ck = CK_SUM8
        self.connected = False
        self.peer_hello = None
        self.own_hello_done = False
        self.r_channel = True           # our R form: from the peer hello +05 (3 = with channel)
        self.inbox = []
        self.trace = trace              # callable(direction, text) for debugging
        self.baud = 19200
        self.stats = {"tx": 0, "rx": 0, "bad": 0, "t_retry": 0}

    # ---- low level
    def _t(self, d, text):
        if self.trace:
            self.trace(d, text)

    def _r_for(self, t):
        ftype, chan = t >> 4, t & 0x0F
        return 0x80 | (chan << 3) | ftype if self.r_channel else 0x80 | ftype

    @staticmethod
    def _valid_t(b):
        return b >> 4 <= 3 and (b & 0x0F) < 6

    def _trailer_len(self, ftype):
        if not self.connected:
            return 1
        return 1 if self.ck == CK_SUM8 else 2

    def _receive_block(self, t):
        """We got T: answer R and read the block. Returns (t, h1, data) or None."""
        if not self.fr.send_r(self._r_for(t)):
            self._t("rx", f"T={t:02x} R not taken")
            self.stats["bad"] += 1
            return None
        try:
            h1, data, tr = self.fr.read_block(self._trailer_len(t >> 4))
        except BlockError as e:
            self._t("rx", f"T={t:02x} {e}")
            self.stats["bad"] += 1
            return None
        want = trailer(self.ck if self.connected else CK_SUM8, t >> 4, h1, data)
        if (tr[:1] != want[:1]) if t >> 4 == 3 else (tr != want):
            self._t("rx", f"T={t:02x} trailer {tr.hex()} want {want.hex()}")
            self.stats["bad"] += 1
            return None
        self.stats["rx"] += 1
        self._t("rx", f"T={t:02x} h1={h1:02x} {data.hex(' ')}")
        return t, h1, data

    def _incoming(self, t):
        if not self.connected and t >> 4 != 3:
            return              # only hellos before the link is up
        f = self._receive_block(t)
        if f is None:
            return
        if f[0] >> 4 == 3:
            self._hello(f[2])
        else:
            self.inbox.append(f)

    def _hello(self, data):
        if self.connected:
            log.warning("peer hello on an established link: peer restarted")
            raise LinkReset()
        self.peer_hello = data
        self.r_channel = data[5] == 3
        log.info("peer hello: mask %02x pref %02x fastest div %d", struct.unpack_from("<H", data, 0x12)[0],
                 data[0x14], struct.unpack_from("<H", data, 0x22)[0])
        self._check_connected()

    def _check_connected(self):
        if self.connected or not (self.peer_hello and self.own_hello_done):
            return
        p = self.peer_hello
        peer_mask, peer_pref = struct.unpack_from("<H", p, 0x12)[0], p[0x14]
        peer_fast = struct.unpack_from("<H", p, 0x22)[0] or 1
        self.ck = negotiate_checksum(CK_SUM8 | CK_FLETCHER | CK_CRC, self.prefer, peer_mask, peer_pref)
        ck_name = {CK_SUM8: "8-bit", CK_FLETCHER: "Fletcher-16", CK_CRC: "CRC-16"}[self.ck]
        if self.parallel:
            # our +1C = 0 makes both ends take 4-BIT; peer +22 is a loop time, not a divisor
            self.connected = True
            log.info("link up: parallel 4-BIT, peer max frame %04x, checksum %s",
                     struct.unpack_from("<H", p, 0x0C)[0], ck_name)
            return
        div = max(peer_fast, self.fastest_div)
        new = BASE // div
        if new != self.baud:
            # let our last block leave the line first: a USB adapter's flush() may return early. The
            # hello block is 51 bytes, 27 ms at 19200
            time.sleep(0.06)
        self.baud = new
        self.tp.set_baud(self.baud)
        self.connected = True
        log.info("link up: %d baud, checksum %s", self.baud, ck_name)

    @property
    def line(self):
        """The line as the user sees it: '115200 baud' or 'parallel 4-BIT'."""
        return "parallel 4-BIT" if self.parallel else f"{self.baud} baud"

    # ---- frames
    def send(self, t, h1, data, attempts=40, stop_on_rx=False):
        """T/R handshake, then the block. True when the block went out. With stop_on_rx, give up
        (False) as soon as a peer frame came in meanwhile, so the caller can handle it first."""
        assert data, "never send len 0"
        ftype = t >> 4
        # the whole block is ready before T: on the parallel cable the peer waits for h1 on a poll count
        header = block_header(h1, len(data))
        tr = trailer(self.ck if self.connected else CK_SUM8, ftype, h1, data)
        for attempt in range(attempts):
            if not self.fr.send_t(t):
                # parallel only: T not taken. The peer is strobing its own byte (a crossing T, which
                # the listen takes) or is not polling; back off with jitter as for a crossing T
                self.stats["t_retry"] += 1
                self._listen(random.uniform(1, 3) * 0.055)
                if stop_on_rx and self.inbox:
                    return False
                continue
            # LPT: a late R comes within P+8Fh = 4 ticks (220 ms); one tick more for its own poll
            wait = 0.22 + 0.055 * min(attempt, 8) + (0.055 if self.parallel else 0)
            end = time.monotonic() + wait
            got_r = False
            while True:
                b = self.tp.read_byte(max(0.0, end - time.monotonic()))
                if b is None:
                    break
                if b & 0xC0 == 0x80 and (b & 7) == ftype:
                    got_r = True
                    break
                if self._valid_t(b):
                    # The peer's T crossed ours (a collision, docs/protocols/laplink-ra.md §4.4). Like the
                    # peer, we do not answer it: both back off and listen. A peer type-1 frame against our
                    # non-type-1 frame gets the floor (back-off 3*P+91h+2 ticks); otherwise P+91h.
                    # P+91h = 2 ticks.
                    if b == 0x30 and ftype != 3 and self.connected:
                        raise LinkReset()
                    if b >> 4 == 1 and ftype != 1:
                        backoff = random.uniform(1, 8) * 0.055
                    else:
                        backoff = random.uniform(1, 3) * 0.055
                    self._listen(backoff)
                    if stop_on_rx and self.inbox:
                        return False
                    break
            if got_r:
                if not self.fr.send_block(header, data, tr):
                    self._t("tx", f"T={t:02x} h1={h1:02x} block not taken")
                    self.stats["bad"] += 1
                    continue
                self.stats["tx"] += 1
                self._t("tx", f"T={t:02x} h1={h1:02x} {data.hex(' ')}")
                return True
            self.stats["t_retry"] += 1
        return False

    def _listen(self, seconds):
        """Receive-ready for a while (a back-off): serve any T that comes."""
        end = time.monotonic() + seconds
        while True:
            b = self.tp.read_byte(max(0.0, end - time.monotonic()))
            if b is None:
                return
            if self._valid_t(b):
                self._incoming(b)

    def poll(self, timeout):
        """One received frame (t, h1, data), or None after timeout."""
        if self.inbox:
            return self.inbox.pop(0)
        end = time.monotonic() + timeout
        while True:
            b = self.tp.read_byte(max(0.0, end - time.monotonic()))
            if b is None:
                return self.inbox.pop(0) if self.inbox else None
            if self._valid_t(b):
                self._incoming(b)
                if self.inbox:
                    return self.inbox.pop(0)

    def establish(self, timeout=60, start_bauds=(19200, 115200, 57600, 38400)):
        """BREAK, then the hello exchange (§4.2, §4.5). Returns when the link is up.

        A palmtop with Baud=0 says hello at 19200; one with a fixed Baud= (the Server application's
        115200, say) at that speed (§2). We listen at each start speed in turn, about 3 s each.

        On the parallel cable: the link pulse burst instead of BREAK, then the hello, no speeds."""
        if self.parallel:
            return self._establish_parallel(timeout)
        self.tp.drain()
        hello = build_hello(self.prefer, self.fastest_div)
        end = time.monotonic() + timeout
        next_hello = 0
        k = 0
        next_speed = 0
        heard = False
        while not self.connected:
            now = time.monotonic()
            if now > end:
                raise TimeoutError("no LLRA peer answered (is LLRA running on the palmtop?)")
            if self.peer_hello is None and not self.own_hello_done and now >= next_speed:
                self.baud = start_bauds[k % len(start_bauds)]
                self.tp.set_baud(self.baud)
                if k == 0:
                    self.tp.send_break()        # once: a link reset for the peer (§3)
                k += 1
                log.info("listening for the palmtop's hello at %d baud", self.baud)
                next_speed = now + 3.2
                next_hello = 0
                heard = False
            # our hello unprompted only at the first speed (the Baud=0 case); at the others only once the
            # palmtop's T=30h was heard there, so we never send at a speed it is not on
            may_send = self.baud == start_bauds[0] or heard
            if may_send and not self.own_hello_done and time.monotonic() >= next_hello:
                if self.send(0x30, 0x01, hello, attempts=1):
                    self.own_hello_done = True
                    self._check_connected()
                    continue
                next_hello = time.monotonic() + 1.0
            b = self.tp.read_byte(0.1)
            if b == 0x30:
                heard = True
            if b is not None and self._valid_t(b):
                self._incoming(b)
        return self

    def _establish_parallel(self, timeout):
        """laplink-ra-parallel.md §6, §10: the peer resends its hello every 24h ticks; we send ours
        every second or so, with jitter so two of our own stacks do not stay in step."""
        self.tp.drain()
        self.tp.send_break()                # the link pulse burst (parallel §5), harmless to a polled peer
        hello = build_parallel_hello(self.prefer)
        end = time.monotonic() + timeout
        next_hello = 0
        while not self.connected:
            if time.monotonic() > end:
                if self.tp.peer_strobe():
                    raise TimeoutError("no LLRA peer answered, and the peer's strobe (pin 11 BUSY) is held: "
                                       "is the cable in, LLRA started for LPT, or is a printer attached?")
                raise TimeoutError("no LLRA peer answered on the parallel cable (is LLRA running on the "
                                   "palmtop, set to this LPT port?)")
            if not self.own_hello_done and time.monotonic() >= next_hello:
                if self.send(0x30, 0x01, hello, attempts=1):
                    self.own_hello_done = True
                    self._check_connected()
                    continue
                next_hello = time.monotonic() + random.uniform(0.8, 1.3)
            b = self.tp.read_byte(0.1)
            if b is not None and self._valid_t(b):
                self._incoming(b)
        return self
