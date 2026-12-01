# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""retroterm.transfer: our sender against our receiver (clean and noisy in-memory lines), against lrzsz
(sz/rz/sx/rx/sb/rb) and C-Kermit through a pty, and the auto-start Detector.

    python3 -m unittest tests.test_transfer
"""
import os
import random
import shutil
import subprocess
import tempfile
import threading
import time
import unittest

from retroterm import transfer
from retroterm.transfer import Detector

SCRATCH = os.path.join(tempfile.gettempdir(), "linkback-tests", "transfer")
MTIME = 1700000000          # a fixed past second for the source files
POSIX = os.name == "posix"
LRZSZ = all(shutil.which(t) for t in ("sz", "rz", "sx", "rx", "sb", "rb"))
KERMIT = shutil.which("kermit") or shutil.which("ckermit")


class Pipe:
    """One direction of an in-memory line."""

    def __init__(self):
        self.buf = bytearray()
        self.cond = threading.Condition()
        self.closed = False

    def put(self, data):
        with self.cond:
            self.buf += data
            self.cond.notify_all()

    def get(self, n, timeout):
        with self.cond:
            if not self.buf and timeout > 0:
                self.cond.wait_for(lambda: self.buf or self.closed, timeout)
            d = bytes(self.buf[:n])
            del self.buf[:n]
            return d


class MemChannel:
    def __init__(self, rx, tx, noise=None):
        self.rx, self.tx, self.noise = rx, tx, noise

    def read(self, n, timeout):
        return self.rx.get(n, timeout)

    def write(self, data):
        if self.noise:
            data = self.noise(bytes(data))
        self.tx.put(data)

    def flush_input(self):
        self.rx.get(1 << 30, 0)


def mem_pair(noise_ab=None, noise_ba=None):
    a2b, b2a = Pipe(), Pipe()
    return MemChannel(b2a, a2b, noise_ab), MemChannel(a2b, b2a, noise_ba)


class Noise:
    """Seeded line noise: flips or drops single bytes in some writes, at most `limit` times."""

    def __init__(self, seed, rate=0.05, limit=6, skip=2, short_rate=0.0):
        self.rng = random.Random(seed)
        self.rate, self.left, self.skip = rate, limit, skip
        self.short_rate = short_rate     # whole short writes (ACK/NAK bytes, Kermit ACKs) lost
        self.hits = 0

    def __call__(self, data):
        if self.skip > 0:
            self.skip -= 1
            return data
        if self.left > 0 and len(data) <= 8 and self.rng.random() < self.short_rate:
            self.left -= 1
            self.hits += 1
            return b""
        if self.left > 0 and len(data) > 8 and self.rng.random() < self.rate:
            self.left -= 1
            self.hits += 1
            i = self.rng.randrange(len(data))
            b = bytearray(data)
            if self.rng.random() < 0.5:
                b[i] ^= 1 << self.rng.randrange(8)
            else:
                del b[i]
            return bytes(b)
        return data


class NoisyChannel:
    """Noise on what we write (tx_noise) and on what we read (rx_noise) of another channel."""

    def __init__(self, ch, tx_noise=None, rx_noise=None):
        self.ch, self.tx, self.rx = ch, tx_noise, rx_noise

    def read(self, n, timeout):
        d = self.ch.read(n, timeout)
        return self.rx(d) if self.rx and d else d

    def write(self, data):
        self.ch.write(self.tx(bytes(data)) if self.tx else data)

    def flush_input(self):
        self.ch.flush_input()


def _controlling_tty():
    """In the child (after setsid): the pty on stdin becomes the controlling terminal (C-Kermit's
    remote mode talks to it)."""
    import fcntl
    import termios
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)


class PtyProc:
    """A program with its stdin/stdout on a raw pty slave; we hold the master as a Channel."""

    def __init__(self, argv, cwd, log):
        import pty
        import tty
        self.master, slave = pty.openpty()
        tty.setraw(slave)
        self.log = open(log, "wb")
        self.proc = subprocess.Popen(argv, stdin=slave, stdout=slave, stderr=self.log, cwd=cwd,
                                     start_new_session=True, preexec_fn=_controlling_tty)
        os.close(slave)
        self.pipe = Pipe()
        self.t = threading.Thread(target=self._reader, daemon=True)
        self.t.start()

    def _reader(self):
        while True:
            try:
                d = os.read(self.master, 65536)
            except OSError:
                d = b""
            if not d:
                with self.pipe.cond:
                    self.pipe.closed = True
                    self.pipe.cond.notify_all()
                return
            self.pipe.put(d)

    def read(self, n, timeout):
        return self.pipe.get(n, timeout)

    def write(self, data):
        data = memoryview(bytes(data))
        while data:
            k = os.write(self.master, data)
            data = data[k:]

    def flush_input(self):
        self.pipe.get(1 << 30, 0)

    def wait(self, timeout=60):
        try:
            return self.proc.wait(timeout)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
            return None
        finally:
            self.log.close()

    def close(self):
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait()
        try:
            os.close(self.master)
        except OSError:
            pass


def in_thread(fn, *args, **kw):
    box = {}

    def run():
        try:
            box["r"] = fn(*args, **kw)
        except BaseException as e:   # noqa
            box["e"] = e
    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t, box


def join(t, box, timeout=60):
    t.join(timeout)
    if t.is_alive():
        raise AssertionError("transfer thread hung")
    if "e" in box:
        raise box["e"]
    return box["r"]


FAST = {"timeout": 1.0, "char_timeout": 0.3, "start_interval": 0.5, "start_timeout": 10, "retries": 15}


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.makedirs(SCRATCH, exist_ok=True)
        cls.root = tempfile.mkdtemp(prefix=cls.__name__ + "-", dir=SCRATCH)
        cls.src = os.path.join(cls.root, "src")
        os.makedirs(cls.src)
        rng = random.Random(1)
        cls.files = {}
        for name, size in (("Small.TXT", 300), ("empty.bin", 0), ("Block128.bin", 128),
                           ("Mid.Bin", 5000), ("ctl.bin", 2000)):
            if name == "ctl.bin":
                data = bytes(rng.choice(b"\x00\x10\x11\x13\x18\x7f\x80\x90\x91\x93\x98\xff\r@~#&") for _ in range(size))
            elif name == "Small.TXT":
                data = (b"Hello @\r\nline two\r\n" * 20)[:size]
            else:
                data = bytes(rng.randrange(256) for _ in range(size))
            cls.add(name, data)
        cls.big = cls.add("big.dat", rng.randbytes(1 << 20))

    @classmethod
    def add(cls, name, data):
        p = os.path.join(cls.src, name)
        with open(p, "wb") as f:
            f.write(data)
        os.utime(p, (MTIME, MTIME))
        cls.files[name] = p
        return p

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root, ignore_errors=True)

    def newdir(self, tag):
        d = tempfile.mkdtemp(prefix=tag + "-", dir=self.root)
        return d

    def data(self, name):
        with open(self.files[name], "rb") as f:
            return f.read()

    def assertSame(self, name, path, padded=False, mtime=False):
        with open(path, "rb") as f:
            got = f.read()
        want = self.data(name)
        if padded:
            self.assertEqual(got[:len(want)], want, name)
            self.assertTrue(set(got[len(want):]) <= {0x1a}, name)
            self.assertEqual(len(got) % 128 if want else 0, 0, name)
        else:
            self.assertEqual(len(got), len(want), name)
            self.assertEqual(got, want, name)
        if mtime:
            self.assertEqual(int(os.path.getmtime(path)), MTIME, name)

    def tool(self, argv, cwd, tag):
        """A tool on a pty in cwd, its stderr logged next to the test files."""
        if not POSIX:
            self.skipTest("pty tests need a POSIX system")
        p = PtyProc(argv, cwd, os.path.join(self.root, tag + ".log"))
        self.addCleanup(p.close)
        return p

    def run_tool_recv(self, argv, protocol, names, opts=None, d=None):
        """We send `names` to the receiving tool started in a fresh (or the given) directory."""
        tag = os.path.basename(argv[0])
        d = d or self.newdir(tag)
        p = self.tool(argv, d, tag)
        res = transfer.send(p, [self.files[n] for n in names], protocol, options=dict(opts or {}))
        rc = p.wait(60)
        return res, rc, d

    def run_tool_send(self, argv, protocol, opts=None, d=None, first=None):
        """The sending tool (started in the source directory) sends to us."""
        tag = os.path.basename(argv[0])
        d = d or self.newdir(tag)
        p = self.tool(argv, self.src, tag)
        res = transfer.receive(p, d, protocol, options=dict(opts or {}))
        rc = p.wait(60)
        return res, rc, d

    def ours(self, protocol, names, opts=None, ropts=None, noise=None, timeout=90):
        a, b = mem_pair(*(noise or (None, None)))
        d = self.newdir(protocol)
        o = dict(FAST, **(opts or {}))
        ro = dict(FAST, **(ropts or opts or {}))
        rt, rbox = in_thread(transfer.receive, b, d, protocol, options=ro)
        st, sbox = in_thread(transfer.send, a, [self.files[n] for n in names], protocol, options=o)
        sres = join(st, sbox, timeout)
        rres = join(rt, rbox, timeout)
        return sres, rres, d


class XYModemOurs(Base):
    def test_xmodem_variants(self):
        for proto in ("xmodem", "xmodem-crc", "xmodem-1k"):
            for name in ("Small.TXT", "Block128.bin", "Mid.Bin", "ctl.bin"):
                with self.subTest(proto=proto, name=name):
                    s, r, d = self.ours(proto, [name], ropts=dict(FAST, filename=name))
                    self.assertTrue(s[0].ok and r[0].ok, (s, r))
                    self.assertSame(name, os.path.join(d, name), padded=True)

    def test_xmodem_strip_padding(self):
        s, r, d = self.ours("xmodem-crc", ["Small.TXT"], ropts=dict(FAST, filename="x", strip_padding=True))
        self.assertTrue(r[0].ok)
        self.assertSame("Small.TXT", os.path.join(d, "x"))

    def test_ymodem_batch(self):
        names = ["Small.TXT", "empty.bin", "Block128.bin", "Mid.Bin", "ctl.bin"]
        for proto in ("ymodem", "ymodem-g"):
            with self.subTest(proto=proto):
                s, r, d = self.ours(proto, names)
                self.assertEqual([x.ok for x in s], [True] * 5, s)
                self.assertEqual([x.name for x in r], names, r)
                for n in names:
                    self.assertSame(n, os.path.join(d, n), mtime=True)

    def test_noise(self):
        for proto in ("xmodem", "xmodem-1k", "ymodem"):
            for seed in (1, 2):
                with self.subTest(proto=proto, seed=seed):
                    n1, n2 = Noise(seed, rate=0.5), Noise(seed + 10, rate=0.3, short_rate=0.15, skip=4)
                    quick = {"timeout": 0.4, "char_timeout": 0.15, "retries": 12}
                    s, r, d = self.ours(proto, ["Mid.Bin"], opts=quick,
                                        ropts=dict(FAST, filename="Mid.Bin", **quick), noise=(n1, n2))
                    self.assertGreater(n1.hits + n2.hits, 0)
                    self.assertTrue(r[-1].ok, r)
                    self.assertSame("Mid.Bin", os.path.join(d, "Mid.Bin"), padded=proto != "ymodem")

    def test_ymodem_g_noise_aborts(self):
        s, r, d = self.ours("ymodem-g", ["Mid.Bin"], noise=(Noise(5, rate=1.0, skip=3), None))
        self.assertFalse(r[-1].ok)
        self.assertFalse(s[-1].ok)

    def test_cancel(self):
        ev = threading.Event()
        seen = []

        def prog(e):
            seen.append(e)
            if e.get("bytes", 0) > 2000:
                ev.set()
        a, b = mem_pair()
        d = self.newdir("cancel")
        rt, rbox = in_thread(transfer.receive, b, d, "ymodem", options=FAST)
        st, sbox = in_thread(transfer.send, a, [self.files["Mid.Bin"]], "ymodem", progress=prog,
                             options=dict(FAST, cancel=ev))
        s = join(st, sbox)
        r = join(rt, rbox)
        self.assertFalse(s[0].ok)
        self.assertFalse(r[-1].ok)
        self.assertIn("cancel", r[-1].error)
        self.assertTrue(seen and {"file", "bytes", "total", "cps", "errors", "state"} <= set(seen[-1]))


@unittest.skipUnless(LRZSZ and POSIX, "lrzsz (sz rz sx rx sb rb) not installed")
class XYModemLrzsz(Base):
    def test_we_send_xmodem_to_rx(self):
        for proto, flags in (("xmodem", []), ("xmodem-crc", ["-c"]), ("xmodem-1k", ["-c"])):
            with self.subTest(proto=proto):
                res, rc, d = self.run_tool_recv(["rx", "-q"] + flags + ["out.bin"], proto, ["Mid.Bin"])
                self.assertTrue(res[0].ok, res)
                self.assertEqual(rc, 0)
                self.assertSame("Mid.Bin", os.path.join(d, "out.bin"), padded=True)

    def test_rx_sends_xmodem_to_us(self):
        for proto, flags in (("xmodem", []), ("xmodem-crc", []), ("xmodem-1k", ["-k"])):
            with self.subTest(proto=proto):
                res, rc, d = self.run_tool_send(["sx", "-q"] + flags + ["Mid.Bin"], proto,
                                                dict(filename="Mid.Bin"))
                self.assertTrue(res[0].ok, res)
                self.assertEqual(rc, 0)
                self.assertSame("Mid.Bin", os.path.join(d, "Mid.Bin"), padded=True)

    def test_we_send_ymodem_to_rb(self):
        names = ["Small.TXT", "empty.bin", "Mid.Bin", "ctl.bin", "big.dat"]
        res, rc, d = self.run_tool_recv(["rb", "-q"], "ymodem", names)
        self.assertEqual([x.ok for x in res], [True] * len(names), res)
        self.assertEqual(rc, 0)
        for n in names:
            self.assertSame(n, os.path.join(d, n), mtime=True)

    def test_sb_sends_ymodem_to_us(self):
        names = ["Small.TXT", "empty.bin", "Mid.Bin", "ctl.bin"]
        for proto in ("ymodem", "ymodem-g"):
            with self.subTest(proto=proto):
                res, rc, d = self.run_tool_send(["sb", "-q"] + names, proto)
                self.assertEqual([x.name for x in res], names, res)
                self.assertTrue(all(x.ok for x in res), res)
                self.assertEqual(rc, 0)
                for n in names:
                    self.assertSame(n, os.path.join(d, n), mtime=True)


ALL = ["Small.TXT", "empty.bin", "Block128.bin", "Mid.Bin", "ctl.bin"]


def partial(d, name, data, n):
    p = os.path.join(d, name)
    with open(p, "wb") as f:
        f.write(data[:n])
    return p


class ZmodemOurs(Base):
    def check_batch(self, s, r, d, names):
        self.assertEqual([x.ok for x in s], [True] * len(names), s)
        self.assertEqual([x.name for x in r], names, r)
        self.assertTrue(all(x.ok for x in r), r)
        for n in names:
            self.assertSame(n, os.path.join(d, n), mtime=True)

    def test_batch_variants(self):
        for opts in ({}, {"crc32": False}, {"escape_all": True}, {"window": 4096}, {"block_size": 8192},
                     {"buffer_size": 2048}):
            with self.subTest(opts=opts):
                s, r, d = self.ours("zmodem", ALL, opts=opts)
                self.check_batch(s, r, d, ALL)

    def test_big(self):
        t = time.monotonic()
        s, r, d = self.ours("zmodem", ["big.dat"])
        self.check_batch(s, r, d, ["big.dat"])
        self.assertLess(time.monotonic() - t, 20)

    def test_noise(self):
        for seed in range(1, 6):
            with self.subTest(seed=seed):
                n1, n2 = Noise(seed, rate=0.2), Noise(seed + 100, rate=0.2)
                s, r, d = self.ours("zmodem", ["Mid.Bin", "ctl.bin"], opts={"block_size": 256},
                                    noise=(n1, n2))
                self.assertGreater(n1.hits + n2.hits, 0)
                self.check_batch(s, r, d, ["Mid.Bin", "ctl.bin"])

    def test_resume(self):
        data = self.data("Mid.Bin")
        for mode in ("sender", "receiver", "bad-part"):
            with self.subTest(mode=mode):
                d = self.newdir("zres")
                partial(d, "Mid.Bin", data if mode != "bad-part" else b"x" * 5000, 3000)
                a, b = mem_pair()
                ropts = dict(FAST, exists="resume" if mode == "receiver" else "rename")
                rt, rbox = in_thread(transfer.receive, b, d, "zmodem", options=ropts)
                st, sbox = in_thread(transfer.send, a, [self.files["Mid.Bin"]], "zmodem",
                                     options=dict(FAST, resume=mode != "receiver"))
                s, r = join(st, sbox), join(rt, rbox)
                self.assertTrue(r[0].ok, r)
                if mode == "bad-part":
                    # the local part is not the start of this file: a new file, from 0
                    self.assertEqual((r[0].offset, r[0].bytes), (0, 5000))
                    self.assertSame("Mid.Bin", r[0].path)
                else:
                    self.assertEqual((r[0].offset, r[0].bytes, s[0].offset, s[0].bytes), (3000, 2000, 3000, 2000))
                    self.assertSame("Mid.Bin", os.path.join(d, "Mid.Bin"), mtime=True)

    def test_exists_policies(self):
        d = self.newdir("zexist")
        partial(d, "Small.TXT", b"old", 3)
        for policy, want in (("skip", False), ("rename", True)):
            a, b = mem_pair()
            rt, rbox = in_thread(transfer.receive, b, d, "zmodem", options=dict(FAST, exists=policy))
            st, sbox = in_thread(transfer.send, a, [self.files["Small.TXT"]], "zmodem", options=FAST)
            s, r = join(st, sbox), join(rt, rbox)
            self.assertEqual(r[0].ok, want, (policy, r))
            self.assertEqual(s[0].ok, want, (policy, s))
        with open(os.path.join(d, "Small.TXT"), "rb") as f:
            self.assertEqual(f.read(), b"old")
        self.assertSame("Small.TXT", os.path.join(d, "Small.1.TXT"))

    def test_cancel_receiver(self):
        ev = threading.Event()
        a, b = mem_pair()
        d = self.newdir("zcancel")
        rt, rbox = in_thread(transfer.receive, b, d, "zmodem",
                             progress=lambda e: e["bytes"] > 100000 and ev.set(),
                             options=dict(FAST, cancel=ev, progress_interval=0))
        st, sbox = in_thread(transfer.send, a, [self.files["big.dat"]], "zmodem", options=FAST)
        s, r = join(st, sbox), join(rt, rbox)
        self.assertFalse(r[0].ok)
        self.assertFalse(s[0].ok)
        self.assertIn("cancel", s[0].error)

    def test_autostart(self):
        """The terminal sees the sender's ZRQINIT in its stream and starts our receiver; and the
        receiver's ZRINIT for an upload."""
        a, b = mem_pair()
        d = self.newdir("zauto")
        st, sbox = in_thread(transfer.send, a, [self.files["Small.TXT"]], "zmodem", options=FAST)
        det = Detector()
        shown = b""
        ev = None
        while ev is None:
            chunk = b.read(3, 5)      # small reads: the trigger is split across chunks
            self.assertTrue(chunk)
            ev, n = det.feed(chunk)
            shown += chunk[:n]
        self.assertEqual(ev, "zmodem-receive")
        self.assertEqual(shown.rstrip(b"*\x18B0"), b"rz\r")
        r = transfer.receive(b, d, "zmodem", options=FAST, first_bytes=det.first_bytes)
        join(st, sbox)
        self.assertTrue(r[0].ok)
        self.assertSame("Small.TXT", r[0].path)
        # upload: the remote rz's ZRINIT arrives after some shell output
        a, b = mem_pair()
        d2 = self.newdir("zauto2")
        a.write(b"$ rz\r\n")
        rt, rbox = in_thread(transfer.receive, a, d2, "zmodem", options=FAST)
        det = Detector()
        ev = None
        while ev is None:
            chunk = b.read(5, 5)
            self.assertTrue(chunk)
            ev, n = det.feed(chunk)
        self.assertEqual(ev, "zmodem-send")
        s = transfer.send(b, [self.files["Mid.Bin"]], "zmodem", options=dict(FAST, send_rz=False),
                          first_bytes=det.first_bytes)
        r = join(rt, rbox)
        self.assertTrue(s[0].ok and r[0].ok)
        self.assertSame("Mid.Bin", r[0].path)


def hex_header(ftype, hdr=b"\0\0\0\0"):
    import binascii
    raw = bytes([ftype]) + hdr
    c = binascii.crc_hqx(raw, 0)
    return b"**\x18B" + (raw + bytes([c >> 8, c & 0xff])).hex().encode() + b"\r\x8a"


class ZmodemSessionEnd(unittest.TestCase):
    """What follows ZFIN belongs to the terminal: only "OO" is taken, if it is there at all."""

    def run_end(self, after):
        a, b = mem_pair()
        a.write(hex_header(8) + after)       # ZFIN
        res = transfer.receive(b, SCRATCH, "zmodem", options=FAST)
        return res, res.leftover + b.read(1 << 20, 0.3)

    def test_zfin_then_text(self):
        res, rest = self.run_end(b"after-transfer\r\n$ ")
        self.assertEqual(list(res), [])
        self.assertEqual(rest, b"after-transfer\r\n$ ")

    def test_zfin_oo_then_text(self):
        self.assertEqual(self.run_end(b"OOafter")[1], b"after")
        self.assertEqual(self.run_end(b"Oops")[1], b"Oops")

    @unittest.skipUnless(LRZSZ and POSIX, "lrzsz not installed")
    def test_sz_then_shell_output(self):
        os.makedirs(SCRATCH, exist_ok=True)
        d = tempfile.mkdtemp(prefix="szend-", dir=SCRATCH)
        self.addCleanup(shutil.rmtree, d, True)
        with open(os.path.join(d, "f"), "wb") as f:
            f.write(b"data")
        p = PtyProc(["sh", "-c", "sz -q f; echo after-transfer; sleep 1"], d, os.path.join(d, "log"))
        self.addCleanup(p.close)
        out = os.path.join(d, "in")
        os.makedirs(out)
        res = transfer.receive(p, out, "zmodem")
        rest = res.leftover
        end = time.monotonic() + 5
        while b"after-transfer" not in rest and time.monotonic() < end:
            rest += p.read(4096, 0.2)
        self.assertTrue(res[0].ok, res)
        self.assertIn(b"after-transfer", rest)
        p.wait(10)


class Compat(Base):
    """Behaviour the palmtop-side programs need (HP 200LX Datacomm, Windows Terminal, Qmodem, ...)."""

    def first_block(self, protocol, start=b"C"):
        a, b = mem_pair()
        st, sbox = in_thread(transfer.send, a, [self.files["Mid.Bin"]], protocol,
                             options=dict(FAST, start_timeout=3))
        b.write(start)
        blk = b.read(1, 3)
        b.write(bytes([0x18] * 5 + [0x08] * 5) + b"C>")   # Datacomm's cancel: 5 CAN, 5 BS; its prompt
        res = join(st, sbox)
        return blk, res

    def test_xmodem_block_sizes(self):
        # XMODEM-CRC answers 'C' with 128-byte blocks (Windows Terminal takes nothing else), only
        # XMODEM-1K sends 1K blocks, and no XMODEM variant sends a YMODEM block 0
        self.assertEqual(self.first_block("xmodem-crc")[0], b"\x01")
        self.assertEqual(self.first_block("xmodem")[0], b"\x01")
        self.assertEqual(self.first_block("xmodem-1k")[0], b"\x02")
        self.assertEqual(self.first_block("xmodem-1k", b"\x15")[0], b"\x01")   # checksum: 128 only

    def test_cancel_5can_5bs(self):
        blk, res = self.first_block("xmodem-crc")
        self.assertFalse(res[0].ok)
        self.assertIn("cancel", res[0].error)
        self.assertEqual(res.leftover, b"C>")        # the BSs were taken with the CANs, not the text

    def test_receiver_waits_for_slow_sender(self):
        a, b = mem_pair()
        d = self.newdir("slow")
        rt, rbox = in_thread(transfer.receive, b, d, "xmodem-crc",
                             options=dict(FAST, filename="m", start_interval=0.3))
        time.sleep(2.0)
        s = transfer.send(a, [self.files["Mid.Bin"]], "xmodem-crc", options=FAST)
        r = join(rt, rbox)
        self.assertTrue(s[0].ok and r[0].ok, (s, r))
        self.assertSame("Mid.Bin", r[0].path, padded=True)

    def test_defaults(self):
        from retroterm.transfer import xmodem
        o = xmodem._Opts({})
        self.assertGreaterEqual(o.start_timeout, 10)   # Qmodem / HyperTerminal: a long first wait
        self.assertGreaterEqual(o.timeout, 10)

    def test_zrqinit_at_once(self):
        a, b = mem_pair()
        st, sbox = in_thread(transfer.send, a, [self.files["Small.TXT"]], "zmodem",
                             options=dict(FAST, retries=1))
        got = b""
        end = time.monotonic() + 0.5
        while b"**\x18B00" not in got and time.monotonic() < end:
            got += b.read(100, 0.05)
        self.assertIn(b"**\x18B00", got)          # Term95, Procomm, HyperTerminal auto-start on it
        b.write(bytes([0x18] * 8))
        join(st, sbox)


class Ascii(Base):
    def test_upload_pacing(self):
        a, b = mem_pair()
        t = time.monotonic()
        s = transfer.send(a, [self.files["Small.TXT"]], "ascii", options={"line_delay": 0.01})
        dt = time.monotonic() - t
        self.assertTrue(s[0].ok)
        self.assertGreaterEqual(dt, 0.2)                        # 20 lines
        self.assertEqual(b.read(1 << 20, 0.1), self.data("Small.TXT").replace(b"\r\n", b"\r"))
        s = transfer.send(a, [self.files["Small.TXT"]], "ascii", options={"eol": "crlf", "char_delay": 0.0005})
        self.assertEqual(b.read(1 << 20, 0.1), self.data("Small.TXT"))

    def test_wait_char_and_capture(self):
        a, b = mem_pair()
        d = self.newdir("cap")
        rt, rbox = in_thread(transfer.receive, b, d, "ascii", options={"idle_timeout": 0.5, "filename": "c.txt"})
        s = transfer.send(a, [self.files["Small.TXT"]], "ascii", options={"eol": "crlf"})
        r = join(rt, rbox)
        self.assertTrue(s[0].ok and r[0].ok)
        self.assertSame("Small.TXT", r[0].path)
        # wait_char: one prompt per line from the "remote"
        a, b = mem_pair()
        b.write(b">" * 20)
        s = transfer.send(a, [self.files["Small.TXT"]], "ascii", options={"wait_char": ">", "wait_timeout": 0.05})
        self.assertTrue(s[0].ok)
        self.assertEqual(s.leftover, b"")

    def test_cancel(self):
        ev = threading.Event()
        a, b = mem_pair()
        threading.Timer(0.1, ev.set).start()
        s = transfer.send(a, [self.files["Small.TXT"]], "ascii", options={"line_delay": 0.05, "cancel": ev})
        self.assertFalse(s[0].ok)
        self.assertLess(s[0].bytes, 300)


class Names(unittest.TestCase):
    def test_safe_name(self):
        from retroterm.transfer.common import safe_name, dest_path
        for raw, want in (("../../etc/passwd", "passwd"), ("C:\\DOS\\COMMAND.COM", "COMMAND.COM"),
                          ("..", "download.bin"), ("CON", "_CON"), ("nul.txt", "_nul.txt"),
                          ("a:b?.txt", "b_.txt"), ("x:y.txt", "y.txt"), ("ab:c", "ab_c"), ("Mixed Case.Txt", "Mixed Case.Txt"),
                          ("trail. ", "trail"), ("x\x00y\x1b", "x_y_"), ("/abs/Name.EXT", "Name.EXT")):
            self.assertEqual(safe_name(raw), want, raw)
        os.makedirs(SCRATCH, exist_ok=True)
        d = tempfile.mkdtemp(prefix="names-", dir=SCRATCH)
        self.addCleanup(shutil.rmtree, d, True)
        p = dest_path(d, "../x.txt")
        self.assertEqual(os.path.dirname(p), os.path.realpath(d))

    def test_codepage(self):
        a, b = mem_pair()
        os.makedirs(SCRATCH, exist_ok=True)
        d = tempfile.mkdtemp(prefix="cp-", dir=SCRATCH)
        self.addCleanup(shutil.rmtree, d, True)
        src = os.path.join(d, "src")
        os.makedirs(src)
        p = os.path.join(src, "\u0424\u0430\u0439\u043b.txt")
        with open(p, "wb") as f:
            f.write(b"x")
        out = os.path.join(d, "out")
        os.makedirs(out)
        rt, rbox = in_thread(transfer.receive, b, out, "zmodem", options=dict(FAST, codepage="cp866"))
        s = transfer.send(a, [p], "zmodem", options=dict(FAST, codepage="cp866"))
        r = join(rt, rbox)
        self.assertTrue(s[0].ok and r[0].ok)
        self.assertEqual(r[0].name, "\u0424\u0430\u0439\u043b.txt")


class DetectorTest(unittest.TestCase):
    def test_split(self):
        stream = b"login ok\r\n$ sz foo\r\n" + b"**\x18B00000000000000\r\x8a\x11"
        for cut in range(1, len(stream)):
            det = Detector()
            ev1, n1 = det.feed(stream[:cut])
            if ev1:
                self.assertEqual(ev1, "zmodem-receive")
                self.assertEqual(stream[:n1], b"login ok\r\n$ sz foo\r\n")
                continue
            self.assertEqual(n1, cut)
            ev2, n2 = det.feed(stream[cut:])
            self.assertEqual(ev2, "zmodem-receive", cut)
            self.assertTrue(det.first_bytes.startswith(b"**\x18B00"))
            self.assertEqual((stream[:cut] + stream[cut:][:n2]).rstrip(b"*\x18B0"), b"login ok\r\n$ sz foo\r\n")

    def test_events(self):
        self.assertEqual(Detector().feed(b"abc**\x18B0100000023be50\r\x8a\x11")[0], "zmodem-send")
        self.assertEqual(Detector().feed(b"plain text ** not a header")[0], None)
        ev, n = Detector().feed(b"xx\x01/ S~/ @-#Y3~^>J)0___A\r")
        self.assertEqual((ev, n), ("kermit-receive", 2))
        self.assertEqual(Detector(kermit=False).feed(b"xx\x01/ S~/ @-#Y3~^>J)0___A\r")[0], None)

    def test_kermit_with_parity(self):
        """A Kermit S packet with any parity in bit 7 (C-Kermit's own S with "set parity odd" ... as
        captured from C-Kermit 10.0 on a pty); one parity across MARK LEN SEQ TYPE, else nothing."""
        from retroterm.transfer.common import add_parity
        s = b'\x019 S~/ @-#&3~^>J)0___N"U1@S\r'
        for parity in ("none", "even", "odd", "mark", "space"):
            with self.subTest(parity=parity):
                det = Detector()
                pkt = add_parity(s, parity)
                self.assertEqual(det.feed(b"$ kermit -s x\r\n" + pkt[:2])[0], None)    # split too
                ev, n = det.feed(pkt[2:])
                self.assertEqual((ev, n), ("kermit-receive", 0))
                self.assertEqual(det.first_bytes, pkt)
        self.assertEqual(bytes.fromhex("01 b9 20 d3 fe 2f 20 40")[:4], add_parity(s, "odd")[:4])
        for bad in (b"\x01\xb9\xa0S", b"\x81\xb9 S", b"\x81\x39\xa0\xd3"):      # parities mixed
            self.assertEqual(Detector().feed(b"x" + bad + b"~/ @")[0], None, bad)
        # cp866 text with bit 7 set is no trigger
        self.assertEqual(Detector().feed("Добрий день! S".encode("cp866"))[0], None)


@unittest.skipUnless(LRZSZ and POSIX, "lrzsz (sz rz sx rx sb rb) not installed")
class ZmodemLrzsz(Base):
    def test_we_send_to_rz(self):
        names = ALL + ["big.dat"]
        for flags, opts in (([], {}), (["-e"], {}), ([], {"escape_all": True}), ([], {"crc32": False}),
                            (["-w", "8192"], {"window": 8192})):
            with self.subTest(flags=flags, opts=opts):
                n = names if not flags and not opts else ALL
                res, rc, d = self.run_tool_recv(["rz", "-q"] + flags, "zmodem", n, opts)
                self.assertEqual([x.ok for x in res], [True] * len(n), res)
                self.assertEqual(rc, 0)
                for x in n:
                    self.assertSame(x, os.path.join(d, x), mtime=True)

    def test_sz_sends_to_us(self):
        names = ALL + ["big.dat"]
        for flags, opts in (([], {}), (["-e"], {}), ([], {"escape_all": True}), (["-o"], {}),
                            (["-8"], {}), (["-w", "4096"], {})):
            with self.subTest(flags=flags, opts=opts):
                n = names if not flags and not opts else ALL
                res, rc, d = self.run_tool_send(["sz", "-q"] + flags + n, "zmodem", opts)
                self.assertEqual([x.name for x in res], n, res)
                self.assertTrue(all(x.ok for x in res), res)
                self.assertEqual(rc, 0)
                for x in n:
                    self.assertSame(x, os.path.join(d, x), mtime=True)

    def test_resume_sz_to_us(self):
        data = self.data("big.dat")
        d = self.newdir("szres")
        partial(d, "big.dat", data, 300000)
        res, rc, d = self.run_tool_send(["sz", "-q", "-r", "big.dat"], "zmodem", d=d)
        self.assertTrue(res[0].ok, res)
        self.assertEqual((res[0].offset, res[0].bytes), (300000, len(data) - 300000))
        self.assertSame("big.dat", os.path.join(d, "big.dat"), mtime=True)
        # our "resume" policy with a plain sz
        partial(d, "big.dat", data, 500000)
        res, rc, d = self.run_tool_send(["sz", "-q", "big.dat"], "zmodem", {"exists": "resume"}, d=d)
        self.assertEqual((res[0].ok, res[0].offset, res[0].bytes), (True, 500000, len(data) - 500000))
        self.assertSame("big.dat", os.path.join(d, "big.dat"), mtime=True)

    def test_noise_recovery(self):
        """Line errors both ways with lrzsz: rz asks us to resend (ZRPOS), we ask sz to resend."""
        d = self.newdir("rznoise")
        p = self.tool(["rz", "-q"], d, "rznoise")
        res = transfer.send(NoisyChannel(p, Noise(7, rate=0.02, limit=5, skip=4)), [self.files["big.dat"]],
                            "zmodem")
        self.assertEqual(p.wait(60), 0)
        self.assertTrue(res[0].ok, res)
        self.assertSame("big.dat", os.path.join(d, "big.dat"), mtime=True)
        d = self.newdir("sznoise")
        p = self.tool(["sz", "-q", "big.dat"], self.src, "sznoise")
        prog = []
        res = transfer.receive(NoisyChannel(p, rx_noise=Noise(8, rate=0.05, limit=5, skip=4)), d, "zmodem",
                               progress=prog.append)
        self.assertEqual(p.wait(60), 0)
        self.assertTrue(res[0].ok, res)
        self.assertGreater(prog[-1]["errors"], 0)
        self.assertSame("big.dat", os.path.join(d, "big.dat"), mtime=True)

    def test_resume_we_send_to_rz(self):
        data = self.data("big.dat")
        for flags, opts in ((["-r"], {}), ([], {"resume": True})):
            with self.subTest(flags=flags, opts=opts):
                d = self.newdir("rzres")
                partial(d, "big.dat", data, 400000)
                res, rc, d = self.run_tool_recv(["rz", "-q"] + flags, "zmodem", ["big.dat"], opts, d=d)
                self.assertTrue(res[0].ok, res)
                self.assertEqual(rc, 0)
                # rz restarts at the last whole 1 KB of what it has
                self.assertEqual(res[0].offset, 400000 // 1024 * 1024)
                self.assertEqual(res[0].bytes, len(data) - res[0].offset)
                self.assertSame("big.dat", os.path.join(d, "big.dat"), mtime=True)


class KermitCodec(unittest.TestCase):
    def test_roundtrip(self):
        from retroterm.transfer.kermit import Codec
        rng = random.Random(3)
        data = bytes(rng.randrange(256) for _ in range(3000)) + b"\0" * 300 + b"~~~~##&&&" + b"\xff" * 5
        for qbin in (None, ord("&")):
            for rept in (None, ord("~")):
                c = Codec(ord("#"), qbin, rept)
                out = bytearray()
                i = 0
                while i < len(data):
                    enc, i2 = c.encode(data, i, 90)
                    self.assertLessEqual(len(enc), 90)
                    self.assertTrue(all(32 <= b < 127 or (b >= 160 and not qbin) for b in enc if b < 128 or not qbin))
                    out += c.decode(enc)
                    i = i2
                self.assertEqual(bytes(out), data, (qbin, rept))

    def test_corrupt_packets_rejected(self):
        """Single-byte flips in type-3 packets never pass; the other-type fallback (CHKTs differed) ends
        with the first packet that verifies."""
        from retroterm.transfer.common import Port, Progress
        from retroterm.transfer.kermit import Link, Packet
        rng = random.Random(9)
        for differ in (False, True):
            a, b = mem_pair()
            link = Link(Port(b), Progress(None, "kermit", "receive"), {})
            link.mine.chkt = 3
            link.theirs.chkt = 2 if differ else 3
            link.negotiate()
            self.assertEqual(link.chkt, 1 if differ else 3)
            link.chkt = 3
            good = link.build(5, ord("D"), bytes(rng.randrange(33, 127) for _ in range(80)), 3)
            if differ:
                a.write(good)
                self.assertIsInstance(link.read_packet(0.2), Packet)
                self.assertEqual((link.chkt, link.chk_alts), (3, set()))   # settled on type 3
            passed = 0
            for _ in range(400):
                pkt = bytearray(good)
                i = rng.randrange(2, len(pkt) - 1)
                pkt[i] = rng.choice([c for c in range(33, 127) if c != pkt[i]])
                a.write(bytes(pkt))
                p = link.read_packet(0.2)
                passed += isinstance(p, Packet)
                link.port.buf.clear()
            self.assertEqual(passed, 0)

    def test_checks(self):
        from retroterm.transfer.kermit import check3
        from retroterm.transfer.common import crc16_kermit
        self.assertEqual(crc16_kermit(b"123456789"), 0x2189)   # CRC-16/KERMIT check value
        self.assertEqual(len(check3(b"abc")), 3)


class KermitOurs(Base):
    def check_batch(self, s, r, d, names, mtime=True):
        self.assertEqual([x.ok for x in s], [True] * len(names), s)
        self.assertEqual([x.name for x in r], names, r)
        self.assertTrue(all(x.ok for x in r), r)
        for n in names:
            self.assertSame(n, os.path.join(d, n), mtime=mtime)

    def test_variants(self):
        for opts in ({}, {"check": 1}, {"check": 2}, {"eightbit": "on"}, {"repeat": False},
                     {"long_packets": False}, {"sliding_windows": False}, {"attributes": False},
                     {"window": 31, "packet_length": 9024}):
            with self.subTest(opts=opts):
                s, r, d = self.ours("kermit", ALL, opts=opts, ropts=FAST)
                self.check_batch(s, r, d, ALL, mtime=opts.get("attributes", True))

    def test_big(self):
        t = time.monotonic()
        s, r, d = self.ours("kermit", ["big.dat"])
        self.check_batch(s, r, d, ["big.dat"])
        self.assertLess(time.monotonic() - t, 30)

    def test_noise(self):
        for seed in range(1, 5):
            with self.subTest(seed=seed):
                n1, n2 = Noise(seed, rate=0.2), Noise(seed + 100, rate=0.2, short_rate=0.1)
                quick = {"timeout": 0.4, "retries": 25}
                s, r, d = self.ours("kermit", ["Mid.Bin", "ctl.bin"],
                                    opts=dict(quick, packet_length=500, window=8), ropts=dict(FAST, **quick),
                                    noise=(n1, n2))
                self.assertGreater(n1.hits + n2.hits, 0)
                self.check_batch(s, r, d, ["Mid.Bin", "ctl.bin"])

    def test_cancel(self):
        ev = threading.Event()
        a, b = mem_pair()
        d = self.newdir("kcancel")
        rt, rbox = in_thread(transfer.receive, b, d, "kermit", options=FAST)
        st, sbox = in_thread(transfer.send, a, [self.files["big.dat"]], "kermit",
                             progress=lambda e: e["bytes"] > 50000 and ev.set(),
                             options=dict(FAST, cancel=ev, progress_interval=0))
        s, r = join(st, sbox), join(rt, rbox)
        self.assertFalse(s[0].ok)
        self.assertFalse(r[0].ok)
        self.assertIn("Cancelled", r[0].error)

    def test_autostart(self):
        a, b = mem_pair()
        d = self.newdir("kauto")
        st, sbox = in_thread(transfer.send, a, [self.files["Small.TXT"]], "kermit", options=FAST)
        det = Detector()
        ev = None
        while ev is None:
            chunk = b.read(4, 5)
            self.assertTrue(chunk)
            ev, n = det.feed(chunk)
        self.assertEqual(ev, "kermit-receive")
        r = transfer.receive(b, d, "kermit", options=FAST, first_bytes=det.first_bytes)
        self.assertTrue(join(st, sbox)[0].ok)
        self.assertTrue(r[0].ok)
        self.assertSame("Small.TXT", r[0].path)


KERMIT_SET = ("set delay 0, set file names literal, set transfer mode manual, set file type binary, "
              "set file collision overwrite, "
              "set receive packet-length 4000, set window 8, set block-check 3")


@unittest.skipUnless(KERMIT and POSIX, "C-Kermit not found: sudo apt install ckermit")
class KermitCKermit(Base):
    def ck(self, cmds, action):
        return [KERMIT, "-Y", "-H", "-q", "-C", cmds + ", " + action + ", exit"]

    BOUND = {"timeout": 5, "retries": 4}

    def test_we_send_to_ckermit(self):
        names = ALL + ["big.dat"]
        for extra, opts in (("", {}), (", set window 1, set receive packet-length 90, set block-check 1", {}),
                            ("", {"eightbit": "on", "check": 2}), ("", {"repeat": False, "window": 31}),
                            (", set block-check 2", {})):
            with self.subTest(extra=extra, opts=opts):
                n = names if not extra and not opts else ALL
                res, rc, d = self.run_tool_recv(self.ck(KERMIT_SET + extra, "receive"), "kermit", n,
                                                dict(self.BOUND, **opts))
                self.assertEqual([x.ok for x in res], [True] * len(n), res)
                self.assertEqual(rc, 0)
                for x in n:
                    self.assertSame(x, os.path.join(d, x), mtime=True)

    def test_noise(self):
        """Line errors with C-Kermit both ways: NAKs, retransmissions, the window refilled."""
        d = self.newdir("cknoise")
        p = self.tool(self.ck(KERMIT_SET, "receive"), d, "cknoise")
        res = transfer.send(NoisyChannel(p, Noise(3, rate=0.05, limit=6, skip=3)), [self.files["big.dat"]],
                            "kermit", options=self.BOUND)
        self.assertEqual(p.wait(60), 0)
        self.assertTrue(res[0].ok, res)
        self.assertSame("big.dat", os.path.join(d, "big.dat"), mtime=True)
        d = self.newdir("cknoise2")
        p = self.tool(self.ck(KERMIT_SET, "send big.dat"), self.src, "cknoise2")
        prog = []
        res = transfer.receive(NoisyChannel(p, rx_noise=Noise(4, rate=0.05, limit=6, skip=3)), d, "kermit",
                               progress=prog.append, options=self.BOUND)
        self.assertEqual(p.wait(60), 0)
        self.assertTrue(res[0].ok, res)
        self.assertGreater(prog[-1]["errors"], 0)
        self.assertSame("big.dat", os.path.join(d, "big.dat"), mtime=True)

    def test_ckermit_sends_to_us(self):
        names = ALL + ["big.dat"]
        for extra, opts in (("", {}), (", set window 1, set block-check 2, set repeat counts off", {}),
                            ("", {"eightbit": "on", "packet_length": 9024, "window": 31})):
            with self.subTest(extra=extra, opts=opts):
                n = names if not extra and not opts else ALL
                res, rc, d = self.run_tool_send(self.ck(KERMIT_SET + extra, "msend " + " ".join(n)), "kermit",
                                                dict(self.BOUND, **opts))
                self.assertEqual([x.name for x in res], n, res)
                self.assertTrue(all(x.ok for x in res), res)
                self.assertEqual(rc, 0)
                for x in n:
                    self.assertSame(x, os.path.join(d, x), mtime=True)
