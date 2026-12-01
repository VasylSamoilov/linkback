# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""Auto-start detection in the terminal stream.

    det = Detector()
    event, n = det.feed(chunk)
    show(chunk[:n])                       # terminal output before the trigger
    if event == "zmodem-receive":         # the remote ran sz: its ZRQINIT came
        receive(ch, dest, "zmodem", first_bytes=det.first_bytes)
    elif event == "zmodem-send":          # the remote ran rz: its ZRINIT came
        send(ch, paths, "zmodem", first_bytes=det.first_bytes)
    elif event == "kermit-receive":       # a Kermit Send-Init packet (the remote runs "kermit -s")
        receive(ch, dest, "kermit", first_bytes=det.first_bytes)

feed() returns (event or None, consumed): chunk[:consumed] is plain terminal output, chunk[consumed:]
starts the protocol stream. A trigger may be split across chunks: its first part was then already
returned as output of the earlier chunk (a few bytes such as "**" on the screen); det.first_bytes is the
whole trigger plus chunk[consumed:], which is what the protocol wants as first_bytes (passing
chunk[consumed:] works too, the protocols resynchronise). After an event the detector is reset.
"""
import re

ZRQINIT = b"**\x18B00"
ZRINIT = b"**\x18B01"


def _kermit_s_pattern():
    """MARK, LEN (>= 3), SEQ 0 (' '), TYPE 'S', with no parity (or space) and with even, odd or mark
    parity in bit 7 (a peer that adds parity on a line we take as 8-bit, as C-Kermit's "set parity"
    does). Each alternative is consistent in itself: one parity for all four bytes."""
    from .common import parity_table
    alts = []
    for par in (None, "even", "odd", "mark"):
        t = parity_table(par) or bytes(range(256))
        lens = sorted({t[c] for c in range(0x23, 0x7f)})
        cls = b"[" + b"".join(re.escape(bytes([c])) for c in lens) + b"]"
        alts.append(re.escape(bytes([t[0x01]])) + cls + re.escape(bytes([t[0x20], t[0x53]])))
    return re.compile(b"|".join(b"(?:" + a + b")" for a in alts))


_KERMIT_S = _kermit_s_pattern()

_TRIGGERS = ((ZRQINIT, "zmodem-receive"), (ZRINIT, "zmodem-send"))
_KEEP = 6


class Detector:
    def __init__(self, zmodem=True, kermit=True):
        self.zmodem = zmodem
        self.kermit = kermit
        self.tail = b""          # the end of the stream so far (a trigger may start in it)
        self.first_bytes = b""

    def reset(self):
        self.tail = b""

    def feed(self, data):
        data = bytes(data)
        buf = self.tail + data
        off = len(self.tail)
        best = None
        if self.zmodem:
            for pat, ev in _TRIGGERS:
                i = buf.find(pat)
                if i >= 0 and (best is None or i < best[0]):
                    best = (i, ev)
            # hex headers in upper case are valid too ("**\x18B00" is all digits, so only the type differs)
        if self.kermit:
            m = _KERMIT_S.search(buf)
            if m and (best is None or m.start() < best[0]):
                best = (m.start(), "kermit-receive")
        if best is None:
            self.tail = buf[-_KEEP:]
            self.first_bytes = b""
            return None, len(data)
        i, ev = best
        self.first_bytes = buf[i:]
        self.tail = b""
        return ev, max(0, i - off)
