# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""SEAlink (Term95's "SEALINK"): the SEAlink protocol of System Enhancement Associates (Thom Henderson,
1986-1987), a sliding-window XMODEM. Written from SEA's SEALINK.DOC and the reference routines SEALINK.C
of the CLINK 1.20 developers' package (discmaster.textfiles.com, "Collection of Tools and Utilities"
comm/clink120.zip; the block 0 table
with "seconds since 1979", struct zeros, WINDOW 6, tries = -10, the NAK then ACK of EOT and an EOT with
blknum <= 1 as the end of the batch checked there line by line); credit for the protocol goes to
System Enhancement Associates, as its licence asks.

Wire (SEALINK.DOC, SEALINK.C):
- Data blocks as XMODEM: SOH, n, n XOR FFh, 128 bytes (^Z padded), CRC-16 (high byte first) or the
  8-bit sum. No 1K blocks.
- The receiver's answers carry the block number: ACK n ~n, NAK n ~n, 'C' n ~n ('C' instead of NAK asks
  for CRC). A sender that sees valid numbers slides with a window of 6 blocks (WINDOW 6); without them
  (a plain XMODEM receiver) the window is 1 and the answers count as XMODEM's.
- Block 0 carries the file: offset 0 length (4 bytes), 4 date and time (4 bytes, "seconds since 1979"
  in SEALINK.DOC), 8 the name (17, NUL-terminated), 25 the sending program (15), 40 the overdrive flag
  ("noacks"), 41 87 bytes of NUL. It is sent only after the receiver's first 'C' / NAK (outblk is reset
  to 0 there); a plain XMODEM receiver takes it as a repeat of the block before 1 and ACKs it.
- The end of a file is EOT, counted as block endblk = blocks + 1. The receiver NAKs the first EOT and
  ACKs (with endblk) the repeated one.
- A batch is file after file; the end of the batch is an EOT where block 0 would be (the sender's
  xmtfile(NULL): no header, an EOT after the receiver's 'C'). A receiver that gets an EOT before any
  data block returns "no more files".
- Overdrive (noacks = 1 in block 0): the receiver stops ACKing good data blocks (it still ACKs block 0,
  repeats and the EOT and NAKs bad blocks); off by default here (it is meant for half-duplex links).
- Receiver: 'C' first; after 10 unanswered tries the checksum (NAK); gives up after 10 more. Waits 3 s
  for the start of a block (timerset(30) in tenths), the sender 30 s for any answer; more than 10 NAKs
  in a row end the sender.

Assumptions (not settled by the two texts): the 4-byte fields are little-endian (the reference was built
with an x86 C compiler); the date is seconds since 1979-01-01 00:00 UTC (SEALINK.C hands the value to
platform routines without defining it). An empty file cannot be sent: with no data block the receiver
takes its EOT as the end of the batch (SEALINK.C's rcvfile), so our sender refuses it; our receiver,
when block 0 named a file, keeps it as an empty file.
"""
import os
import struct
import time

from .common import (Cancelled, ProtocolError, Result, crc16, dest_path, file_info, finish_file, name_codecs,
                     open_dest, open_source, should_convert)
from .xmodem import CAN, _cancel, _remote_cancel

SOH, EOT, ACK, NAK, SUB = 0x01, 0x04, 0x06, 0x15, 0x1A
CRC_C = 0x43
WINDOW = 6
EPOCH_1979 = 283996800          # 1979-01-01 00:00 UTC as Unix time
PROGRAM = b"retroterm"


def header_block(size, mtime, name, overdrive=False):
    """Block 0's 128 data bytes."""
    stamp = max(0, int(mtime or 0) - EPOCH_1979) if mtime else 0
    return (struct.pack("<II", size & 0xffffffff, stamp & 0xffffffff) + name[:16].ljust(17, b"\0") +
            PROGRAM[:14].ljust(15, b"\0") + bytes([1 if overdrive else 0]) + bytes(87))


def parse_header(data):
    """-> dict size, mtime (Unix), name (bytes), program (bytes), overdrive."""
    size, stamp = struct.unpack("<II", data[:8])
    return {"size": size, "mtime": stamp + EPOCH_1979 if stamp else None, "name": data[8:25].split(b"\0")[0],
            "program": data[25:40].split(b"\0")[0], "overdrive": bool(data[40])}


def block(n, data, crc):
    data = bytes(data).ljust(128, bytes([SUB]))
    head = bytes([SOH, n & 0xff, 0xff - (n & 0xff)])
    if crc:
        c = crc16(data)
        return head + data + bytes([c >> 8, c & 0xff])
    return head + data + bytes([sum(data) & 0xff])


def answer(kind, n):
    """ACK / NAK / 'C' with the block number and its complement (SEALINK.C sendack)."""
    return bytes([kind, n & 0xff, 0xff - (n & 0xff)])


class _Opts:
    def __init__(self, o):
        self.timeout = float(o.get("timeout", 30.0))           # sender: no answer for this long ends it
        self.block_timeout = float(o.get("start_interval", 3.0))  # receiver: wait for a block's start
        self.char_timeout = float(o.get("char_timeout", 1.0))  # receiver: between a block's bytes
        self.retries = int(o.get("retries", 10))
        self.exists = o.get("exists", "rename")
        self.overdrive = bool(o.get("overdrive", False))
        self.filename = o.get("filename", "sealink.bin")


# ------------------------------------------------------------------------------------------------- send

class Sender:
    def __init__(self, port, prog, options):
        self.port, self.prog, self.options = port, prog, options
        self.o = _Opts(options)
        self.decode, self.encode = name_codecs(options)
        self.crc = None              # undetermined until the first 'C' / NAK
        self.overdrive = self.o.overdrive
        self.ackseen = 0
        self.numbered_seen = False

    def answers(self, wait):
        """Read the receiver's answers: -> list of (kind, number or None)."""
        out = []
        c = self.port.getc(wait)
        while c >= 0:
            if c in (ACK, NAK, CRC_C):
                n = self.port.getc(0.5)
                m = self.port.getc(0.5) if n >= 0 else -1
                if n >= 0 and m >= 0 and m == 0xff - n:
                    out.append((c, n))
                else:
                    for x in (m, n):
                        if x >= 0:
                            self.port.unread(bytes([x]))
                    out.append((c, None))
            elif _remote_cancel(self.port, c, 0.5, self.prog):
                raise Cancelled("cancelled by the receiver")
            if not self.port.available():
                break
            c = self.port.getc(0)
        return out

    def transfer(self, f, size, mtime, name):
        """One file (f None: the end of the batch). -> bytes sent."""
        nblocks = (size + 127) // 128 if f is not None else 0
        endblk = nblocks + 1 if f is not None else 0
        hdr = header_block(size, mtime, self.encode(name), self.overdrive) if f is not None else None
        outblk, ackblk, slide, numnak = 1, -1, False, 0
        deadline = time.monotonic() + self.o.timeout
        sent_max = 0
        while ackblk < endblk:
            if time.monotonic() > deadline:
                raise ProtocolError("no answer from the receiver for %d s" % self.o.timeout)
            sent = False
            if outblk <= ackblk + (WINDOW if slide else 1) and self.crc is not None:
                if outblk < endblk:
                    if outblk > 0:
                        f.seek((outblk - 1) * 128)
                        data = f.read(128)
                        self.port.write(block(outblk, data, self.crc))
                        if outblk > sent_max:
                            sent_max = outblk
                        else:
                            self.prog.stats["resent"] = self.prog.stats.get("resent", 0) + 128
                    else:
                        self.port.write(block(0, hdr, self.crc))
                    if self.overdrive and slide:
                        ackblk = outblk
                elif outblk == endblk:
                    self.port.write(bytes([EOT]))
                outblk += 1
                sent = True
            for kind, n in self.answers(0 if sent else 0.5):
                deadline = time.monotonic() + self.o.timeout
                if self.crc is None and kind in (NAK, CRC_C):
                    self.crc = kind == CRC_C
                    self.prog.set_negotiated(start="'C' (CRC-16)" if self.crc else "NAK (checksum)",
                                             check="CRC-16" if self.crc else "8-bit checksum",
                                             detection="CRC-16" if self.crc else "8-bit checksum")
                if n is not None:
                    r = outblk - ((outblk - n) & 0xff)
                    if not (0 <= r <= outblk and r > outblk - 128):
                        continue
                    if not self.numbered_seen:
                        self.numbered_seen = True
                        self.prog.set_negotiated(streaming="window %d (numbered ACK/NAK)" % WINDOW,
                                                 recovery="go back to the NAKed block")
                    if kind == ACK:
                        ackblk = max(ackblk, r)
                        slide, numnak = True, 0
                        if self.overdrive:
                            self.ackseen += 1
                            if self.ackseen > 10:
                                self.overdrive = False
                                self.prog.quirk("receiver ACKs in overdrive: overdrive off")
                    else:
                        if 0 < r < endblk and sent_max:
                            self.prog.error("NAK of block %d" % r, "naks")
                        outblk = max(r, 0)
                        numnak += 1
                        slide = numnak < 4
                else:                      # a plain XMODEM answer
                    if kind == ACK:
                        ackblk += 1
                        slide, numnak = False, 0
                    else:
                        if sent_max:
                            self.prog.error("NAK", "naks")
                        outblk = ackblk + 1
                        numnak += 1
                        slide = False
                if numnak > self.o.retries:
                    raise ProtocolError("too many NAKs")
            if f is not None and ackblk >= 1:
                self.prog.advance(min(size, ackblk * 128))
        if f is not None and not self.numbered_seen:
            self.prog.quirk("receiver answers as XMODEM (no block numbers): window 1")
        return size

    def run(self, paths):
        results = self.results = getattr(self, "results", [])
        files = []
        total = 0
        for p in paths:
            sz = os.path.getsize(p)
            files.append(p)
            total += sz
        self.prog.batch(len(paths), total)
        self.prog.set_negotiated(block_size=128, overdrive=self.overdrive)
        self.prog.emit("wait")
        for path in files:
            name = os.path.basename(path)
            src, size, text = open_source(path, self.options)
            _, mtime, _ = file_info(path)
            res = Result(name, path, 0, False, size=size, mtime=mtime, text=text)
            results.append(res)
            if size == 0:
                src.close()
                res.error = "SEAlink cannot send an empty file (its receiver takes it as the end of the batch)"
                self.prog.quirk(res.error)
                continue
            self.prog.new_file(name, size)
            with src:
                res.bytes = self.transfer(src, size, mtime, name)
            res.ok = True
            self.prog.file_done()
        try:
            self.transfer(None, 0, 0, "")            # the end of the batch
        except ProtocolError:
            if not self.port.eof:
                raise
        return results


# ---------------------------------------------------------------------------------------------- receive

class Receiver:
    def __init__(self, port, dest, prog, options):
        self.port, self.dest, self.prog, self.options = port, dest, prog, options
        self.o = _Opts(options)
        self.decode, _ = name_codecs(options)
        self.crc = True
        self.results = []
        self.cur = None
        self.f = None               # the file being received (closed on a cancel too)

    def read_block(self, timeout):
        """-> ("eot",) | ("block", n, data) | ("bad", why) | ("timeout",)."""
        end = time.monotonic() + timeout
        while True:
            c = self.port.getc(max(0.0, end - time.monotonic()))
            if c < 0:
                return ("timeout",)
            if c == EOT:
                return ("eot",)
            if c == SOH:
                break
            if c == CAN and _remote_cancel(self.port, c, 0.5, self.prog):
                raise Cancelled("cancelled by the sender")
        ct = self.o.char_timeout * (40 if self.overdrive else 1)
        rest = self.port.read(2 + 128 + (2 if self.crc else 1), ct)
        if rest is None:
            return ("bad", "timeouts")
        n, cn, data = rest[0], rest[1], rest[2:130]
        if n != 0xff - cn:
            return ("bad", "sync")
        if self.crc:
            if crc16(data) != (rest[130] << 8 | rest[131]):
                return ("bad", "crc")
        elif sum(data) & 0xff != rest[130]:
            return ("bad", "crc")
        return ("block", n, data)

    def nak(self, blknum):
        self.tries += 1
        if blknum > 1:
            self.toterr += 1
        if self.tries > self.o.retries:
            raise ProtocolError("too many errors")
        if self.tries == 0:
            self.crc = False
            self.prog.quirk("sender ignored 'C': fell back to NAK (checksum)")
        self.port.write(answer(CRC_C if self.crc else NAK, blknum))
        if self.overdrive and self.toterr > 20:
            self.overdrive = False
            self.prog.quirk("too many errors: overdrive off")

    def rcvfile(self):
        """One file -> Result, or None at the end of the batch."""
        blknum, self.tries, self.toterr = 0, -self.o.retries, 0
        self.overdrive = False
        hdr = None
        endblk, left = 0, None
        f = path = res = None
        got = 0
        self.nak(blknum)
        while True:
            r = self.read_block(self.o.block_timeout)
            kind = r[0]
            if kind == "eot":
                if endblk and endblk != blknum:
                    self.nak(blknum)
                    continue
                self.port.write(answer(CRC_C if self.crc else NAK, blknum))   # NAK the first EOT
                if self.port.getc(2.0) != EOT:
                    self.nak(blknum)
                    continue
                self.port.write(answer(ACK, blknum))
                if blknum > 1 or (hdr is not None and hdr["name"]):
                    if f is None:
                        f, path, res = self.open(hdr)
                    if f is not None:
                        f.close()
                    if res is not None:
                        res.bytes, res.ok = got, path is not None
                        if path:
                            finish_file(res, self.options, hdr["mtime"] if hdr else None)
                        self.prog.file_done(bool(path))
                    return res
                return None
            if kind in ("timeout", "bad"):
                self.prog.error({"timeout": "timeout", "crc": "CRC/checksum error", "sync": "bad block number",
                                 "timeouts": "short block"}[r[1] if kind == "bad" else "timeout"],
                                r[1] if kind == "bad" else "timeouts")
                self.nak(blknum)
                continue
            n, data = r[1], r[2]
            if n == 0 and blknum <= 1:
                hdr = parse_header(data)
                self.port.write(answer(ACK, 0))
                self.overdrive = hdr["overdrive"]
                if hdr["size"]:
                    left = hdr["size"]
                    endblk = (left + 127) // 128 + 1
                name = self.decode(hdr["name"]) if hdr["name"] else self.o.filename
                ann = {"size": hdr["size"], "mtime": hdr["mtime"], "program": hdr["program"].decode("latin-1"),
                       "overdrive": hdr["overdrive"]}
                self.prog.new_file(name, hdr["size"])
                self.prog.announce(**ann)
                self.prog.set_peer(header="SEAlink block 0: %s, %d bytes, from %s%s" % (
                    name, hdr["size"], ann["program"] or "?", ", overdrive" if hdr["overdrive"] else ""))
                if f is None:
                    f, path, res = self.open(hdr)
                blknum = 1
                continue
            if n == blknum & 0xff:
                if not self.overdrive:
                    self.port.write(answer(ACK, n))
                if f is None:
                    f, path, res = self.open(hdr)
                if left is not None:
                    data = data[:left]
                    left -= len(data)
                if path is not None:
                    f.write(data)
                got += len(data)
                self.prog.advance(got)
                self.tries = 0
                blknum += 1
                continue
            c = blknum & 0xff
            if n < c or n > c + 100:
                self.port.write(answer(ACK, n))            # a repeat: our ACK was lost
            # a block ahead of ours: ignored (SEALINK.C), the sender goes back on our next NAK

    def open(self, hdr):
        name = self.decode(hdr["name"]) if hdr and hdr["name"] else self.o.filename
        text = should_convert(self.options, False)
        res = Result(name, "", 0, False, size=hdr["size"] if hdr else None, mtime=hdr["mtime"] if hdr else None,
                     text=text, announced=dict(size=hdr["size"], mtime=hdr["mtime"]) if hdr else {})
        self.results.append(res)
        self.cur = res
        path = dest_path(self.dest, name, self.o.exists, "sealink.bin")
        if path is None:
            res.error = "file exists (skipped)"
            self.f = open(os.devnull, "wb")
            return self.f, None, res
        res.path = path
        self.f = open_dest(path, "wb", text, self.options)
        return self.f, path, res

    def run(self):
        self.prog.emit("wait")
        self.prog.set_negotiated(block_size=128, check="CRC-16", start="'C' (CRC-16)")
        while True:
            res = self.rcvfile()
            if res is None:
                return [r for r in self.results]
            self.cur = None


def send(port, paths, protocol, prog, options):
    s = Sender(port, prog, options)
    s.results = []
    try:
        return s.run(paths)
    except (Cancelled, ProtocolError) as e:
        _cancel(port)
        out = list(s.results)
        if out and not out[-1].ok and not out[-1].error:
            out[-1].error = str(e)
        for p in paths[len(out):]:
            out.append(Result(os.path.basename(p), p, 0, False, str(e) if len(out) == len(s.results) else "not sent"))
        return out


def receive(port, dest_dir, protocol, prog, options):
    r = Receiver(port, dest_dir, prog, options)
    try:
        return r.run()
    except (Cancelled, ProtocolError) as e:
        _cancel(port)
        if r.f is not None:
            r.f.close()             # written out before its size is taken
            r.f = None
        out = list(r.results)
        if r.cur is not None:
            r.cur.ok = False
            r.cur.error = str(e)
            if r.cur.path and os.path.exists(r.cur.path):
                r.cur.bytes = os.path.getsize(r.cur.path)
        else:
            out.append(Result("", "", 0, False, str(e)))
        return out
