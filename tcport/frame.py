# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""Frames of Total Commander's port connection (docs/protocols/totalcmd-portconnect.md §4), no I/O here.

    magic 18 24 42 81 | len32 LE | seq32 LE | data[len] | s1 LE16, s2 LE16

The sum is Adler-32 without the modulo: s1 = 1, s2 = 0; per data byte s1 += b, s2 += s1, both 16-bit.

FrameReader handles bytes as TC's receiver does, including its two resync cases, so a frame whose first 18h was eaten by the server's idle poll still parses.
"""
import struct

MAGIC = b"\x18\x24\x42\x81"
MAX_DATA = 0x1000                   # data blocks and the receiver's clamp
SEQ_LINE = 0                        # command and reply lines
SEQ_ABORT = 0xFFFFFFFF              # -1: abort (len 0 from the sender; as expected seq: receiver aborts)

# verdict codes the receiver writes on D0..D3 after the last byte; the sender reads S & 78h
V_OK, V_ABORT, V_SEQ, V_BADSUM = 0x00, 0x0D, 0x0E, 0x0F

# results, as TC's routines return them (the callers only test for zero)
R_OK = 0
R_ABORTED = 1       # sender: the receiver answered 0Dh (it aborts, or we sent the abort frame)
R_SEQ = 3           # receiver: abort frame, or a sequence slip of at most 2
R_FAIL = 5          # timeout, bad header, sequence error, more than 10 bad sums
BAD_SUM_LIMIT = 10  # the 11th bad frame in one receive fails


def checksum(data, s1=1, s2=0):
    """(s1, s2) after `data`, both 16-bit and wrapping."""
    for b in data:
        s1 = (s1 + b) & 0xFFFF
        s2 = (s2 + s1) & 0xFFFF
    return s1, s2


def trailer(data):
    s1, s2 = checksum(data)
    return struct.pack("<HH", s1, s2)


def build(seq, data):
    """The whole frame as the sender puts it on the cable."""
    return MAGIC + struct.pack("<II", len(data), seq & 0xFFFFFFFF) + bytes(data) + trailer(data)


def to_signed(v):
    return v - 0x100000000 if v & 0x80000000 else v


class FrameReader:
    """Feed received bytes one at a time. feed() returns None while more bytes are wanted, "header" when
    the header cannot be resynced (the receiver gives up: result 5), or "done" after the last byte.
    After "done": seq, data (len clamped to 1000h as TC does), sum_ok."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.buf = bytearray(MAGIC)     # header bytes 0..3 (magic), as rebuilt by the resync
        self.lenb = bytearray(4)
        self.seqb = bytearray(4)
        self.body = bytearray()         # data + trailer
        self.count = 0
        self.total = None               # 16 + len from the unclamped header
        self.length = None
        self.s1, self.s2 = 1, 0

    @property
    def seq(self):
        return struct.unpack("<I", self.seqb)[0]

    def feed(self, b):
        c = self.count
        if c < 4:
            self.buf[c] = b
        elif c < 8:
            self.lenb[c - 4] = b
            if c == 4:
                r = self._resync(b)
                if r:
                    return r
                c = self.count
        elif c < 12:
            self.seqb[c - 8] = b
        else:
            self.body.append(b)
            if c < 12 + self.length:
                self.s1 = (self.s1 + b) & 0xFFFF
                self.s2 = (self.s2 + self.s1) & 0xFFFF
        if c == 7:
            self.length = struct.unpack("<I", self.lenb)[0]
            self.total = self.length + 16
        self.count = c + 1
        if self.total is not None and self.count == self.total:
            return "done"
        return None

    def _resync(self, b):
        """At the 5th byte: the four collected bytes must be the magic, or one of two
        shifted forms."""
        got = bytes(self.buf)
        if got == MAGIC:
            return None
        if got[1:4] == MAGIC[:3]:
            # a stray byte before 18h: drop it; this byte is taken as 81h without a check
            self.buf[:] = MAGIC
            self.lenb[0] = 0
            self.count = 3
            return None
        if got[0:3] == MAGIC[1:4]:
            # the first 18h was eaten (server idle poll): shift the other way
            self.buf[:] = MAGIC
            self.lenb[0] = got[3]
            self.lenb[1] = b
            self.count = 5
            return None
        return "header"

    @property
    def data(self):
        return bytes(self.body[:min(self.length, MAX_DATA)])

    @property
    def sum_ok(self):
        t = self.body[self.length:self.length + 4]
        return len(t) == 4 and struct.unpack("<HH", t) == (self.s1, self.s2)


def verdict(reader, expected, bad_sums):
    """The receiver's decision after the last byte: (code written, result or None to keep
    receiving, new bad_sums count). `expected` is the expected seq, SEQ_ABORT when we abort."""
    seq = reader.seq
    if seq == SEQ_ABORT:
        return V_ABORT, R_SEQ, bad_sums
    if not reader.sum_ok:
        bad_sums += 1
        return V_BADSUM, (R_FAIL if bad_sums > BAD_SUM_LIMIT else None), bad_sums
    if seq == expected:
        return V_OK, R_OK, bad_sums
    if expected == SEQ_ABORT:
        return V_ABORT, R_SEQ, bad_sums
    diff = abs(to_signed(seq) - to_signed(expected))
    return V_SEQ, (R_SEQ if diff <= 2 else R_FAIL), bad_sums
