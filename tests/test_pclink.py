# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""pclink (Sharp Zaurus PC Link) without a Zaurus: our packets byte for byte against frames seen on a
ZR-5800, and the whole session against a simulated Zaurus on a socket pair, written from the protocol
description (docs/protocols/zaurus-pclink.md): link-up with a busy (CAN) answer, dir, get, put with the result
check, delete, status, the lock and the password, a missing file, bad sums both ways, cancel both ways, the
size probe and its stop in three device behaviours, the CLI and linkback's adapter; the database files (zdb)
on synthetic files laid out by the format description, PC Files (ZRDA SEND), Databases as CSV, the zaurus
character set, and (only where ZAURUS_FILES names a folder of them) a parse of a ZR-5800's own files."""
import contextlib
import csv
import glob
import io
import os
import select
import shutil
import socket
import tempfile
import threading
import time
import unittest

from pclink import zdb
from pclink.client import (Client, Locked, NotFound, Status, ZaurusError, explain, le24, le24_text,
                           parse_header, text)
from pclink.link import (ACK, CAN, ENQ, LAST, NAK, SYN, WAKE, Aborted, Link, LinkError, Timing, blocks,
                         control_packet, data_packet, sum16)
from tests.test_core import CoreCase, until

SCRATCH = os.path.join(tempfile.gettempdir(), "linkback-tests", "pclink")
SYS = "S1:\\System files\\"
REAL_FILES = os.environ.get("ZAURUS_FILES", "")    # a folder of a ZR-5800's own files: read only, never copied
FAST = dict(enq=0.15, linkup=3.0, ack=0.5, recv=1.0, short=0.5, error=1.0, quiet=0.5, abort_cap=10.0,
            quiet_after=0.3, wake_reply=0.05)


def scratch(prefix):
    os.makedirs(SCRATCH, exist_ok=True)
    return tempfile.mkdtemp(prefix=prefix, dir=SCRATCH)


class SocketPort:
    """pclink's port interface over one end of a socket pair."""

    def __init__(self, sock):
        self.s = sock
        self.lines, self.parity, self.written = [], [], bytearray()

    def read(self, timeout):
        try:
            if not select.select([self.s], [], [], max(0.0, timeout))[0]:
                return b""
            return self.s.recv(4096)
        except OSError:
            return b""

    def write(self, data):
        self.written += data
        self.s.sendall(data)

    def purge_rx(self):
        while select.select([self.s], [], [], 0)[0]:
            if not self.s.recv(4096):
                break

    def purge_tx(self):
        pass

    def set_parity(self, odd):
        self.parity.append(odd)

    def set_lines(self, dtr=None, rts=None):
        self.lines.append((dtr, rts))

    def close(self):
        try:
            self.s.close()
        except OSError:
            pass


class Gone(Exception):
    pass


class SimZaurus(threading.Thread):
    """The Zaurus side, from the protocol description. Its own byte parsing (not pclink's), the preambles
    the device uses (00 02 00 00 00 before its ENQ and SYN, five zeros before the rest), the replies as a
    ZR-5800 sends them ("OK" NUL 1A, "NG XPROT 00" NUL 1A).

    Knobs: busy (CAN answers to the next ENQs), corrupt ({(word, block index)} sent once with a bad sum),
    nak_ours (our good packets NAKed once each), nak_mode (after a NAK of a block it sends: "retry" up to 4
    tries then drop the stream, "stop" drop it at once, "enq" drop it and then send a few more ENQs),
    locked_probe (a locked Zaurus answers FILE RECEIVE with "silent" nothing or "cancel" a one-byte 18),
    put_result (the ZRSYST ERROR reply after FILE SEND)."""

    def __init__(self, sock, files=None, card=None, password=None, used=0x020053, total=0x1A96DB):
        super().__init__(daemon=True)
        self.s = sock
        self.buf = bytearray()
        self.files = {"S1:": dict(files or {}), "S2:": dict(card) if card is not None else None}
        self.password, self.unlocked = password, password is None
        self.used, self.total = used, total
        self.busy = 0
        self.corrupt = set()
        self.nak_ours = 0
        self.nak_mode = "retry"
        self.locked_probe = "silent"
        self.put_result = None
        self.last = "NG XPROT 00"
        self.commands, self.naks_got, self.drops = [], 0, 0
        self.idx_streams = []
        self.enq_wait, self.ack_wait, self.recv_wait, self.linkup = 0.15, 0.4, 0.4, 3.0

    # ---- bytes
    def _fill(self, deadline):
        left = deadline - time.monotonic()
        try:
            if left <= 0 or not select.select([self.s], [], [], left)[0]:
                return False
            d = self.s.recv(4096)
        except (ValueError, OSError):           # the test closed the socket under us
            raise Gone() from None
        if not d:
            raise Gone()
        self.buf += d
        return True

    def _byte(self, dl):
        while not self.buf:
            if not self._fill(dl):
                raise TimeoutError
        c = self.buf[0]
        del self.buf[0]
        return c

    def _head(self, dl):
        while True:
            if self._byte(dl) == 0x96:
                t = self._byte(dl)
                if t in (0x81, 0x82):
                    return t

    def wait_ctl(self, timeout, want=None):
        dl = time.monotonic() + timeout
        while True:
            if self._head(dl) == 0x82:
                c = self._byte(dl)
                if want is None or c == want:
                    return c

    def read_packet(self, dl):
        try:
            while self._head(dl) != 0x81:
                self._byte(dl)
            h = bytes(self._byte(dl) for _ in range(8))
            n = h[6] | h[7] << 8
            p = bytes(self._byte(dl) for _ in range(n))
            s = self._byte(dl) | self._byte(dl) << 8
        except TimeoutError:
            return None
        return (h[1] | h[2] << 8, p) if s == sum(p) & 0xFFFF and h[0] == 0x10 else None

    def ctl(self, code):
        pre = b"\x00\x02\x00\x00\x00" if code in (ENQ, SYN) else b"\x00" * 5
        self.s.sendall(pre + bytes((0x96, 0x82, code)))

    # ---- receiving from the PC
    def receive(self, idle):
        tries = 0
        while tries < 4:
            try:
                self.wait_ctl(3600 if idle else self.recv_wait, ENQ)
            except TimeoutError:
                tries += 1
                self.ctl(NAK)
                continue
            if self.busy:
                self.busy -= 1
                self.ctl(CAN)
                continue
            self.ctl(SYN)
            r = self.read_packet(time.monotonic() + self.recv_wait)
            if r is not None and self.nak_ours:
                self.nak_ours -= 1
                r = None
            if r is not None:
                self.ctl(ACK)
                return r
            tries += 1
            self.ctl(NAK)
        return None

    # ---- sending to the PC
    def link_up(self):
        end = time.monotonic() + self.linkup
        while time.monotonic() < end:
            self.ctl(ENQ)
            try:
                self.wait_ctl(self.enq_wait, SYN)
                return True
            except TimeoutError:
                pass
        return False

    def send_block(self, blk, payload, corrupt=False):
        for t in range(4):
            if not self.link_up():
                return False
            s = sum(payload) & 0xFFFF
            if corrupt and t == 0:
                s ^= 0x5A5A
            n = len(payload)
            self.s.sendall(b"\x00" * 5 + bytes((0x96, 0x81, 0x10, blk & 0xFF, blk >> 8, 1, 0x40, 0xFE, n & 0xFF,
                                                n >> 8)) + payload + bytes((s & 0xFF, s >> 8)))
            end = time.monotonic() + self.ack_wait
            c = None
            while c not in (ACK, NAK):
                try:
                    c = self.wait_ctl(max(0.0, end - time.monotonic()))
                except TimeoutError:
                    break
            if c == ACK:
                return True
            if c == NAK:
                self.naks_got += 1
                if self.nak_mode != "retry":
                    return False
        return False

    def reply(self, data, word=""):
        n = max(1, (len(data) + 511) // 512)
        for i in range(n):
            blk = LAST if i == n - 1 else i + 1
            corrupt = (word, i) in self.corrupt
            self.corrupt.discard((word, i))
            if not self.send_block(blk, data[i * 512:(i + 1) * 512], corrupt):
                self.drops += 1
                if self.nak_mode == "enq":
                    for _ in range(3):          # a few more ENQs, nothing after the SYN
                        self.ctl(ENQ)
                        try:
                            self.wait_ctl(0.3, SYN)
                            self.wait_ctl(1.0, NAK)
                        except TimeoutError:
                            pass
                return False
        return True

    # ---- the commands
    def run(self):
        try:
            while True:
                r = self.receive(idle=True)
                if r is None:
                    continue
                cmd = r[1].split(b"\x00", 1)[0].decode("cp437")       # the names as DIR gives them
                self.commands.append(cmd)
                self.handle(cmd)
        except (Gone, OSError):
            pass

    def status_text(self, drive):
        if drive == "S2:" and self.files["S2:"] is None:
            return "08\r\n000000\r\n000000\r\n00\r\n"
        flags = 0x08 | (1 if self.password else 0)
        return "%02X\r\n%s\r\n%s\r\n00\r\n" % (flags, le24_text(self.used), le24_text(self.total))

    def handle(self, cmd):
        w = cmd.split(" ")
        if w[0] == "FILE":
            verb, arg = w[1], cmd.split(" ", 3)[3] if len(w) > 3 else ""
            drive, name = arg[:3], arg[3:]
            files = self.files.get(drive)
            if not self.unlocked:
                self.last = "NG XPROT A6"
                if not (verb == "RECEIVE" and self.locked_probe == "silent"):
                    self.reply(b"\x18")
                return
            if verb == "DIR":
                if files is None:
                    self.reply(b"NG FC 0A\x00\x1a")
                else:
                    self.reply(b"\x00".join(n.encode("cp437") for n in files) + b"\x00", "DIR")
            elif verb == "RECEIVE":
                if files is None or name not in files:
                    self.reply(b"\x18")
                else:
                    data = files[name]
                    self.reply(name.encode("cp437") + b" " + le24_text(len(data)).encode() + data + b"\x1a",
                               "RECEIVE")
            elif verb == "SEND":
                buf = bytearray()
                while True:
                    r = self.receive(idle=False)
                    if r is None:
                        self.last = "NG XPROT A3"
                        return
                    buf += r[1]
                    if r[0] == LAST:
                        break
                size = le24(bytes(buf[:6]))
                if self.put_result:
                    self.last = self.put_result
                elif len(buf) < 6 + size:           # the stream ended short: a ZR-5800 says 44 (seen)
                    self.last = "NG XPROT 44"
                elif buf[6 + size:7 + size] != b"\x1a":
                    self.last = "NG XPROT B8"
                else:
                    files[name] = bytes(buf[6:6 + size])
                    self.last = "NG XPROT 00"
            elif verb == "DELETE":
                if files is not None and name in files:
                    del files[name]
                    self.reply(b"OK\x00\x1a")
                else:
                    self.reply(b"NG FC 02\x00\x1a")
        elif cmd == "ZRDA SEND":
            buf = bytearray()
            while True:
                r = self.receive(idle=False)
                if r is None:
                    self.last = "NG XPROT A3"
                    return
                buf += r[1]
                if r[0] == LAST:
                    break
            self.idx_streams.append(bytes(buf))
            self.last = self.pc_record(bytes(buf))
        elif cmd == "ZRSYST ERROR":
            self.reply(self.last.encode() + b"\x00\x1a")
        elif cmd.startswith("ZRSYST RECEIVE STATUS "):
            self.reply(self.status_text(cmd[-3:]).encode() + b"\x1a")
        elif cmd.startswith("ZRSYST SEND PASSWORD "):
            if cmd[len("ZRSYST SEND PASSWORD "):] == self.password:
                self.unlocked = True
                self.reply(b"OK\x00\x1a")
            else:
                self.reply(b"NG PASSWORD\x00\x1a")
        elif cmd == "ZRSYST QUIT":
            self.reply(b"OK\x00\x1a")
        else:
            self.reply(b"NG XPROT B7\x00\x1a")

    def pc_record(self, stream):
        """A PC-FILES IDX stream (I, F, T, one D line, 1A) -> a new record in MAILFILE.BOX; the result."""
        if not stream.endswith(b"\x1a"):
            return "NG XPROT B8"
        rows = list(csv.reader(io.StringIO(stream[:-1].decode("latin-1"))))
        if [r[0] for r in rows] != ["I", "F", "T", "D"] or len(rows[3]) != len(rows[0]):
            return "NG XPROT C1"
        v = dict(zip(rows[0][1:], rows[3][1:]))
        if v.get("HIST") not in ("0", "1", "2", "3"):
            return "NG XPROT C9"
        drive, name = rows[1][1][:3], rows[1][1][3:]
        files = self.files[drive]
        recs = [(r.id, r.values) for r in zdb.parse_box(files[name]).records] if name in files else []
        rid = max((r[0] for r in recs), default=0) + 1
        t = v["FLTM"]
        recs.append(pc_record(rid, v["FLDT"].encode("latin-1"), zdb.dec34(v["LDDB"]),
                              (int(t[:4]), int(t[4:6]), int(t[6:8]))))
        files[name] = mailfile(recs)
        return "NG XPROT 00"


def pair(test, **kw):
    a, b = socket.socketpair()
    sim = SimZaurus(b, **kw)
    sim.start()

    def stop():
        for s in (a, b):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            s.close()
        sim.join(5)
    test.addCleanup(stop)
    return SocketPort(a), sim


FILES = {"MEMO.TXT": b"Hello, Zaurus\r\n", "BIG.DAT": bytes(range(256)) * 12, "MID.DAT": os.urandom(1000),
         "SYSTEM.INF": b"\xff\x00\x17\x00" + bytes(32)}

# ---- a .BOX writer by the format description (docs, section 11), for synthetic files (no device data)
EMPTY_INDEX = bytes.fromhex("06 00 01 00 01 00 00 ff ff 0f")       # a .BOX without records ends with it
INDEX_SIZE = 768                                                    # the record index, padded with zeros


def length_prefix(n):
    return bytes((n,)) if n < 0x80 else bytes((0x80 | n >> 8, n & 0xFF))


def build_box(app_id, fields, records):
    """fields: [(code, type, title bytes)]; records: [(id, [value bytes])]. The record index after the records:
    one 3-byte offset per block of 2^k ids (the first record of the block, 1 for none)."""
    table = b"".join((len(t) + 5).to_bytes(2, "little") + bytes((ty,)) + c.encode("latin-1") + t
                     for c, ty, t in fields)
    table_end = 0x16 + len(table)
    hdr = bytearray(b"\xff\x00\x10\x03" + (table_end - 4).to_bytes(3, "little") + b"\x11\x00\x00" + bytes(9)
                    + app_id.to_bytes(2, "little") + bytes((len(fields),)))
    if not records:
        hdr[0x0A:0x0D] = hdr[4:7]
        return bytes(hdr) + table + EMPTY_INDEX + bytes(INDEX_SIZE)
    body, offsets = bytearray(), {}
    for rid, values in sorted(records):
        offsets[rid] = len(body)
        rec = b"\x01" + bytes((len(values),)) + b"".join(length_prefix(len(v)) + v for v in values)
        body += rid.to_bytes(2, "little") + len(rec).to_bytes(2, "little") + rec
    body += b"\x00\x00"
    k = 0
    while (max(offsets) >> k) + 1 > 256:
        k += 1
    n = (max(offsets) >> k) + 1
    idx = bytearray((3 * n + 6).to_bytes(2, "little") + k.to_bytes(2, "little") + b"\x01\x00\x00")
    for blk in range(n):
        first = [offsets[i] for i in sorted(offsets) if i >> k == blk]
        idx += (first[0] if first else 1).to_bytes(3, "little")
    idx += b"\xff\xff\x0f" + bytes(max(0, INDEX_SIZE - len(idx) - 3))
    hdr[0x0A:0x0D] = (table_end + len(body) - 4).to_bytes(3, "little")
    return bytes(hdr) + table + bytes(body) + bytes(idx)


def date_bytes(year=None, month=None, day=None, hour=None, minute=0):
    """5 date bytes: year bits 28..35 (FF none), month 24..27 (13 none), day 19..23, hour 14..18 (1F none),
    minute 8..13."""
    v = (0xFF if year is None else year - 1900) << 28 | (13 if month is None else month) << 24 \
        | (day or 0) << 19 | (0x1F if hour is None else hour) << 14 | (minute or 0) << 8
    return v.to_bytes(5, "little")


PC_SCHEMA = [("ATTR", 0x06, b"ATTRIBUTE"), ("PCID", 0x08, b"PCID"), ("FLAT", 0x06, b"DATA-ATTR"),
             ("LDST", 0x0A, b"LINK-START"), ("LDNX", 0x0A, b"NEXT-CARD-ID"), ("FLTM", 0x04, b"ATTACH-DATE"),
             ("FLTP", 0x01, b"ATTACH-TYPE"), ("FLDT", 0x01, b"ATTACH-TITLE"), ("FLDD", 0x01, b"DESCRIPTION"),
             ("LDOF", 0x0A, b"OPEN-FLAG"), ("LDSZ", 0x09, b"ATTACH-SIZE"), ("LDDB", 0x09, b"ATTACH-DATA")]


def pc_record(rid, title, data, date=(2026, 12, 7), nxt=0, size=None):
    """A PC-FILES record as a ZR-5800 keeps one sent by ZRDA SEND (LDST 1: its meaning is unknown)."""
    return (rid, [b"\x00", b"", b"\x01", b"\x01\x00", nxt.to_bytes(2, "little") if nxt else b"",
                  date_bytes(*date), b"BINARY", title, title, b"",
                  (len(data) if size is None else size).to_bytes(4, "little"), data])


def mailfile(records):
    return build_box(0x34, PC_SCHEMA, records)


TEL_SCHEMA = [("ATTR", 0x06, b"ATTRIBUTE"), ("PCID", 0x08, b"PCID"), ("NAME", 0x01, b"NAME"),
              ("TEL1", 0x01, b"TEL"), ("MEM1", 0x01, b"MEMO")]
SCHED_SCHEMA = [("ATTR", 0x06, b"ATTRIBUTE"), ("PCID", 0x08, b"PCID"), ("TIM1", 0x04, b"START"),
                ("TIM2", 0x04, b"END"), ("ALRM", 0x04, b"ALARM"), ("MEM1", 0x01, b"DESCRIPTION")]
ANN_SCHEMA = [("ATTR", 0x06, b"ATTRIBUTE"), ("PCID", 0x08, b"PCID"), ("ANN1", 0x04, b"DATE"),
              ("MEM1", 0x01, b"MEMO")]
BIG_NOTE = bytes(range(0x20, 0x7F)) * 3         # 285 bytes: a two-byte length prefix
ANN_CSV = b"ATTRIBUTE,PCID,DATE,MEMO\r\n"
DBFILES = {
    "MAILFILE.BOX": mailfile([pc_record(1, b"HELLO.BIN", b"\x00\x01\x02hello"),
                              pc_record(2, b"ZMON.BIN", bytes(range(256)) * 2, (2026, 12, 8))]),
    "TEL1.BOX": build_box(0x06, TEL_SCHEMA, [
        (1, [b"\x00", b"", b"Caf\x82 Test", b"555-0100", b"line 1\x1fline 2"]),
        (2, [b"\x80", b"\x01\x00", b"Second, \"quoted\"", b"", BIG_NOTE]),
        (0xFF01, [b"\x00", b"", b"hidden", b"", b""])]),
    "SCHEDULE.BOX": build_box(0x01, SCHED_SCHEMA, [
        (3, [b"\x00", b"", date_bytes(2026, 12, 24, 9, 30), date_bytes(2026, 12, 24, 10, 0),
             date_bytes(2026, 12, 24), b"Meeting"])]),
    "ANN1.BOX": build_box(0x02, ANN_SCHEMA, []),
    "CALENDAR.BOX": build_box(0x01, [("ATTR", 0x06, b"ATTRIBUTE")], []),
}


class Zdb(unittest.TestCase):
    """The database files (pclink.zdb) on synthetic files laid out by the format description."""

    def test_empty_box(self):
        raw = DBFILES["ANN1.BOX"]
        end = 0x16 + sum(7 + len(t) for _, _, t in ANN_SCHEMA)
        self.assertEqual(raw[:4], b"\xff\x00\x10\x03")
        self.assertEqual(raw[4:7], (end - 4).to_bytes(3, "little"))
        self.assertEqual(raw[7:10], b"\x11\x00\x00")
        self.assertEqual(raw[0x0A:0x0D], raw[4:7])                 # equal: no records
        self.assertEqual(raw[0x13:0x16], b"\x02\x00\x04")
        self.assertEqual(raw[0x16:0x16 + 16], b"\x0e\x00\x06ATTRATTRIBUTE")
        self.assertEqual(raw[end:], bytes.fromhex("06 00 01 00 01 00 00 ff ff 0f") + bytes(768))
        box = zdb.parse_box(raw)
        self.assertEqual((box.app_id, [f.code for f in box.fields], [f.type for f in box.fields], box.records),
                         (2, ["ATTR", "PCID", "ANN1", "MEM1"], [6, 8, 4, 1], []))
        self.assertEqual(zdb.parse_box(raw[:end]).records, [])     # a file that ends at its field table

    def test_records(self):
        raw = DBFILES["TEL1.BOX"]
        box = zdb.parse_box(raw)
        self.assertEqual([r.id for r in box.records], [1, 2])     # an id from FF00 up is no record
        self.assertEqual(box.record(1).get("NAME"), b"Caf\x82 Test")
        self.assertEqual(box.record(2).get("MEM1"), BIG_NOTE)
        self.assertEqual(box.record(2).get("PCID"), b"\x01\x00")
        self.assertEqual(box.end, box.index_at)                   # the records end where the header says
        self.assertIn(b"\x81\x1d" + BIG_NOTE, raw)                 # 285 bytes: 15-bit big-endian length
        self.assertIn(b"\x08555-0100", raw)
        # fewer values than fields: the rest are empty
        short = build_box(6, TEL_SCHEMA, [(1, [b"\x00", b"", b"X"])])
        self.assertEqual(zdb.parse_box(short).record(1).values, [b"\x00", b"", b"X", b"", b""])

    def test_bad_files(self):
        raw = DBFILES["TEL1.BOX"]
        start = zdb.parse_box(raw).table_end
        with self.assertRaisesRegex(zdb.ZdbError, "not a Zaurus .BOX"):
            zdb.parse_box(b"\xff\x00\x10\x02" + raw[4:])
        with self.assertRaisesRegex(zdb.ZdbError, "field table ends"):
            zdb.parse_box(raw[:4] + b"\x00\x00\x00" + raw[7:])
        cut = raw[:start + 20]
        with self.assertRaisesRegex(zdb.ZdbError, "record 1 cut short"):
            zdb.parse_box(cut)
        box = zdb.parse_box(cut, partial=True)
        self.assertEqual((box.records, box.truncated), ([], "record 1 cut short (16 of 38 bytes)"))
        box = zdb.parse_box(raw[:raw.index(BIG_NOTE) + 10], partial=True)
        self.assertEqual([r.id for r in box.records], [1])
        for at, byte, why in ((4, 0x02, "no 01 mark"), (9, 0x30, "field 3 past"), (5, 0x21, "33 fields")):
            bad = bytearray(raw)
            bad[start + at] = byte
            with self.assertRaisesRegex(zdb.ZdbError, why):
                zdb.parse_box(bytes(bad))
        bad = bytearray(raw)
        bad[start + 5] = 0x04                                      # 4 fields: bytes left over
        with self.assertRaisesRegex(zdb.ZdbError, "the length is 38, the fields take 24"):
            zdb.parse_box(bytes(bad))

    def test_dates(self):
        v = (2026 - 1900) << 28 | 12 << 24 | 24 << 19 | 9 << 14 | 30 << 8 | 0xA5      # byte 0 is not read
        self.assertEqual(zdb.date_parts(v.to_bytes(5, "little")), (2026, 12, 24, 9, 30))
        self.assertEqual(zdb.date_parts(date_bytes(2026, 12, 24)), (2026, 12, 24, None, None))
        self.assertEqual(zdb.date_parts(date_bytes(None, 5, None)), (None, 5, None, None, None))
        self.assertEqual(zdb.iso_date((2026, 12, 24, 9, 30)), "2026-12-24T09:30")
        self.assertEqual(zdb.iso_date((2026, 12, 24, None, None)), "2026-12-24")
        self.assertEqual(zdb.iso_date((None, 12, 24, None, None)), "--12-24")
        self.assertEqual(zdb.iso_date((None, None, None, None, None)), "")
        self.assertIsNone(zdb.date_parts(b"\x00\x00"))
        f = zdb.Field
        dec = lambda b: b.decode("latin-1")
        self.assertEqual(zdb.value_text(f("ANN1", 4, b""), date_bytes(None, 3, 15), dec), "--03-15")
        self.assertEqual(zdb.value_text(f("ANN2", 7, b""), bytes((0x25, 0x0B)), dec), "11/2/5")
        self.assertEqual(zdb.value_text(f("MNTH", 4, b""), date_bytes(2026, 1, 1), dec),
                         date_bytes(2026, 1, 1).hex().upper())              # a date code not described: hex
        self.assertEqual(zdb.value_text(f("PRIO", 0x0A, b""), b"\x02", dec), "02")
        self.assertEqual(zdb.value_text(f("MEM1", 1, b""), b"a\x1fb", dec), "a\nb")

    def test_csv(self):
        from llra.codepage import Codepage
        cp = Codepage("zaurus")
        rows = list(csv.reader(io.StringIO(zdb.to_csv(zdb.parse_box(DBFILES["TEL1.BOX"]), cp.decode),
                                           newline="")))
        self.assertEqual(rows, [["ATTRIBUTE", "PCID", "NAME", "TEL", "MEMO"],
                                ["00", "", "Café Test", "555-0100", "line 1\nline 2"],
                                ["80", "0100", 'Second, "quoted"', "", BIG_NOTE.decode("ascii")]])
        rows = list(csv.reader(io.StringIO(zdb.to_csv(zdb.parse_box(DBFILES["SCHEDULE.BOX"]), cp.decode))))
        self.assertEqual(rows[1], ["00", "", "2026-12-24T09:30", "2026-12-24T10:00", "2026-12-24", "Meeting"])
        self.assertEqual(zdb.app_name("tel1.box"), "Tel 1")
        self.assertEqual(zdb.app_name("CALENDAR.BOX"), "CALENDAR")

    def test_pc_files(self):
        box = zdb.parse_box(DBFILES["MAILFILE.BOX"])
        files = zdb.pc_files(box)
        self.assertEqual([(f.id, f.title, f.size, f.date) for f in files],
                         [(1, b"HELLO.BIN", 8, (2026, 12, 7, None, None)),
                          (2, b"ZMON.BIN", 512, (2026, 12, 8, None, None))])
        self.assertEqual(files[0].data, b"\x00\x01\x02hello")
        # a file over several records, linked by LDNX: one entry, the data joined
        a, b = b"A" * 4096, b"B" * 100
        chain = mailfile([pc_record(1, b"BIG.BIN", a, nxt=3, size=4196), pc_record(2, b"ONE.TXT", b"1"),
                          pc_record(3, b"", b, size=0)])
        files = zdb.pc_files(zdb.parse_box(chain))
        self.assertEqual([(f.title, f.data, f.ids) for f in files], [(b"BIG.BIN", a + b, [1, 3]),
                                                                     (b"ONE.TXT", b"1", [2])])
        self.assertEqual({f.error for f in files}, {None})
        # a bad entry gets its error; the others stay usable
        good = pc_record(9, b"GOOD.TXT", b"ok")
        for recs, why in (([pc_record(1, b"X", b"abc", size=4)], "record 1: 3 data bytes, LDSZ says 4"),
                          ([pc_record(1, b"X", b"a", nxt=5)], "record 1: LDNX points at record 5, which is not there"),
                          ([pc_record(1, b"X", b"a", nxt=2), pc_record(2, b"", b"b", nxt=1)],
                           "record 1: only reached in a loop of LDNX links"),
                          ([pc_record(1, b"X", b"a", nxt=2), pc_record(2, b"", b"b", nxt=3),
                            pc_record(3, b"", b"c", nxt=2)], "record 1: the LDNX chain loops")):
            files = zdb.pc_files(zdb.parse_box(mailfile(recs + [good])))
            self.assertEqual([(f.title, f.error) for f in files if f.title != b"GOOD.TXT"][0], (b"X", why))
            self.assertEqual([(f.data, f.error) for f in files if f.title == b"GOOD.TXT"], [(b"ok", None)])

    def test_pcfiles_idx(self):
        """The stream in the form a ZR-5800 accepted, byte for byte."""
        self.assertEqual(zdb.pcfiles_idx(b"HELLO.BIN", b"\x00\x01\x02hello", "20261207"),
                         b'"I","SCRT","HIST","PCID","FLAT","FLTM","FLTP","FLDT","FLDD","LDSZ","LDDB"\r\n'
                         b'"F","S1:MAILFILE.BOX"\r\n'
                         b'"T","ATTRIBUTE","","PCID","DATA-ATTR","ATTACH-DATE","ATTACH-TYPE","ATTACH-TITLE",'
                         b'"DESCRIPTION","ATTACH-SIZE","ATTACH-DATA"\r\n'
                         b'"D"," ","0","","01","20261207      ","BINARY","HELLO.BIN","HELLO.BIN","08000000",'
                         b'"0120c;gPgjO"\r\n\x1a')
        self.assertIn(b'"A""B.TXT"', zdb.pcfiles_idx(b'A"B.TXT', b"", "20261207", "S2:"))
        for n in range(0, 9):
            data = os.urandom(n * 37 + n % 3)
            self.assertEqual(zdb.dec34(zdb.enc34(data)), data)

    def test_filer(self):
        schema = [("ATTR", 6, b"ATTRIBUTE"), ("PCID", 8, b"PCID"), ("FOLD", 1, b"FOLDER-NAME"),
                  ("FNAM", 1, b"FILE-NAME")] + [(c, 6, c.encode()) for c in zdb.FDX_FLAGS]
        rows = [(i + 1, [b"\x00", b"", b"", b"\x00" * 6] + [b""] * 14) for i in range(26)]
        rows[18] = (19, [b"\x00", b"", b"IN     \x00", b"INBOX1"] + [b"\x01"] * 14)
        box = zdb.parse_box(build_box(0x0B, schema, rows))
        r = zdb.filer_rows(box)
        self.assertEqual(len(r), 26)
        self.assertEqual(r[18][:4], (18, 19, b"IN     \x00", b"INBOX1"))
        self.assertEqual(r[18][4]["TEL1"], b"\x01")
        self.assertEqual(zdb.fdx_name(r[18][3], 18, "TEL1"), b"INBOX1\x92F.FDX")
        self.assertEqual(zdb.fdx_name(b"SERCH1", 24, "SCHEDULE"), b"SERCH1\x98A.FDX")
        self.assertEqual(zdb.fdx_name(r[0][3], 0, "OUTLINE"), b"FILER1\x80N.FDX")

    def test_zaurus_charset(self):
        from llra.codepage import Codepage
        cp = Codepage("zaurus")
        every = bytes(range(256))
        self.assertEqual(cp.encode(cp.decode(every)), every)
        self.assertEqual(cp.decode(b"\x82\x8e\x9a\xe1"), "éÄÜß")
        self.assertEqual(cp.encode("é€ß"), b"\x82\xc0\xe1")          # the table: Windows E9 80 DF
        self.assertEqual(cp.decode(b"SERCH1\x98A.FDX"), "SERCH1ÿA.FDX")


@unittest.skipUnless(REAL_FILES and os.path.isdir(REAL_FILES), "set ZAURUS_FILES to a folder of a ZR-5800's files")
class RealFiles(unittest.TestCase):
    """Every .BOX copied from a ZR-5800 parses; nothing of them is kept or printed here."""

    def test_parse(self):
        boxes = sorted(glob.glob(os.path.join(REAL_FILES, "*.BOX")))
        self.assertTrue(boxes)
        for p in boxes:
            with open(p, "rb") as f:
                raw = f.read()
            box = zdb.parse_box(raw)
            if box.index_at - 4 not in (0, box.table_end - 4):     # where the header gives the index, it is there
                self.assertEqual(box.end, box.index_at, p)
                self.assertEqual(len(raw), box.index_at + 778, p)
            zdb.to_csv(box, lambda b: b.decode("latin-1"))
            if os.path.basename(p).upper() == zdb.PCFILES:
                self.assertEqual({f.error for f in zdb.pc_files(box)} - {None}, set())


class Frames(unittest.TestCase):
    """Our packets against frames seen on a ZR-5800."""

    def test_control_frames(self):
        self.assertEqual(control_packet(ENQ), bytes.fromhex("00 00 00 00 00 96 82 05"))
        self.assertEqual(control_packet(SYN), bytes.fromhex("00 00 00 00 00 96 82 16"))
        self.assertEqual(control_packet(ACK), bytes.fromhex("00 00 00 00 00 96 82 06"))

    def test_command_frames(self):
        self.assertEqual(data_packet(LAST, b"FILE DIR 0200 S1:\x00"), bytes.fromhex(
            "00 00 00 00 00 96 81 10 ff ff 01 40 fe 12 00 46 49 4c 45 20 44 49 52 20 30 32 30 30 20 53 31 3a 00"
            " df 03"))
        self.assertEqual(data_packet(LAST, b"ZRSYST RECEIVE STATUS S1:\x00"), bytes.fromhex(
            "00 00 00 00 00 96 81 10 ff ff 01 40 fe 1a 00 5a 52 53 59 53 54 20 52 45 43 45 49 56 45 20 53 54 41"
            " 54 55 53 20 53 31 3a 00 04 07"))
        self.assertEqual(data_packet(LAST, b"ZRSYST ERROR\x00"), bytes.fromhex(
            "00 00 00 00 00 96 81 10 ff ff 01 40 fe 0d 00 5a 52 53 59 53 54 20 45 52 52 4f 52 00 a9 03"))
        self.assertEqual(data_packet(LAST, b"FILE RECEIVE 0200 S1:SYSTEM.INF\x00")[-2:], bytes.fromhex("f3 07"))
        self.assertEqual(data_packet(LAST, b"FILE SEND 0200 S1:HELLO.BIN\x00")[-2:], bytes.fromhex("a5 06"))

    def test_device_frames_parsed(self):
        """A device ENQ (its 00 02 00 00 00 preamble, split reads) and two reply packets."""
        a, b = socket.socketpair()
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        link = Link(SocketPort(a), Timing(**FAST))
        for part in ("00", "02 00 00", "00", "96 82 05"):
            b.sendall(bytes.fromhex(part))
        self.assertEqual(link.wait_ctl(1.0), ENQ)
        b.sendall(bytes.fromhex("00 00 00 00 00 96 81 10 ff ff 01 40 fe 19 00 30 38 0d 0a 42 34 45 36 30 39 0d 0a"
                                " 38 42 33 36 31 41 0d 0a 30 30 0d 0a 1a ed 03"))
        blk, p = link.read_packet(time.monotonic() + 1)
        self.assertEqual(blk, LAST)
        st = Status(text(p))
        self.assertEqual((st.flags, st.field1, st.field2, st.tail), (8, 0x09E6B4, 0x1A368B, 0))
        self.assertEqual(st.free, 0x1A368B - 0x09E6B4)
        self.assertFalse(st.locked)
        b.sendall(bytes.fromhex("00 00 00 00 00 96 81 10 ff ff 01 40 fe 0d 00 4e 47 20 58 50 52 4f 54 20 30 30 00"
                                " 1a ec 02"))
        blk, p = link.read_packet(time.monotonic() + 1)
        self.assertEqual(text(p), "NG XPROT 00")
        b.sendall(bytes.fromhex("00 00 00 00 00 96 81 10 ff ff 01 40 fe 0d 00 4e 47 20 58 50 52 4f 54 20 30 30 00"
                                " 1a ec 03"))
        self.assertIsNone(link.read_packet(time.monotonic() + 0.3))      # a bad sum
        self.assertEqual(link.bad, 1)

    def test_numbers_and_strings(self):
        self.assertEqual(le24("530002"), 0x020053)
        self.assertEqual(le24_text(0x020053), "530002")
        self.assertEqual(le24_text(0xFC), "FC0000")
        self.assertEqual(parse_header(b"SYSTEM.INF 240000" + b"x" * 36), (36, b"x" * 36))
        self.assertEqual(sum16(b"NG XPROT 00\x00\x1a"), 0x02EC)
        self.assertEqual([(b, len(d)) for b, d in blocks(b"x" * 1100)], [(1, 512), (2, 512), (LAST, 76)])
        self.assertEqual([(b, len(d)) for b, d in blocks(b"x" * 1024)], [(1, 512), (LAST, 512)])
        self.assertEqual(list(blocks(b"")), [(LAST, b"")])
        self.assertEqual(explain("NG XPROT A6"), "the Zaurus is locked (password needed)")
        self.assertEqual(explain("NG FC 99"), "unknown file error")
        self.assertTrue(Status("08\r\n000000\r\n000000\r\n00\r\n").empty)
        self.assertTrue(Status("09 530002 DB961A 00").locked)


class Session(unittest.TestCase):
    def client(self, sim_kw=None, **kw):
        port, sim = pair(self, files=dict(FILES), **(sim_kw or {}))
        link = Link(port, Timing(**FAST))
        c = Client(link)
        for k, v in kw.items():
            setattr(sim, k, v)
        return c, sim, port

    def test_busy_dir_get_put_delete_status(self):
        c, sim, port = self.client(dict(card={"CARD.TXT": b"on the card"}))
        sim.busy = 2                    # CAN, CAN, then SYN
        self.assertEqual(c.open(), "NG XPROT 00")
        self.assertEqual(c.link.busy, 2)
        self.assertEqual(sim.commands[:2], ["FILE RECEIVE 0200 S1:SYSTEM.INF", "ZRSYST ERROR"])
        self.assertEqual(sorted(c.dir()), sorted(FILES))
        self.assertEqual(c.dir("S2:"), ["CARD.TXT"])
        for name, data in FILES.items():
            out, seen = io.BytesIO(), []
            self.assertEqual(c.get(name, out, progress=lambda d, t: seen.append((d, t))), len(data))
            self.assertEqual(out.getvalue(), data)
            self.assertEqual(seen[-1], (len(data), len(data)))
        new = os.urandom(1500)
        seen = []
        self.assertEqual(c.put("NEW.BIN", new, progress=lambda d, t: seen.append(d)), 1500)
        self.assertEqual(sim.files["S1:"]["NEW.BIN"], new)
        self.assertEqual(seen, [506, 1018, 1500])
        self.assertEqual(sim.commands[-2:], ["FILE SEND 0200 S1:NEW.BIN", "ZRSYST ERROR"])
        c.put("EMPTY.TXT", b"")
        self.assertEqual(sim.files["S1:"]["EMPTY.TXT"], b"")
        c.delete("NEW.BIN")
        self.assertNotIn("NEW.BIN", sim.files["S1:"])
        st = c.status()
        self.assertEqual((st.flags, st.free), (8, 0x1A96DB - 0x020053))
        self.assertTrue(c.card_present())
        c.close()
        self.assertEqual(sim.commands[-1], "ZRSYST QUIT")
        # the frames as they went out
        self.assertIn(data_packet(LAST, b"FILE DIR 0200 S1:\x00"), port.written)

    def test_no_card_not_found_and_refusals(self):
        c, sim, _ = self.client()
        c.open()
        self.assertFalse(c.card_present())
        with self.assertRaises(NotFound) as cm:
            c.get("NOPE.TXT", io.BytesIO())
        self.assertEqual(cm.exception.filename, "NOPE.TXT")
        with self.assertRaises(NotFound):
            c.size("NOPE.TXT")
        with self.assertRaises(NotFound):
            c.delete("NOPE.TXT")
        sim.put_result = "NG FC 0C"
        with self.assertRaises(ZaurusError) as cm:
            c.put("FULL.BIN", b"x" * 100)
        self.assertIn("memory full", str(cm.exception))
        self.assertEqual(cm.exception.reply, "NG FC 0C")
        self.assertEqual(c.dir(), list(FILES))      # the link still in step

    def test_bad_sums_both_ways(self):
        c, sim, _ = self.client()
        c.open()
        sim.corrupt = {("RECEIVE", 1)}  # the second block of the next file, once
        out = io.BytesIO()
        c.get("BIG.DAT", out)
        self.assertEqual(out.getvalue(), FILES["BIG.DAT"])
        self.assertEqual((c.link.bad, sim.naks_got), (1, 1))
        sim.nak_ours = 1                # our command is NAKed once: sent again at once
        t0 = time.monotonic()
        self.assertEqual(sorted(c.dir()), sorted(FILES))
        self.assertLess(time.monotonic() - t0, FAST["ack"] * 2)

    def test_lock_and_password(self):
        for probe in ("silent", "cancel"):
            with self.subTest(probe=probe):
                c, sim, _ = self.client(dict(password="SECRET"), locked_probe=probe)
                with self.assertRaises(Locked) as cm:
                    c.open()
                self.assertEqual(str(cm.exception), "Zaurus is locked, password needed")
                c, sim, _ = self.client(dict(password="SECRET"), locked_probe=probe)
                with self.assertRaises(Locked) as cm:
                    c.open("WRONG")
                self.assertIn("password refused: NG PASSWORD", str(cm.exception))
                c, sim, _ = self.client(dict(password="SECRET"), locked_probe=probe)
                self.assertEqual(c.open("SECRET"), "NG XPROT A6")
                self.assertTrue(c.locked)
                self.assertEqual(sim.commands[-1], "ZRSYST SEND PASSWORD SECRET")
                self.assertTrue(c.status().locked)
                self.assertEqual(sorted(c.dir()), sorted(FILES))
        with self.assertRaises(ZaurusError):
            c.open("пароль")

    def test_cancel_get(self):
        c, sim, _ = self.client()
        c.open()
        out = io.BytesIO()
        with self.assertRaises(Aborted):
            c.get("BIG.DAT", out, progress=lambda d, t: False)
        self.assertEqual(sim.drops, 1)
        self.assertEqual(sim.naks_got, 4)               # every try of the next block NAKed
        self.assertEqual(sorted(c.dir()), sorted(FILES))

    def test_cancel_put(self):
        c, sim, _ = self.client()
        c.open()
        with self.assertRaises(Aborted):
            c.put("HALF.BIN", os.urandom(3000), progress=lambda d, t: False)
        self.assertNotIn("HALF.BIN", sim.files["S1:"])
        self.assertEqual(sim.commands[-2:], ["FILE SEND 0200 S1:HALF.BIN", "ZRSYST ERROR"])
        self.assertEqual(sim.last, "NG XPROT 44")       # ended at once with an empty last block
        self.assertEqual(sorted(c.dir()), sorted(FILES))
        self.assertEqual(sim.commands[-1], "FILE DIR 0200 S1:")

    def test_size_probe(self):
        for mode in ("retry", "stop", "enq"):
            with self.subTest(nak_mode=mode):
                c, sim, _ = self.client(nak_mode=mode)
                c.open()
                self.assertEqual(c.size("MEMO.TXT"), len(FILES["MEMO.TXT"]))     # one block
                self.assertEqual(c.size("MID.DAT"), 1000)       # read to the end: little left
                self.assertEqual(sim.drops, 0)
                self.assertEqual(c.size("BIG.DAT"), 3072)       # stopped after the first block
                self.assertEqual(sim.drops, 1)
                self.assertEqual(sim.naks_got, 4 if mode == "retry" else 1)
                out = io.BytesIO()
                c.get("BIG.DAT", out)                           # the link is in step again
                self.assertEqual(out.getvalue(), FILES["BIG.DAT"])
                c.read_rest_below = 0
                self.assertEqual(c.size("MID.DAT"), 1000)
                self.assertEqual(sim.drops, 2)
                self.assertEqual(c.status().flags, 8)

    def test_no_zaurus(self):
        a, b = socket.socketpair()
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        c = Client(Link(SocketPort(a), Timing(**FAST)))
        t0 = time.monotonic()
        with self.assertRaises(LinkError):
            c.open(timeout=0.5)
        self.assertLess(time.monotonic() - t0, 2)

    def test_wake(self):
        class WakePort(SocketPort):
            def __init__(self):
                self.lines, self.parity, self.written, self.pending = [], [], bytearray(), b""

            def read(self, timeout):
                d, self.pending = self.pending, b""
                return d

            def write(self, data):
                self.written += data
                if data == b"\xf0":
                    self.pending = b"\xf4"

            def purge_rx(self):
                pass
        p = WakePort()
        self.assertEqual(Link(p, Timing(**FAST)).wake(), 0xF4)
        self.assertEqual(bytes(p.written), b"\xf0" + WAKE)
        self.assertEqual(p.parity, [False, True])
        self.assertEqual(p.lines, [(True, True), (None, False), (None, True), (False, None), (True, None)])


class Cli(unittest.TestCase):
    def test_commands(self):
        from pclink.__main__ import main
        from pclink.link import Timing as T
        port, sim = pair(self, files=dict(FILES))
        d = scratch("cli-")
        self.addCleanup(shutil.rmtree, d, True)
        src = os.path.join(d, "up.txt")
        with open(src, "wb") as f:
            f.write(b"from Linux\r\n")
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = main(["-v", "dir", ";", "get", "MEMO.TXT", d, ";", "put", src, "UP.TXT", ";", "size", "UP.TXT",
                       ";", "dir", "--names-only", ";", "del", "UP.TXT", ";", "status"], port=port, timing=T(**FAST))
        self.assertEqual(rc, 0, err.getvalue())
        lines = out.getvalue().splitlines()
        self.assertIn("%10d MEMO.TXT" % len(FILES["MEMO.TXT"]), lines)
        self.assertIn("%10d BIG.DAT" % 3072, lines)
        self.assertIn("12 UP.TXT", lines)
        self.assertIn("UP.TXT", lines)
        self.assertIn("deleted S1:UP.TXT", lines)
        self.assertIn("S2: no card", lines)
        with open(os.path.join(d, "memo.txt"), "rb") as f:
            self.assertEqual(f.read(), FILES["MEMO.TXT"])
        self.assertNotIn("UP.TXT", sim.files["S1:"])
        self.assertNotIn("ZRSYST QUIT", sim.commands)       # PC Link mode stays on after a call
        self.assertRegex(err.getvalue(), r"\n +[0-9.]+ PC>    8 00 00 00 00 00 96 82 05 \|\.\.\.\.\.\.\.\.\|\n")
        port, sim = pair(self, files=dict(FILES))
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            rc = main(["quit"], port=port, timing=T(**FAST))
        self.assertEqual(rc, 0)
        self.assertEqual(sim.commands[-1], "ZRSYST QUIT")
        self.assertIn("PC Link mode ended on the Zaurus", out.getvalue())

    def test_errors(self):
        from pclink.__main__ import main
        from pclink.link import Timing as T
        port, sim = pair(self, files=dict(FILES), password="SECRET")
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            rc = main(["dir"], port=port, timing=T(**FAST))
        self.assertEqual(rc, 2)
        self.assertIn("error: Zaurus is locked, password needed", err.getvalue())
        port, sim = pair(self, files=dict(FILES))
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            rc = main(["get", "NOPE.TXT", scratch("cli-"), ";", "dir"], port=port, timing=T(**FAST))
        self.assertEqual(rc, 1)
        self.assertIn("NOPE.TXT: not found", err.getvalue())
        self.assertIn("FILE DIR 0200 S1:", sim.commands)       # the next command still ran
        self.assertNotIn("ZRSYST QUIT", sim.commands)


class Adapter(unittest.TestCase):
    """linkback's ZaurusFS over the simulated Zaurus, through the Worker as the windows use it."""

    def setUp(self):
        from linkback import remote
        self.port, self.sim = pair(self, files=dict(FILES), card={"CARD.TXT": b"card"}, password="SECRET")
        saved = remote.open_pclink_port
        remote.open_pclink_port = lambda spec: self.port
        self.addCleanup(setattr, remote, "open_pclink_port", saved)
        self.local = scratch("zlocal-")
        self.addCleanup(shutil.rmtree, self.local, True)

    def open(self, **kw):
        from linkback import remote
        from linkback.remote import Params
        from tests.test_linkback_gui import open_worker
        fs = remote.make_fs(Params(kind="zaurus", port="/dev/ttyS9", password="SECRET", timeout=3, **kw))
        fs.timing = Timing(**FAST)
        return fs, open_worker(self, fs)

    def test_files(self):
        from linkback import tasks
        from tests.test_linkback_gui import call, run_transfer
        fs, w = self.open()
        self.assertEqual(fs.peer, "Zaurus (unlocked)")
        info = fs.line_info()
        self.assertEqual((info["baud"], info["parity"], info["flow"], info["wiring"]),
                         (9600, "odd", "none", "3-wire, no handshake lines"))
        drives = call(w, lambda fs: fs.drives())
        self.assertEqual([(d.letter, d.root, d.free) for d in drives],
                         [("S1", "S1:\\", 0x1A96DB - 0x020053), ("S2", "S2:\\", 0x1A96DB - 0x020053)])
        self.assertEqual(fs.parent(SYS + "MEMO.TXT"), SYS[:-1])
        self.assertEqual(fs.parent(SYS), "S1:\\")
        self.assertEqual(fs.parent("S2:\\CARD.TXT"), "S2:\\")
        self.assertIsNone(fs.parent("S1:\\"))
        n = len(self.sim.commands)
        root = call(w, lambda fs: fs.listdir("S1:\\"))
        self.assertEqual([(i.name, i.is_dir) for i in root],
                         [("PC Files", True), ("Databases", True), ("System files", True)])
        self.assertEqual(self.sim.commands[n:], [])                                     # no request
        items = call(w, lambda fs: fs.listdir(SYS))
        self.assertEqual({i.name: i.size for i in items}, {k: None for k in FILES})     # names only
        self.assertEqual(self.sim.commands[n:], ["FILE DIR 0200 S1:"])                   # no size probe
        big = next(i for i in items if i.name == "BIG.DAT")
        steps = call(w, lambda fs: tasks.plan_get(fs, [(SYS + "BIG.DAT", big)], self.local))
        self.assertEqual(steps[0].size, 0)
        t = run_transfer(w, steps)
        self.assertEqual(t.state, "done", [s.error for s in t.steps])
        self.assertEqual((steps[0].size, t.total), (3072, 3072))           # learned from the first block
        self.assertEqual({i.name: i.size for i in call(w, lambda fs: fs.listdir(SYS))}["BIG.DAT"], 3072)
        with open(os.path.join(self.local, "big.dat"), "rb") as f:
            self.assertEqual(f.read(), FILES["BIG.DAT"])
        src = os.path.join(self.local, "Нотатки.txt")
        with open(src, "wb") as f:
            f.write(b"x" * 700)
        steps = call(w, lambda fs: tasks.plan_put(fs, [src], "S2:\\"))
        self.assertTrue(steps[0].dst.startswith("S2:\\") and steps[0].dst.endswith(".TXT"), steps[0].dst)
        t = run_transfer(w, steps)
        self.assertEqual(t.state, "done", [s.error for s in t.steps])
        name = steps[0].dst[4:]
        self.assertEqual(self.sim.files["S2:"][name], b"x" * 700)
        self.assertIn(name, {i.name: i.size for i in call(w, lambda fs: fs.listdir("S2:\\"))})
        call(w, lambda fs: fs.delete("S2:\\" + name))
        self.assertNotIn(name, self.sim.files["S2:"])
        for op, words in ((lambda fs: fs.mkdir(SYS + "NEW"), "no folders"),
                          (lambda fs: fs.rename(SYS + "MEMO.TXT", "X.TXT"), "cannot rename"),
                          (lambda fs: fs.listdir("S1:\\SUB\\"), "no such folder"),
                          (lambda fs: fs.listdir(SYS + "SUB\\X"), "no such folder"),
                          (lambda fs: fs.listdir("S2:\\SUB\\X"), "no folders"),
                          (lambda fs: fs.put(__file__, "S1:\\X.TXT", lambda d, t: None, threading.Event()),
                           "copy into PC Files or System files"),
                          (lambda fs: fs.remove(SYS[:-1], True), "no folders")):
            with self.assertRaises(Exception) as cm:
                call(w, op)
            self.assertIn(words, tasks.describe(cm.exception))
        self.assertEqual(w.state, "idle")
        with self.assertRaises(FileNotFoundError) as cm:
            call(w, lambda fs: fs.get(SYS + "NOPE.TXT", os.path.join(self.local, "nope.txt"), lambda d, t: None,
                                     threading.Event()))
        self.assertEqual(tasks.describe(cm.exception), "NOPE.TXT: not found")
        self.assertFalse(os.path.exists(os.path.join(self.local, "nope.txt")))
        self.assertEqual(call(w, lambda fs: fs.free("S1:\\")), 0x1A96DB - 0x020053)

    def test_cancel_and_names_only(self):
        from linkback import tasks
        from linkback.remote import Item
        from tests.test_linkback_gui import call, run_transfer
        fs, w = self.open(names_only=True)
        items = call(w, lambda fs: fs.listdir(SYS))
        self.assertEqual({i.size for i in items}, {None})
        self.assertFalse(any(c.startswith("FILE RECEIVE 0200 S1:MEMO") for c in self.sim.commands))
        steps = call(w, lambda fs: tasks.plan_get(fs, [(SYS + "BIG.DAT", Item("BIG.DAT", 3072))], self.local))
        t = tasks.Transfer("copy", steps)
        fs_get = fs.c.get

        def get(name, out, drive, progress):
            def p(done, total):
                if done:
                    t.cancel.set()
                return progress(done, total)
            return fs_get(name, out, drive, p)
        fs.c.get = get
        w.queue_transfer(t)
        from tests.test_linkback_gui import wait
        wait(w, lambda: t.state in ("done", "failed", "cancelled"), 30)
        self.assertEqual(t.state, "cancelled")
        self.assertFalse(os.path.exists(os.path.join(self.local, "big.dat")))
        fs.c.get = fs_get
        self.assertEqual(len(call(w, lambda fs: fs.listdir(SYS))), len(FILES))

    def test_read_sizes(self):
        """Read sizes: a transfer of size steps with its progress text; a cancel stops it between files."""
        from linkback import tasks
        from tests.test_linkback_gui import call, wait
        fs, w = self.open()
        items = call(w, lambda fs: fs.listdir(SYS))
        read, seen = fs.read_size, []

        def size_steps():
            return [tasks.Step("size", SYS + i.name, None, 0, i.name) for i in items]
        t = tasks.Transfer(tasks.SIZES, size_steps())

        def probe(path):
            seen.append(tasks.activity(fs, t))
            return read(path)
        fs.read_size = probe
        w.queue_transfer(t)
        wait(w, lambda: t.state in ("done", "failed", "cancelled"), 30)
        self.assertEqual(t.state, "done", [s.error for s in t.steps])
        self.assertEqual(seen, ["reading sizes %d/%d %s" % (k + 1, len(items), i.name) for k, i in enumerate(items)])
        self.assertEqual({s.name: s.size for s in t.steps}, {k: len(v) for k, v in FILES.items()})
        self.assertEqual(t.snapshot()["file_no"], len(items))
        n = len(self.sim.commands)
        self.assertEqual({i.name: i.size for i in call(w, lambda fs: fs.listdir(SYS))},
                         {k: len(v) for k, v in FILES.items()})
        self.assertEqual(self.sim.commands[n:], ["FILE DIR 0200 S1:"])
        # cancelled during the first file: that probe ends cleanly, the others are not asked
        fs.sizes.clear()
        t = tasks.Transfer(tasks.SIZES, size_steps())

        def probe_cancel(path):
            t.cancel.set()
            return read(path)
        fs.read_size = probe_cancel
        n = len(self.sim.commands)
        w.queue_transfer(t)
        wait(w, lambda: t.state in ("done", "failed", "cancelled"), 30)
        self.assertEqual(t.state, "cancelled")
        self.assertEqual([s.state for s in t.steps], ["done"] + ["cancelled"] * (len(items) - 1))
        self.assertEqual(self.sim.commands[n:n + 1], ["FILE RECEIVE 0200 S1:" + items[0].name])
        self.assertFalse(any(c.startswith("FILE RECEIVE") for c in self.sim.commands[n + 1:]))
        self.assertEqual(list(fs.sizes), [("S1:", items[0].name)])
        self.assertEqual(call(w, lambda fs: fs.free("S1:\\")), 0x1A96DB - 0x020053)     # the link is fine
        self.assertEqual(w.state, "idle")
        self.assertEqual(tasks.activity(fs, t), "")

    def test_command_log(self):
        """Every command and its result as a "request" event; the password is not in it."""
        from tests.test_linkback_gui import call
        fs, w = self.open()
        call(w, lambda fs: fs.listdir(SYS))
        call(w, lambda fs: fs.read_size(SYS + "BIG.DAT"))
        with self.assertRaises(FileNotFoundError):
            call(w, lambda fs: fs.read_size(SYS + "NOPE.TXT"))
        call(w, lambda fs: fs.delete(SYS + "MEMO.TXT"))
        evs = [e for e in fs.events if e["kind"] == "request"]
        self.assertTrue(all(e["status"].endswith(" s") for e in evs), evs)
        log = [(e["op"], e["path"], e["status"].rsplit(", ", 1)[0]) for e in evs]
        self.assertEqual(log[:4], [("FILE RECEIVE 0200", "S1:SYSTEM.INF", "no file (the lock probe)"),
                                   ("ZRSYST ERROR", "", "NG XPROT A6 (the Zaurus is locked (password needed))"),
                                   ("ZRSYST SEND PASSWORD ***", "", "OK"),
                                   ("FILE DIR 0200", "S1:", "%d names" % len(FILES))])
        self.assertIn(("FILE RECEIVE 0200", "S1:BIG.DAT", "3072 bytes, stopped after the first block"), log)
        self.assertIn(("FILE RECEIVE 0200", "S1:NOPE.TXT", "NOPE.TXT: not found"), log)
        self.assertEqual(log[-1], ("FILE DELETE 0200", "S1:MEMO.TXT", "OK"))
        self.assertNotIn("SECRET", repr(list(fs.events)))


class AdapterDb(unittest.TestCase):
    """ZaurusFS's PC Files and Databases folders over the simulated Zaurus with synthetic database files."""

    def setUp(self):
        from linkback import remote
        files = dict(FILES, **DBFILES)
        files["SERCH1ÿA.FDX"] = b"\xff\x00\x1f\x03" + bytes(20)        # byte 98 in the name
        self.port, self.sim = pair(self, files=files)
        saved = remote.open_pclink_port
        remote.open_pclink_port = lambda spec: self.port
        self.addCleanup(setattr, remote, "open_pclink_port", saved)
        self.local = scratch("zdb-")
        self.addCleanup(shutil.rmtree, self.local, True)

    def open(self):
        from linkback import remote
        from linkback.remote import Params
        from tests.test_linkback_gui import open_worker
        fs = remote.make_fs(Params(kind="zaurus", port="/dev/ttyS9", codepage="zaurus", timeout=3))
        fs.timing = Timing(**FAST)
        return fs, open_worker(self, fs)

    def test_pc_files(self):
        from linkback import tasks
        from tests.test_linkback_gui import call, run_transfer
        fs, w = self.open()
        n = len(self.sim.commands)
        items = call(w, lambda fs: fs.listdir("S1:\\PC Files"))
        self.assertEqual([(i.name, i.size, i.mtime.isoformat()) for i in items],
                         [("HELLO.BIN", 8, "2026-12-07T00:00:00"), ("ZMON.BIN", 512, "2026-12-08T00:00:00")])
        self.assertEqual(self.sim.commands[n:], ["FILE RECEIVE 0200 S1:MAILFILE.BOX"])
        call(w, lambda fs: fs.listdir("S1:\\PC Files"))
        self.assertEqual(len(self.sim.commands), n + 1)                # read once a session
        steps = call(w, lambda fs: tasks.plan_get(fs, [("S1:\\PC Files\\" + i.name, i) for i in items], self.local))
        t = run_transfer(w, steps)
        self.assertEqual(t.state, "done", [s.error for s in t.steps])
        self.assertEqual(len(self.sim.commands), n + 1)                # the data came with the listing
        with open(os.path.join(self.local, "hello.bin"), "rb") as f:
            self.assertEqual(f.read(), b"\x00\x01\x02hello")
        with open(os.path.join(self.local, "zmon.bin"), "rb") as f:
            self.assertEqual(f.read(), bytes(range(256)) * 2)
        # a copy to PC Files: one ZRDA SEND, ZRSYST ERROR checked, the listing read again
        src = os.path.join(self.local, "new.dat")
        with open(src, "wb") as f:
            f.write(bytes(range(200)))
        steps = call(w, lambda fs: tasks.plan_put(fs, [src], "S1:\\PC Files"))
        self.assertEqual(steps[0].dst, "S1:\\PC Files\\NEW.DAT")
        t = run_transfer(w, steps)
        self.assertEqual(t.state, "done", [s.error for s in t.steps])
        self.assertEqual(self.sim.commands[-2:], ["ZRDA SEND", "ZRSYST ERROR"])
        self.assertEqual(self.sim.idx_streams[-1], zdb.pcfiles_idx(b"NEW.DAT", bytes(range(200)),
                                                                   time.strftime("%Y%m%d")))
        items = call(w, lambda fs: fs.listdir("S1:\\PC Files"))
        self.assertEqual([(i.name, i.size) for i in items], [("HELLO.BIN", 8), ("ZMON.BIN", 512), ("NEW.DAT", 200)])
        self.assertEqual(self.sim.commands[-1], "FILE RECEIVE 0200 S1:MAILFILE.BOX")
        # the same name again: refused (it could not be replaced); delete: refused
        n = len(self.sim.commands)
        for op, words in ((lambda fs: fs.put(src, "S1:\\PC Files\\NEW.DAT", lambda d, t: None, threading.Event()),
                           "cannot be replaced or deleted over the link yet"),
                          (lambda fs: fs.delete("S1:\\PC Files\\NEW.DAT"), "not supported on the Zaurus yet"),
                          (lambda fs: fs.get("S1:\\PC Files\\NOPE.BIN", os.path.join(self.local, "x"),
                                             lambda d, t: None, threading.Event()), "not found")):
            with self.assertRaises(Exception) as cm:
                call(w, op)
            self.assertIn(words, tasks.describe(cm.exception))
        self.assertEqual(self.sim.commands[n:], [])
        # a refused record: the error from ZRSYST ERROR
        self.sim.pc_record = lambda stream: "NG XPROT C9"
        with self.assertRaises(ZaurusError) as cm:
            call(w, lambda fs: fs.put(src, "S1:\\PC Files\\OTHER.DAT", lambda d, t: None, threading.Event()))
        self.assertIn("NG XPROT C9", str(cm.exception))

    def test_duplicate_titles_and_a_bad_entry(self):
        from tests.test_linkback_gui import call
        self.sim.files["S1:"]["MAILFILE.BOX"] = mailfile([pc_record(1, b"A.TXT", b"one"),
                                                          pc_record(4, b"A.TXT", b"two"),
                                                          pc_record(5, b"", b"x"), pc_record(6, b"B\\C", b"y"),
                                                          pc_record(7, b"BAD.BIN", b"abc", size=9)])
        fs, w = self.open()
        items = call(w, lambda fs: fs.listdir("S1:\\PC Files"))
        self.assertEqual([(i.name, i.size) for i in items],
                         [("A.TXT", 3), ("A.TXT (#4)", 3), ("#5", 1), ("#6", 1), ("BAD.BIN", 9)])
        self.assertEqual(fs.local_name("A.TXT (#4)"), "a.txt")
        path = os.path.join(self.local, "two")
        call(w, lambda fs: fs.get("S1:\\PC Files\\A.TXT (#4)", path, lambda d, t: None, threading.Event()))
        with open(path, "rb") as f:
            self.assertEqual(f.read(), b"two")
        with self.assertRaises(ZaurusError) as cm:
            call(w, lambda fs: fs.get("S1:\\PC Files\\BAD.BIN", os.path.join(self.local, "bad"), lambda d, t: None,
                                      threading.Event()))
        self.assertEqual(str(cm.exception), "BAD.BIN: record 7: 3 data bytes, LDSZ says 9; not copied")
        self.assertFalse(os.path.exists(os.path.join(self.local, "bad")))

    def test_no_pc_files(self):
        from tests.test_linkback_gui import call
        del self.sim.files["S1:"]["MAILFILE.BOX"]
        fs, w = self.open()
        self.assertEqual(call(w, lambda fs: fs.listdir("S1:\\PC Files")), [])

    def test_databases(self):
        from linkback import tasks
        from tests.test_linkback_gui import call, run_transfer
        fs, w = self.open()
        n = len(self.sim.commands)
        items = call(w, lambda fs: fs.listdir("S1:\\Databases"))
        self.assertEqual([(i.name, i.size, i.attr_text) for i in items],
                         [("Tel 1.csv", None, "----"), ("Schedule.csv", None, "----"),
                          ("Anniversary 1.csv", None, "----")])           # CALENDAR.BOX is no application's
        self.assertEqual(self.sim.commands[n:], ["FILE DIR 0200 S1:"])     # no .BOX read to list them
        t = run_transfer(w, [tasks.Step("size", "S1:\\Databases\\" + i.name, None, 0, i.name) for i in items],
                         tasks.SIZES)
        self.assertEqual(t.state, "done", [s.error for s in t.steps])
        self.assertEqual(self.sim.commands[n + 1:], ["FILE RECEIVE 0200 S1:" + f
                                                     for f in ("TEL1.BOX", "SCHEDULE.BOX", "ANN1.BOX")])
        items = call(w, lambda fs: fs.listdir("S1:\\Databases"))
        tel = zdb.to_csv(zdb.parse_box(DBFILES["TEL1.BOX"]), fs.cp.decode).encode("utf-8")
        self.assertEqual([(i.name, i.size, i.attr_text) for i in items],
                         [("Tel 1.csv", len(tel), "2 records"), ("Schedule.csv", items[1].size, "1 record"),
                          ("Anniversary 1.csv", len(ANN_CSV), "0 records")])
        n = len(self.sim.commands)
        steps = call(w, lambda fs: tasks.plan_get(fs, [("S1:\\Databases\\" + i.name, i) for i in items], self.local))
        t = run_transfer(w, steps)
        self.assertEqual(t.state, "done", [s.error for s in t.steps])
        self.assertEqual(self.sim.commands[n:], [])                        # read once a session
        with open(os.path.join(self.local, "Tel 1.csv"), "rb") as f:
            self.assertEqual(f.read(), tel)
        with open(os.path.join(self.local, "Anniversary 1.csv"), "rb") as f:
            self.assertEqual(f.read(), ANN_CSV)
        for op in (lambda fs: fs.put(__file__, "S1:\\Databases\\Tel 1.csv", lambda d, t: None, threading.Event()),
                   lambda fs: fs.delete("S1:\\Databases\\Tel 1.csv")):
            with self.assertRaises(ZaurusError) as cm:
                call(w, op)
            self.assertIn("read-only", str(cm.exception))
        # a raw copy of a .BOX into System files: what was read from it goes
        src = os.path.join(self.local, "TEL1.BOX")
        with open(src, "wb") as f:
            f.write(DBFILES["ANN1.BOX"])
        call(w, lambda fs: fs.put(src, SYS + "TEL1.BOX", lambda d, t: None, threading.Event()))
        self.assertEqual(call(w, lambda fs: fs.read_size("S1:\\Databases\\Tel 1.csv")), len(ANN_CSV))

    def test_database_reading_cancelled(self):
        from linkback import tasks
        from tests.test_linkback_gui import wait
        fs, w = self.open()
        cancel = threading.Event()
        fetch = fs.c.fetch

        def slow(name, drive, progress):
            def p(done, total):
                cancel.set()
                return progress(done, total)
            return fetch(name, drive, p)
        fs.c.fetch = slow
        t = tasks.Transfer("copy", [tasks.Step("get", "S1:\\Databases\\Tel 1.csv", os.path.join(self.local, "t.csv"),
                                               0, "Tel 1.csv")])
        t.cancel = cancel
        w.queue_transfer(t)
        wait(w, lambda: t.state in ("done", "failed", "cancelled"), 30)
        self.assertEqual(t.state, "cancelled", [s.error for s in t.steps])
        self.assertFalse(os.path.exists(os.path.join(self.local, "t.csv")))
        self.assertEqual(fs.boxes, {})

    def test_names_round_trip(self):
        """A System files name with bytes such as 98 (.FDX) comes back to the Zaurus with the same bytes."""
        from linkback import tasks
        from tests.test_linkback_gui import call, run_transfer
        fs, w = self.open()
        items = call(w, lambda fs: fs.listdir(SYS))
        fdx = next(i for i in items if i.name.endswith(".FDX"))
        self.assertEqual(fs.cp.encode(fdx.name), b"SERCH1\x98A.FDX")
        steps = call(w, lambda fs: tasks.plan_get(fs, [(SYS + fdx.name, fdx)], self.local))
        self.assertEqual(os.path.basename(steps[0].dst), "serch1ÿa.fdx")
        self.assertEqual(run_transfer(w, steps).state, "done")
        del self.sim.files["S1:"]["SERCH1ÿA.FDX"]
        steps = call(w, lambda fs: tasks.plan_put(fs, [steps[0].dst], SYS))
        self.assertEqual(steps[0].dst, SYS + "SERCH1ÿA.FDX")
        self.assertEqual(run_transfer(w, steps).state, "done")
        self.assertEqual(self.sim.commands[-2], "FILE SEND 0200 S1:SERCH1ÿA.FDX")
        self.assertEqual(fs.names_for(["ü1.txt", "long name.txt"]),
                         {"ü1.txt": "ü1.TXT", "long name.txt": "LONGNA~1.TXT"})


class CliDb(unittest.TestCase):
    def test_commands(self):
        from pclink.__main__ import main
        from pclink.link import Timing as T
        port, sim = pair(self, files=dict(FILES, **DBFILES))
        d = scratch("clidb-")
        self.addCleanup(shutil.rmtree, d, True)
        src = os.path.join(d, "up.bin")
        with open(src, "wb") as f:
            f.write(b"\x01\x02\x03")
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = main(["pcfiles", ";", "pcget", "hello.bin", d, ";", "pcput", src, ";", "pcfiles", ";", "db", ";",
                       "dbcsv", "TEL1.BOX", os.path.join(d, "tel.csv")], port=port, timing=T(**FAST))
        self.assertEqual(rc, 0, err.getvalue())
        lines = out.getvalue().splitlines()
        self.assertIn("%10d %-10s %s" % (8, "2026-12-07", "HELLO.BIN"), lines)
        self.assertIn("2 PC files", lines)
        self.assertIn("%s -> PC Files UP.BIN (3 bytes)" % src, lines)
        self.assertIn("%10d %-10s %s" % (3, time.strftime("%Y-%m-%d"), "UP.BIN"), lines)
        self.assertIn("3 PC files", lines)
        self.assertIn("%-14s %-14s %5d records, %d fields" % ("Tel 1", "TEL1.BOX", 2, 5), lines)
        self.assertIn("3 databases", lines)
        self.assertIn("S1:TEL1.BOX -> %s (2 records)" % os.path.join(d, "tel.csv"), lines)
        with open(os.path.join(d, "hello.bin"), "rb") as f:
            self.assertEqual(f.read(), b"\x00\x01\x02hello")
        with open(os.path.join(d, "tel.csv"), encoding="utf-8", newline="") as f:
            self.assertEqual(f.read().split("\r\n")[1], "00,,Café Test,555-0100,\"line 1\nline 2\"")
        port, sim = pair(self, files=dict(FILES, **DBFILES))
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            rc = main(["pcget", "NOPE.BIN"], port=port, timing=T(**FAST))
        self.assertEqual(rc, 1)
        self.assertIn("no PC file titled NOPE.BIN", err.getvalue())


class CoreZaurus(CoreCase):
    """The Zaurus as an llcore task: names first, the sizes action as a transfer, the busy text, the
    command events."""

    def setUp(self):
        from linkback import remote
        super().setUp()
        port, self.sim = pair(self, files=dict(FILES, **DBFILES))
        saved, timing = remote.open_pclink_port, remote.ZaurusFS.timing
        remote.open_pclink_port = lambda spec: port
        remote.ZaurusFS.timing = Timing(**FAST)
        self.addCleanup(setattr, remote, "open_pclink_port", saved)
        self.addCleanup(setattr, remote.ZaurusFS, "timing", timing)

    def test_sizes(self):
        tid = self.c.post("/api/tasks", {"type": "laplink", "kind": "zaurus", "port": "test", "timeout": 3}
                          )["task"]["id"]
        t = self.wait_state(tid, ("connected", "failed"), 30)
        self.assertEqual(t["state"], "connected", t["text"])
        self.assertIn("sizes", t["caps"])
        r = self.act(tid, "list", path="S1:\\")
        self.assertEqual([(i["name"], i["size"]) for i in r["items"]],
                         [("PC Files", 0), ("Databases", 0), ("System files", 0)])
        r = self.act(tid, "list", path=SYS)
        self.assertEqual({i["name"]: i["size"] for i in r["items"]}, {k: None for k in dict(FILES, **DBFILES)})
        self.assertFalse(any(c.startswith("FILE RECEIVE") and "SYSTEM.INF" not in c for c in self.sim.commands))
        busy = []
        orig = self.core.tasks[tid].fs.read_size

        def probe(path):
            busy.append(None)
            until(lambda: self.task(tid)["text"].endswith(" " + path.rsplit("\\", 1)[-1]), 10, "the busy text")
            busy[-1] = self.task(tid)["text"]
            return orig(path)
        self.core.tasks[tid].fs.read_size = probe
        x = self.act(tid, "sizes", paths=[SYS + "MEMO.TXT", SYS + "BIG.DAT"])
        end = until(lambda: [e for e in self.events(tid, "transfer-end") if e["transfer"] == x["transfer"]], 30,
                    "the end of the sizes")[0]
        self.assertEqual((end["title"], end["state"], end["ok"], end["files"]), ("Sizes", "done", 2, 2))
        self.assertEqual(busy, ["reading sizes 1/2 MEMO.TXT", "reading sizes 2/2 BIG.DAT"])
        sizes = {i["name"]: i["size"] for i in self.act(tid, "list", path=SYS)["items"]}
        self.assertEqual((sizes["MEMO.TXT"], sizes["BIG.DAT"], sizes["MID.DAT"]), (15, 3072, None))
        until(lambda: self.task(tid)["text"] == "connected to Zaurus", 10, "the connected text again")
        reqs = [(e["op"], e["path"]) for e in self.events(tid, "request")]
        self.assertIn(("FILE DIR 0200", "S1:"), reqs)
        self.assertIn(("FILE RECEIVE 0200", "S1:BIG.DAT"), reqs)
        self.assertEqual(self.core.xferlog.records(), [])          # sizes are no copies

    def test_pc_files_and_databases(self):
        """Listing PC Files reads MAILFILE.BOX with "reading MAILFILE.BOX" as the busy text; Databases show
        their record counts once read."""
        tid = self.c.post("/api/tasks", {"type": "laplink", "kind": "zaurus", "port": "test", "timeout": 3}
                          )["task"]["id"]
        self.assertEqual(self.wait_state(tid, ("connected", "failed"), 30)["state"], "connected")
        fs = self.core.tasks[tid].fs
        self.assertEqual(fs.cp.name, "zaurus")
        fetch, seen = fs.c.fetch, []

        def watched(name, drive, progress):
            until(lambda: self.task(tid)["text"].startswith("reading " + name), 10, "the busy text")
            seen.append(self.task(tid)["text"])
            return fetch(name, drive, progress)
        fs.c.fetch = watched
        r = self.act(tid, "list", path="S1:\\PC Files")
        self.assertEqual([(i["name"], i["size"]) for i in r["items"]], [("HELLO.BIN", 8), ("ZMON.BIN", 512)])
        self.assertEqual((r["parent"], seen), ("S1:\\", ["reading MAILFILE.BOX"]))
        fs.c.fetch = fetch
        x = self.act(tid, "sizes", paths=["S1:\\Databases\\Tel 1.csv"])
        end = until(lambda: [e for e in self.events(tid, "transfer-end") if e["transfer"] == x["transfer"]], 30,
                    "the end of the sizes")[0]
        self.assertEqual((end["state"], end["ok"]), ("done", 1))
        items = {i["name"]: i["attr_text"] for i in self.act(tid, "list", path="S1:\\Databases")["items"]}
        self.assertEqual(items, {"Tel 1.csv": "2 records", "Schedule.csv": "----", "Anniversary 1.csv": "----"})


if __name__ == "__main__":
    unittest.main()
