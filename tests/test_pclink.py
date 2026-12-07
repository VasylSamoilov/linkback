# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""pclink (Sharp Zaurus PC Link) without a Zaurus: our packets byte for byte against frames seen on a
ZR-5800, and the whole session against a simulated Zaurus on a socket pair, written from the protocol
description (docs/protocols/zaurus-pclink.md): link-up with a busy (CAN) answer, dir, get, put with the result
check, delete, status, the lock and the password, a missing file, bad sums both ways, cancel both ways, the
size probe and its stop in three device behaviours, the CLI and linkback's adapter."""
import contextlib
import io
import os
import select
import shutil
import socket
import tempfile
import threading
import time
import unittest

from pclink.client import (Client, Locked, NotFound, Status, ZaurusError, explain, le24, le24_text,
                           parse_header, text)
from pclink.link import (ACK, CAN, ENQ, LAST, NAK, SYN, WAKE, Aborted, Link, LinkError, Timing, blocks,
                         control_packet, data_packet, sum16)
from tests.test_core import CoreCase, until

SCRATCH = os.path.join(tempfile.gettempdir(), "linkback-tests", "pclink")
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
                cmd = r[1].split(b"\x00", 1)[0].decode("latin-1")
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
        self.assertEqual(fs.parent("S1:\\MEMO.TXT"), "S1:\\")
        self.assertIsNone(fs.parent("S1:\\"))
        n = len(self.sim.commands)
        items = call(w, lambda fs: fs.listdir("S1:\\"))
        self.assertEqual({i.name: i.size for i in items}, {k: None for k in FILES})     # names only
        self.assertEqual(self.sim.commands[n:], ["FILE DIR 0200 S1:"])                   # no size probe
        big = next(i for i in items if i.name == "BIG.DAT")
        steps = call(w, lambda fs: tasks.plan_get(fs, [("S1:\\BIG.DAT", big)], self.local))
        self.assertEqual(steps[0].size, 0)
        t = run_transfer(w, steps)
        self.assertEqual(t.state, "done", [s.error for s in t.steps])
        self.assertEqual((steps[0].size, t.total), (3072, 3072))           # learned from the first block
        self.assertEqual({i.name: i.size for i in call(w, lambda fs: fs.listdir("S1:\\"))}["BIG.DAT"], 3072)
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
        for op, words in ((lambda fs: fs.mkdir("S1:\\NEW"), "no folders"),
                          (lambda fs: fs.rename("S1:\\MEMO.TXT", "X.TXT"), "cannot rename"),
                          (lambda fs: fs.listdir("S1:\\SUB\\"), "no folders")):
            with self.assertRaises(Exception) as cm:
                call(w, op)
            self.assertIn(words, tasks.describe(cm.exception))
        self.assertEqual(w.state, "idle")
        with self.assertRaises(FileNotFoundError) as cm:
            call(w, lambda fs: fs.get("S1:\\NOPE.TXT", os.path.join(self.local, "nope.txt"), lambda d, t: None,
                                     threading.Event()))
        self.assertEqual(tasks.describe(cm.exception), "NOPE.TXT: not found")
        self.assertFalse(os.path.exists(os.path.join(self.local, "nope.txt")))
        self.assertEqual(call(w, lambda fs: fs.free("S1:\\")), 0x1A96DB - 0x020053)

    def test_cancel_and_names_only(self):
        from linkback import tasks
        from linkback.remote import Item
        from tests.test_linkback_gui import call, run_transfer
        fs, w = self.open(names_only=True)
        items = call(w, lambda fs: fs.listdir("S1:\\"))
        self.assertEqual({i.size for i in items}, {None})
        self.assertFalse(any(c.startswith("FILE RECEIVE 0200 S1:MEMO") for c in self.sim.commands))
        steps = call(w, lambda fs: tasks.plan_get(fs, [("S1:\\BIG.DAT", Item("BIG.DAT", 3072))], self.local))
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
        self.assertEqual(len(call(w, lambda fs: fs.listdir("S1:\\"))), len(FILES))

    def test_read_sizes(self):
        """Read sizes: a transfer of size steps with its progress text; a cancel stops it between files."""
        from linkback import tasks
        from tests.test_linkback_gui import call, wait
        fs, w = self.open()
        items = call(w, lambda fs: fs.listdir("S1:\\"))
        read, seen = fs.read_size, []

        def size_steps():
            return [tasks.Step("size", "S1:\\" + i.name, None, 0, i.name) for i in items]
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
        self.assertEqual({i.name: i.size for i in call(w, lambda fs: fs.listdir("S1:\\"))},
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
        call(w, lambda fs: fs.listdir("S1:\\"))
        call(w, lambda fs: fs.read_size("S1:\\BIG.DAT"))
        with self.assertRaises(FileNotFoundError):
            call(w, lambda fs: fs.read_size("S1:\\NOPE.TXT"))
        call(w, lambda fs: fs.delete("S1:\\MEMO.TXT"))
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


class CoreZaurus(CoreCase):
    """The Zaurus as an llcore task: names first, the sizes action as a transfer, the busy text, the
    command events."""

    def setUp(self):
        from linkback import remote
        super().setUp()
        port, self.sim = pair(self, files=dict(FILES))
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
        self.assertEqual({i["name"]: i["size"] for i in r["items"]}, {k: None for k in FILES})
        self.assertFalse(any(c.startswith("FILE RECEIVE") and "SYSTEM.INF" not in c for c in self.sim.commands))
        busy = []
        orig = self.core.tasks[tid].fs.read_size

        def probe(path):
            busy.append(None)
            until(lambda: self.task(tid)["text"].endswith(" " + path[4:]), 10, "the busy text")
            busy[-1] = self.task(tid)["text"]
            return orig(path)
        self.core.tasks[tid].fs.read_size = probe
        x = self.act(tid, "sizes", paths=["S1:\\MEMO.TXT", "S1:\\BIG.DAT"])
        end = until(lambda: [e for e in self.events(tid, "transfer-end") if e["transfer"] == x["transfer"]], 30,
                    "the end of the sizes")[0]
        self.assertEqual((end["title"], end["state"], end["ok"], end["files"]), ("Sizes", "done", 2, 2))
        self.assertEqual(busy, ["reading sizes 1/2 MEMO.TXT", "reading sizes 2/2 BIG.DAT"])
        sizes = {i["name"]: i["size"] for i in self.act(tid, "list", path="S1:\\")["items"]}
        self.assertEqual((sizes["MEMO.TXT"], sizes["BIG.DAT"], sizes["MID.DAT"]), (15, 3072, None))
        until(lambda: self.task(tid)["text"] == "connected to Zaurus", 10, "the connected text again")
        reqs = [(e["op"], e["path"]) for e in self.events(tid, "request")]
        self.assertIn(("FILE DIR 0200", "S1:"), reqs)
        self.assertIn(("FILE RECEIVE 0200", "S1:BIG.DAT"), reqs)
        self.assertEqual(self.core.xferlog.records(), [])          # sizes are no copies


if __name__ == "__main__":
    unittest.main()
