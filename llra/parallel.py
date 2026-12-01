# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""LLRA 2.11 parallel link, 4-BIT mode (docs/protocols/laplink-ra-parallel.md), as a framed transport for
Link.

The classic LapLink cable joins our D0..D3 to the peer's S3..S6 and our D4 to its S7 (BUSY, read
inverted), both ways. A byte goes as two nibbles: the low one while the sender's D4 = 0 (the peer reads
bit7 = 1), the high one while D4 = 1; the receiver acks each nibble by mirroring D4 on its own side.

    T and R (§3): the receiver acks 0Fh / FFh; the T sender checks the ack nibble 1111, which tells
        an ack from a peer that started its own T at the same moment (its nibble is the T channel).
    blocks (§4): h1, len_hi, len_lo, hchk, the data padded to an even length, the trailer; the
        receiver acks 00h / F0h. Every nibble is handshaked: our hello asks for that (+20 = 1,
        +22 = +24 = FFFFh), so the peer never streams unpaced.

The frame layer above (T/R rules, checksums, hello, session) is Link's, unchanged.

Timing (§6, §10): the DOS side polls the port from its timer, every 6.9 or 55 ms, so a strobe
we start (T; R as the receiver; h1 after R) is held up to `hold` (≥ 150 ms). Inside a byte or block it
answers in microseconds; `nibble` (100 ms) is ample. The poll fires on a change against the previous
tick's sample, so after a T or R of ours the line stays idle for `poll_gap` before the next one. After
our final ack of a byte we keep the lines
still for `dwell` (≥ 100 µs) before driving the next strobe, so the peer sees our ack. Inside a byte
or frame we spin on time.perf_counter; while idle we nap between reads.

UNTESTED ON HARDWARE: everything here follows the protocol document and is checked only against our
own simulated cable (tests/test_parallel.py). The DOS deadlines in ms are UNKNOWN (§12).
"""
import time

from .link import BlockError, header_ok

BUSY = 0x80         # status bit 7: the peer's D4, inverted by the port
NIB = 0x78          # status bits 3..6: the peer's D0..D3


def nibble(s):
    return (s >> 3) & 0x0F


class ParallelTransport:
    framed = True
    parallel = True

    def __init__(self, port, hold=0.25, nibble=0.1, dwell=200e-6, ack_grace=0.005, poll_gap=0.06,
                 pulses=False, link_pulses=True):
        """port: a llra.parport port. pulses: send LLRA's four wake pulses before T and R (only an
        IRQ-driven peer would need them; LLRA 2.11 polls, §6). link_pulses: the burst at open and
        close that LLRA sends instead of BREAK (§5). ack_grace: see send_r. poll_gap: see _gap."""
        self.port = port
        self.hold = hold
        self.nib = nibble
        self.dwell = dwell
        self.ack_grace = ack_grace
        self.poll_gap = poll_gap
        self._strobe_end = -1e9
        self.pulses = pulses
        self.link_pulses = link_pulses
        self._quiet = 0.0
        port.claim()
        port.data_dir(False)
        port.write_control(0x04)
        port.write_data(0xFF)                   # idle: D4 = 1, so the peer reads bit7 = 0

    # ---- helpers
    def _settle(self):
        """Keep our last ack on the lines until the dwell is over."""
        left = self._quiet - time.perf_counter()
        if left > 0:
            self.port.wait_status(0, 1, left)   # never matches: a timed wait that keeps reading

    def _acked(self):
        self._quiet = time.perf_counter() + self.dwell

    def _gap(self):
        """DOS takes our T and R from its timer poll, which fires on a change of bit 7 against the value
        the previous tick sampled (stored before the callback runs). After a tick took
        our strobe, the stored value is 1; a new strobe counts only after a tick has seen the line idle.
        So keep idle for poll_gap (one 55 ms tick and a little) after our last T or R. False if the peer
        strobes meanwhile. UNTESTED ON HARDWARE: the tick rate on the palmtop (6.9 or 55 ms)."""
        left = self._strobe_end + self.poll_gap - time.perf_counter()
        return left <= 0 or self.port.wait_status(BUSY, BUSY, left, idle=True) is None

    def _strobed(self):
        self._strobe_end = time.perf_counter()

    def _wake(self):
        w = self.port.write_data
        for _ in range(4):                      # wake pulses: D3 toggles, D4 stays 1
            for v in (0xFC, 0xF4):
                for _ in range(4):
                    w(v)

    def peer_strobe(self):
        return bool(self.port.read_status() & BUSY)

    # ---- byte transport API used by Link
    def write(self, data):
        raise NotImplementedError("the parallel link sends T, R and blocks, not a byte stream")

    def drain(self):
        pass

    def set_baud(self, baud):
        pass

    def send_break(self, duration=0.0):
        """The link pulse burst: D4 stays 1, so a polled peer does not see it."""
        if not self.link_pulses:
            return
        p = self.port
        p.write_control(0x04)
        for v in (0xFB, 0xF3, 0xFB, 0xFF, 0xF7, 0xFF, 0xFB, 0xF3, 0xFB, 0xF3, 0xFB):
            p.write_data(v)
        p.write_data(0xFF)

    def read_byte(self, timeout):
        """One T or R byte from the peer (mirror of ABB9): wait for its strobe, read the low nibble, ack
        0Fh; wait for bit7 = 0, read the high nibble, ack FFh. None after timeout."""
        p = self.port
        rs, w, wait = p.read_status, p.write_data, p.wait_status
        end = time.perf_counter() + timeout
        while True:
            left = end - time.perf_counter()
            if left <= 0 or wait(BUSY, BUSY, left, idle=True) is None:
                return None
            lo = nibble(rs())                   # re-read after the edge: the nibble may settle later
            w(0x0F)
            if wait(BUSY, 0, self.nib) is not None:
                hi = nibble(rs())
                w(0xFF)
                self._acked()
                return hi << 4 | lo
            w(0xFF)
            # a half byte (a peer that gave up, or a held strobe): wait for the line to go idle
            wait(BUSY, 0, max(0.0, end - time.perf_counter()), idle=True)

    def send_t(self, t):
        """Send T (mirror of AB00 without the wake pulses). False if the peer did not take it: it is
        strobing its own byte (then read_byte takes that), or it did not answer within hold."""
        p = self.port
        rs, w, wait = p.read_status, p.write_data, p.wait_status
        if rs() & BUSY or not self._gap():
            return False
        self._settle()
        if self.pulses:
            self._wake()
        w(t | 0xF0)
        w((t & 0x0F) | 0xE0)                    # low nibble, D4 = 0
        s = wait(BUSY, BUSY, self.hold)
        if s is not None and nibble(s) != 0x0F:
            # bit7 = 1 with another nibble: the peer's own T (chan 0..5), or an ack still settling
            s = wait(BUSY | NIB, BUSY | NIB, 50e-6)
        if s is None:
            w(0xFF)
            self._strobed()
            return False
        w(t >> 4)
        w((t >> 4) | 0xF0)                      # high nibble, D4 = 1
        # The receiver acks with FFh, then at once (in DOS: no wait for us) goes on to its wake pulses
        # (D4 = 1, nibble 1100/0100) and its R strobe, whose low nibble is never 1111 (bit 2 is 0). So
        # any change from its 0Fh ack is the ack, even if we were too late to see FFh itself.
        ok = wait(BUSY | NIB, BUSY | NIB, self.nib, differ=True) is not None
        w(0xFF)
        self._acked()
        self._strobed()
        return ok

    def send_r(self, r):
        """Answer T with R (as the DOS receiver sends R in its block receive), then D = F0h,
        ready for h1. The T sender ends its byte with D = FFh; wait for that before our strobe."""
        p = self.port
        w, wait = p.write_data, p.wait_status
        wait(BUSY | NIB, NIB, self.nib)
        if not self._gap():
            return False                        # the peer gave up and strobes again: its new T
        self._settle()
        if self.pulses:
            self._wake()
        w(r | 0xF0)
        w((r & 0x0F) | 0xE0)
        if wait(BUSY, BUSY, self.hold) is None:
            w(0xFF)
            self._strobed()
            return False
        self._strobed()
        w(r >> 4)
        w((r >> 4) | 0xF0)
        # The DOS sender acks with FFh and starts h1 at once (it does not wait for us). Any change
        # from its 0Fh ack is the ack. If h1's low nibble is 1111 and we missed the FFh, the lines look
        # the same as the 0Fh ack; DOS acks within microseconds, so after ack_grace we take it as acked.
        # UNTESTED ON HARDWARE: that grace against the real DOS timing.
        wait(BUSY | NIB, BUSY | NIB, self.ack_grace, differ=True)
        w(0xF0)
        return True

    def read_block(self, ntrail):
        """h1, len_hi, len_lo, hchk, ceil(len/2)*2 data bytes (the pad dropped), ntrail trailer bytes;
        each nibble acked 00h / F0h (mirror of AEE0). (h1, data, trailer) or BlockError."""
        p = self.port
        rs, w, wait = p.read_status, p.write_data, p.wait_status
        hold, nt = self.hold, self.nib
        got = bytearray()

        def fail(msg):
            w(0xF0)
            w(0xFF)
            wait(BUSY, 0, hold, idle=True)      # let the sender give up before we listen again
            self._acked()
            raise BlockError(msg)

        def take(count, first):
            for _ in range(count):
                if wait(BUSY, BUSY, first) is None:
                    return False
                lo = nibble(rs())
                w(0x00)
                if wait(BUSY, 0, nt) is None:
                    return False
                hi = nibble(rs())
                w(0xF0)
                got.append(hi << 4 | lo)
                first = nt
            return True

        if not take(1, hold) or not take(3, nt):
            fail(f"block timeout after {bytes(got).hex()}")
        if not header_ok(got):
            fail(f"header check {bytes(got[:4]).hex()}")
        ln = got[1] << 8 | got[2]
        want = (ln + 1) & ~1
        if not take(want + ntrail, nt):
            fail(f"data timeout {len(got) - 4}/{want + ntrail}")
        w(0xFF)
        self._acked()
        return got[0], bytes(got[4:4 + ln]), bytes(got[4 + want:])

    def send_block(self, header, data, tr):
        """Our block after the peer's R (as the DOS block sender does it, pace FFFFh). The receiver sets D = F0h
        once its R is acked; take that as ready, but wait only a few ms for it (DOS's h1 deadline is a
        poll count), else the dwell alone. False if a nibble was not acked."""
        p = self.port
        w, wait = p.write_data, p.wait_status
        wait(BUSY | NIB, 0, min(self.nib, 0.005))
        self._settle()
        payload = header + data + (b"\0" if len(data) & 1 else b"") + tr
        to = self.hold
        ok = True
        last = len(payload) - 1
        for i, b in enumerate(payload):
            w(b | 0xF0)
            w((b & 0x0F) | 0xE0)
            if wait(BUSY, BUSY, to) is None:
                ok = False
                break
            w(b >> 4)
            w((b >> 4) | 0xF0)
            if i == last:
                # the receiver's F0h ends the frame, and it may start its own T right after: any change
                # from its 00h ack counts (a T on channel 0 looks like 00h and times out, then retries)
                ok = wait(BUSY | NIB, BUSY, self.nib, differ=True) is not None
            elif wait(BUSY, 0, self.nib) is None:
                ok = False
                break
            to = self.nib
        w(0xF0)
        w(0xFF)
        self._acked()
        return ok

    def close(self):
        try:
            self.send_break()
            self.port.write_data(0xFF)
            self.port.write_control(0x04)
            self.port.release()
        finally:
            self.port.close()


def open_parallel(spec, **kw):
    from .parport import open_port
    return ParallelTransport(open_port(spec), **kw)
