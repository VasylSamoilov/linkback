# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""Kermit after Frank da Cruz's "Kermit Protocol Manual" and "Kermit, A File Transfer Protocol".

Packet: MARK (SOH) LEN SEQ TYPE DATA CHECK, then the receiver's EOL; numbers are tochar(x) = x + 32.
Long packets: LEN = tochar(0), then LENX1 LENX2 (95 * LENX1 + LENX2 = data + check length) and a
type-1 header check. Block checks: 1 (6-bit sum), 2 (12-bit sum), 3 (CRC-CCITT, bit-reversed).
The Send-Init exchange (S and its ACK, both with check type 1) sets MAXL, TIME, NPAD, PADC, EOL,
QCTL, QBIN, CHKT, REPT, CAPAS (long packets, sliding windows, attributes), WINDO, MAXLX1/2.

Data encoding: control characters (and DEL, also with the 8th bit) as QCTL + (c XOR 64); QCTL, and
QBIN/REPT when in use, prefixed by QCTL; 8th-bit prefixing with QBIN when negotiated; runs of 3 or
more as REPT tochar(n) c. Attribute packets carry size ('1', '!'), date ('#') and type ('"' B8).

Implemented: send and receive, batch, long packets, sliding windows (selective repeat), the three
block checks, 8th-bit and control prefixing, repeat counts, attributes, file and batch interruption
(X/Z in ACKs), E packets. Files go binary (type B8) unless options["text"] is "text" (type AMJ,
CR LF lines in the remote codepage); a text file from the peer (type A) is stored byte-exact unless
text is "text" or "auto". Attributes sent: system id ('.' U1), type, date, size, Unix protection
(','); received ones are all reported. Recovery as C-Kermit's RESEND does it (its ckcfn3.c, sattr /
rsattr / gattr; tested against C-Kermit 10.0): CAPAS bit 16 both ways, the sender adds disposition
'+' R to the A packet, the receiver's ACK carries '1' tochar(n) and the n digits of the length it
has, and the data starts there (binary files only). options resume asks for it when sending; a
sender's R is always honoured. Transfer character sets (options kermit_charset, TRANSFER_CHARSETS): a
text file goes in that standard set with '*' C<designator> in its A packet; a received '*' decides
how text is decoded (else the device codepage, as before).

Server mode (Protocol Manual 6.2), both sides. As the client of a remote server: GET (one R packet per
file specification, the server's wildcards; answered by S and a batch, or E), FINISH (G F), BYE (G L),
REMOTE commands (G D dir, C cd, A pwd, U space, E delete, T type, H help, W who; C host) with short
(text in the ACK) and long replies (S, X text header, D, Z, B: the text is returned). SEND to a server
is the plain send. As a server (Server, as the palmtop's Datacomm is one): S, R (the served directory's
matching files only), I, G F and G L; other REMOTE commands and C / K packets get an E packet, and the
server stays in command wait, NAKing packet 0 on its idle timeouts. Tested against C-Kermit 10.0 both
ways (its `server`; its get, send, remote dir, finish, bye as our client).

Options: check (1/2/3, default 3), window (1-31, default 16), packet_length (long packets, default
4096), eightbit ("auto": accept 8th-bit prefixing if the peer asks; "on": ask for it; "off"),
repeat, long_packets, sliding_windows, attributes, resend (offer recovery; all default True),
resume (send: ask for recovery; default False), timeout, retries.
Parity: on a 7-bit line (options parity / seven_bit / line) we ask for 8th-bit prefixing and drop
bit 7 of what arrives; the parity bit itself is made by the serial port, or in software by
common.ParityChannel on a pty or socket. A peer that adds parity on what we took as an 8-bit line
is detected from its first packet: each byte's bit 7 against even, odd and mark parity (SOH alone
tells nothing about odd: 01h with odd and space, 81h with even and mark); bit 7 is then stripped and
8th-bit prefixing asked for. Space parity looks like none; a peer asking for 8th-bit prefixing is
reported as maybe space. (C-Kermit's "set parity" adds parity in software: without that detection
its packets were never found, and both sides retried until their timeouts ran out.)
"""
import fnmatch
import os
import re
import time

from .common import (Cancelled, Progress, ProtocolError, Result, crc16_kermit, dest_path, finish_file,
                     line_parity, name_codecs, open_dest, open_source, parity_table, safe_name, seven_bit,
                     should_convert)

MARK = 0x01
CR = 0x0d

# Transfer character sets (MS-DOS Kermit's and C-Kermit's SET TRANSFER CHARACTER-SET): text in the
# packets is in this standard set, announced in the attribute packet's encoding attribute '*' as "C" and
# the set's ISO registration designator; "A" is transparent (no translation, as C-Kermit sends it), and
# for plain ASCII C-Kermit sends no '*' at all. The designators as C-Kermit 10.0 sends them, observed on a
# pty (CI6/100 ... CI190); the names are C-Kermit's keywords (its HELP SET TRANSFER lists them). KOI8 is no
# transfer set there (a file set only): a KOI8 device converts on its own side, the wire carries
# CYRILLIC-ISO. UTF-8 (CI190: what C-Kermit sends in its automatic mode from a UTF-8 file) is converted
# too; UCS-2 (CI162) is recognised but not converted (an announced one is stored byte-exact, a quirk).
TRANSFER_CHARSETS = {"ascii": (None, "ascii"), "latin1": ("I6/100", "latin-1"), "latin2": ("I6/101", "iso8859-2"),
                     "latin9": ("I6/203", "iso8859-15"), "cyrillic-iso": ("I6/144", "iso8859-5"),
                     "greek-iso": ("I6/126", "iso8859-7"), "hebrew-iso": ("I6/138", "iso8859-8"),
                     "utf8": ("I190", "utf-8"), "transparent": ("A", None)}
MULTIBYTE_SETS = {"I162": "UCS-2"}


class _Utf8:
    """UTF-8 as a 'codepage' for the text conversion: decoded incrementally (a character may be split
    between two packets' chunks)."""
    name = "utf-8"

    def __init__(self):
        import codecs
        self.dec = codecs.getincrementaldecoder("utf-8")("replace")

    def decode(self, data):
        return self.dec.decode(bytes(data))

    @staticmethod
    def encode_lossy(text):
        return text.encode("utf-8")


def charset_codepage(codec):
    """llra.codepage.Codepage for the single-byte sets (encode_lossy gives close substitutes)."""
    if codec == "utf-8":
        return _Utf8()
    from llra.codepage import Codepage
    return Codepage(codec)


def charset_of(designator):
    """An announced '*' value ("CI6/144", "A") -> (our name or None, Python codec or None)."""
    d = designator or ""
    if d[:1] == "A":
        return "transparent", None
    if d[:1] == "C":
        for name, (des, codec) in TRANSFER_CHARSETS.items():
            if des == d[1:]:
                return name, codec
    return None, None


def tochar(x):
    return x + 32


def unchar(c):
    return c - 32


def ctl(c):
    return c ^ 64


def _valid_prefix(c):
    return 33 <= c <= 62 or 96 <= c <= 126


def check1(data):
    s = sum(data)
    return bytes([tochar((s + ((s & 192) >> 6)) & 63)])


def check2(data):
    s = sum(data) & 0xfff
    return bytes([tochar((s >> 6) & 63), tochar(s & 63)])


def check3(data):
    c = crc16_kermit(data)
    return bytes([tochar((c >> 12) & 0x0f), tochar((c >> 6) & 63), tochar(c & 63)])


CHECKS = {1: check1, 2: check2, 3: check3}
CHECK_NAMES = {1: "type 1 (6-bit checksum)", 2: "type 2 (12-bit checksum)", 3: "type 3 (CRC-16 CCITT)"}

CAP_LONG, CAP_SWIND, CAP_ATTR, CAP_RESEND, CAP_LS = 2, 4, 8, 16, 32
SYSTEM_ID = b"U8" if os.name == "nt" else b"U1"      # our '.' attribute: MS-DOS-like or UNIX
# The Protocol Manual defines #3-#5 (attributes, sliding windows, long packets) and calls the two high
# bits reserved; C-Kermit sets both. Bit 16 is its RESEND (recovery): C-Kermit 10.0 refuses "resend"
# with "RESEND capabilities not negotiated" until the other side sets it (tested). Bit 32, by C-Kermit's
# documentation locking shifts, is not checked here: shown with that caveat.
CAP_NAMES = ((CAP_LONG, "long packets"), (CAP_SWIND, "sliding windows"), (CAP_ATTR, "attributes"),
             (CAP_RESEND, "resend (recovery; bit 16, C-Kermit's)"),
             (CAP_LS, "bit 32 (reserved; C-Kermit: locking shifts)"))
# '.' system ids, from the Protocol Manual's table (a few of them)
SYSTEMS = {"U1": "UNIX", "U8": "MS-DOS", "U3": "CP/M-80", "U4": "CP/M-86", "UD": "OS-9", "D7": "VAX/VMS",
           "A3": "Macintosh", "L3": "Amiga", "K2": "Atari ST", "I1": "VM/CMS"}


def describe_params(p):
    """One side's Send-Init as a dict for the status panel."""
    def pc(c):
        return chr(c) if 33 <= c <= 126 else ("none" if c == 32 else "%02Xh" % c)
    return {"MAXL": p.maxl, "TIME": p.time, "NPAD": p.npad, "PADC": "%02Xh" % p.padc, "EOL": "%02Xh" % p.eol,
            "QCTL": pc(p.qctl), "QBIN": {ord("Y"): "Y (if asked)", ord("N"): "N (no)"}.get(p.qbin, pc(p.qbin)),
            "CHKT": p.chkt, "REPT": pc(p.rept),
            "CAPAS": [n for bit, n in CAP_NAMES if p.capas & bit] or ["none"],
            "WINDO": p.window if p.capas & CAP_SWIND else None,
            "MAXLX": p.maxlx if p.capas & CAP_LONG else None}


class Params:
    """One side's Send-Init parameters."""

    def __init__(self):
        self.maxl = 80
        self.time = 5
        self.npad = 0
        self.padc = 0
        self.eol = CR
        self.qctl = ord("#")
        self.qbin = ord(" ")
        self.chkt = 1
        self.rept = ord(" ")
        self.capas = 0
        self.window = 1
        self.maxlx = 500

    def encode(self):
        d = bytes([tochar(self.maxl), tochar(self.time), tochar(self.npad), ctl(self.padc), tochar(self.eol),
                   self.qctl, self.qbin, ord(str(self.chkt)), self.rept, tochar(self.capas),
                   tochar(self.window), tochar(self.maxlx // 95), tochar(self.maxlx % 95)])
        return d

    @classmethod
    def decode(cls, d):
        p = cls()
        p.window = 1
        n = len(d)

        def at(i, default):
            return d[i] if i < n and d[i] != 32 else default
        p.maxl = unchar(at(0, tochar(80))) or 80
        p.time = unchar(at(1, tochar(5)))
        p.npad = unchar(at(2, tochar(0)))
        p.padc = ctl(at(3, ctl(0)))
        p.eol = unchar(at(4, tochar(CR))) or CR
        p.qctl = at(5, ord("#"))
        p.qbin = d[6] if n > 6 else ord(" ")
        try:
            p.chkt = int(chr(d[7])) if n > 7 and d[7] in b"123" else 1
        except ValueError:
            p.chkt = 1
        p.rept = d[8] if n > 8 else ord(" ")
        i = 9
        p.capas = 0
        if n > i:
            p.capas = unchar(d[i])
            while i < n and unchar(d[i]) & 1:   # continuation bit: more capability bytes
                i += 1
            i += 1
        if p.capas & CAP_SWIND and i < n:
            p.window = max(1, unchar(d[i]))
        if p.capas & CAP_LONG and i + 2 < n:
            p.maxlx = unchar(d[i + 1]) * 95 + unchar(d[i + 2]) or 500
        return p


class Codec:
    """Packet data encoding and decoding with the negotiated prefixes."""

    def __init__(self, qctl=ord("#"), qbin=None, rept=None):
        self.qctl, self.qbin, self.rept = qctl, qbin, rept
        self.table = [self._enc1(c) for c in range(256)]
        pre = {qctl} | ({qbin} if qbin else set()) | ({rept} if rept else set())
        self.special = re.compile(b"[" + b"".join(re.escape(bytes([c])) for c in sorted(pre)) + b"]")

    def _enc1(self, c):
        out = bytearray()
        if self.qbin and c & 0x80:
            out.append(self.qbin)
            c &= 0x7f
        c7 = c & 0x7f
        if c7 < 32 or c7 == 127:
            out += bytes([self.qctl, ctl(c)])
        elif c7 == self.qctl or (self.qbin and c7 == self.qbin) or (self.rept and c7 == self.rept):
            out += bytes([self.qctl, c])
        else:
            out.append(c)
        return bytes(out)

    _RUNS = re.compile(rb"(.)\1*", re.S)

    def encode(self, data, start, capacity):
        """Encode data[start:] up to `capacity` bytes; -> (encoded, new start)."""
        out = []
        n = 0
        table = self.table
        i = start
        end = len(data)
        if not self.rept:
            while i < end:
                e = table[data[i]]
                if n + len(e) > capacity:
                    break
                out.append(e)
                n += len(e)
                i += 1
            return b"".join(out), i
        rept = bytes([self.rept])
        for m in self._RUNS.finditer(data, start):
            c = data[m.start()]
            k = m.end() - m.start()
            e = table[c]
            j = m.start()
            while k > 0:
                if k >= 3 or (k == 2 and len(e) > 1):
                    r = min(k, 94)
                    piece = rept + bytes([tochar(r)]) + e
                else:
                    r = 1
                    piece = e
                if n + len(piece) > capacity:
                    return b"".join(out), j
                out.append(piece)
                n += len(piece)
                j += r
                k -= r
            i = m.end()
        return b"".join(out), i

    def decode(self, d):
        out = bytearray()
        i = 0
        n = len(d)
        qctl, qbin, rept = self.qctl, self.qbin, self.rept
        special = self.special
        while i < n:
            m = special.search(d, i)
            if m is None:
                out += d[i:]
                break
            if m.start() > i:
                out += d[i:m.start()]
                i = m.start()
            count = 1
            c = d[i]
            if rept and c == rept and i + 2 < n + 1:
                if i + 1 >= n:
                    break
                count = unchar(d[i + 1])
                i += 2
                if i >= n:
                    break
                c = d[i]
            i += 1
            hb = 0
            if qbin and c == qbin:
                if i >= n:
                    break
                hb = 0x80
                c = d[i]
                i += 1
            if c == qctl:
                if i >= n:
                    break
                c = d[i]
                i += 1
                if 63 <= c & 0x7f <= 95:
                    c = ctl(c)
            out += bytes([c | hb]) * count
        return bytes(out)


class Packet:
    __slots__ = ("seq", "type", "data")

    def __init__(self, seq, ptype, data):
        self.seq, self.type, self.data = seq, ptype, data

    def __repr__(self):
        return "Packet(%d, %r, %r)" % (self.seq, chr(self.type), self.data[:40])


class Link:
    def __init__(self, port, prog, options):
        self.port = port
        self.prog = prog
        o = options
        self.o = o
        self.timeout = float(o.get("timeout", 10.0))
        self.retries = int(o.get("retries", 10))
        self.mine = Params()
        self.mine.maxl = 94
        self.mine.time = max(1, min(94, int(round(self.timeout))))
        self.mine.eol = CR
        self.mine.qctl = ord("#")
        eb = o.get("eightbit", "auto")
        self.seven = seven_bit(o)
        self.parity = line_parity(o)
        if self.seven and eb not in (False, "off"):
            eb = "on"                # a 7-bit line: 8-bit bytes only get through prefixed
        self.mine.qbin = ord("&") if eb in (True, "on") else (ord("N") if eb in (False, "off") else ord("Y"))
        self.mine.chkt = int(o.get("check", 3))
        self.mine.rept = ord("~") if o.get("repeat", True) else ord(" ")
        caps = 0
        if o.get("long_packets", True):
            caps |= CAP_LONG
        if o.get("sliding_windows", True):
            caps |= CAP_SWIND
        if o.get("attributes", True):
            caps |= CAP_ATTR
            if o.get("resend", True):
                caps |= CAP_RESEND     # recovery: needs the attributes (disposition R, size in the ACK)
        self.mine.capas = caps
        self.mine.window = max(1, min(31, int(o.get("window", 16))))
        self.mine.maxlx = max(95, min(9024, int(o.get("packet_length", 4096))))
        self.theirs = Params()
        self.chkt = 1
        self.chk_alts = set()
        self.codec = Codec()      # decodes the peer's data (its QCTL)
        self.enc = Codec()        # encodes ours
        self.window = 1
        self.attrs = False
        self.resend = False
        self.send_maxl = 80
        self.long = False
        self.trace = o.get("trace")
        # the peer's parity, detected from its packets (see _sniff_parity); a server's next transaction
        # on the same port keeps what an earlier one found
        self.parity_seen = bool(getattr(port, "strip", False))
        self.peer_parity = None
        self.sniff = True             # until the first good packet
        self.qbin = None

    def negotiate(self):
        m, t = self.mine, self.theirs
        self.chkt = m.chkt if m.chkt == t.chkt else 1
        self.chk_alts = {m.chkt, t.chkt, 1} if m.chkt != t.chkt else set()
        rept = m.rept if m.rept == t.rept and _valid_prefix(m.rept) else None
        qbin = None
        if m.qbin == ord("Y") and _valid_prefix(t.qbin):
            qbin = t.qbin
        elif t.qbin == ord("Y") and _valid_prefix(m.qbin):
            qbin = m.qbin
        elif m.qbin == t.qbin and _valid_prefix(m.qbin):
            qbin = m.qbin
        self.codec = Codec(t.qctl if _valid_prefix(t.qctl) else ord("#"), qbin, rept)
        # we prefix with our QCTL; the peer with its own: we decode with theirs, encode with ours
        self.enc = Codec(m.qctl, qbin, rept)
        self.long = bool(m.capas & t.capas & CAP_LONG)
        self.window = min(m.window, t.window) if m.capas & t.capas & CAP_SWIND else 1
        self.attrs = bool(m.capas & t.capas & CAP_ATTR)
        self.resend = self.attrs and bool(m.capas & t.capas & CAP_RESEND)
        self.send_maxl = t.maxlx if self.long else t.maxl
        self.qbin = qbin
        prog = self.prog
        prog.set_peer(send_init=describe_params(t))
        recv_maxl = m.maxlx if self.long else m.maxl
        prog.set_negotiated(
            ours=describe_params(m), check=CHECK_NAMES[self.chkt], window=self.window,
            streaming="sliding windows, %d packets" % self.window if self.window > 1 else "stop-and-wait",
            long_packets="%d bytes out, %d in" % (self.send_maxl, recv_maxl) if self.long else
            "no (%d bytes out)" % self.send_maxl,
            eighth_bit="prefixed with %s" % chr(qbin) if qbin else "sent bare (8-bit line)",
            repeat="prefix %s" % chr(rept) if rept else "off", attributes=self.attrs,
            detection="Kermit " + CHECK_NAMES[self.chkt],
            recovery="selective retransmission (NAK / timeout) in a %d-packet window" % self.window
            if self.window > 1 else "retransmission on NAK / timeout (stop-and-wait)")
        if self.seven or self.parity_seen:
            if qbin:
                prog.quirk("8th-bit prefixing for parity")
            else:
                prog.quirk("7-bit line but the peer refused 8th-bit prefixing: 8-bit bytes would be lost")
        elif qbin and t.qbin == qbin and m.qbin == ord("Y"):
            # C-Kermit asks "&" instead of "Y" when it has a parity set (observed: odd, even, mark and
            # space). Space parity leaves bit 7 clear, so it looks like no parity, or 7 data bits
            prog.quirk("peer asks for 8th-bit prefixing (QBIN %s) and its bit 7 is clear: space parity, a "
                       "7-bit line or just its choice (they look the same)" % chr(qbin))
            prog.set_negotiated(parity="none seen; space or 7 data bits possible (the peer asks for 8th-bit "
                                       "prefixing)")
        if m.chkt != t.chkt:
            prog.quirk("block check: we asked %d, the peer %d -> type %d (until a packet says otherwise)"
                       % (m.chkt, t.chkt, self.chkt))

    # ---- packets
    def build(self, seq, ptype, data, chkt=None):
        chkt = chkt or self.chkt
        data = bytes(data)
        n = len(data) + 2 + chkt
        if n <= 94:
            body = bytes([tochar(n), tochar(seq), ptype]) + data
        else:
            lx = len(data) + chkt
            h = bytes([tochar(0), tochar(seq), ptype, tochar(lx // 95), tochar(lx % 95)])
            body = h + check1(h) + data
        pkt = bytes([MARK]) + body + CHECKS[chkt](body) + bytes([self.theirs.eol])
        if self.theirs.npad:
            pkt = bytes([self.theirs.padc]) * self.theirs.npad + pkt
        return pkt

    def send_packet(self, seq, ptype, data=b"", chkt=None):
        if self.trace:
            self.trace("send %s %d %r" % (chr(ptype), seq, bytes(data[:60])))
        self.port.write(self.build(seq, ptype, data, chkt))

    def capacity(self):
        """Encoded data bytes per packet we send."""
        if self.long:
            return max(10, self.send_maxl - 9 - self.chkt)
        return max(10, min(94, self.send_maxl) - 2 - self.chkt)

    def _sniff_parity(self, i, end):
        """Before the first good packet, on a line we took as 8-bit: does the packet at buf[i] carry a
        parity bit? A Kermit packet is printable 7-bit text (MARK and EOL aside), so a byte with bit 7 set
        there is parity (or noise). The bytes up to the EOL are checked against each parity: the one they
        all fit is the peer's (SOH alone cannot tell: it is 81h with even and mark, 01h with odd and
        space). Then bit 7 is stripped from here on and 8th-bit prefixing asked for. Space parity leaves
        bit 7 clear, like no parity: it cannot be seen here (see negotiate). -> True if now stripping."""
        port = self.port
        buf = port.buf
        while True:
            seg = bytes(buf[i:i + 200])
            j = next((k for k in range(1, len(seg)) if seg[k] & 0x7f in (CR, self.mine.eol)), -1)
            if j > 0 or len(seg) >= 200:
                break
            left = min(1.0, end - time.monotonic())
            if left <= 0 or not port._pull(65536, left):
                break
            buf = port.buf
        if j > 0:
            seg = seg[:j + 1]
        if not any(c & 0x80 for c in seg):
            return False
        fits = [p for p in ("even", "odd", "mark") if seg.translate(parity_table(p)) == seg]
        if not fits:
            return False              # bit 7 in no parity's pattern: noise, the check will tell
        name = " or ".join(fits)
        port.set_strip()
        self.parity_seen = True
        self.peer_parity = name
        how = "SOH arrives as 81h" if seg[0] & 0x80 else "SOH 01h, bit 7 set on other bytes"
        self.prog.quirk("peer sends with %s parity (%s): bit 7 stripped" % (name, how))
        self.prog.set_negotiated(parity="%s (detected from the peer's packets)" % name)
        return True

    def read_packet(self, timeout, chkt=None):
        """-> Packet | "timeout" | "bad"."""
        end = time.monotonic() + timeout
        port = self.port
        while True:
            buf = port.buf
            i = buf.find(MARK)
            if self.sniff and not port.strip:
                k = buf.find(MARK | 0x80)
                if k >= 0 and (i < 0 or k < i):
                    i = k
                if i >= 0:
                    if self._sniff_parity(i, end):
                        continue              # bit 7 is stripped now: look again
                    if buf[i] != MARK:        # an 81h that is no parity: not a packet start
                        del buf[:i + 1]
                        continue
            if i < 0:
                buf.clear()
            elif i:
                del buf[:i]
            if not buf:
                left = end - time.monotonic()
                if left <= 0 or not port._pull(65536, left):
                    return "timeout"
                continue
            if len(buf) < 2 and not port._pull(65536, max(0.5, end - time.monotonic())):
                return "timeout"
            ln = unchar(buf[1])
            if ln == 0:
                h = port.read(7, 2.0)
                if h is None:
                    return "timeout"
                body_h = h[1:6]
                if check1(body_h) != h[6:7]:
                    port.unread(h[1:])
                    return "bad"
                lx = unchar(h[4]) * 95 + unchar(h[5])
                rest = port.read(lx, 2.0)
                if rest is None:
                    return "bad"
                seq, ptype = unchar(h[2]), h[3]
                body = h[1:7] + rest
            elif ln < 3:
                del buf[:1]
                continue
            else:
                h = port.read(2 + ln, 2.0)
                if h is None:
                    return "timeout"
                if MARK in h[1:]:
                    # a new packet starts inside this one: this one was truncated
                    port.unread(h[1 + h[1:].index(MARK):])
                    return "bad"
                seq, ptype = unchar(h[2]), h[3]
                body = h[1:]
                rest = None
            k = 1 if ptype in b"SIR" else (chkt or self.chkt)
            payload, chk = body[:-k], body[-k:]
            if CHECKS[k](payload) != chk:
                # The manual: a CHKT that the other side does not echo means type 1. C-Kermit instead
                # takes the receiver's answer. Receive tolerant: a packet that checks with another type
                # switches us to that type (the peer evidently uses it).
                # Only while the two CHKTs differed and no packet has verified yet: a weaker check
                # tried on every packet would pass corrupted ones (type 1 matches 1 in 64).
                alts = self.chk_alts if chkt is None and ptype not in b"SIRE" else ()
                for alt in sorted(alts, reverse=True):
                    if alt != k and len(body) > alt + 2 and CHECKS[alt](body[:-alt]) == body[-alt:]:
                        payload = body[:-alt]
                        self.chkt = alt
                        self.chk_alts = set()
                        self.prog.quirk("C-Kermit block-check fallback: the peer uses type %d" % alt)
                        self.prog.set_negotiated(check=CHECK_NAMES[alt], detection="Kermit " + CHECK_NAMES[alt])
                        break
                else:
                    self.prog.error("bad block check", "crc")
                    return "bad"
            elif chkt is None and ptype not in b"SIRE":
                self.chk_alts = set()     # the type is settled
            data = payload[6:] if ln == 0 else payload[3:]
            if not 0 <= seq < 64:
                return "bad"
            p = Packet(seq, ptype, bytes(data))
            self.sniff = False        # a good packet: from now on a byte with bit 7 is data, not parity
            if self.trace:
                self.trace("recv %s %d %r" % (chr(ptype), seq, p.data[:60]))
            return p

    def error_packet(self, seq, msg):
        try:
            # straight to the channel: the port refuses writes once the cancel is set
            self.port.ch.write(self.build(seq % 64, ord("E"),
                                          self.enc.encode(msg.encode("latin-1", "replace"), 0, 80)[0]))
        except Exception:
            pass


# ------------------------------------------------------------------------------------------------- send

class Sender(Link):
    def __init__(self, port, prog, options):
        super().__init__(port, prog, options)
        self.decode, self.encode_name = name_codecs(options)
        self.seq = 0
        self.results = []

    def exchange(self, ptype, data, chkt=None):
        """Stop-and-wait: send one packet, return the ACK's data."""
        seq = self.seq
        why = None
        for attempt in range(self.retries + 1):
            if attempt:
                self.prog.error("%s packet sent again (%s)" % (chr(ptype), why),
                                {"timeout": "timeouts", "NAK": "naks"}.get(why, "retries"), resent=len(data))
            self.send_packet(seq, ptype, data, chkt)
            while True:
                p = self.read_packet(self.timeout, chkt)
                why = p if isinstance(p, str) else "NAK"
                if p == "timeout":
                    break
                if p == "bad":
                    break
                if p.type == ord("E"):
                    raise ProtocolError("remote error: " + self.codec.decode(p.data).decode("latin-1"))
                if p.type == ord("Y") and p.seq == seq:
                    self.seq = (seq + 1) % 64
                    return p.data
                if p.type == ord("N") and p.seq == (seq + 1) % 64:
                    self.seq = (seq + 1) % 64     # NAK of the next packet = ACK of this one
                    return b""
                if p.type == ord("N"):
                    break
                # an ACK of an older packet: keep waiting
        raise ProtocolError("no answer to %s packet" % chr(ptype))

    def start(self):
        d = self.exchange(ord("S"), self.mine.encode(), chkt=1)
        self.theirs = Params.decode(d)
        self.negotiate()
        if "timeout" not in self.o and self.theirs.time:
            self.timeout = float(self.theirs.time)

    def attributes(self, size, mtime, text=False, mode=None):
        def a(tag, val):
            return bytes([ord(tag), tochar(len(val))]) + val
        lt = time.localtime(mtime)
        out = (a(".", SYSTEM_ID) + a('"', b"AMJ" if text else b"B8") +
               a("#", time.strftime("%Y%m%d %H:%M:%S", lt).encode()) +
               a("!", b"%d" % ((size + 1023) // 1024)) + a("1", b"%d" % size))
        if mode is not None and SYSTEM_ID == b"U1":
            out += a(",", b"%o" % (mode & 0o777))
        if self.o.get("resume") and self.resend and not text:
            out += a("+", b"R")     # disposition R: recovery (C-Kermit's RESEND); the ACK says from where
        tcs = self.o.get("kermit_charset")
        if text and tcs and TRANSFER_CHARSETS[tcs][0]:
            des = TRANSFER_CHARSETS[tcs][0]
            out += a("*", b"A" if des == "A" else b"C" + des.encode())
        return out

    def text_options(self):
        """The options for open_source: with a transfer character set the text goes in that set, not in
        the device codepage."""
        tcs = self.o.get("kermit_charset")
        if not tcs:
            return self.o
        if tcs not in TRANSFER_CHARSETS:
            raise ValueError("kermit_charset: one of " + ", ".join(TRANSFER_CHARSETS))
        codec = TRANSFER_CHARSETS[tcs][1]
        if codec is None:
            return self.o                     # transparent: the device codepage, as before
        self.prog.set_negotiated(transfer_charset="%s (%s)" % (tcs, TRANSFER_CHARSETS[tcs][0] or "no '*'"))
        return dict(self.o, text_codepage=charset_codepage(codec))

    def send_file(self, path):
        name = os.path.basename(path)
        st = os.stat(path)
        mtime = int(st.st_mtime)
        src, size, text = open_source(path, self.text_options())
        res = Result(name, path, 0, False, size=size, mtime=mtime, mode=st.st_mode & 0o7777, text=text)
        self.results.append(res)
        self.prog.new_file(name, size)
        if self.seven and not self.qbin:
            # what would go out (a converted text file too: a codepage has bytes over 7Fh)
            if text:
                sent = src.getvalue()
            else:
                with open(path, "rb") as f:
                    sent = f.read()
            if sent.translate(None, bytes(range(128))):
                src.close()
                res.error = "8-bit data on a 7-bit line, and the peer does not do 8th-bit prefixing"
                return False
        enc_name = self.enc.encode(self.encode_name(name), 0, self.capacity())[0]
        self.exchange(ord("F"), enc_name)
        offset = 0
        if self.attrs:
            r = self.exchange(ord("A"), self.attributes(size, mtime, text, st.st_mode))
            if r[:1] == b"N":
                res.error = "refused by the receiver"
                self.exchange(ord("Z"), b"D")
                src.close()
                return False
            if r[:1] == b"1" and self.o.get("resume") and self.resend and not text:
                # the receiver has this many bytes (C-Kermit's rsattr(): '1', tochar(n), n digits)
                n = unchar(r[1]) if len(r) > 1 else 0
                digits = r[2:2 + n]
                if digits.isdigit() and 0 < int(digits) <= size:
                    offset = int(digits)
                    src.seek(offset)
                    res.offset = offset
                    self.prog.new_file(name, size, offset=offset)
                    self.prog.set_negotiated(resume="from %d (the receiver's length)" % offset)
        with src as f:
            stop = self.send_data(f, res, offset)
        if stop:
            self.exchange(ord("Z"), b"D")
            res.error = "interrupted by the receiver"
            return stop == "batch"
        self.exchange(ord("Z"), b"")
        res.ok = True
        self.prog.file_done()
        return False

    def send_data(self, f, res, offset=0):
        """D packets through the window (from `offset`, where f stands). -> None, "file" (receiver said
        X) or "batch" (Z)."""
        cap = self.capacity()
        buf = b""
        bpos = 0
        sent = 0
        eof = False
        window = self.window
        out = {}          # seq -> [packet bytes, acked, raw bytes]
        order = []        # seqs in flight, oldest first
        stop = None
        tries = 0

        def next_packet():
            nonlocal buf, bpos, eof, sent
            if len(buf) - bpos < cap and not eof:
                more = f.read(max(65536, cap * 2))
                if not more:
                    eof = True
                buf = buf[bpos:] + more
                bpos = 0
            if bpos >= len(buf):
                return None
            enc, nb = self.enc.encode(buf, bpos, cap)
            raw = nb - bpos
            bpos = nb
            return enc, raw

        while True:
            while stop is None and len(order) < window:
                np = next_packet()
                if np is None:
                    break
                enc, raw = np
                seq = self.seq
                self.seq = (seq + 1) % 64
                pkt = self.build(seq, ord("D"), enc)
                out[seq] = [pkt, False, raw]
                order.append(seq)
                self.port.write(pkt)
            if not order:
                return stop
            p = self.read_packet(self.timeout)
            if p == "timeout" or p == "bad":
                if p == "timeout":
                    tries += 1
                    if tries > self.retries:
                        raise ProtocolError("no ACK for data")
                    for s in order:   # resend the oldest unacknowledged
                        if not out[s][1]:
                            self.prog.error("timeout", "timeouts", resent=out[s][2])
                            self.port.write(out[s][0])
                            break
                continue
            if p.type == ord("E"):
                raise ProtocolError("remote error: " + self.codec.decode(p.data).decode("latin-1"))
            if p.type == ord("Y") and p.seq in out:
                tries = 0
                out[p.seq][1] = True
                if p.data[:1] == b"X":
                    stop = "file"
                elif p.data[:1] == b"Z":
                    stop = "batch"
            elif p.type == ord("N"):
                if p.seq in out:
                    if not out[p.seq][1]:
                        self.prog.error("NAK", "naks", resent=out[p.seq][2])
                        self.port.write(out[p.seq][0])
                elif p.seq == self.seq:
                    for s in order:         # NAK for the packet after the window: all arrived
                        out[s][1] = True
            while order and out[order[0]][1]:
                s = order.pop(0)
                sent += out[s][2]
                del out[s]
                res.bytes = sent
                self.prog.advance(offset + sent)
            if stop and not order:
                return stop

    def run(self, paths):
        self.prog.batch(len(paths), None if self.o.get("text") in (True, "text") else
                        sum(os.path.getsize(p) for p in paths))
        self.prog.emit("wait")
        self.start()
        for p in paths:
            if self.send_file(p):
                break
        self.exchange(ord("B"), b"")
        return self.results


# ---------------------------------------------------------------------------------------------- receive

_DATE = re.compile(rb"(\d{8}|\d{6})(?:\s+(\d\d):(\d\d)(?::(\d\d))?)?")


def attribute_info(data):
    """An A packet's attributes as a dict: size (bytes, '1'), size_k ('!'), mtime ('#'), date (as sent),
    type (as sent: "AMJ", "B8" ...), text (type A), system ("U1" ...), system_name, mode (the ','
    protection as octal Unix bits, when the sender is UNIX), protection (',' as sent), generic ('-'),
    and raw: {tag: value} for every attribute."""
    attrs = {}
    i = 0
    while i + 1 < len(data):
        tag = chr(data[i])
        n = unchar(data[i + 1])
        attrs[tag] = bytes(data[i + 2:i + 2 + n])
        i += 2 + n
    out = {"raw": {k: v.decode("latin-1") for k, v in attrs.items()}}
    try:
        if "1" in attrs:
            out["size"] = int(attrs["1"])
        if "!" in attrs:
            out["size_k"] = int(attrs["!"])
    except ValueError:
        pass
    if "#" in attrs:
        out["date"] = attrs["#"].decode("latin-1")
        m = _DATE.match(attrs["#"].strip())
        if m:
            d = m.group(1).decode()
            if len(d) == 6:
                d = "19" + d
            hh, mm, ss = (int(m.group(k) or 0) for k in (2, 3, 4))
            try:
                out["mtime"] = time.mktime((int(d[:4]), int(d[4:6]), int(d[6:8]), hh, mm, ss, 0, 0, -1))
            except (OverflowError, ValueError):
                pass
    if '"' in attrs:
        out["type"] = attrs['"'].decode("latin-1")
        out["text"] = attrs['"'][:1] == b"A"
    if "." in attrs:
        sid = attrs["."].decode("latin-1")
        out["system"] = sid
        out["system_name"] = SYSTEMS.get(sid[:2], "?")
    if "," in attrs:
        out["protection"] = attrs[","].decode("latin-1")
        if out.get("system", "")[:2] == "U1" and re.fullmatch(rb"[0-7]{1,6}", attrs[","]):
            out["mode"] = int(attrs[","], 8)
    if "*" in attrs:
        enc = attrs["*"].decode("latin-1")
        out["encoding"] = enc
        name, _ = charset_of(enc)
        out["transfer_charset"] = name or MULTIBYTE_SETS.get(enc[1:], "unknown %s" % enc)
    if "-" in attrs and attrs["-"]:
        g = unchar(attrs["-"][0])
        out["generic"] = ", ".join(f for bit, f in ((1, "read"), (2, "write"), (4, "execute"), (8, "append"),
                                                 (16, "delete"), (32, "list")) if g & bit) or "none"
    return out


class Receiver(Link):
    def __init__(self, port, dest_dir, prog, options):
        super().__init__(port, prog, options)
        self.dest = dest_dir
        self.exists = options.get("exists", "rename")
        self.decode_name, _ = name_codecs(options)
        self.results = []
        self.f = None
        self.pending = None
        self.attrs_in = {}
        self.cur = None
        self.done = False
        self.expected = 0
        self.acks = {}
        self.resume_at = 0
        self.screen = None            # a text header (X): the D packets go here, not to a file
        self.texts = []               # the texts of a server's long replies, (header, bytes)

    def run(self, first=None, request=None):
        """Receive a batch. first: its first packet, already read: a Send-Init (a server that got S in
        command wait), or the X / F packet that starts a server's long reply without one (type 1 block
        checks and the defaults; Protocol Manual 6.2.5). request: an R packet's data (a GET from a
        server): sent, and again on each timeout or NAK, until the server's S (or E) comes; the R packet
        is not ACKed (Protocol Manual 6.2.3)."""
        self.prog.emit("wait")
        # the Send-Init: the sender repeats it; we NAK on our timeouts meanwhile
        tries = 0
        p = first
        if request is not None:
            self.send_packet(0, ord("R"), request, 1)
        while p is None:
            p = self.read_packet(self.timeout, 1)
            if isinstance(p, Packet) and p.type == ord("S"):
                break
            if isinstance(p, Packet) and p.type == ord("E"):
                raise ProtocolError("remote error: " + self.codec.decode(p.data).decode("latin-1"))
            # a server in command wait NAKs packet 0 now and then: our R was lost, or is still coming
            lost = p in ("timeout", "bad") or (isinstance(p, Packet) and p.type == ord("N"))
            p = None
            tries += 1
            if tries > self.retries:
                raise ProtocolError("no Kermit sender" if request is None else "no answer to the GET")
            if lost and request is not None:
                self.prog.error("R packet sent again", "retries")
                self.send_packet(0, ord("R"), request, 1)
            elif lost:
                self.send_packet(0, ord("N"), b"", 1)
        held = {}
        start = None
        if p.type == ord("S"):
            self.theirs = Params.decode(p.data)
            if self.parity_seen and self.mine.qbin == ord("Y"):
                self.mine.qbin = ord("&")        # the peer uses parity: 8-bit bytes must come prefixed
            self.negotiate()
            ack = self.mine.encode()
            self.send_packet(p.seq, ord("Y"), ack, 1)
            self.acks[p.seq] = (ack, 1)
            self.expected = (p.seq + 1) % 64
            if "timeout" not in self.o and self.theirs.time:
                self.timeout = float(self.theirs.time)
        else:
            self.theirs = Params()               # no Send-Init: both sides' defaults
            self.mine = Params()
            self.negotiate()
            self.expected = p.seq
            start = p
        tries = 0
        while not self.done:
            if start is not None:
                p, start = start, None
            else:
                p = self.read_packet(self.timeout)
            if not isinstance(p, Packet):
                tries += 1
                if tries > self.retries * 2:
                    raise ProtocolError("too many errors")
                if p == "timeout":
                    self.prog.error("timeout", "timeouts")
                self.prog.stats["naks"] += 1
                self.send_packet(self.expected, ord("N"))
                continue
            tries = 0
            if p.type == ord("E"):
                raise ProtocolError("remote error: " + self.codec.decode(p.data).decode("latin-1"))
            diff = (p.seq - self.expected) % 64
            if diff == 0:
                self.deliver_and_ack(p)
                while not self.done and self.expected in held:
                    q = held.pop(self.expected)
                    self.deliver(q)
                    self.acks[q.seq] = (b"", None)
                    self.expected = (self.expected + 1) % 64
            elif diff < self.window:
                if p.type == ord("D"):
                    held[p.seq] = p
                    self.send_packet(p.seq, ord("Y"))
                    # ask again for the ones missing before it
                    for k in range(diff):
                        s = (self.expected + k) % 64
                        if s not in held:
                            self.prog.stats["naks"] += 1
                            self.send_packet(s, ord("N"))
                            break
            elif diff >= 64 - max(self.window, 2):
                # already delivered: our ACK was lost
                data, k = self.acks.get(p.seq, (b"", None))
                self.send_packet(p.seq, ord("Y"), data, k)
        return self.results

    def deliver_and_ack(self, p):
        data = self.deliver(p)
        if p.type == ord("S"):
            return
        self.send_packet(p.seq, ord("Y"), data)
        self.acks[p.seq] = (data, None)
        if len(self.acks) > 64:
            self.acks.pop(next(iter(self.acks)))
        self.expected = (p.seq + 1) % 64

    def deliver(self, p):
        t = chr(p.type)
        if t == "F":
            self.close_file(ok=False, error="no end of file")
            name = self.decode_name(self.codec.decode(p.data))
            self.cur = Result(name, "", 0, False)
            self.results.append(self.cur)
            self.prog.new_file(name)
            self.skip = False
            self.resume_at = 0
            self.attrs_in = {}
            path = dest_path(self.dest, name, self.exists if self.exists in ("rename", "overwrite", "skip")
                             else "rename")
            if path is None:
                self.skip = True
                self.cur.error = "file exists (skipped)"
                return b""
            self.cur.path = path
            self.pending = path       # opened at the first data: the A packet may say "text"
            self.attrs_in = {}
            return b""
        if t == "A":
            a = attribute_info(p.data)
            if self.cur is not None:
                self.attrs_in.update(a)
                self.cur.size, self.cur.mtime = a.get("size"), a.get("mtime")
                self.cur.mode = a.get("mode")
                self.cur.announced.update({k: v for k, v in a.items() if k != "raw"})
                self.cur.announced["attributes"] = a["raw"]
                self.prog.total = a.get("size")
                self.prog.announce(**{k: v for k, v in a.items() if k != "raw"})
                if a.get("text") and not should_convert(self.o, True):
                    self.prog.quirk("sender marked a file as text (type %s): stored byte-exact" % a["type"])
                if a["raw"].get("+", "")[:1] == "R":
                    return self._resume(a)
            if self.cur is not None and getattr(self, "skip", False):
                return b"N"
            return b"Y"
        if t == "X":
            # a text header: a server's long reply to a REMOTE command, for the screen (6.2.5)
            self.close_file(ok=False, error="no end of file")
            self.screen = bytearray()
            self.texts.append((self.codec.decode(p.data), self.screen))
            return b""
        if self.screen is not None and t in "DZ":
            if t == "D":
                self.screen += self.codec.decode(p.data)
            else:
                self.screen = None
            return b""
        if t == "D":
            self._open()
            if self.f is None:
                return b"X" if getattr(self, "skip", False) else b""
            d = self.codec.decode(p.data)
            self.f.write(d)
            self.cur.bytes += len(d)
            self.prog.advance(self.cur.offset + self.cur.bytes)
            return b""
        if t == "Z":
            discard = self.codec.decode(p.data)[:1] == b"D"
            if self.cur is not None and getattr(self, "skip", False):
                self.cur = None
                return b""
            self.close_file(ok=not discard, error="discarded by the sender" if discard else "")
            return b""
        if t == "B":
            self.close_file(ok=False, error="no end of file")
            self.done = True
            return b""
        return b""

    def _resume(self, a):
        """The sender asks for recovery (disposition '+' R, C-Kermit's RESEND): if a shorter file of
        that name is here, continue it; the ACK carries its length as attribute '1' (C-Kermit then sends
        from there). Binary only: a file converted here has no byte offsets in common with the sender's.
        Otherwise the file starts over (a plain ACK: the sender sends from 0)."""
        cur = self.cur
        self.prog.quirk("sender asks for recovery (RESEND, disposition R)")
        if should_convert(self.o, a.get("text")):
            self.prog.quirk("recovery refused for a converted text file: sent again whole")
            return b"N" if getattr(self, "skip", False) else b"Y"
        local = os.path.join(os.path.realpath(self.dest), safe_name(cur.name))
        have = os.path.getsize(local) if os.path.isfile(local) else 0
        size = a.get("size")
        if not have or (size is not None and have > size):
            return b"N" if getattr(self, "skip", False) else b"Y"
        self.skip = False
        cur.path = self.pending = local
        cur.offset = have
        cur.error = ""
        self.resume_at = have
        self.prog.new_file(cur.name, size, offset=have)
        self.prog.set_negotiated(resume="from %d (sender's RESEND)" % have)
        n = b"%d" % have
        return b"1" + bytes([tochar(len(n))]) + n     # as C-Kermit's gattr() answers (ckcfn3.c)

    def _open(self):
        if self.f is None and self.pending:
            path, self.pending = self.pending, None
            text = should_convert(self.o, self.attrs_in.get("text"))
            opts = self.o
            enc = self.attrs_in.get("encoding")
            if text and enc:
                name, codec = charset_of(enc)
                if codec:
                    # the text is in the announced transfer character set, not the device codepage
                    opts = dict(self.o, text_codepage=charset_codepage(codec))
                    self.prog.set_negotiated(transfer_charset="%s (%s), converted to UTF-8" % (name, enc))
                elif name != "transparent":
                    text = False
                    self.prog.quirk("transfer character set %s (%s) not converted here: stored byte-exact"
                                    % (self.attrs_in.get("transfer_charset"), enc))
            self.cur.text = text
            if self.resume_at:
                self.f = open(path, "r+b")
                self.f.seek(self.resume_at)
                self.f.truncate()
                self.resume_at = 0
            else:
                self.f = open_dest(path, "wb", text, opts)

    def close_file(self, ok, error=""):
        if ok:
            self._open()             # an empty file: no D packets came
        self.pending = None
        if self.f is None:
            if self.cur is not None and not ok and not getattr(self, "skip", False):
                self.cur.error = error
                self.cur = None
            return
        self.f.close()
        self.f = None
        res = self.cur
        self.cur = None
        if res is None:
            return
        if ok:
            res.ok = True
            finish_file(res, self.o, res.mtime, res.mode)
            self.prog.file_done()
        else:
            res.error = error
            if error == "discarded by the sender":
                try:
                    os.remove(res.path)
                except OSError:
                    pass


def send(port, paths, protocol, prog, options):
    s = Sender(port, prog, options)
    try:
        return s.run(paths)
    except (Cancelled, ProtocolError) as e:
        if isinstance(e, Cancelled):
            s.error_packet(s.seq, "Cancelled")
        out = list(s.results)
        if out and not out[-1].ok and not out[-1].error:
            out[-1].error = str(e)
        for p in paths[len(out):]:
            out.append(Result(os.path.basename(p), p, 0, False, str(e)))
        return out


def receive(port, dest_dir, protocol, prog, options, first=None, request=None):
    r = Receiver(port, dest_dir, prog, options)
    try:
        return r.run(first, request)
    except (Cancelled, ProtocolError) as e:
        if isinstance(e, Cancelled):
            r.error_packet(r.expected, "Cancelled")
        if r.f is not None:
            r.f.close()
            r.f = None
        out = list(r.results)
        if r.cur is not None:
            r.cur.error = str(e)
        elif not out or out[-1].ok:
            out.append(Result("", "", 0, False, str(e)))
        return out


# ------------------------------------------------------------------------------------------ server mode
# Protocol Manual 6.2: a server in "command wait" takes packet 0 with a type 1 block check: S (it then
# receives), R (a GET: it sends the files named), I (parameters only), G (generic: F finish, L logout /
# BYE, and the REMOTE commands), C (a host command), K (a Kermit command). The sequence numbers and the
# block check go back to 0 and type 1 after each transaction. Replies are short (an ACK with text) or
# long (S, then X or F, D packets, Z, B, as a file transfer).

# The answers our server gives to what it does not do. The texts are the palmtop Datacomm's; which one it
# sends for which packet is an assumption.
UNIMPLEMENTED_REMOTE = "Unimplemented REMOTE command"
UNIMPLEMENTED_SERVER = "Unimplemented server function"
BADLY_FORMED = "Badly formed server command"
NOT_FOUND = "File not found"

# REMOTE commands we can ask of a server: name -> the generic command letter (Protocol Manual 6.2.1;
# PWD is C-Kermit's 'A'). "host" is a C packet, "finish" and "bye" are G F and G L.
GENERIC = {"finish": "F", "bye": "L", "logout": "L", "dir": "D", "cd": "C", "cwd": "C", "pwd": "A",
           "space": "U", "delete": "E", "del": "E", "type": "T", "help": "H", "who": "W"}
REMOTE_COMMANDS = tuple(GENERIC) + ("host",)
PACKET_TYPES = b"SIRGCKYNEDZBFAX"


def generic_data(letter, fields=()):
    """A G packet's data before prefix encoding: the letter, then each field as tochar(len) + field."""
    out = letter.encode("ascii")
    for f in fields:
        f = f.encode("latin-1") if isinstance(f, str) else bytes(f)
        out += bytes([tochar(min(len(f), 94))]) + f[:94]
    return out


def generic_fields(data):
    """-> (letter, [fields]) of a decoded G packet; fields are cut at the end of the data (6.2.1: a
    server must not read past it, whatever a length says)."""
    letter = chr(data[0]) if data else ""
    fields = []
    i = 1
    while i < len(data):
        n = unchar(data[i])
        fields.append(bytes(data[i + 1:i + 1 + max(0, n)]))
        i += 1 + max(0, n)
    return letter, fields


class Client(Link):
    """We as the user Kermit of a remote server: GET (R packets), the generic commands (FINISH, BYE,
    REMOTE ...) and host commands. SEND to a server needs nothing new: it takes an S in command wait."""

    def __init__(self, port, prog, options):
        super().__init__(port, prog, options)
        self.decode_name, self.encode_name = name_codecs(options)

    def flush(self):
        """The server's command-wait NAKs pile up meanwhile: dropped before a command (6.2.2)."""
        self.port.buf.clear()
        try:
            self.port.ch.flush_input()
        except Exception:
            pass

    def encode_command(self, data):
        enc, used = self.enc.encode(data, 0, 90)
        if used < len(data):
            raise ProtocolError("the command does not fit into one packet")
        return enc

    def command(self, ptype, data):
        """Send a server command (packet 0, type 1 check), again on a timeout or the server's NAK, until
        an answer: Y (a short reply), or the S / X / F that begins a long one. E raises."""
        self.flush()
        enc = self.encode_command(data)
        why = None
        for attempt in range(self.retries + 1):
            if attempt:
                self.prog.error("%s packet sent again (%s)" % (chr(ptype), why), "retries")
            self.send_packet(0, ptype, enc, 1)
            while True:
                p = self.read_packet(self.timeout, 1)
                if not isinstance(p, Packet):
                    why = p
                    break
                if p.type == ord("N"):
                    why = "NAK"
                    break
                if p.type == ord("E"):
                    raise ProtocolError("remote error: " + self.codec.decode(p.data).decode("latin-1"))
                if p.type == ord("Y") and p.seq == 0:
                    return p
                if p.type in b"SXF":
                    return p
                # anything else is stale (an earlier transaction's): keep reading
        raise ProtocolError("no answer from the server")

    def reply(self, p, dest_dir):
        """A command's answer -> (text, results): a short reply's text, or a long reply received (its
        text headers and D packets as text; files it sends go to dest_dir)."""
        if p.type == ord("Y"):
            return self.codec.decode(p.data), []
        r = Receiver(self.port, dest_dir, self.prog, self.o)
        res = r.run(first=p)
        text = b"".join(((h + b"\n") if h else b"") + bytes(body) for h, body in r.texts)
        return text, res

    def get(self, spec):
        """Ask the server for the files `spec` names (its wildcards); -> the R packet's data."""
        return self.encode_command(self.encode_name(spec))


def get(port, specs, dest_dir, prog, options):
    """GET: one R packet per file specification, each answered by a batch (or an E: "file not found")."""
    out = []
    for spec in specs:
        c = Client(port, prog, options)
        c.flush()
        r = Receiver(port, dest_dir, prog, options)
        try:
            out += r.run(request=c.get(spec))
        except (Cancelled, ProtocolError) as e:
            if isinstance(e, Cancelled):
                r.error_packet(r.expected, "Cancelled")
            if r.f is not None:
                r.f.close()
                r.f = None
            got = list(r.results)
            if r.cur is not None:
                r.cur.error = str(e)
            out += got
            if not got or got[-1].ok:
                out.append(Result(spec, "", 0, False, str(e)))
            if isinstance(e, Cancelled):
                break
    return out


class Reply:
    """A server command's outcome: ok, text (a short reply's or a long reply's text, decoded), error,
    and results (files a long reply carried)."""

    def __init__(self, ok, text="", error="", results=()):
        self.ok, self.text, self.error, self.results = ok, text, error, list(results)

    def __repr__(self):
        return "Reply(%r, %r, %r)" % (self.ok, self.text[:60], self.error)


def remote(port, command, args, prog, options, dest_dir="."):
    """FINISH, BYE or a REMOTE command (see REMOTE_COMMANDS) to a server. args: the command's argument
    (a file specification, a directory, a host command line). -> Reply."""
    command = command.lower()
    if command not in REMOTE_COMMANDS:
        raise ValueError("unknown server command %r (one of %s)" % (command, ", ".join(REMOTE_COMMANDS)))
    c = Client(port, prog, options)
    decode, _ = name_codecs(options)
    arg = c.encode_name(args) if args else b""
    try:
        if command == "host":
            p = c.command(ord("C"), arg)
        else:
            p = c.command(ord("G"), generic_data(GENERIC[command], [arg] if arg else []))
        text, res = c.reply(p, dest_dir)
        return Reply(True, decode(text), results=res)
    except (Cancelled, ProtocolError) as e:
        if isinstance(e, Cancelled):
            c.error_packet(0, "Cancelled")
        return Reply(False, error=str(e))


class Server:
    """Our side as a simple Kermit server, as the palmtop's Datacomm is one ("Put HP100LX in server
    mode"): S (files to us, into `directory`), R (a GET: the matching files of `directory`, no
    subdirectories, nothing outside it), I (parameters), G F (FINISH) and G L (BYE) end it; any other
    REMOTE command (G ...) and C / K packets get an E packet, and the server stays in command wait.

    notify(event): a dict, "event" one of "wait", "command" (text: what the client asked), "start" and
    "end" (direction "receive" / "send"; "end" has the results), "error" (message). progress: the
    transfer progress callback, a fresh Progress per transaction. options: as for send / receive, plus
    server_naks (NAK packet 0 on each idle timeout, default True; the manual's deadlock guard) and
    server_timeout (seconds per idle wait, default the timeout)."""

    def __init__(self, port, directory, progress, options, notify=None):
        self.port = port
        self.dir = os.path.realpath(directory)
        self.cb = progress
        self.o = options
        self.notify = notify or (lambda ev: None)
        self.results = []
        self.how = None
        self.init = None              # the client's I packet parameters, for the next command

    def _prog(self, direction):
        return Progress(self.cb, "kermit", direction, self.o.get("progress_interval", 0.1), self.o.get("line"))

    def match(self, spec):
        """The files of the served directory that `spec` names: one or more patterns (space separated),
        each matched against the names there, case-insensitively (a DOS client asks in upper case)."""
        try:
            names = sorted(n for n in os.listdir(self.dir) if os.path.isfile(os.path.join(self.dir, n)))
        except OSError:
            return []
        out = []
        for pat in spec.split():
            pat = pat.replace("\\", "/").rsplit("/", 1)[-1]     # a path: only its name, here
            if pat in ("", ".", ".."):
                continue
            hits = [n for n in names if fnmatch.fnmatchcase(n, pat)] or \
                [n for n in names if fnmatch.fnmatchcase(n.lower(), pat.lower())]
            out += [os.path.join(self.dir, n) for n in hits if os.path.join(self.dir, n) not in out]
        return out

    def run(self):
        """Command wait until FINISH or BYE -> "finish" / "bye"; "closed" when the line goes. A cancel
        raises Cancelled."""
        o = self.o
        idle = float(o.get("server_timeout", o.get("timeout", 10.0)))
        naks = o.get("server_naks", True)
        decode_name, _ = name_codecs(o)
        self.notify({"event": "wait"})
        while True:
            w = Link(self.port, Progress(None, "kermit", "serve"), o)
            if self.init is not None:
                w.theirs = self.init
                w.negotiate()          # the client's prefixes for decoding its next command
            try:
                p = w.read_packet(idle, 1)
            except ProtocolError:
                if self.port.eof:
                    self.how = "closed"
                    return self.how
                raise
            if not isinstance(p, Packet):
                if naks or p == "bad":
                    w.send_packet(0, ord("N"), b"", 1)
                continue
            t = p.type
            if t == ord("I"):
                w.theirs = Params.decode(p.data)
                w.negotiate()
                self.init = w.theirs
                w.send_packet(0, ord("Y"), w.mine.encode(), 1)
                self.notify({"event": "command", "text": "parameters (I)"})
                continue
            if t == ord("S"):
                self.notify({"event": "command", "text": "SEND (files to us)"})
                self._transaction("receive", lambda prog: receive(self.port, self.dir, "kermit", prog, o, first=p))
            elif t == ord("R"):
                spec = decode_name(w.codec.decode(p.data))
                self.notify({"event": "command", "text": "GET " + spec})
                paths = self.match(spec)
                if not paths:
                    self._refuse(w, "%s: %s" % (NOT_FOUND, spec))
                else:
                    self._transaction("send", lambda prog: send(self.port, paths, "kermit", prog, o))
            elif t == ord("G"):
                letter, fields = generic_fields(w.codec.decode(p.data))
                if letter in ("F", "L"):
                    w.send_packet(0, ord("Y"), b"", 1)
                    self.how = "finish" if letter == "F" else "bye"
                    self.notify({"event": "command", "text": self.how.upper()})
                    return self.how
                self.notify({"event": "command", "text": "REMOTE (G %s)" % (letter or "?")})
                self._refuse(w, UNIMPLEMENTED_REMOTE if letter else BADLY_FORMED)
            elif t in b"CK" or t not in PACKET_TYPES:
                self.notify({"event": "command", "text": "%s packet" % chr(t)})
                self._refuse(w, UNIMPLEMENTED_SERVER)
            # Y N E D Z B F A X here are an earlier transaction's leftovers: ignored
            self.init = None
            self.notify({"event": "wait"})

    def _refuse(self, w, msg):
        w.send_packet(0, ord("E"), w.enc.encode(msg.encode("latin-1", "replace"), 0, 80)[0], 1)
        self.notify({"event": "error", "message": msg})

    def _transaction(self, direction, fn):
        prog = self._prog(direction)
        self.notify({"event": "start", "direction": direction, "progress": prog})
        res = fn(prog)
        self.results += res
        self.notify({"event": "end", "direction": direction, "results": res})


def serve(port, directory, progress, options, notify=None):
    """Run a server (see Server) -> (how it ended, every transaction's results)."""
    s = Server(port, directory, progress, options, notify)
    try:
        how = s.run()
    except Cancelled:
        how = "cancelled"
    return how, s.results
