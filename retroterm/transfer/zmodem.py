# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""ZMODEM after Chuck Forsberg's "ZMODEM - an Efficient File Transfer Protocol" (the 1988 document).

Headers: hex (ZPAD ZPAD ZDLE 'B' + 14 hex digits, CR LF, XON), binary with CRC-16 (ZPAD ZDLE 'A') or
CRC-32 (ZPAD ZDLE 'C'); type byte then four bytes: a little-endian file position, or flags with ZF0
in the last byte. Data subpackets: ZDLE-escaped bytes ended by ZDLE + ZCRCE/ZCRCG/ZCRCQ/ZCRCW and the
CRC of the header type that opened the frame. ZDLE (CAN) escapes by XOR 0x40.

Implemented: batch send and receive, CRC-16 and CRC-32, escaping (XON/XOFF/DLE/ZDLE, CR after '@',
and escape-all-control both ways: ESCCTL in ZRINIT, TESCCTL in ZSINIT), streaming with back-channel
ZRPOS error recovery, an optional window (ZCRCQ/ZACK) and the receiver's buffer size (ZCRCW),
ZFILE info (name, size, mtime, mode), crash recovery (ZCRESUM from the sender or our "resume"
policy; the local part is checked with ZCRC), ZSKIP, ZFIN/"OO", ZCHALLENGE. ZCOMMAND is refused.
"""
import os
import re
import struct
import time

from .common import (BS, CAN, Cancelled, ProtocolError, Result, crc16, crc32, dest_path, file_info,
                     finish_file, name_codecs, open_dest, open_source, parse_header_fields, safe_name,
                     set_mtime, should_convert, text_mode)

ZPAD, ZDLE = 0x2a, 0x18
ZBIN, ZHEX, ZBIN32 = 0x41, 0x42, 0x43
XON, XOFF = 0x11, 0x13

(ZRQINIT, ZRINIT, ZSINIT, ZACK, ZFILE, ZSKIP, ZNAK, ZABORT, ZFIN, ZRPOS, ZDATA, ZEOF, ZFERR, ZCRC,
 ZCHALLENGE, ZCOMPL, ZCAN, ZFREECNT, ZCOMMAND, ZSTDERR) = range(20)
NAMES = ("ZRQINIT ZRINIT ZSINIT ZACK ZFILE ZSKIP ZNAK ZABORT ZFIN ZRPOS ZDATA ZEOF ZFERR ZCRC "
         "ZCHALLENGE ZCOMPL ZCAN ZFREECNT ZCOMMAND ZSTDERR").split()

ZCRCE, ZCRCG, ZCRCQ, ZCRCW = 0x68, 0x69, 0x6a, 0x6b
ZRUB0, ZRUB1 = 0x6c, 0x6d
FRAMEENDS = (ZCRCE, ZCRCG, ZCRCQ, ZCRCW)

# ZRINIT ZF0
CANFDX, CANOVIO, CANBRK, CANCRY, CANLZW, CANFC32, ESCCTL, ESC8 = 1, 2, 4, 8, 16, 32, 64, 128
# ZSINIT ZF0
TESCCTL, TESC8 = 64, 128
# ZFILE ZF0 (conversion)
ZCBIN, ZCNL, ZCRESUM = 1, 2, 3

CANCEL_SEQ = bytes([CAN] * 8 + [BS] * 10)
HEXDIGITS = b"0123456789abcdef"

ZRINIT_FLAGS = ((CANFDX, "CANFDX"), (CANOVIO, "CANOVIO"), (CANBRK, "CANBRK"), (CANCRY, "CANCRY"),
                (CANLZW, "CANLZW"), (CANFC32, "CANFC32"), (ESCCTL, "ESCCTL"), (ESC8, "ESC8"))
ZRINIT_MEANING = {"CANFDX": "full duplex", "CANOVIO": "receives during disk I/O", "CANBRK": "can send a break",
                  "CANCRY": "can decrypt", "CANLZW": "can uncompress", "CANFC32": "CRC-32",
                  "ESCCTL": "wants control characters escaped", "ESC8": "wants 8th bit escaped"}
# ZFILE ZF0 conversion, ZF1 management, ZF2 transport and ZF3 extended values (shown for information;
# ZCNL, ZCRESUM and the ZF1 management options are acted on). Checked against lrzsz's src/zmodem.h (Forsberg's header as lrzsz
# ships it; github.com/UweOhse/lrzsz, master, read 2026-11-26), which names the management values with a
# ZF1_ prefix (ZF1_ZMNEWL ... ZF1_ZMCHNG, ZF1_ZMSKNOLOC 0x80, ZF1_ZMMASK 0x1f); the same frame types,
# ZRINIT/ZSINIT bits and ZF0..ZF3 byte positions (ZF0 = hdr[3]) as above. ZF3: ZXSPARS 0x40 (sparse files).
ZCONV = {0: "none", ZCBIN: "ZCBIN (binary)", ZCNL: "ZCNL (text: convert newlines)", ZCRESUM: "ZCRESUM (resume)"}
ZMSKNOLOC, ZMMASK = 0x80, 0x1f
ZMANAGE = {0: "none", 1: "ZMNEWL", 2: "ZMCRC", 3: "ZMAPND", 4: "ZMCLOB", 5: "ZMNEW", 6: "ZMDIFF", 7: "ZMPROT",
           8: "ZMCHNG"}
ZTRANS = {0: "none", 1: "ZTLZW", 2: "ZTCRYPT", 3: "ZTRLE"}
# Our sender's management option by name (option "manage"), as lrzsz's sz flags name them
MANAGE_NAMES = {"newer-or-longer": 1, "crc": 2, "append": 3, "clobber": 4, "newer": 5, "diff": 6, "protect": 7,
                "rename": 8}
# Crash recovery: how the receiver checks a local part before continuing it (option "resume_check").
# PROCOMM PLUS for Windows offers recovery "by date and time match" or "by file CRC";
# ZMODEM.DOC's ZCRESUM itself only says to continue at the offset that is
# the destination file's length, with no check of the part (paraphrased).
RESUME_CHECKS = {"crc": "by file CRC (ZCRC of the local part)", "date": "by date and time match",
                 "length": "by length only (ZCRESUM as ZMODEM.DOC states it)"}
ZXSPARS = 0x40


def decode_zrinit(hdr):
    """ZRINIT header bytes -> {"flags": [names], "buffer": size (0 = full streaming), "f0": int}."""
    f0 = hdr[3]
    return {"flags": [n for bit, n in ZRINIT_FLAGS if f0 & bit], "buffer": hdr[0] | (hdr[1] << 8),
            "f0": f0, "f1": hdr[2]}


def decode_zfile(hdr):
    """ZFILE ZF0..ZF3 (conversion, management, transport, extended)."""
    f0, f1, f2, f3 = hdr[3], hdr[2], hdr[1], hdr[0]
    ext = ["ZXSPARS"] if f3 & ZXSPARS else []
    if f3 & ~ZXSPARS:
        ext.append("%02Xh" % (f3 & ~ZXSPARS))
    return {"conversion": ZCONV.get(f0, "%d" % f0), "management": ZMANAGE.get(f1 & ZMMASK, "%d" % (f1 & ZMMASK))
            + (" +ZMSKNOLOC" if f1 & ZMSKNOLOC else ""), "transport": ZTRANS.get(f2, "%d" % f2),
            "extended": " ".join(ext) or "none", "zf0": f0}


def pos_hdr(pos):
    return struct.pack("<I", pos & 0xffffffff)


def flags_hdr(f0, f1=0, f2=0, f3=0):
    return bytes([f3, f2, f1, f0])


def hdr_pos(h):
    return struct.unpack("<I", h)[0]


class Escaper:
    """ZDLE encoding of outgoing bytes."""

    def __init__(self, escape_all=False):
        self.set_mode(escape_all)

    def set_mode(self, escape_all):
        self.escape_all = escape_all
        esc = {ZDLE, ZDLE | 0x80, 0x10, 0x90, XON, XOFF, XON | 0x80, XOFF | 0x80}
        if escape_all:
            esc |= {c for c in range(256) if c & 0x60 == 0}
        self.table = {bytes([c]): bytes([ZDLE, c ^ 0x40]) for c in esc}
        for c in (0x0d, 0x8d):
            self.table.setdefault(bytes([c]), bytes([ZDLE, c ^ 0x40]))
        cls = b"".join(re.escape(bytes([c])) for c in sorted(esc))
        # CR after '@' is escaped too (the Telenet "@ CR" escape), the rest of CRs stay
        self.re = re.compile(b"[" + cls + b"]|(?<=[@\xc0])[\r\x8d]")
        self._rep = lambda m: self.table[m.group()]

    def __call__(self, data):
        return self.re.sub(self._rep, bytes(data))


class Link:
    """Header and data-subpacket I/O shared by the sender and the receiver."""

    def __init__(self, port, prog, options):
        self.port = port
        self.prog = prog
        o = options
        self.timeout = float(o.get("timeout", 10.0))
        self.retries = int(o.get("retries", 10))
        self.escape_all = bool(o.get("escape_all", False))
        self.esc = Escaper(self.escape_all)
        self.rx_escctl = False   # we asked the peer to escape controls: drop unescaped ones
        self.rx_bin32 = False    # the last binary header was CRC-32: its data subpackets are too
        self.trace = o.get("trace")
        self.seen_fmt = {}

    def _drop(self):
        if self.rx_escctl:
            return bytes(c for c in range(256) if c & 0x60 == 0 and c != ZDLE)
        return bytes([XON, XOFF, XON | 0x80, XOFF | 0x80])

    # ---- sending
    def send_hex(self, ftype, hdr):
        raw = bytes([ftype]) + hdr
        c = crc16(raw)
        raw += bytes([c >> 8, c & 0xff])
        s = b"**\x18B" + b"".join(bytes([HEXDIGITS[b >> 4], HEXDIGITS[b & 15]]) for b in raw) + b"\r\x8a"
        if ftype not in (ZACK, ZFIN):
            s += bytes([XON])
        self._log("send", ftype, hdr)
        self.port.write(s)

    def bin_header(self, ftype, hdr, use32):
        raw = bytes([ftype]) + hdr
        if use32:
            return b"*\x18C" + self.esc(raw + struct.pack("<I", crc32(raw)))
        c = crc16(raw)
        return b"*\x18A" + self.esc(raw + bytes([c >> 8, c & 0xff]))

    def send_bin(self, ftype, hdr, use32):
        self._log("send", ftype, hdr)
        self.port.write(self.bin_header(ftype, hdr, use32))

    def subpacket(self, data, end, use32):
        data = bytes(data)
        if use32:
            c = struct.pack("<I", crc32(data + bytes([end])))
        else:
            v = crc16(data + bytes([end]))
            c = bytes([v >> 8, v & 0xff])
        return self.esc(data) + bytes([ZDLE, end]) + self.esc(c)

    def _log(self, way, ftype, hdr):
        if self.trace:
            name = NAMES[ftype] if 0 <= ftype < len(NAMES) else str(ftype)
            self.trace("%s %s %s" % (way, name, hdr.hex()))

    # ---- receiving
    def zgetc(self, timeout):
        """A ZDLE-decoded byte; -1 timeout; -2 bad escape; 0x100|frameend for ZDLE ZCRCx."""
        drop = self._drop()
        while True:
            c = self.port.getc(timeout)
            if c < 0:
                return -1
            if c == ZDLE:
                break
            if c in drop:
                continue
            return c
        while True:
            c = self.port.getc(timeout)
            if c < 0:
                return -1
            if c in (XON, XOFF, XON | 0x80, XOFF | 0x80):
                continue
            if c == ZDLE:
                self._check_can(2)
                return -2
            if c in FRAMEENDS:
                return 0x100 | c
            if c == ZRUB0:
                return 0x7f
            if c == ZRUB1:
                return 0xff
            if c & 0x60 == 0x40:
                return c ^ 0x40
            return -2

    def _check_can(self, have):
        """`have` CANs were just read: five in a row cancel the session."""
        while have < 5:
            c = self.port.peekc(1.0)
            if c != CAN:
                return
            self.port.getc(0)
            have += 1
        bss = 0
        while self.port.peekc(0.2) in (CAN, BS):
            if self.port.getc(0) == CAN:
                have += 1
            else:
                bss += 1
        from .xmodem import cancel_quirk
        self.prog.quirk(cancel_quirk(have, bss))
        raise Cancelled("cancelled by the remote")

    _HUNT = re.compile(rb"[\x2a\x18]")

    def get_header(self, timeout=None, garbage_limit=1 << 20):
        """-> (type, 4 header bytes) | ("timeout", None) | ("bad", None). Skips garbage before ZPAD."""
        timeout = self.timeout if timeout is None else timeout
        end = time.monotonic() + timeout
        skipped = 0
        while True:
            buf = self.port.buf
            if buf:
                m = self._HUNT.search(buf)
                if m is None:
                    skipped += len(buf)
                    buf.clear()
                else:
                    skipped += m.start()
                    del buf[:m.start()]
            if skipped > garbage_limit:
                return ("bad", None)
            if not buf:
                left = end - time.monotonic()
                if left <= 0 or not self.port._pull(65536, left):
                    return ("timeout", None)
                continue
            c = self.port.getc(0)
            if c == CAN:
                self._check_can(1)
                continue
            # ZPAD: more ZPADs, then ZDLE and the header format
            c = self.port.getc(1.0)
            while c == ZPAD:
                c = self.port.getc(1.0)
            if c != ZDLE:
                if c == CAN:
                    pass
                elif c >= 0:
                    self.port.unread(bytes([c]))
                continue
            fmt = self.port.getc(1.0)
            if fmt == ZHEX:
                r = self._hex()
            elif fmt == ZBIN:
                r = self._bin(False)
            elif fmt == ZBIN32:
                r = self._bin(True)
            elif fmt == CAN:
                self._check_can(2)
                continue
            else:
                continue
            if r is None:
                self.prog.error("bad header", "crc")
                return ("bad", None)
            if fmt != ZHEX and not self.seen_fmt.get(fmt):
                self.seen_fmt[fmt] = True
                self.prog.set_negotiated(**{"peer_headers": "binary CRC-32" if fmt == ZBIN32
                                            else "binary CRC-16"})
            self._log("recv", r[0], r[1])
            return r

    def _hex(self):
        raw = bytearray()
        for _ in range(7):
            d = self.port.read(2, 1.0)
            if d is None:
                return None
            try:
                raw.append(int(d, 16))
            except ValueError:
                return None
        if crc16(bytes(raw[:5])) != (raw[5] << 8 | raw[6]):
            return None
        # CR LF (LF may have its parity bit set), then XON: consumed if they are there
        c = self.port.peekc(0.5)
        if c in (0x0d, 0x8d):
            self.port.getc(0)
            c = self.port.peekc(0.5)
        if c in (0x0a, 0x8a):
            self.port.getc(0)
            if self.port.peekc(0.05) == XON:
                self.port.getc(0)
        self.rx_bin32 = False
        return raw[0], bytes(raw[1:5])

    def _bin(self, use32):
        n = 5 + (4 if use32 else 2)
        raw = bytearray()
        for _ in range(n):
            c = self.zgetc(1.0)
            if c < 0 or c > 0xff:
                return None
            raw.append(c)
        if use32:
            if crc32(bytes(raw[:5])) != struct.unpack("<I", raw[5:9])[0]:
                return None
        elif crc16(bytes(raw[:5])) != (raw[5] << 8 | raw[6]):
            return None
        self.rx_bin32 = use32
        return raw[0], bytes(raw[1:5])

    def read_subpacket(self, maxlen=8192, use32=None):
        """-> (data, frameend) or (None, reason): "crc", "timeout", "long", "bad"."""
        use32 = self.rx_bin32 if use32 is None else use32
        drop = self._drop()
        out = bytearray()
        port = self.port
        buf = port.buf
        while True:
            if not buf and not port._pull(65536, self.timeout):
                return None, "timeout"
            i = buf.find(ZDLE)
            if i < 0:
                out += bytes(buf).translate(None, drop)
                buf.clear()
            else:
                if i:
                    out += bytes(buf[:i]).translate(None, drop)
                    del buf[:i]
                while len(buf) < 2:
                    if not port._pull(65536, 1.0):
                        return None, "timeout"
                c = buf[1]
                if c in (XON, XOFF, XON | 0x80, XOFF | 0x80):
                    del buf[1]
                    continue
                if c in FRAMEENDS:
                    del buf[:2]
                    crc = bytearray()
                    for _ in range(4 if use32 else 2):
                        b = self.zgetc(1.0)
                        if b < 0 or b > 0xff:
                            return None, "bad"
                        crc.append(b)
                    if use32:
                        ok = crc32(bytes(out) + bytes([c])) == struct.unpack("<I", crc)[0]
                    else:
                        ok = crc16(bytes(out) + bytes([c])) == (crc[0] << 8 | crc[1])
                    if not ok:
                        return None, "crc"
                    return bytes(out), c
                if c == ZDLE:
                    del buf[:2]
                    self._check_can(2)
                    return None, "bad"
                if c == ZRUB0:
                    out.append(0x7f)
                elif c == ZRUB1:
                    out.append(0xff)
                elif c & 0x60 == 0x40:
                    out.append(c ^ 0x40)
                else:
                    del buf[:2]
                    return None, "bad"
                del buf[:2]
            if len(out) > maxlen:
                return None, "long"


def _info(name_bytes, size, mtime, mode, files_left, bytes_left):
    return (name_bytes + b"\0" + b"%d %o %o 0 %d %d" % (size, mtime, 0o100000 | (mode & 0o777),
                                                       files_left, bytes_left) + b"\0")


def _file_crc(f, n):
    """CRC-32 of the first n bytes of an open file (n == 0: all of it)."""
    f.seek(0)
    c = 0
    left = n if n > 0 else None
    while True:
        d = f.read(65536 if left is None else min(65536, left))
        if not d:
            break
        c = crc32(d, c)
        if left is not None:
            left -= len(d)
            if left <= 0:
                break
    return c


# ------------------------------------------------------------------------------------------------- send

class Sender(Link):
    def __init__(self, port, prog, options):
        super().__init__(port, prog, options)
        o = options
        self.block = max(32, min(8192, int(o.get("block_size", 1024))))
        # Bytes in flight before we wait for a ZACK (ZCRCQ asks for them along the way); 0: pure
        # streaming. Bounded by default: after a line error the receiver hunts for our next header
        # through everything already queued in the line's buffers, and lrzsz rz counts more than
        # its garbage limit as one more error (20 end the file).
        self.window = int(o.get("window", 16384))
        self.want32 = bool(o.get("crc32", True))
        self.resume = bool(o.get("resume", False))  # ask for crash recovery (ZCRESUM)
        m = o.get("manage") or 0                   # ZF1 management: a MANAGE_NAMES name or the value
        if isinstance(m, str):
            if m not in MANAGE_NAMES:
                raise ValueError("manage: one of " + ", ".join(MANAGE_NAMES))
            m = MANAGE_NAMES[m]
        self.manage = int(m) & ZMMASK
        self.skip_no_local = bool(o.get("skip_no_local", False))
        self.send_rz = bool(o.get("send_rz", True))
        self.decode, self.encode = name_codecs(o)
        self.options = o
        self.use32 = False
        self.rxbuflen = 0
        self.rxflags = 0
        self.results = []

    def hdr(self, ftype, hdr):
        self.send_bin(ftype, hdr, self.use32)

    def start(self):
        h = ("timeout", None)
        if self.port.available():
            h = self.get_header(0.5)       # the terminal handed over the remote's ZRINIT
        if h[0] != ZRINIT:
            if self.send_rz:
                self.port.write(b"rz\r")
            self.send_hex(ZRQINIT, pos_hdr(0))
        tries = 0
        while h[0] != ZRINIT:
            h = self.get_header()
            if h[0] == ZRINIT:
                break
            if h[0] == ZCHALLENGE:
                self.send_hex(ZACK, h[1])
                continue
            if h[0] in ("timeout", "bad", ZNAK):
                tries += 1
                if tries > self.retries:
                    raise ProtocolError("no ZRINIT from the receiver")
                self.send_hex(ZRQINIT, pos_hdr(0))
                continue
            if h[0] in (ZABORT, ZFIN, ZCAN):
                raise ProtocolError("receiver ended the session")
            # ZRQINIT echoed by the line, ZCOMMAND etc.: ignore
        self.rxflags = h[1][3]
        self.rxbuflen = h[1][0] | (h[1][1] << 8)
        self.use32 = bool(self.rxflags & CANFC32) and self.want32
        zr = decode_zrinit(h[1])
        self.prog.set_peer(zrinit=zr["flags"], zrinit_text=", ".join(
            "%s (%s)" % (n, ZRINIT_MEANING[n]) for n in zr["flags"]) or "none",
            buffer=zr["buffer"])
        if self.rxflags & ESCCTL and not self.esc.escape_all:
            self.esc.set_mode(True)
            self.prog.quirk("receiver asked ESCCTL: escaping all control characters")
        if self.rxflags & ESC8:
            self.prog.quirk("receiver asked ESC8 (8th-bit escaping): not implemented, sent 8-bit")
        if self.escape_all:
            # ask the receiver to escape its controls to us too
            for _ in range(self.retries):
                self.hdr(ZSINIT, flags_hdr(TESCCTL))
                self.port.write(self.subpacket(b"\0", ZCRCW, self.use32))
                h = self.get_header()
                if h[0] == ZACK:
                    self.rx_escctl = True
                    break
                if h[0] == ZRINIT:
                    continue
            else:
                raise ProtocolError("ZSINIT not acknowledged")
        streaming = "full streaming" if not self.rxbuflen and not self.window else (
            "window %d (ZCRCQ/ZACK)" % self.window if self.window else "") + (
            ", receiver buffer %d (ZCRCW)" % self.rxbuflen if self.rxbuflen else "")
        self.prog.set_negotiated(check="CRC-32" if self.use32 else "CRC-16", block_size=self.block,
                                 streaming=streaming.strip(", "), escape_all=self.esc.escape_all,
                                 escape_all_rx=self.rx_escctl,
                                 detection="CRC-32" if self.use32 else "CRC-16",
                                 recovery="retransmission from the receiver's ZRPOS")
        if not self.use32 and self.want32:
            self.prog.quirk("receiver has no CANFC32: CRC-16")

    def send_file(self, path, files_left, bytes_left):
        name = os.path.basename(path)
        _, mtime, mode = file_info(path)
        src, size, text = open_source(path, self.options)
        res = Result(name, path, 0, False, size=size, mtime=mtime, mode=mode, text=text)
        self.results.append(res)
        self.prog.new_file(name, size)
        info = _info(self.encode(name), size, mtime, mode, files_left, bytes_left)
        # ZF0 is one value: text (ZCNL) and crash recovery (ZCRESUM) exclude each other
        conv = ZCNL if text else (ZCRESUM if self.resume else ZCBIN)
        self.prog.set_negotiated(conversion=ZCONV[conv])
        f1 = self.manage | (ZMSKNOLOC if self.skip_no_local else 0)
        if f1:
            self.prog.set_negotiated(management=ZMANAGE.get(self.manage, "none") +
                                     (" +ZMSKNOLOC" if self.skip_no_local else ""))
        with src as f:
            tries = 0
            while True:
                self.hdr(ZFILE, flags_hdr(conv, f1))
                self.port.write(self.subpacket(info, ZCRCW, self.use32))
                stale = 0
                while True:
                    h = self.get_header()
                    if h[0] == ZCRC:
                        n = hdr_pos(h[1])
                        self.hdr(ZCRC, pos_hdr(_file_crc(f, n)))
                        continue
                    if h[0] in (ZRINIT, ZACK) and stale < 3:
                        # the answer to our ZRQINIT, or to an earlier ZEOF: the receiver repeats
                        # ZRINIT on its own timeout if it did not get our ZFILE
                        stale += 1
                        continue
                    break
                t = h[0]
                if t == ZRPOS:
                    break
                if t == ZSKIP:
                    res.error = "skipped by the receiver"
                    self.prog.emit("skipped", force=True)
                    return
                if t in (ZABORT, ZFIN, ZCAN, ZFERR):
                    raise ProtocolError("receiver aborted (%s)" % NAMES[t])
                tries += 1
                if tries > self.retries:
                    raise ProtocolError("ZFILE not answered")
                # ZRINIT (it did not see ZFILE), ZNAK, timeout: send it again
            start = hdr_pos(h[1])
            res.offset = start
            if start:
                self.prog.set_negotiated(resume="from %d" % start)
                if start % 1024 == 0:
                    # a guess from the number alone: lrzsz rz rounds its partial file down to 1 KB
                    self.prog.quirk("resume at a 1 KB boundary (likely rz restart at 1 KB boundary)")
            pos = self.send_data(f, size, start)
            res.bytes = pos - start
            res.ok = True
            self.prog.file_done()

    def send_data(self, f, size, pos):
        errors = 0
        self.prog.new_file(self.prog.file, size, offset=pos)
        while True:   # one frame per pass: ZDATA header, subpackets
            f.seek(pos)
            self.hdr(ZDATA, pos_hdr(pos))
            acked = pos
            since_q = 0
            restart = None
            while True:
                data = f.read(self.block)
                eof = len(data) < self.block or f.tell() >= size
                if eof:
                    end = ZCRCE
                elif self.rxbuflen and pos + len(data) - acked >= self.rxbuflen:
                    end = ZCRCW
                elif self.window and since_q + len(data) >= max(self.block, self.window // 4):
                    end = ZCRCQ
                else:
                    end = ZCRCG
                self.port.write(self.subpacket(data, end, self.use32))
                pos += len(data)
                since_q = 0 if end == ZCRCQ else since_q + len(data)
                self.prog.advance(pos)
                if end == ZCRCW:
                    restart = self.wait_ack(pos)
                    if restart is None:
                        acked = pos
                        self.hdr(ZDATA, pos_hdr(pos))
                        continue
                    break
                if eof:
                    break
                # the back channel: ZRPOS (error), ZACK (window), cancel
                r = self.back_channel(pos, wait=self.window and pos - acked >= self.window)
                if r is not None:
                    kind, val = r
                    if kind == "ack":
                        acked = max(acked, val)
                        continue
                    if kind == "rpos":
                        restart = val
                        break
            if restart is not None:
                errors += 1
                self.prog.error("ZRPOS %d" % restart, "zrpos", resent=max(0, pos - restart))
                if errors > self.retries * 3:
                    raise ProtocolError("too many errors")
                # end the frame so the receiver resynchronises on the next header
                self.port.write(self.subpacket(b"", ZCRCE, self.use32))
                pos = restart
                continue
            # end of file: ZEOF until the receiver says ZRINIT
            tries = 0
            while True:
                self.hdr(ZEOF, pos_hdr(pos))
                h = self.get_header()
                while h[0] == ZACK:
                    h = self.get_header()
                if h[0] == ZRINIT:
                    return pos
                if h[0] == ZRPOS:
                    restart = hdr_pos(h[1])
                    break
                if h[0] == ZSKIP:
                    return pos
                if h[0] in (ZABORT, ZFIN, ZCAN, ZFERR):
                    raise ProtocolError("receiver aborted (%s)" % NAMES[h[0]])
                tries += 1
                if tries > self.retries:
                    raise ProtocolError("ZEOF not answered")
            errors += 1
            self.prog.error("ZRPOS %d" % restart, "zrpos", resent=max(0, pos - restart))
            pos = restart

    def wait_ack(self, pos):
        """After ZCRCW: None on ZACK, else the position a ZRPOS asks for."""
        for _ in range(self.retries):
            h = self.get_header()
            if h[0] == ZACK:
                return None
            if h[0] == ZRPOS:
                return hdr_pos(h[1])
            if h[0] == ZSKIP:
                raise _Skip()
            if h[0] in (ZABORT, ZFIN, ZCAN, ZFERR):
                raise ProtocolError("receiver aborted")
        return pos   # no answer: send from here again

    def back_channel(self, pos, wait=False):
        if not wait and not self.port.poll():
            return None
        while True:
            buf = self.port.buf
            if not wait:
                # only headers matter on the back channel; drop XON/XOFF and noise
                m = self._HUNT.search(buf)
                if m is None:
                    buf.clear()
                    return None
                del buf[:m.start()]
            h = self.get_header(self.timeout if wait else 1.0)
            t = h[0]
            if t == ZRPOS:
                return ("rpos", hdr_pos(h[1]))
            if t == ZACK:
                return ("ack", hdr_pos(h[1]))
            if t == ZSKIP:
                raise _Skip()
            if t in (ZABORT, ZFIN, ZCAN, ZFERR):
                raise ProtocolError("receiver aborted (%s)" % NAMES[t])
            if t == "timeout":
                return ("rpos", pos) if wait else None
            if not wait and not self.port.available():
                return None

    def finish(self):
        for _ in range(min(self.retries, 4)):
            self.send_hex(ZFIN, pos_hdr(0))
            h = self.get_header(min(self.timeout, 5.0))
            while h[0] in (ZRINIT, ZACK, "bad"):     # late answers to earlier headers
                h = self.get_header(min(self.timeout, 5.0))
            if h[0] == ZFIN:
                break
        self.port.write(b"OO")

    def run(self, paths):
        self.start()
        left = sum(os.path.getsize(p) for p in paths)
        self.prog.batch(len(paths), left if text_mode(self.options) != "text" else None)
        for i, p in enumerate(paths):
            size = os.path.getsize(p)
            try:
                self.send_file(p, len(paths) - i, left)
            except _Skip:
                self.results[-1].error = "skipped by the receiver"
                self.results[-1].ok = False
            left -= size
        try:
            self.finish()
        except ProtocolError:
            if not self.port.eof:
                raise           # the files are through; a receiver that exited at once is fine
        return self.results


class _Skip(Exception):
    pass


# ---------------------------------------------------------------------------------------------- receive

class Receiver(Link):
    def __init__(self, port, dest_dir, prog, options):
        super().__init__(port, prog, options)
        o = options
        self.dest = dest_dir
        self.exists = o.get("exists", "rename")
        self.verify = bool(o.get("resume_verify", True))
        # how a local part is checked before it is continued (RESUME_CHECKS)
        self.resume_check = o.get("resume_check", "crc" if self.verify else "length")
        if self.resume_check not in RESUME_CHECKS:
            raise ValueError("resume_check: one of " + ", ".join(RESUME_CHECKS))
        self.manage = o.get("manage_rx", "honour")      # the sender's ZF1 management: "honour" or "ignore"
        self.want32 = bool(o.get("crc32", True))
        self.bufsize = int(o.get("buffer_size", 0))   # ZRINIT buffer size; 0: full streaming
        self.decode, _ = name_codecs(o)
        self.options = o
        self.max_sub = 0
        self.windowed = False
        self.results = []
        self.attn = b""
        self.cur = None
        if self.escape_all:
            self.rx_escctl = True

    def eat_oo(self):
        """The sender's "OO" ("over and out") after ZFIN: only 'O's are taken; lrzsz often sends
        none, and whatever comes instead stays in the port for the terminal (Results.leftover)."""
        self.port.eof_ok = True          # the session is over: sz may have exited already
        if self.port.peekc(0.5, chunk=1) != ord("O"):
            return
        while self.port.available() < 2:
            if not self.port._pull(1, 0.5):
                return
        if self.port.buf[1] == ord("O"):
            self.port.take(2)

    def rinit(self):
        f0 = CANFDX | CANOVIO | (CANFC32 if self.want32 else 0) | (ESCCTL if self.escape_all else 0)
        hdr = bytes([self.bufsize & 0xff, self.bufsize >> 8 & 0xff, 0, f0])
        if "ours_zrinit" not in self.prog.negotiated:
            self.prog.set_negotiated(ours_zrinit=decode_zrinit(hdr)["flags"], buffer=self.bufsize,
                                     escape_all_rx=self.escape_all)
        self.send_hex(ZRINIT, hdr)

    def run(self):
        self.rinit()
        tries = 0
        while True:
            h = self.get_header()
            t = h[0]
            if t in ("timeout", "bad"):
                tries += 1
                if tries > self.retries:
                    raise ProtocolError("no ZMODEM sender")
                self.rinit()
                continue
            if t == ZRQINIT:
                self.rinit()
            elif t == ZSINIT:
                data, end = self.read_subpacket(256)
                if data is None:
                    self.send_hex(ZNAK, pos_hdr(0))
                    continue
                self.attn = data.split(b"\0")[0]
                if h[1][3] & TESCCTL:
                    self.esc.set_mode(True)
                flags = [n for bit, n in ((TESCCTL, "TESCCTL"), (TESC8, "TESC8")) if h[1][3] & bit]
                self.prog.set_peer(zsinit=flags or ["none"], attn=self.attn.hex() or "none")
                self.prog.set_negotiated(escape_all=self.esc.escape_all)
                self.send_hex(ZACK, pos_hdr(1))
            elif t == ZFILE:
                tries = 0
                self.recv_file(h)
            elif t == ZFIN:
                self.send_hex(ZFIN, pos_hdr(0))
                self.eat_oo()
                return self.results
            elif t == ZCOMMAND:
                self.read_subpacket(8192)
                self.send_hex(ZCOMPL, pos_hdr(1))   # remote commands are never run
            elif t == ZFREECNT:
                self.send_hex(ZACK, pos_hdr(0))
            elif t in (ZABORT, ZCAN):
                raise Cancelled("sender aborted")
            elif t in (ZEOF, ZNAK):
                self.rinit()     # our ZRINIT after the last ZEOF was lost

    def parse_info(self, data):
        raw_name, _, rest = data.partition(b"\0")
        fields = rest.split(b"\0")[0].split()
        size = mtime = None
        try:
            if fields:
                size = int(fields[0])
            if len(fields) > 1:
                mtime = int(fields[1], 8) or None
        except ValueError:
            pass
        return self.decode(raw_name), size, mtime

    def recv_file(self, h):
        conv = h[1][3]
        data, end = self.read_subpacket(1024 + 64)
        if data is None:
            self.send_hex(ZNAK, pos_hdr(0))
            return
        name, size, mtime = self.parse_info(data)
        fields = parse_header_fields(data.partition(b"\0")[2])
        zf = decode_zfile(h[1])
        sender_text = conv == ZCNL
        text = should_convert(self.options, sender_text)
        ann = dict(fields, type="text (ZCNL)" if sender_text else "binary", conversion=zf["conversion"],
                   management=zf["management"], transport=zf["transport"], extended=zf["extended"])
        res = Result(name, "", 0, False, size=size, mtime=mtime, mode=fields.get("mode"), text=text,
                     announced=ann)
        self.prog.new_file(name, size)
        self.prog.announce(**ann)
        if fields.get("files_left") is not None:
            self.prog.batch(len(self.results) + fields["files_left"],
                            self.prog.batch_done + fields["bytes_left"] if "bytes_left" in fields else None)
        self.prog.set_negotiated(conversion=zf["conversion"] + (" (converted here)" if text else ""))
        if sender_text and not text:
            self.prog.quirk("sender marked a file as text (ZCNL): stored byte-exact")
        offset = 0
        path = None
        append = False
        want_resume = (conv == ZCRESUM or self.exists == "resume") and not text
        local = os.path.join(os.path.realpath(self.dest), safe_name(name))
        mgmt, noloc = h[1][2] & ZMMASK, bool(h[1][2] & ZMSKNOLOC)
        honour = self.manage == "honour"
        if honour and noloc and not os.path.isfile(local):
            res.error = "skipped: not here (the sender's ZMSKNOLOC)"
            self.results.append(res)
            self.send_hex(ZSKIP, pos_hdr(0))
            return
        if os.path.isfile(local) and want_resume:
            have = os.path.getsize(local)
            if self.resume_check != "crc":
                self.prog.set_negotiated(resume_check=RESUME_CHECKS[self.resume_check])
            if size is not None and have == size and self.part_ok(local, have, mtime):
                res.path, res.ok, res.offset, res.error = local, True, have, "already complete"
                self.results.append(res)
                self.send_hex(ZSKIP, pos_hdr(0))
                return
            if (size is None or have < size) and have > 0 and self.part_ok(local, have, mtime):
                path, offset = local, have
        if path is None and honour and mgmt and os.path.isfile(local):
            verdict, why = self.management(mgmt, local, size, mtime)
            self.prog.set_negotiated(management="%s: %s" % (ZMANAGE.get(mgmt, mgmt), why))
            if verdict == "skip":
                res.error = "skipped: " + why
                self.results.append(res)
                self.send_hex(ZSKIP, pos_hdr(0))
                return
            if verdict in ("replace", "append"):
                path, append = local, verdict == "append" and not text
            elif verdict == "rename":
                path = dest_path(self.dest, name, "rename")
        if path is None:
            policy = self.exists if self.exists in ("rename", "overwrite", "skip") else "rename"
            path = dest_path(self.dest, name, policy)
        if path is None:
            res.error = "file exists (skipped)"
            self.results.append(res)
            self.send_hex(ZSKIP, pos_hdr(0))
            return
        res.path = path
        res.offset = offset
        self.results.append(res)
        if offset:
            self.prog.set_negotiated(resume="from %d" % offset)
        f = open_dest(path, "ab" if append else ("r+b" if offset else "wb"), text, self.options)
        pos = None
        try:
            if offset:
                f.seek(offset)
                f.truncate()
            pos = self.recv_data(f, offset, res)
        finally:
            f.close()
            if pos is None and mtime and not text and not append and self.options.get("apply_mtime", True):
                # an interrupted file gets the sender's date, so that a later recovery "by date" finds
                # it (as Procomm's "by date and time match" needs; how Procomm stamps a partial file
                # itself is not known: an assumption)
                set_mtime(path, mtime)
        if pos is not None:
            res.bytes = pos - offset
            res.ok = True
            finish_file(res, self.options, mtime, fields.get("mode"))
            self.prog.file_done()

    def part_ok(self, path, have, mtime):
        """May the local part be continued? By RESUME_CHECKS: the CRC of the part (ZCRC both ways), the
        date (the local file's mtime is the announced one, within 2 s for a FAT file), or the length
        alone."""
        if self.resume_check == "crc":
            return self.check_crc(path, have, force=True)
        if self.resume_check == "date":
            ok = mtime is not None and abs(os.path.getmtime(path) - mtime) <= 2
            if not ok:
                self.prog.quirk("recovery by date: the local part's date differs, sent again whole")
            return ok
        return True

    def management(self, mgmt, local, size, mtime):
        """The sender's ZF1 management option for a file that is here -> (verdict, why): "skip",
        "replace", "append" or "rename". The meanings as the comments in zmodem.h (Forsberg's header,
        as lrzsz ships it) give them: ZMNEWL transfer if source newer or longer, ZMCRC transfer if
        different file CRC or length, ZMAPND append contents to existing file, ZMCLOB replace existing
        file, ZMNEW transfer if source newer, ZMDIFF transfer if dates or lengths different, ZMPROT
        protect destination file, ZMCHNG change filename if destination exists. Dates within 2 s are
        the same (FAT); an unknown date counts as newer (an assumption)."""
        have = os.path.getsize(local)
        lmt = os.path.getmtime(local)
        newer = mtime is None or mtime > lmt + 2
        longer = size is None or size > have
        if mgmt == 1:
            return ("replace", "source newer or longer") if newer or longer else ("skip", "not newer or longer")
        if mgmt == 2:
            if size is not None and size != have:
                return "replace", "lengths differ"
            same = self.check_crc(local, have, force=True)
            return ("skip", "same CRC and length") if same else ("replace", "CRCs differ")
        if mgmt == 3:
            return "append", "append to the local file"
        if mgmt == 4:
            return "replace", "replace the local file"
        if mgmt == 5:
            return ("replace", "source newer") if newer else ("skip", "not newer")
        if mgmt == 6:
            diff = size != have or mtime is None or abs(mtime - lmt) > 2
            return ("replace", "date or length differ") if diff else ("skip", "same date and length")
        if mgmt == 7:
            return "skip", "the sender protects the local file"
        if mgmt == 8:
            return "rename", "a new name"
        return None, "unknown option %d: our own policy" % mgmt

    def check_crc(self, path, n, force=False):
        if not self.verify and not force:
            return True
        with open(path, "rb") as f:
            mine = _file_crc(f, n)
        for _ in range(3):
            self.send_hex(ZCRC, pos_hdr(n))
            h = self.get_header()
            if h[0] == ZCRC:
                return hdr_pos(h[1]) == mine
            if h[0] == ZFILE:      # the sender repeated ZFILE: take its subpacket, ask again
                self.read_subpacket(1024 + 64)
                continue
            if h[0] in (ZABORT, ZCAN, ZFIN):
                raise Cancelled("sender aborted")
        return False

    def zrpos(self, pos):
        if self.attn:
            self.port.write(self.attn)
        if self.prog.state == "transfer":
            self.prog.stats["zrpos"] += 1
        self.send_hex(ZRPOS, pos_hdr(pos))

    def recv_data(self, f, pos, res):
        self.prog.new_file(res.name, res.size, offset=pos)
        self.zrpos(pos)
        errors = 0
        stale_eof = 0
        while True:
            h = self.get_header()
            t = h[0]
            if t != ZEOF:
                stale_eof = 0
            if t == ZDATA:
                if self.prog.negotiated.get("check") != ("CRC-32" if self.rx_bin32 else "CRC-16"):
                    c = "CRC-32" if self.rx_bin32 else "CRC-16"
                    self.prog.set_negotiated(check=c, detection=c,
                                             recovery="retransmission from our ZRPOS")
                if hdr_pos(h[1]) != pos:
                    errors += 1
                    self.prog.error("ZDATA at %d, want %d" % (hdr_pos(h[1]), pos), "sync")
                    if errors > self.retries * 3:
                        raise ProtocolError("too many errors")
                    self.zrpos(pos)
                    continue
                while True:
                    data, end = self.read_subpacket(8192 + 64)
                    if data is None:
                        errors += 1
                        self.prog.error("subpacket: " + end, {"crc": "crc", "timeout": "timeouts"}.get(end, "other"))
                        if errors > self.retries * 3:
                            raise ProtocolError("too many errors")
                        self.zrpos(pos)
                        break
                    if len(data) > self.max_sub:
                        self.max_sub = len(data)
                        self.prog.set_negotiated(block_size=len(data))
                    if end in (ZCRCQ, ZCRCW) and not self.windowed:
                        self.windowed = True
                        self.prog.set_negotiated(streaming="sender asks ZACKs (%s)" % ("ZCRCQ" if end == ZCRCQ
                                                                                   else "ZCRCW"))
                    if data:
                        f.write(data)
                        pos += len(data)
                        res.bytes = pos - res.offset
                        self.prog.advance(pos)
                    if end == ZCRCW:
                        self.send_hex(ZACK, pos_hdr(pos))
                        break
                    if end == ZCRCQ:
                        self.send_hex(ZACK, pos_hdr(pos))
                    elif end == ZCRCE:
                        break
            elif t == ZEOF:
                if hdr_pos(h[1]) == pos:
                    self.rinit()
                    return pos
                # The first one may have crossed our ZRPOS on the line: ignored. The sender repeats
                # ZEOF only on its timeout: then our ZRPOS was lost.
                stale_eof += 1
                if stale_eof >= 2:
                    self.zrpos(pos)
            elif t == ZFILE:
                # the sender repeats ZFILE on its timeout: it did not get our ZRPOS
                self.read_subpacket(1024 + 64)
                self.zrpos(pos)
            elif t in ("timeout", "bad", ZNAK):
                errors += 1
                if t != "bad":
                    self.prog.error(t if t == "timeout" else "ZNAK", "timeouts" if t == "timeout" else "znak")
                if t == "timeout" and errors > self.retries:
                    raise ProtocolError("timeout in the data")
                if errors > self.retries * 3:
                    raise ProtocolError("too many errors")
                self.zrpos(pos)
            elif t == ZFIN:
                res.error = "sender ended the file early"
                self.send_hex(ZFIN, pos_hdr(0))
                self.eat_oo()
                raise _Done()
            elif t in (ZABORT, ZCAN):
                raise Cancelled("sender aborted")


class _Done(Exception):
    pass


def _cancel(port):
    try:
        port.ch.write(CANCEL_SEQ)
    except Exception:
        pass


def send(port, paths, protocol, prog, options):
    s = Sender(port, prog, options)
    try:
        return s.run(paths)
    except (Cancelled, ProtocolError) as e:
        _cancel(port)
        out = list(s.results)
        if out and not out[-1].ok and not out[-1].error:
            out[-1].error = str(e)
        for p in paths[len(out):]:
            out.append(Result(os.path.basename(p), p, 0, False, str(e) if len(out) == len(s.results)
                              else "not sent"))
        return out


def receive(port, dest_dir, protocol, prog, options):
    r = Receiver(port, dest_dir, prog, options)
    try:
        return r.run()
    except _Done:
        return r.results
    except (Cancelled, ProtocolError) as e:
        _cancel(port)
        out = list(r.results)
        if out and not out[-1].ok and not out[-1].error:
            out[-1].error = str(e)
        else:
            out.append(Result("", "", 0, False, str(e)))
        return out
