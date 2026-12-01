# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""The byte and frame layer of Total Commander's port connection on the LapLink 4-bit cable
(docs/protocols/totalcmd-portconnect.md §3, §4), on any llra.parport port.

Cable: our D0..D3 -> peer S3..S6, our D4 -> peer S7 (BUSY, read inverted: peer D4 = 1 <=> S7 = 0).
This is the same cable as LLRA's 4-BIT mode, but TC's handshake is its own: idle is D = 00h, a byte
goes low nibble first with D4 = 1, and the receiver acks with 10h / 00h, putting a verdict code on
D0..D3 with its last ack of a frame.

    send a byte b                           receive a byte
    out (b & 0Fh) | 10h                     wait S7 = 0; read S; lo = S >> 3 & 0Fh; out 10h
    wait S7 = 0                             wait S7 = 1; read S; hi = (S << 1) & F0h
    out b >> 4                              out 00h, or after the last byte the verdict code
    wait S7 = 1; code = S & 78h

The sender restarts the frame on code 78h (bad sum), stops on 70h (sequence) and 68h (abort).
Timeouts: TC waits up to 3 s per edge; `edge` here. No fixed delays inside a frame.

UNTESTED ON HARDWARE: checked against our own simulated cable and a scripted peer written from the
protocol document (tests/test_tcport.py).
"""
import logging
import time

from . import frame as fr

log = logging.getLogger("tcport.cable")

BUSY = 0x80         # S7: the peer's D4, inverted
NIB = 0x78          # S3..S6: the peer's D0..D3


class CableLink:
    def __init__(self, port, edge=3.0, fail_pause=0.05, signal_step=0.1, unknown_step=0.05, turnaround=0.002,
                 trace=None):
        """port: a llra.parport port (claimed here). edge: the per-edge timeout (TC: 3000 ms).
        fail_pause: the pause after a failed send (50 ms). signal_step, unknown_step: the steps of the
        failure and "unknown command" signals (100 and 50 ms). turnaround: see send(); also how long
        a verdict stays on the lines before our idle 00h may replace it.
        trace(direction, seq, data, result): called for every frame, for -vvv."""
        self.port = port
        self.edge = edge
        self.turnaround = turnaround
        self._verdict_at = -1e9
        self.rx_hook = None             # tests: rx_hook(position in frame, byte) -> byte (line errors)
        self.fail_pause = fail_pause
        self.signal_step = signal_step
        self.unknown_step = unknown_step
        self.trace = trace
        self.stats = {"sent": 0, "received": 0, "resent": 0, "bad_sums": 0, "failed": 0}
        port.claim()
        port.data_dir(False)
        self.init_port()

    # ---- port
    def init_port(self):
        """As TC opens the port: control 04h (nINIT high, IRQ off, data lines out), data 00h (idle)."""
        self.port.write_control(0x04)
        self.port.write_data(0x00)

    def idle(self):
        self._turn()
        self.port.write_data(0x00)

    def close(self):
        try:
            self.port.write_data(0x00)
            self.port.release()
        finally:
            self.port.close()

    def _pause(self, seconds):
        """A wait that keeps the lines as they are (TC processes window messages meanwhile)."""
        if seconds > 0:
            time.sleep(seconds)

    def _turn(self):
        left = self._verdict_at + self.turnaround - time.monotonic()
        if left > 0:
            time.sleep(left)

    # ---- signals
    def fail_signal(self):
        """The receiver's failure signal: 1Eh, 0Eh, then idle. A sender in the middle of a
        byte sees D4 rise and fall with code 0Eh, which it takes as a sequence error and stops."""
        self._turn()
        w = self.port.write_data
        w(0x1E)
        self._pause(self.signal_step)
        w(0x0E)
        self._pause(self.signal_step)
        w(0x00)

    def unknown_signal(self):
        """The server's answer to an unknown command: 0Eh 1Eh 0Eh 1Eh, then idle. TC starts
        it right after the frame's verdict; a sender that reads the code late sees 0Eh and fails. We
        keep the turnaround first, so the command frame itself counts as delivered."""
        self._turn()
        w = self.port.write_data
        for v in (0x0E, 0x1E, 0x0E, 0x1E):
            w(v)
            self._pause(self.unknown_step)
        w(0x00)

    def wake(self):
        """The client's hand-sent 18h before CONNECT: only when the peer is idle.
        False if the peer is not idle or does not answer."""
        p = self.port
        w, wait = p.write_data, p.wait_status
        w(0x00)
        if not p.read_status() & BUSY:
            return False
        w(0x18)
        if wait(BUSY, 0, self.edge) is None:
            w(0x00)
            return False
        w(0x01)
        if wait(BUSY, BUSY, self.edge) is None:
            w(0x00)
            return False
        return True

    # ---- frames
    def send(self, seq, data=b""):
        """Send one frame. R_OK, R_ABORTED (receiver answered 0Dh) or R_FAIL.

        Nothing in the protocol tells a receiver that the sender has seen its last ack (the verdict):
        if the receiver raises D4 for its own reply too soon, the sender misses the drop and times out.
        TC's own turnaround is its command processing. Ours is `turnaround` (2 ms) after our last
        verdict before our first nibble; a sleep, so a thread at the other end of the simulated cable
        gets to run. (Not in TC's code; it only adds a pause.)"""
        self._turn()
        p = self.port
        w, rs, wait = p.write_data, p.read_status, p.wait_status
        raw = fr.build(seq, data)
        edge = self.edge
        result = fr.R_OK
        i = 0
        n = len(raw)
        while i < n:
            b = raw[i]
            w((b & 0x0F) | 0x10)
            if wait(BUSY, 0, edge) is None:
                result = fr.R_FAIL
                break
            w(b >> 4)
            if wait(BUSY, BUSY, edge) is None:
                result = fr.R_FAIL
                break
            code = rs() & NIB
            if code == 0:
                i += 1
            elif code == 0x78:
                self.stats["resent"] += 1
                log.debug("bad sum at the receiver: frame seq %d again", seq)
                i = 0
            elif code == 0x70:
                result = fr.R_FAIL
                break
            elif code == 0x68:
                result = fr.R_ABORTED
                break
            else:
                i += 1                      # other codes: TC goes on
        if result != fr.R_OK:
            w(0x00)
            self.stats["failed"] += 1
            self._pause(self.fail_pause)
        else:
            self.stats["sent"] += 1
        if self.trace:
            self.trace(">", seq, data, result)
        return result

    def receive(self, expected, first=None, idle=False):
        """Receive one frame expecting `expected` as its seq (fr.SEQ_ABORT: we abort the peer's
        stream). first: the timeout for the first edge (default `edge`); idle: nap between reads while
        waiting for it. Returns (result, seq, data); result R_OK, R_SEQ or R_FAIL. On R_FAIL the failure
        signal has been sent."""
        p = self.port
        w, rs, wait = p.write_data, p.read_status, p.wait_status
        rd = fr.FrameReader()
        bad = 0
        result = None
        to = self.edge if first is None else first
        nap = idle
        while result is None:
            if wait(BUSY, 0, to, idle=nap) is None:
                result = fr.R_FAIL
                break
            lo = (rs() >> 3) & 0x0F
            w(0x10)
            if wait(BUSY, BUSY, self.edge) is None:
                result = fr.R_FAIL
                break
            b = ((rs() << 1) & 0xF0) | lo
            if self.rx_hook is not None:
                b = self.rx_hook(rd.count, b)
            to, nap = self.edge, False
            r = rd.feed(b)
            if r is None:
                w(0x00)
                continue
            if r == "header":
                result = fr.R_FAIL
                log.debug("bad frame header %s", bytes(rd.buf).hex())
                break
            code, result, bad = fr.verdict(rd, expected, bad)
            w(code)
            self._verdict_at = time.monotonic()
            if code == fr.V_BADSUM:
                self.stats["bad_sums"] += 1
                log.debug("bad sum in frame seq %d (%d so far)", rd.seq, bad)
                if result is None:
                    rd.reset()
        if result == fr.R_FAIL:
            self.stats["failed"] += 1
            self.fail_signal()
            if self.trace:
                self.trace("<", None, b"", result)
            return result, None, b""
        self.stats["received"] += 1
        if self.trace:
            self.trace("<", rd.seq, rd.data, result)
        return result, rd.seq, rd.data

    def idle_poll(self, timeout, poll=0.1):
        """The server's idle loop: hold 00h, look at the lines every `poll` s. On the peer's
        D4 with nibble 8, ack with 10h; if the next nibble is 1 (the byte 18h), write 00h and return True:
        a frame follows (its 18h was the one we just took, or the next one). Otherwise write 0Eh.
        False after timeout (None: wait forever)."""
        p = self.port
        w, rs, wait = p.write_data, p.read_status, p.wait_status
        end = None if timeout is None else time.monotonic() + timeout
        self._turn()            # keep a verdict (e.g. 0Dh) on the lines until the sender has read it
        while True:
            w(0x00)
            left = poll if end is None else min(poll, end - time.monotonic())
            if left <= 0:
                return False
            s = wait(BUSY, 0, left, idle=True)
            if s is not None:
                s = rs()
                if (s >> 3) & 0x0F == 8:
                    w(0x10)
                    if wait(BUSY, BUSY, self.edge) is not None:
                        if (rs() >> 3) & 0x0F == 1:
                            w(0x00)
                            return True
                        w(0x0E)
                # TC waits for its next 100 ms tick before it looks again
                self._pause(poll)
