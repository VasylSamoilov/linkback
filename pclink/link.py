# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""The packet layer of PC Link (docs/protocols/zaurus-pclink.md, sections 2 to 5): the serial port, control and data
packets, one block sent or received with its link-up, retries and timeouts, streams of blocks, and the two
ways to stop a stream in the middle.

Control packet:  00 00 00 00 00 96 82 cc
Data packet:     00 00 00 00 00 96 81 10 bb bb 01 40 FE ll ll  payload  ss ss
(bb = block number, ll = payload length, ss = 16-bit sum of the payload bytes, all low byte first.)

Sender, for every block: ENQ until the Zaurus answers SYN (one ENQ a second), the packet, then ACK within 5 s;
4 tries. Receiver: ENQ, SYN, the packet, ACK if good, NAK otherwise; 20 s per try, 4 tries.
"""
import time

ENQ, ACK, CTL10, NAK, SYN, CAN = 0x05, 0x06, 0x10, 0x15, 0x16, 0x18
CODES = frozenset({ENQ, ACK, CTL10, NAK, SYN, CAN})        # the codes a receiver takes after 96 82
NAMES = {ENQ: "ENQ", ACK: "ACK", CTL10: "10", NAK: "NAK", SYN: "SYN", CAN: "CAN"}
PRE = b"\x00" * 5
LAST = 0xFFFF           # the number of a stream's last block (and of a command)
BLOCK = 512             # data bytes per block we send
MAX_PAYLOAD = 2048      # a longer length field is taken as a broken packet
WAKE = bytes.fromhex("0B 21 37 45 50 64 70 D1 56 D0 87 91 11")


class LinkError(Exception):
    """The link failed: no answer, or no good block after all tries."""


class Aborted(Exception):
    """A stream we stopped on purpose (the user cancelled)."""


class Timing:
    """Every wait of the link, in seconds. The defaults are the protocol's; tests give shorter ones."""
    enq = 0.2           # one ENQ, waiting for SYN (ZLink: 1 s; a ZR-5800 answers in 20-60 ms but drops an ENQ
                        # that comes right after a finished exchange, so a quick second ENQ saves most of 1 s)
    ready_for = 0.5     # a SYN younger than this still stands: the block goes out without a new ENQ
    linkup = 90.0       # the link-up before each block we send
    ack = 5.0           # ACK after a block we sent
    send_tries = 4
    recv = 20.0         # one receive try: the ENQ, and then the packet after our SYN
    recv_tries = 4
    short = 5.0         # the lock probe's receive (SYSTEM.INF)
    short_tries = 2
    error = 10.0        # the reply to ZRSYST ERROR
    quiet = 6.0         # stopping a reception: done when no ENQ came for this long
    quiet_after = 1.5   # ... or this long once we NAKed recv_tries times (the ZR-5800 then gives up: seen)
    abort_cap = 120.0   # ... or after this long, whatever comes
    wake_reply = 0.5    # the F4/F5 answer to F0

    def __init__(self, **kw):
        for k, v in kw.items():
            if not hasattr(Timing, k):
                raise TypeError("unknown timing %r" % k)
            setattr(self, k, v)


def sum16(payload):
    return sum(payload) & 0xFFFF


def control_packet(code):
    return PRE + bytes((0x96, 0x82, code))


def data_packet(blk, payload):
    n, s = len(payload), sum16(payload)
    return PRE + bytes((0x96, 0x81, 0x10, blk & 0xFF, blk >> 8, 0x01, 0x40, 0xFE, n & 0xFF, n >> 8)) + \
        bytes(payload) + bytes((s & 0xFF, s >> 8))


def blocks(data, size=BLOCK):
    """A stream as (block number, bytes): 1, 2, ... and the last one LAST; an empty stream is one empty
    LAST block."""
    n = max(1, (len(data) + size - 1) // size)
    for i in range(n):
        yield (LAST if i == n - 1 else i + 1), data[i * size:(i + 1) * size]


class SerialPort:
    """A serial device (or pyserial URL) at 9600 8O1, no flow control, DTR and RTS on."""

    def __init__(self, spec, baud=9600):
        import serial
        self.ser = serial.serial_for_url(spec, baudrate=baud, bytesize=8, parity="O", stopbits=1, timeout=0,
                                         rtscts=False, xonxoff=False, dsrdtr=False)
        self.set_lines(dtr=True, rts=True)

    def read(self, timeout):
        """What has come in, waiting up to timeout (at most 50 ms at a time) for the first byte; b"" if none."""
        n = self.ser.in_waiting
        if not n:
            self.ser.timeout = max(0.0, min(timeout, 0.05))
            d = self.ser.read(1)
            self.ser.timeout = 0
            if not d:
                return b""
            n = self.ser.in_waiting
            return d + (self.ser.read(n) if n else b"")
        return self.ser.read(n)

    def write(self, data):
        self.ser.write(data)
        self.ser.flush()

    def purge_rx(self):
        self.ser.reset_input_buffer()

    def purge_tx(self):
        self.ser.reset_output_buffer()

    def set_parity(self, odd):
        self.ser.parity = "O" if odd else "N"

    def set_lines(self, dtr=None, rts=None):
        try:
            if dtr is not None:
                self.ser.dtr = dtr
            if rts is not None:
                self.ser.rts = rts
        except (OSError, ValueError, AttributeError):
            pass                        # a URL without modem lines

    def close(self):
        self.ser.close()


def tracer(out, start=None):
    """trace(direction, data) writing one line per read or write:
    time, PC> or <ZR, length, hex, printable text."""
    t0 = time.monotonic() if start is None else start

    def trace(d, data):
        out.write("%9.3f %s %4d %s |%s|\n" % (time.monotonic() - t0, d, len(data), data.hex(" "),
                                             "".join(chr(c) if 32 <= c < 127 else "." for c in data)))
        out.flush()
    return trace


class Link:
    """Blocks and streams over a port (SerialPort or anything with read(timeout), write, purge_rx, purge_tx,
    set_parity, set_lines). trace(direction, bytes): every write ("PC>") and read ("<ZR")."""

    def __init__(self, port, timing=None, trace=None):
        self.port = port
        self.t = timing or Timing()
        self.trace = trace
        self.buf = bytearray()
        self.busy = 0                   # CAN answers to our ENQ seen (the Zaurus was busy)
        self.bad = 0                    # packets with a bad sum
        self.ready_at = None            # when the last SYN came that no block has used yet

    # ---- bytes
    def _write(self, data):
        if self.trace:
            self.trace("PC>", data)
        self.port.write(data)

    def _fill(self, deadline):
        while True:
            left = deadline - time.monotonic()
            d = self.port.read(max(0.0, left))      # past the deadline: only what is there already
            if d:
                break
            if left <= 0:
                return False
        if self.trace:
            self.trace("<ZR", d)
        self.buf += d
        return True

    def _byte(self, deadline):
        while not self.buf:
            if not self._fill(deadline):
                raise TimeoutError
        c = self.buf[0]
        del self.buf[0]
        return c

    def _bytes(self, n, deadline):
        while len(self.buf) < n:
            if not self._fill(deadline):
                raise TimeoutError
        r = bytes(self.buf[:n])
        del self.buf[:n]
        return r

    def purge(self, tx=False):
        """Drop what has come in (and what waits to go out)."""
        self.port.purge_rx()
        if tx:
            self.port.purge_tx()
        self.buf.clear()

    def _sync(self, deadline):
        """Scan for 96, then for the next 81 or 82 (bytes in between are skipped). Returns 0x81 or 0x82."""
        while True:
            if self._byte(deadline) != 0x96:
                continue
            while True:
                t = self._byte(deadline)
                if t in (0x81, 0x82):
                    return t

    # ---- control packets
    def send_ctl(self, code):
        self.ready_at = None
        self._write(control_packet(code))

    def wait_ctl(self, timeout, want=None):
        """The next control code; with want, only that one (any other is read and dropped). A data packet
        on the way is skipped. TimeoutError when none comes in time."""
        dl = time.monotonic() + timeout
        while True:
            if self._sync(dl) == 0x82:
                c = self._byte(dl)
                if c in CODES and (want is None or c == want):
                    return c
                if c == CAN and want == SYN:
                    self.busy += 1

    def link_up(self, budget=None, cancel=None):
        """ENQ every Timing.enq seconds until the Zaurus answers SYN. A CAN answer means it is busy: the next
        ENQ asks again. LinkError when budget seconds pass without SYN. A SYN from a link-up just before
        (Timing.ready_for) is used as it is: a second ENQ after it would be dropped by the Zaurus."""
        if self.ready_at is not None and time.monotonic() - self.ready_at < self.t.ready_for:
            return
        self.ready_at = None
        end = time.monotonic() + (self.t.linkup if budget is None else budget)
        while True:
            self.send_ctl(ENQ)
            try:
                self.wait_ctl(self.t.enq, SYN)
                self.ready_at = time.monotonic()
                return
            except TimeoutError:
                pass
            if time.monotonic() >= end:
                raise LinkError("no answer to ENQ: is the Zaurus in PC Link mode?")
            if cancel is not None and cancel():
                raise Aborted()

    # ---- data packets
    def read_packet(self, deadline):
        """One data packet: (block number, payload), or None on a timeout, a bad length or a bad sum.
        Control packets on the way are skipped."""
        try:
            while self._sync(deadline) != 0x81:
                self._byte(deadline)
            h = self._bytes(8, deadline)        # 10, block, 01 40 FE, length (the 4 constants not checked)
            blk, n = h[1] | h[2] << 8, h[6] | h[7] << 8
            if n > MAX_PAYLOAD:
                self.bad += 1
                return None
            p = self._bytes(n, deadline)
            ck = self._bytes(2, deadline)
        except TimeoutError:
            return None
        if ck[0] | ck[1] << 8 != sum16(p):
            self.bad += 1
            return None
        return blk, p

    def send_block(self, blk, payload, budget=None, cancel=None):
        """One block: link-up, the packet, ACK within Timing.ack; up to Timing.send_tries tries. A NAK
        retries at once; any other code is not an answer and the wait for ACK goes on."""
        pkt = data_packet(blk, payload)
        for _ in range(self.t.send_tries):
            self.link_up(budget, cancel)
            self.ready_at = None
            self._write(pkt)
            end = time.monotonic() + self.t.ack
            while True:
                try:
                    c = self.wait_ctl(max(0.0, end - time.monotonic()))
                except TimeoutError:
                    break
                if c == ACK:
                    return
                if c == NAK:
                    break
            self.purge()
        raise LinkError("block %04X not acknowledged after %d tries" % (blk, self.t.send_tries))

    def recv_block(self, wait=None, tries=None):
        """One block from the Zaurus: (block number, payload). Each try waits for its ENQ, answers SYN and
        reads the packet within wait seconds; ACK if good, else NAK (also when no ENQ came) and the next try.
        No purge after our control codes: on a USB adapter it can eat the start of the reply."""
        wait = self.t.recv if wait is None else wait
        tries = self.t.recv_tries if tries is None else tries
        for _ in range(tries):
            try:
                self.wait_ctl(wait, ENQ)
            except TimeoutError:
                self.send_ctl(NAK)
                continue
            self.send_ctl(SYN)
            r = self.read_packet(time.monotonic() + wait)
            if r is not None:
                self.send_ctl(ACK)
                return r
            self.send_ctl(NAK)
        raise LinkError("no good block from the Zaurus after %d tries" % tries)

    # ---- commands and streams
    def command(self, text, budget=None):
        """A command: one LAST block holding the text and a NUL. RX and TX are purged first."""
        self.purge(tx=True)
        self.send_block(LAST, bytes(text) + b"\x00", budget)

    def send_stream(self, data, progress=None):
        """data in blocks 1, 2, ..., LAST. progress(bytes sent) after each block; when it returns False the
        stream stops before the next block and Aborted is raised (abort_send() then settles the line)."""
        sent = 0
        for blk, chunk in blocks(data):
            self.send_block(blk, chunk)
            sent += len(chunk)
            if progress is not None and progress(sent) is False and blk != LAST:
                raise Aborted()

    def recv_stream(self, wait=None, tries=None):
        """Blocks until the LAST one, joined."""
        out = bytearray()
        while True:
            blk, p = self.recv_block(wait, tries)
            out += p
            if blk == LAST:
                return bytes(out)

    # ---- stopping a stream
    def abort_receive(self):
        """Stop a stream the Zaurus is sending: every block it offers gets NAK, good or not, until no ENQ came
        for Timing.quiet seconds, Timing.quiet_after once it was NAKed recv_tries times (a ZR-5800 resends the
        block about 0.8 s after each NAK and stops after the 4th), or Timing.abort_cap passed. Returns the NAKs
        sent."""
        naks = 0
        cap = time.monotonic() + self.t.abort_cap
        while True:
            left = min(self.t.quiet if naks < self.t.recv_tries else self.t.quiet_after, cap - time.monotonic())
            if left <= 0:
                break
            try:
                self.wait_ctl(left, ENQ)
            except TimeoutError:
                break
            self.send_ctl(SYN)
            self.read_packet(time.monotonic() + self.t.quiet)
            self.send_ctl(NAK)
            naks += 1
        self.purge()
        return naks

    def abort_send(self):
        """Stop a stream we were sending, before its LAST block: an empty LAST block ends it at once. Silence
        does not: a ZR-5800 still waited for the next block after 90 s and took the next command as it. The
        stream is then short of its size, and the Zaurus drops the file (ZRSYST ERROR: NG XPROT 44, seen)."""
        self.purge(tx=True)
        self.send_block(LAST, b"")

    # ---- the optional wake
    def wake(self):
        """The wake sequence at 8N1: DTR and RTS on, 100 ms, RTS off, 50 ms, RTS on, 50 ms, DTR off; F0; an F4
        or F5 answer gets the 13 wake bytes. Then DTR on and 8O1 again. Returns the answer byte or None."""
        p = self.port
        p.set_parity(False)
        p.set_lines(dtr=True, rts=True)
        time.sleep(0.1)
        p.set_lines(rts=False)
        time.sleep(0.05)
        p.set_lines(rts=True)
        time.sleep(0.05)
        p.set_lines(dtr=False)
        self.purge()
        self._write(b"\xf0")
        got = None
        end = time.monotonic() + self.t.wake_reply
        while got is None and time.monotonic() < end:
            d = p.read(end - time.monotonic())
            if d:
                if self.trace:
                    self.trace("<ZR", d)
                got = d[0]
        if got in (0xF4, 0xF5):
            self._write(WAKE)
            time.sleep(0.03)
        self.purge()
        p.set_lines(dtr=True)
        p.set_parity(True)
        return got
