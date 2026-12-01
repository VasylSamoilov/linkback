# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""tcport: Total Commander's port connection, over the simulated LapLink cable (llra.parport.FakeCable).

- Frames and the checksum against vectors (zlib's Adler-32 where no 16-bit wrap happens, a closed form
  where it does), the receiver's resync cases and its verdicts.
- The byte layer against literal line sequences, with a scripted peer written from the protocol
  document (send, receive, server idle poll), so a mistake made the same way
  in our sender and receiver cannot pass.
- Errors injected on the cable: bad sums (resend, the 11th fails), a stalled peer, aborts both ways.
- Our client against our server: connect, drive list, ls, get, put (with resume), mkdir, rmdir, rm,
  ren, attributes and dates, short-name mode, the codepage.

Nothing here touches a real port."""
import os
import shutil
import tempfile
import threading
import time
import unittest
import zlib

from llra.parport import FakeCable
from tcport import frame as fr
from tcport.cable import CableLink

SCRATCH = os.path.join(tempfile.gettempdir(), "linkback-tests", "tcport")


def scratch(prefix):
    os.makedirs(SCRATCH, exist_ok=True)
    return tempfile.mkdtemp(prefix=prefix, dir=SCRATCH)


def fast(port, **kw):
    """A CableLink with short timeouts, for tests."""
    kw.setdefault("edge", 1.0)
    kw.setdefault("fail_pause", 0.005)
    kw.setdefault("signal_step", 0.01)
    kw.setdefault("unknown_step", 0.005)
    return CableLink(port, **kw)


def run(fn, *a):
    out = {}

    def body():
        try:
            out["r"] = fn(*a)
        except BaseException as e:          # pragma: no cover - reported by the test
            out["e"] = e
    t = threading.Thread(target=body, daemon=True)
    t.start()
    return t, out


def done(t, out, timeout=30):
    t.join(timeout)
    if t.is_alive():
        raise AssertionError("thread did not finish")
    if "e" in out:
        raise out["e"]
    return out.get("r")


class Frames(unittest.TestCase):
    def test_checksum_is_adler_without_modulo(self):
        for s in (b"", b"OK", b"CONNECT S", b"LIST C:\\*.*", bytes(range(40))):
            a = zlib.adler32(s)
            self.assertEqual(fr.checksum(s), (a & 0xFFFF, a >> 16), s)
        self.assertEqual(fr.trailer(b"CONNECT S"), bytes.fromhex("7e02c60c"))
        # 1000h bytes of FFh wrap both sums; closed form: s1 = 1 + sum, s2 = n + sum (n - i) * b_i
        data = b"\xff" * 0x1000
        n = len(data)
        s1 = (1 + sum(data)) & 0xFFFF
        s2 = (n + sum((n - i) * b for i, b in enumerate(data))) & 0xFFFF
        self.assertEqual(fr.checksum(data), (s1, s2))
        a = zlib.adler32(data)
        self.assertNotEqual(fr.checksum(data), (a & 0xFFFF, a >> 16))   # Adler's modulo would differ

    def test_build(self):
        self.assertEqual(fr.build(0, b"OK").hex(),
                         "18244281" "02000000" "00000000" "4f4b" "9b00eb00")
        self.assertEqual(fr.build(fr.SEQ_ABORT, b"").hex(),
                         "18244281" "00000000" "ffffffff" "01000000")

    def feed(self, raw):
        rd = fr.FrameReader()
        for b in raw:
            r = rd.feed(b)
            if r:
                return r, rd
        return None, rd

    def test_reader_plain_and_resync(self):
        raw = fr.build(7, b"hello")
        for name, wire in (("plain", raw), ("first 18h eaten", raw[1:]), ("stray byte first", b"\x55" + raw)):
            r, rd = self.feed(wire)
            self.assertEqual(r, "done", name)
            self.assertEqual((rd.seq, rd.data, rd.sum_ok), (7, b"hello", True), name)
        r, rd = self.feed(b"\x00\x11\x22\x33\x44")
        self.assertEqual(r, "header")

    def test_reader_clamps_after_the_frame(self):
        # len 1001h: the whole frame is read by the unclamped length, data is cut to 1000h
        data = bytes(range(256)) * 16 + b"X"
        r, rd = self.feed(fr.build(1, data))
        self.assertEqual(r, "done")
        self.assertEqual(len(rd.data), 0x1000)
        self.assertTrue(rd.sum_ok)

    def test_verdicts(self):
        def reader(seq, data=b"x", corrupt=False):
            raw = bytearray(fr.build(seq, data))
            if corrupt:
                raw[12] ^= 1
            return self.feed(raw)[1]
        V = fr.verdict
        self.assertEqual(V(reader(0), 0, 0), (fr.V_OK, fr.R_OK, 0))
        self.assertEqual(V(reader(fr.SEQ_ABORT, b""), 3, 0), (fr.V_ABORT, fr.R_SEQ, 0))
        self.assertEqual(V(reader(4), fr.SEQ_ABORT, 0), (fr.V_ABORT, fr.R_SEQ, 0))
        self.assertEqual(V(reader(3), 1, 0), (fr.V_SEQ, fr.R_SEQ, 0))
        self.assertEqual(V(reader(4), 1, 0), (fr.V_SEQ, fr.R_FAIL, 0))
        self.assertEqual(V(reader(1, corrupt=True), 1, 0), (fr.V_BADSUM, None, 1))
        self.assertEqual(V(reader(1, corrupt=True), 1, 10), (fr.V_BADSUM, fr.R_FAIL, 11))
        # the abort seq is checked before the sum (35B3 before 35DB)
        self.assertEqual(V(reader(fr.SEQ_ABORT, corrupt=True), 1, 0)[0], fr.V_ABORT)


# ---- a scripted peer, written from the protocol document (not from tcport.cable)

class TcPeer:
    """The port side of TC's send and receive as plain loops; each wait has a
    timeout so a broken test ends."""

    def __init__(self, port, timeout=2.0):
        self.p = port
        self.t = timeout
        port.write_control(0x04)
        port.write_data(0x00)

    def _wait(self, want_s7):
        s = self.p.wait_status(0x80, 0x80 if want_s7 else 0, self.t)
        if s is None:
            raise TimeoutError
        return s

    def send(self, raw):
        """Bytes as given (the caller builds the frame), verdict handling as TC's sender."""
        out, rs = self.p.write_data, self.p.read_status
        i = 0
        while i < len(raw):
            b = raw[i]
            out((b & 0x0F) | 0x10)
            self._wait(False)
            out(b >> 4)
            self._wait(True)
            code = rs() & 0x78
            if code == 0x78:
                i = 0
                continue
            if code == 0x70:
                return 5
            if code == 0x68:
                return 1
            i += 1
        return 0

    def receive_bytes(self, n, verdict=0x00):
        """n bytes, ack 10h / 00h, the last ack = verdict."""
        out, rs = self.p.write_data, self.p.read_status
        got = bytearray()
        for i in range(n):
            self._wait(False)
            lo = (rs() >> 3) & 0x0F
            out(0x10)
            self._wait(True)
            got.append(((rs() << 1) & 0xF0) | lo)
            out(verdict if i == n - 1 else 0x00)
        return bytes(got)

    def idle_eat(self):
        """The server's idle poll once the strobe is seen: nibble 8 -> 10h, nibble 1 -> 00h."""
        out, rs = self.p.write_data, self.p.read_status
        self._wait(False)
        if (rs() >> 3) & 0x0F != 8:
            return False
        out(0x10)
        self._wait(True)
        if (rs() >> 3) & 0x0F != 1:
            out(0x0E)
            return False
        out(0x00)
        return True


class ByteLayer(unittest.TestCase):
    def setUp(self):
        self.cable = FakeCable(data=0x00)
        self.a, self.b = self.cable.a, self.cable.b

    def test_send_line_sequence(self):
        """Our sender's writes for the frame "OK" and a TC receiver's acks, literally."""
        link = fast(self.a)
        peer = TcPeer(self.b)
        self.a.record = self.b.record = True
        raw = fr.build(0, b"OK")
        t, out = run(peer.receive_bytes, len(raw))
        self.assertEqual(link.send(0, b"OK"), fr.R_OK)
        self.assertEqual(done(t, out), raw)
        want = []
        for b in raw:
            want += [(b & 0x0F) | 0x10, b >> 4]
        self.assertEqual(self.a.log, want)
        self.assertEqual(self.b.log, [0x10, 0x00] * len(raw))

    def test_receive_line_sequence(self):
        link = fast(self.a)
        peer = TcPeer(self.b)
        self.a.record = True
        raw = fr.build(0, b"OK S")
        t, out = run(peer.send, raw)
        r, seq, data = link.receive(0)
        self.assertEqual((r, seq, data), (fr.R_OK, 0, b"OK S"))
        self.assertEqual(done(t, out), 0)
        self.assertEqual(self.a.log, [0x10, 0x00] * (len(raw) - 1) + [0x10, fr.V_OK])

    def test_verdict_codes_reach_the_sender(self):
        link = fast(self.a)
        peer = TcPeer(self.b)
        raw = fr.build(0, b"x")
        for code, want in ((0x0D, fr.R_ABORTED), (0x0E, fr.R_FAIL)):
            t, out = run(peer.receive_bytes, len(raw), code)
            self.assertEqual(link.send(0, b"x"), want)
            done(t, out)

    def test_bad_sum_restart(self):
        """A TC receiver answers 0Fh once: our sender starts the frame again from the magic."""
        link = fast(self.a)
        peer = TcPeer(self.b)
        raw = fr.build(1, b"data")

        def twice():
            first = peer.receive_bytes(len(raw), 0x0F)
            second = peer.receive_bytes(len(raw), 0x00)
            return first, second
        t, out = run(twice)
        self.assertEqual(link.send(1, b"data"), fr.R_OK)
        self.assertEqual(done(t, out), (raw, raw))
        self.assertEqual(link.stats["resent"], 1)

    def test_tc_sender_restarts_on_our_bad_sum(self):
        link = fast(self.a)
        peer = TcPeer(self.b)
        good = fr.build(2, b"abc")
        bad = bytearray(good)
        bad[-1] ^= 0x40
        # as TC resends, but the copy sent again is the good one (as if the line had garbled the first)
        seq = [bytes(bad), good]

        def sender():
            out, rs = self.b.write_data, self.b.read_status
            raw = seq.pop(0)
            i = 0
            while i < len(raw):
                v = raw[i]
                out((v & 0x0F) | 0x10)
                peer._wait(False)
                out(v >> 4)
                peer._wait(True)
                code = rs() & 0x78
                if code == 0x78:
                    raw, i = seq.pop(0), 0
                    continue
                i += 1
            return 0
        t, out = run(sender)
        self.assertEqual(link.receive(2), (fr.R_OK, 2, b"abc"))
        done(t, out)
        self.assertEqual(link.stats["bad_sums"], 1)

    def test_idle_poll_eats_18h_then_frame(self):
        """Our server's idle poll against a TC client: the hand-sent 18h, then the frame."""
        link = fast(self.a)
        tc = TcPeer(self.b)

        def client():
            # wake byte by hand as TC's client sends it, then the CONNECT frame
            out = self.b.write_data
            out(0x18)
            tc._wait(False)
            out(0x01)
            tc._wait(True)
            return tc.send(fr.build(0, b"CONNECT S"))
        t, out = run(client)
        self.assertTrue(link.idle_poll(2.0, poll=0.01))
        self.assertEqual(link.receive(0), (fr.R_OK, 0, b"CONNECT S"))
        self.assertEqual(done(t, out), 0)

    def test_idle_poll_eats_first_frame_byte(self):
        """Later commands: the idle poll takes the frame's own 18h; the parser starts at 24h."""
        link = fast(self.a)
        tc = TcPeer(self.b)
        t, out = run(tc.send, fr.build(0, b"MD C:\\X"))
        self.assertTrue(link.idle_poll(2.0, poll=0.01))
        self.assertEqual(link.receive(0), (fr.R_OK, 0, b"MD C:\\X"))
        self.assertEqual(done(t, out), 0)

    def test_our_wake_against_tc_idle(self):
        link = fast(self.a)
        tc = TcPeer(self.b)
        t, out = run(tc.idle_eat)
        self.assertTrue(link.wake())
        self.assertTrue(done(t, out))

    def test_receiver_timeout_sends_failure_signal(self):
        link = fast(self.a, edge=0.05)
        self.a.record = True
        r, _, _ = link.receive(0)
        self.assertEqual(r, fr.R_FAIL)
        self.assertEqual(self.a.log, [0x1E, 0x0E, 0x00])

    def test_failure_signal_stops_a_tc_sender(self):
        """Our receiver gives up mid-frame (a stalled byte): the TC sender sees 0Eh and stops (5)."""
        link = fast(self.b)
        out = {}

        def half_receiver():
            # take two bytes, then stall until the sender's edge timeout would hit; then signal
            p = self.a
            peer = TcPeer(p)
            peer.receive_bytes(2)
            link_a = fast(p)
            link_a.fail_signal()
            return True
        t, o = run(half_receiver)
        self.assertEqual(link.send(0, b"stalled"), fr.R_FAIL)
        done(t, o)


class FlakyCable(FakeCable):
    """A cable that flips D0 of the low nibble on the line for chosen bytes sent by either side:
    bad[side] is a set of byte numbers, counted from 0 over everything that side sends (a byte starts
    with a write that has D4 = 1; resent frames count again)."""

    def __init__(self):
        super().__init__(data=0x00)
        self.bad = {"a": set(), "b": set()}
        self.sent = {"a": 0, "b": 0}
        for side in ("a", "b"):
            self._wrap(side)

    def _wrap(self, side):
        port = getattr(self, side)
        orig = port.write_data

        def write(v):
            if v & 0x10:
                n = self.sent[side]
                self.sent[side] = n + 1
                if n in self.bad[side]:
                    v ^= 0x01
            orig(v)
        port.write_data = write


class Injected(unittest.TestCase):
    def frame_pair(self, k, data=b"payload"):
        """Corrupt the first data byte of the first k transmissions of one frame."""
        cable = FlakyCable()
        n = len(fr.build(1, data))
        cable.bad["a"] = {12 + j * n for j in range(k)}
        tx, rx = fast(cable.a), fast(cable.b)
        t, out = run(tx.send, 1, data)
        got = rx.receive(1)
        return got, done(t, out), tx, rx

    def test_ten_bad_sums_recover(self):
        got, sent, tx, rx = self.frame_pair(10)
        self.assertEqual(got, (fr.R_OK, 1, b"payload"))
        self.assertEqual(sent, fr.R_OK)
        self.assertEqual((tx.stats["resent"], rx.stats["bad_sums"]), (10, 10))

    def test_eleventh_bad_sum_fails(self):
        got, sent, tx, rx = self.frame_pair(11)
        self.assertEqual(got[0], fr.R_FAIL)
        self.assertNotEqual(sent, fr.R_OK)

    def test_sequence_slip(self):
        cable = FakeCable(data=0x00)
        tx, rx = fast(cable.a), fast(cable.b)
        for seq, want_rx, want_tx in ((3, fr.R_SEQ, fr.R_FAIL), (9, fr.R_FAIL, fr.R_FAIL)):
            t, out = run(tx.send, seq, b"z")
            self.assertEqual(rx.receive(1)[0], want_rx)
            self.assertEqual(done(t, out), want_tx)

    def test_abort_by_receiver_and_by_sender(self):
        cable = FakeCable(data=0x00)
        tx, rx = fast(cable.a), fast(cable.b)
        t, out = run(tx.send, 1, b"block")
        self.assertEqual(rx.receive(fr.SEQ_ABORT)[0], fr.R_SEQ)
        self.assertEqual(done(t, out), fr.R_ABORTED)
        t, out = run(tx.send, fr.SEQ_ABORT, b"")
        self.assertEqual(rx.receive(2)[0], fr.R_SEQ)
        self.assertEqual(done(t, out), fr.R_ABORTED)

    def test_stalled_receiver(self):
        cable = FakeCable(data=0x00)
        tx = fast(cable.a, edge=0.05)
        self.assertEqual(tx.send(0, b"nobody"), fr.R_FAIL)


# ---- our client against our server

class ServerPaths(unittest.TestCase):
    """Paths from the client: one name per part, inside the served folder."""

    def setUp(self):
        from llra.codepage import Codepage
        from tcport.server import FolderServer
        self.root = scratch("paths-")
        self.out = scratch("outside-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.addCleanup(shutil.rmtree, self.out, True)
        os.symlink(self.out, os.path.join(self.root, "out"))
        self.s = FolderServer(object(), {"C": self.root}, Codepage("cp1252"))
        self.replies = []
        self.s.reply = self.replies.append

    def test_refused(self):
        from tcport.server import Fail
        for p in ("C:\\a\0b", "C:\\D:x", "C:\\..\\x", "C:\\out\\new.txt", "C:\\out"):
            with self.assertRaises(Fail, msg=repr(p)):
                self.s.resolve(p, new=True)
        self.s.dispatch("GET C:\\a\0b")
        self.assertEqual(self.replies, ["FILE ERROR 3"])
        self.assertEqual(os.listdir(self.out), [])


class Loop(unittest.TestCase):
    cp_name = "cp1252"
    short = False
    utf8 = True             # as TC 11.x on NT asks; LoopShort talks like 6.58 (codepage names)

    def setUp(self):
        self.root = scratch("serve-")
        self.local = scratch("local-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.addCleanup(shutil.rmtree, self.local, True)
        with open(os.path.join(self.root, "readme.txt"), "wb") as f:
            f.write(b"hello\r\n")
        os.mkdir(os.path.join(self.root, "Sub Dir"))
        self.big = os.urandom(3 * 0x1000 + 123)
        with open(os.path.join(self.root, "Sub Dir", "big.bin"), "wb") as f:
            f.write(self.big)
        os.utime(os.path.join(self.root, "readme.txt"), (1700000000, 1700000000))
        self.start()

    def start(self, cable=None):
        from llra.codepage import Codepage
        from tcport.protocol import Client
        from tcport.server import FolderServer
        self.cable = cable or FakeCable(data=0x00)
        cp = Codepage(self.cp_name)
        self.server = FolderServer(fast(self.cable.b), {"C": self.root}, cp, reply=2.0)
        self.st, self.so = run(self.server.serve)
        self.client = Client(fast(self.cable.a), cp, reply=2.0)
        reply = self.client.connect(5.0, short=self.short, utf8=self.utf8)
        self.assertEqual(reply, "OK" + (" S" if self.short else "") + (" U" if self.utf8 else ""))
        self.assertEqual(self.client.utf8, self.utf8)
        self.addCleanup(self.stop)

    def stop(self):
        self.server.stop()
        done(self.st, self.so)

    def test_drives_and_ls(self):
        c = self.client
        self.assertEqual(c.drives(), ["C:"])
        names = {e.name: e for e in c.listdir("C:\\")}
        self.assertEqual(set(names), {"readme.txt", "Sub Dir"})
        self.assertTrue(names["Sub Dir"].is_dir)
        e = names["readme.txt"]
        self.assertEqual((e.size, e.attr & 0x30), (7, 0x20))
        self.assertEqual(e.mtime.timestamp(), 1700000000)
        self.assertEqual([x.name for x in c.listdir("C:\\Sub Dir")], ["big.bin"])
        self.assertEqual(sorted(x.name for x in c.listdir("C:\\*.TXT")), ["Sub Dir", "readme.txt"])
        with self.assertRaises(Exception) as cm:
            c.listdir("C:\\nowhere")
        self.assertIn("DIR ERROR 3", str(cm.exception))

    def test_get_put_roundtrip(self):
        c = self.client
        dst = os.path.join(self.local, "big.bin")
        self.assertEqual(c.get("C:\\Sub Dir\\big.bin", dst), len(self.big))
        with open(dst, "rb") as f:
            self.assertEqual(f.read(), self.big)
        dst2 = os.path.join(self.local, "readme.txt")
        c.get("C:\\README.TXT", dst2)
        self.assertEqual(int(os.path.getmtime(dst2)), 1700000000)
        # put it back under another name, with its date
        os.utime(dst, (1600000000, 1600000000))
        self.assertEqual(c.put(dst, "C:\\copy.bin"), len(self.big))
        c.drives()          # nothing answers an upload: wait for the server with the next command
        p = os.path.join(self.root, "copy.bin")
        with open(p, "rb") as f:
            self.assertEqual(f.read(), self.big)
        self.assertEqual(int(os.path.getmtime(p)), 1600000000)
        # an empty file goes without blocks
        empty = os.path.join(self.local, "empty")
        open(empty, "wb").close()
        c.put(empty, "C:\\empty.dat")
        # nothing comes back after an upload: the next command is what waits for the server
        self.assertEqual(c.stat("C:\\empty.dat").size, 0)
        self.assertEqual(os.path.getsize(os.path.join(self.root, "empty.dat")), 0)
        c.get("C:\\empty.dat", os.path.join(self.local, "e2"))
        self.assertEqual(os.path.getsize(os.path.join(self.local, "e2")), 0)
        with self.assertRaises(Exception) as cm:
            c.get("C:\\missing.txt", os.path.join(self.local, "x"))
        self.assertIn("FILE ERROR 2", str(cm.exception))

    def test_resume(self):
        c = self.client
        dst = os.path.join(self.local, "big.bin")
        with open(dst, "wb") as f:
            f.write(self.big[:0x2345])              # a partial copy
        n = c.get("C:\\Sub Dir\\big.bin", dst, resume=True)
        self.assertEqual(n, len(self.big) - 0x1000)  # from ((2345h - 1000h) div 400h) * 400h
        with open(dst, "rb") as f:
            self.assertEqual(f.read(), self.big)
        # a partial local copy that does not match: refused at the first block, the copy left alone
        with open(dst, "wb") as f:
            f.write(b"\xAA" * 0x2345)
        with self.assertRaises(Exception) as cm:
            c.get("C:\\Sub Dir\\big.bin", dst, resume=True)
        self.assertIn("does not match", str(cm.exception))
        self.assertEqual(os.path.getsize(dst), 0x2345)
        with open(dst, "wb") as f:
            f.write(self.big)
        # upload resume: the server has a partial copy that matches
        part = os.path.join(self.root, "up.bin")
        with open(part, "wb") as f:
            f.write(self.big[:0x2800])
        self.assertEqual(c.put(dst, "C:\\up.bin", resume=True), len(self.big) - 0x1800)
        c.drives()                                  # the server is done with the upload
        with open(part, "rb") as f:
            self.assertEqual(f.read(), self.big)
        # and one that does not match: the server aborts at the first block
        with open(part, "wb") as f:
            f.write(b"\0" * 0x2800)
        with self.assertRaises(Exception) as cm:
            c.put(dst, "C:\\up.bin", resume=True)
        self.assertIn("aborted", str(cm.exception))

    def test_file_commands(self):
        c = self.client
        c.mkdir("C:\\NEWDIR")
        # short-name mode: names made here are lower case on our side (--case lower)
        newdir = "newdir" if self.short else "NEWDIR"
        self.assertTrue(os.path.isdir(os.path.join(self.root, newdir)))
        c.rename("C:\\readme.txt", "C:\\NEWDIR\\read.me")
        self.assertTrue(os.path.isfile(os.path.join(self.root, newdir, "read.me")))
        with self.assertRaises(Exception) as cm:
            c.rmdir("C:\\NEWDIR")
        self.assertIn("DIR ERROR 5", str(cm.exception))
        c.delete("C:\\NEWDIR\\READ.ME")
        c.rmdir("C:\\newdir")
        self.assertEqual(sorted(os.listdir(self.root)), ["Sub Dir"])
        with self.assertRaises(Exception) as cm:
            c.delete("C:\\nothing")
        self.assertIn("FILE ERROR 2", str(cm.exception))
        with self.assertRaises(Exception) as cm:
            c.rename("C:\\nothing", "C:\\else")
        self.assertIn("RENAME ERROR", str(cm.exception))
        with self.assertRaises(Exception):
            c.listdir("C:\\..\\..")

    def test_md5(self):
        import hashlib
        c = self.client
        self.assertEqual(c.md5("C:\\Sub Dir\\big.bin"), hashlib.md5(self.big).hexdigest().upper())
        with self.assertRaises(Exception) as cm:
            c.md5("C:\\nothing")
        self.assertIn("ERROR: OPEN", str(cm.exception))

    def test_names_on_the_wire(self):
        """UTF-8 after U; the chosen codepage otherwise (here a name cp1252 cannot carry: its alias)."""
        name = "Привіт.txt"
        with open(os.path.join(self.root, name), "wb") as f:
            f.write(b"x")
        names = {e.name for e in self.client.listdir("C:\\")}
        if self.utf8:
            self.assertIn(name, names)
            self.client.get("C:\\" + name, os.path.join(self.local, "u"))
        elif self.short:
            self.assertIn("ПРИВІТ.TXT", names)

    def test_unknown_command_signal(self):
        """The server's pulse answer; the client is not left hanging afterwards."""
        self.client._line("XMD5 C:\\readme.txt")
        time.sleep(0.1)
        self.assertEqual(self.client.drives(), ["C:"])

    def test_abort_get(self):
        c = self.client
        dst = os.path.join(self.local, "big.bin")
        with self.assertRaises(Exception) as cm:
            c.get("C:\\Sub Dir\\big.bin", dst, progress=lambda done, total: done < 0x1000)
        self.assertIn("aborted", str(cm.exception))
        self.assertEqual(os.path.getsize(dst), 0x1000)
        self.assertEqual(c.drives(), ["C:"])            # both sides back to commands

    def test_abort_put(self):
        c = self.client
        src = os.path.join(self.local, "src")
        with open(src, "wb") as f:
            f.write(self.big)
        with self.assertRaises(Exception):
            c.put(src, "C:\\half.bin", progress=lambda done, total: done < 0x1000)
        self.assertEqual(c.drives(), ["C:"])
        self.assertEqual(os.path.getsize(os.path.join(self.root, "half.bin")), 0x1000)


class LoopShort(Loop):
    """CONNECT S, as TC on Windows 3.x sends it: 8.3 aliases, and names in cp1251."""
    cp_name = "cp1251"
    short = True
    utf8 = False

    def test_drives_and_ls(self):
        c = self.client
        self.assertTrue(c.short)
        with open(os.path.join(self.root, "Привіт.txt"), "wb") as f:
            f.write(b"x")
        names = sorted(e.name for e in c.listdir("C:\\"))
        self.assertEqual(names, ["README.TXT", "SUBDIR~1", "ПРИВІТ.TXT"])
        self.assertEqual([e.name for e in c.listdir("C:\\SUBDIR~1")], ["BIG.BIN"])
        c.get("C:\\ПРИВІТ.TXT", os.path.join(self.local, "p"))
        c.put(os.path.join(self.local, "p"), "C:\\SUBDIR~1\\NEW.TXT")
        c.drives()
        self.assertTrue(os.path.isfile(os.path.join(self.root, "Sub Dir", "new.txt")))


class LoopNoisy(Loop):
    """Every 10007th data or sum byte garbled at both receivers: bad sums and resends all through the
    session. (A garbled header is fatal in TC's protocol, result 5, so the header is spared here. A
    1000h block is resent whole, so a line that garbles more than about one byte in 4 KB never gets a
    block through: the 11th bad sum fails it.)"""

    def start(self, cable=None):
        super().start(cable)
        for link, phase in ((self.client.link, 11), (self.server.link, 47)):
            n = [phase]

            def hook(pos, b, n=n):
                if pos < 12:
                    return b
                n[0] += 1
                return b ^ 0x01 if n[0] % 10007 == 0 else b
            link.rx_hook = hook

    def test_get_put_roundtrip(self):
        super().test_get_put_roundtrip()
        for link in (self.client.link, self.server.link):
            self.assertGreater(link.stats["bad_sums"], 0)
        self.assertGreater(self.client.link.stats["resent"] + self.server.link.stats["resent"], 1)


class LoopHeaderError(Loop):
    """A garbled magic byte fails that frame (result 5, the failure signal); the next command works."""

    def test_recovers(self):
        hit = [True]

        def hook(pos, b):
            if pos == 2 and hit[0]:
                hit[0] = False
                return b ^ 0x10
            return b
        self.server.link.rx_hook = hook
        with self.assertRaises(Exception):
            self.client.drives()
        time.sleep(0.1)
        self.assertEqual(self.client.drives(), ["C:"])

    test_drives_and_ls = test_get_put_roundtrip = test_resume = test_file_commands = None
    test_unknown_command_signal = test_abort_get = test_abort_put = None


class Cli(unittest.TestCase):
    """python3 -m tcport's commands against our server (the port handed in instead of -p)."""

    def test_commands(self):
        import io
        from contextlib import redirect_stderr, redirect_stdout
        from llra.codepage import Codepage
        from tcport.__main__ import main
        from tcport.server import FolderServer
        root, local = scratch("cli-serve-"), scratch("cli-local-")
        self.addCleanup(shutil.rmtree, root, True)
        self.addCleanup(shutil.rmtree, local, True)
        os.mkdir(os.path.join(root, "docs"))
        for n in ("a.txt", "b.txt", "c.dat"):
            with open(os.path.join(root, "docs", n), "w") as f:
                f.write(n * 100)
        cable = FakeCable(data=0x00)
        srv = FolderServer(fast(cable.b), {"C": root}, Codepage("cp1252"))
        t, o = run(srv.serve)
        try:
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                rc = main(["ls", "C:\\docs", ";", "get", "C:\\docs\\*.txt", local, ";",
                           "cd", "C:\\docs", ";", "put", os.path.join(local, "a.txt"), "copy.txt", ";",
                           "mkdir", "C:\\x", ";", "ren", "C:\\x", "y", ";", "rmdir", "C:\\y", ";",
                           "rm", "C:\\docs\\*.dat", ";", "get", "-r", "C:\\docs", local],
                          port=cable.a)
            self.assertEqual(rc, 0, err.getvalue())
            self.assertIn("3 entries", out.getvalue())
        finally:
            srv.stop()
            done(t, o)
        self.assertEqual(sorted(os.listdir(local)), ["a.txt", "b.txt", "docs"])
        self.assertEqual(sorted(os.listdir(os.path.join(local, "docs"))), ["a.txt", "b.txt", "copy.txt"])
        self.assertEqual(sorted(os.listdir(root)), ["docs"])
        with open(os.path.join(root, "docs", "copy.txt")) as f:
            self.assertEqual(f.read(), "a.txt" * 100)

    def test_server_without_utf8(self):
        """--no-utf8 on our server: a client asking U gets a plain OK and codepage names."""
        from llra.codepage import Codepage
        from tcport.protocol import Client
        from tcport.server import FolderServer
        root = scratch("cli-nou-")
        self.addCleanup(shutil.rmtree, root, True)
        cable = FakeCable(data=0x00)
        srv = FolderServer(fast(cable.b), {"C": root}, Codepage("cp1252"), utf8=False)
        t, o = run(srv.serve)
        try:
            c = Client(fast(cable.a), Codepage("cp1252"))
            self.assertEqual(c.connect(5.0), "OK")
            self.assertFalse(c.utf8)
            self.assertEqual(c.drives(), ["C:"])
        finally:
            srv.stop()
            done(t, o)

    def test_parse_drives(self):
        from tcport.__main__ import parse_drives
        a, b = scratch("cli-a-"), scratch("cli-b-")
        self.addCleanup(shutil.rmtree, a, True)
        self.addCleanup(shutil.rmtree, b, True)
        self.assertEqual(parse_drives([a, "E=" + b]), {"C": a, "E": b})
        self.assertEqual(parse_drives(["C=" + a, b]), {"C": a, "D": b})
        with self.assertRaises(ValueError):
            parse_drives([os.path.join(a, "missing")])
