# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""Decode a recorded serial session: modem lines, link frames, session messages and remote-control
messages, per direction.

    python3 -m ll6.capture CAPTURE.bin [--frames] [--rc] [--units] [--ft] [--cable]

The recording is a run of records: direction (1 byte: 0, 1, or 2 = a text marker such as a new
viewer), time in microseconds (8 bytes LE), length (4 bytes LE), the bytes as a DOSBox-X nullmodem
carries them (FFh FFh = FFh, FFh n = line-state byte n).

--cable: the recording is of a Windows host's Cable port: tokens and 10-byte-header frames instead of
the AAh frames; file-transfer blocks are listed as compressed or stored.

Direction 0 = viewer to host ("v>h"), 1 = host to viewer ("h>v"). Every frame CRC or sequencing problem is
printed with "!!".
"""
import argparse
import struct
import sys

from . import cable, ftpacket, rc
from .link import BOM, EOM, FrameParser, LACK, LREQ, RR, SREJ
from .session import NAMES, parse


def chunks(path):
    """(us, direction, bytes) with the DOSBox-X escapes removed; line-state bytes as (us, d, None, state)."""
    with open(path, "rb") as f:
        buf = f.read()
    pend = {0: b"", 1: b""}
    i = 0
    while i < len(buf):
        d, us, n = struct.unpack_from("<BQI", buf, i)
        i += 13
        chunk = buf[i:i + n]
        i += n
        if d == 2:
            yield us, d, chunk, None
            continue
        chunk = pend[d] + chunk
        pend[d] = b""
        out = bytearray()
        k = 0
        while k < len(chunk):
            b = chunk[k]
            if b == 0xFF:
                if k + 1 >= len(chunk):
                    pend[d] = b"\xff"
                    break
                nb = chunk[k + 1]
                k += 2
                if nb == 0xFF:
                    out.append(0xFF)
                else:
                    if out:
                        yield us, d, bytes(out), None
                        out = bytearray()
                    yield us, d, None, nb
                continue
            out.append(b)
            k += 1
        if out:
            yield us, d, bytes(out), None


class Side:
    def __init__(self, name, args, out):
        self.name = name
        self.args = args
        self.out = out
        self.text = bytearray()
        self.t = 0
        self.parser = FrameParser(self._text)
        self.vr = 0
        self.msg = None
        self.decoders = {}          # (src, dst) -> rc.Decoder for RC connections
        self.sessions = []
        self.c0 = False
        self.other = None
        self.services = {}          # viewer's connection id -> service type (shared by both sides)
        self.blocks = {"compressed": 0, "stored": 0}    # file-transfer blocks sent by this side

    def p(self, s):
        self.out.write("%10.3f %s %s\n" % (self.t / 1e6, self.name, s))

    def _text(self, bs):
        for b in bs:
            if b in (10, 13):
                if self.text:
                    self.p("modem %r" % bytes(self.text))
                    self.text.clear()
            else:
                self.text.append(b)

    def feed(self, us, data):
        self.t = us
        bad = self.parser.bad
        for f in self.parser.feed(data):
            self.frame(f)
        if self.parser.bad != bad:
            self.p("!! %d bad frame(s)" % (self.parser.bad - bad))

    def frame(self, f):
        c = f.b2
        if c == LREQ:
            if self.args.frames:
                self.p("C0 link request b3 %02X params %s" % (f.b3, f.data.hex(" ")))
            # sequence numbers restart only when both ends sent C0 (a C0 to a running link only gets D0)
            self.c0 = True
            if self.other.c0:
                self.vr = self.other.vr = 0
                self.c0 = self.other.c0 = False
            return
        if c == LACK:
            if self.args.frames:
                self.p("D0 link accept")
            return
        if c & 0x80:
            if self.args.frames:
                kind = {RR: "RR", SREJ: "SREJ"}.get(c & 0xF0, "%02X" % c)
                self.p("%s N(R)=%d%s" % (kind, f.b3 & 0x7F, " poll" if f.b3 & 0x80 else ""))
            return
        ns = c & 0x1F
        if self.args.frames:
            self.p("I N(S)=%d N(R)=%d%s%s%s len %d" % (ns, f.b3 & 0x7F, " poll" if f.b3 & 0x80 else "",
                                                       " BOM" if f.b1 & BOM else "", " EOM" if f.b1 & EOM else "",
                                                       len(f.data)))
        if ns == self.vr:
            if self.args.frames:
                self.p("   (repeat)")
            return
        if ns != (self.vr + 1) % 32:
            self.p("!! N(S) %d after %d" % (ns, self.vr))
        self.vr = ns
        if f.b1 & BOM:
            self.msg = bytearray()
        if self.msg is None:
            self.p("!! segment without BOM")
            return
        self.msg += f.data
        if f.b1 & EOM:
            self.session(bytes(self.msg))
            self.msg = None

    def session(self, m):
        p = parse(m)
        if not p:
            self.p("!! bad session message %s" % m[:16].hex(" "))
            return
        src, dst, code, arg, data = p
        name = NAMES.get(code, "%02X" % code)
        key = (src, dst)
        host_id = src if self.name == "h>v" else dst
        viewer_id = dst if self.name == "h>v" else src
        if code in (0xB0, 0x91):
            self.decoders.pop((src, dst), None)     # a new session: the host zeroes its delta buffers
        if code == 0xB0 and self.name == "v>h":
            # the security header's service type (+35h) tells what the connection carries
            self.services[viewer_id] = 0 if dst == 0 else (data[0x35] if len(data) > 0x35 else None)
        svc = self.services.get(viewer_id)
        if code == 0x27 and host_id != 0 and svc == 2:
            pk = ftpacket.Packet.decode(data)
            self.p("FT %d->%d %r" % (src, dst, pk))
            if self.args.ft:
                self.p("   %s" % data.hex(" "))
            self.ftblock(pk)
            return
        if code == 0x27 and host_id != 0 and svc == 1:
            self.p("chat %d->%d %r" % (src, dst, data))
            return
        if code == 0x27 and host_id != 0:       # not the connection manager (id 0): remote control
            self.rcunit(key, data)
            return
        self.p("%-8s %d->%d arg %04X %s" % (name, src, dst, arg, data.hex(" ")))

    def ftblock(self, pk):
        """A copy packet with a file block (copy record TYPE 4 + block item): counted in .blocks."""
        if pk.type != 1 or len(pk.items) < 2 or len(pk.items[0]) < 2 or len(pk.items[1]) < 6:
            return
        if struct.unpack_from("<H", pk.items[0])[0] != 4:
            return
        comp, n, eof = struct.unpack_from("<HHH", pk.items[1])
        self.blocks["compressed" if comp else "stored"] += 1
        self.p("   block %s, %d bytes%s" % ("compressed" if comp else "stored", n, ", eof" if eof else ""))

    def rcunit(self, key, u):
        d = self.decoders.get(key)
        if d is None:
            d = self.decoders[key] = rc.Decoder(rc.TextScreen())
            self.sessions.append((key, d))
        n = len(d.log)
        if self.args.units:
            self.p("unit %d->%d %s" % (key[0], key[1], u.hex(" ")))
        d.feed_unit(u)
        if self.args.rc:
            for t, b in d.log[n:]:
                self.p("RC %02X %s" % (t, b[:48].hex(" ") + (" ..." if len(b) > 48 else "")))
        for pr in d.problems:
            self.p("!! RC " + pr)
        d.problems.clear()


class CableSide(Side):
    """One direction of a Windows host's Cable port (ll6/cable.py, docs/protocols/laplink-windows.md §2): single-byte
    tokens and 10-byte-header frames; frames are found by their header CRC, a repeated frame number is a
    resend, data frames carry session messages (b3: 80h first, 40h last part)."""

    def __init__(self, name, args, out):
        super().__init__(name, args, out)
        self.buf = bytearray()
        self.last = None            # number of the last accepted frame

    def reset(self):
        self.buf.clear()
        self.last = None
        self.msg = None

    def feed(self, us, data):
        self.t = us
        self.buf += data
        while self.buf:
            b = self.buf[0]
            if b in cable.TOKENS:
                if self.args.frames:
                    self.p("token %02X" % b)
                del self.buf[0]
                continue
            if len(self.buf) < 10:
                break
            h = bytes(self.buf[:10])
            n = (h[4] << 8) | h[5]
            if n > 0x2000 or cable.crc16(h[:4] + h[5:6] + h[4:5] + h[7:8] + h[6:7]) != (h[8] << 8) | h[9]:
                self.p("!! byte %02X outside a frame" % b)
                del self.buf[0]
                continue
            if len(self.buf) < 10 + n:
                break
            f = bytes(self.buf[10:10 + n])
            del self.buf[:10 + n]
            if n and cable.crc16(f) != (h[6] << 8) | h[7]:
                self.p("data CRC bad (the frame is sent again)")
                continue
            self.cframe(h[0], h[2], h[3], f)

    def cframe(self, type_, num, b3, data):
        if type_ in (cable.T_LREQ, cable.T_LACK):
            self.p("%s number %d params %s" % ("link request" if type_ == cable.T_LREQ else "link accept", num,
                                               data.hex(" ")))
            self.last = num
            return
        if num == self.last:
            if self.args.frames:
                self.p("   (repeat of frame %d)" % num)
            return
        self.last = num
        if self.args.frames or type_ != cable.T_DATA:
            self.p("frame %02X number %d b3 %02X len %d" % (type_, num, b3, len(data)))
        if type_ != cable.T_DATA:
            return
        if b3 & cable.BOM:
            self.msg = bytearray()
        if self.msg is None:
            self.p("!! segment without the first part")
            return
        self.msg += data
        if b3 & cable.EOM:
            self.session(bytes(self.msg))
            self.msg = None


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("capture")
    ap.add_argument("--cable", action="store_true",
                    help="a Windows host's Cable port (tokens and 10-byte-header frames)")
    ap.add_argument("--frames", action="store_true", help="every link frame")
    ap.add_argument("--rc", action="store_true", help="every remote-control message")
    ap.add_argument("--units", action="store_true", help="the raw RC units")
    ap.add_argument("--ft", action="store_true", help="file-transfer packets in hex too")
    a = ap.parse_args(argv)
    decode(a.capture, sys.stdout, a)


def decode(path, out, args=None):
    """Print the decoded capture to out; return {0: viewer side, 1: host side} (Side.sessions holds every
    RC session's (key, rc.Decoder) in order)."""
    args = args or argparse.Namespace(frames=False, rc=False, units=False, ft=False, cable=False)
    kind = CableSide if getattr(args, "cable", False) else Side
    sides = {0: kind("v>h", args, out), 1: kind("h>v", args, out)}
    sides[0].other, sides[1].other = sides[1], sides[0]
    sides[1].services = sides[0].services
    for us, d, data, line in chunks(path):
        if d == 2:
            out.write("%10.3f -- %s\n" % (us / 1e6, data.decode()))
            for s in sides.values():        # a new viewer; the host's link may still be up (no C0)
                if kind is CableSide:
                    s.reset()
                else:
                    s.parser = FrameParser(s._text)
            continue
        if data is None:
            continue
        sides[d].feed(us, data)
    for s in sides.values():
        for key, dec in s.sessions:
            out.write("%s RC %d->%d message counts %s\n" % (s.name, key[0], key[1],
                                                           {"%02X" % k: v for k, v in sorted(dec.counts.items())}))
    return sides


if __name__ == "__main__":
    main()
