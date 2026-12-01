# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""retroterm host mode: a "device" on the far end of a pty uses the menu and pulls and pushes files with
lrzsz (rz, sz, rx, sx) and C-Kermit started on the pty slave, as the devices' terminal programs would;
a Telnet caller on a listening port (our own client and receiver); a modem that rings; the password; the
transfer log records.

    python3 -m unittest tests.test_host
"""
import json
import os
import pty
import select
import shutil
import subprocess
import tempfile
import threading
import time
import tty
import unittest

from dosscreen.model import Screen
from llra.codepage import Codepage
from retroterm import host
from retroterm.terminal import Terminal
from tests.test_transfer import KERMIT, LRZSZ, mem_pair

SCRATCH = os.path.join(tempfile.gettempdir(), "linkback-tests", "host")


class MasterChannel:
    """Our side of a pty (the host's line)."""
    kind = "pty"
    seven_bit = False

    def __init__(self, fd):
        self.fd = fd

    def describe(self):
        return "pty"

    def line_info(self):
        return {"type": "pty", "target": "test"}

    def read(self, n, timeout):
        r, _, _ = select.select([self.fd], [], [], max(0.0, timeout))
        if not r:
            return b""
        try:
            return os.read(self.fd, n)
        except OSError:
            raise ConnectionError("pty closed") from None

    def write(self, data):
        data = memoryview(bytes(data))
        while data:
            k = os.write(self.fd, data)
            data = data[k:]

    def flush_input(self):
        while self.read(65536, 0):
            pass

    def close(self):
        pass


class Device:
    """The caller's side: types into the slave, reads the host's screen, starts programs on the slave."""

    def __init__(self, fd, cwd, logdir):
        self.fd, self.cwd, self.logdir = fd, cwd, logdir
        self.seen = b""

    def type(self, text):
        os.write(self.fd, text.encode("latin-1"))

    def until(self, text, timeout=20):
        want = text.encode("latin-1")
        end = time.monotonic() + timeout
        while want not in self.seen:
            r, _, _ = select.select([self.fd], [], [], 0.2)
            if r:
                self.seen += os.read(self.fd, 4096)
            if time.monotonic() > end:
                raise AssertionError("no %r from the host; got %r" % (text, self.seen[-400:]))
        i = self.seen.index(want) + len(want)
        out, self.seen = self.seen[:i], self.seen[i:]
        return out

    def run(self, argv, name):
        with open(os.path.join(self.logdir, name + ".log"), "wb") as log:
            p = subprocess.Popen(argv, stdin=self.fd, stdout=self.fd, stderr=log, cwd=self.cwd)
            return p.wait(90)


def make_files(d):
    os.makedirs(d, exist_ok=True)
    files = {"Mid.Bin": os.urandom(5000), "Small.TXT": b"Hello\r\n" * 40, "big.dat": os.urandom(200000),
             "Other.doc": b"x" * 10}
    for n, data in files.items():
        with open(os.path.join(d, n), "wb") as f:
            f.write(data)
    return files


class Base(unittest.TestCase):
    def setUp(self):
        os.makedirs(SCRATCH, exist_ok=True)
        self.root = tempfile.mkdtemp(prefix=self.id().rsplit(".", 1)[-1] + "-", dir=SCRATCH)
        self.addCleanup(shutil.rmtree, self.root, True)
        self.served = os.path.join(self.root, "served")
        self.files = make_files(self.served)
        self.dev = os.path.join(self.root, "device")
        os.makedirs(self.dev)
        self.logs = os.path.join(self.root, "logs")

    def terminal(self, conn, emulation="ansi"):
        return Terminal(conn, Screen(), Codepage("cp437"), emulation, download_dir=self.served,
                        log_dir=self.logs)

    def records(self):
        p = os.path.join(self.logs, "transfers.jsonl")
        if not os.path.exists(p):
            return []
        with open(p) as f:
            return [json.loads(line) for line in f if line.strip()]


@unittest.skipUnless(LRZSZ and os.name == "posix", "lrzsz not installed")
class HostPty(Base):
    def test_device_with_lrzsz(self):
        master, slave = pty.openpty()
        tty.setraw(slave)
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        term = self.terminal(MasterChannel(master))
        job = {"kind": "host", "line": host.DirectLine(term.conn), "calls": 1, "password": "s3cret"}
        t = threading.Thread(target=term.run_host, args=(job,), daemon=True)
        t.start()
        dev = Device(slave, self.dev, self.root)
        dev.type("\r")
        dev.until("Password: ")
        dev.type("wrong\r")
        dev.until("Wrong password.")
        dev.until("Password: ")
        dev.type("s3cret\r")
        dev.until("Choice: ")
        dev.type("f")
        listing = dev.until("Choice: ")
        for n in self.files:
            self.assertIn(n.encode(), listing)
        # ZMODEM download: rz on the device starts on our ZRQINIT
        dev.type("d")
        dev.until("wildcards allowed: ")
        dev.type("*.bin big.dat\r")
        dev.until("Esc: back)? ")
        dev.type("z")
        self.assertEqual(dev.run(["rz", "-q"], "rz"), 0)
        dev.until("2 file(s) transferred")
        dev.until("Choice: ")
        for n in ("Mid.Bin", "big.dat"):
            with open(os.path.join(self.dev, n), "rb") as f:
                self.assertEqual(f.read(), self.files[n], n)
        # ZMODEM upload: the device's sz; its -y (ZMCLOB, replace) onto a name that is here is not
        # honoured: the folder keeps its file, the upload gets a new name
        with open(os.path.join(self.dev, "up.zm"), "wb") as f:
            f.write(b"zmodem upload\n" * 100)
        with open(os.path.join(self.served, "up.zm"), "wb") as f:
            f.write(b"ours")
        dev.type("u")
        dev.until("Esc: back)? ")
        dev.type("z")
        dev.until("upload (send) now.")
        self.assertEqual(dev.run(["sz", "-q", "-y", "up.zm"], "sz"), 0)
        dev.until("1 file(s) transferred")
        dev.until("Choice: ")
        with open(os.path.join(self.served, "up.zm"), "rb") as f:
            self.assertEqual(f.read(), b"ours")
        with open(os.path.join(self.served, "up.1.zm"), "rb") as f:
            self.assertEqual(f.read(), b"zmodem upload\n" * 100)
        # XMODEM-CRC download (Windows Terminal style: the device starts its receive first)
        dev.type("d")
        dev.until("allowed: ")
        dev.type("small.txt\r")
        dev.until("back)? ")
        dev.type("x")
        dev.until("receive) now.")
        self.assertEqual(dev.run(["rx", "-q", "-c", "got.txt"], "rx"), 0)
        dev.until("1 file(s) transferred")
        dev.until("Choice: ")
        with open(os.path.join(self.dev, "got.txt"), "rb") as f:
            got = f.read()
        self.assertEqual(got[:len(self.files["Small.TXT"])], self.files["Small.TXT"])
        # XMODEM-1K upload: the name is asked
        dev.type("u")
        dev.until("back)? ")
        dev.type("1")
        dev.until("store it under: ")
        dev.type("x1k.bin\r")
        dev.until("upload (send) now.")
        self.assertEqual(dev.run(["sx", "-q", "-k", "up.zm"], "sx"), 0)
        dev.until("1 file(s) transferred")
        dev.until("Choice: ")
        with open(os.path.join(self.served, "x1k.bin"), "rb") as f:
            self.assertTrue(f.read().startswith(b"zmodem upload\n" * 100))
        dev.type("g")
        dev.until("Goodbye.")
        t.join(20)
        self.assertFalse(t.is_alive())
        self.assertEqual(len(term.host_calls), 1)
        recs = self.records()
        self.assertEqual(sorted(r["protocol"] for r in recs if r.get("result") == "ok" or r.get("ok")),
                         sorted(["zmodem", "zmodem", "zmodem", "xmodem-crc", "xmodem-1k"]), recs)

    @unittest.skipUnless(KERMIT, "C-Kermit not installed")
    def test_device_kermit_server(self):
        master, slave = pty.openpty()
        tty.setraw(slave)
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        term = self.terminal(MasterChannel(master), "vt100")
        job = {"kind": "host", "line": host.DirectLine(term.conn), "calls": 1}
        t = threading.Thread(target=term.run_host, args=(job,), daemon=True)
        t.start()
        dev = Device(slave, self.dev, self.root)
        dev.type("\r")
        dev.until("Choice: ")
        dev.type("k")
        dev.until("FINISH (or BYE) ends it.")
        rc = dev.run([KERMIT, "-Y", "-H", "-q", "-l", "/dev/fd/0", "-b", "38400", "-C",
                      "set carrier-watch off, set flow none, robust, get Mid.Bin, finish, exit"], "kermit")
        self.assertEqual(rc, 0)
        dev.until("1 file(s) transferred")
        dev.until("Choice: ")
        dev.type("g")
        t.join(20)
        with open(os.path.join(self.dev, "Mid.Bin"), "rb") as f:
            self.assertEqual(f.read(), self.files["Mid.Bin"])


class HostTelnet(Base):
    def test_listener(self):
        from retroterm import transfer
        from retroterm.telnet import TelnetConnection
        line = host.Listener("127.0.0.1", 0)
        self.addCleanup(line.close)
        term = self.terminal(None)
        job = {"kind": "host", "line": line, "calls": 1, "password": "pw"}
        t = threading.Thread(target=term.run_host, args=(job,), daemon=True)
        t.start()
        c = TelnetConnection("127.0.0.1", line.addr[1])
        self.addCleanup(c.close)
        seen = b""

        def until(text, timeout=10):
            nonlocal seen
            end = time.monotonic() + timeout
            while text.encode() not in seen:
                seen += c.read(4096, 0.2)
                self.assertLess(time.monotonic(), end, seen)
            i = seen.index(text.encode()) + len(text)
            out, seen = seen[:i], seen[i:]
            return out
        until("Password: ")
        c.write(b"pw\r\n")                 # a Telnet client's Enter: CR LF
        until("Choice: ")
        self.assertIn(1, c.him)            # the server echoes (WILL ECHO accepted)
        c.write(b"d")
        until("allowed: ")
        c.write(b"Small.TXT\r\n")           # the LF after the CR must not pick the default protocol
        until("back)? ")
        c.write(b"y")
        until("Ymodem\r\n")
        d = os.path.join(self.root, "telnet-dl")
        os.makedirs(d)
        res = transfer.receive(c, d, "ymodem", options={"timeout": 5})
        self.assertTrue(res[0].ok, res)
        with open(os.path.join(d, "Small.TXT"), "rb") as f:
            self.assertEqual(f.read(), self.files["Small.TXT"])
        until("Choice: ")
        c.write(b"g")
        until("Goodbye.")
        t.join(10)
        self.assertFalse(t.is_alive())


class HostModem(Base):
    def test_ring_ata_connect(self):
        a, b = mem_pair()           # a: our serial line, b: the modem
        a.describe = lambda: "modem"
        a.hangups = 0

        def hangup():
            a.hangups += 1
        a.hangup = hangup
        line = host.ModemLine(a, "ring")
        cancel = threading.Event()
        out = {}

        def run():
            out["calls"] = host.run_host(line, self.served, Codepage("cp437"), "tty", calls=1, cancel=cancel.is_set)
        t = threading.Thread(target=run, daemon=True)
        t.start()
        b.write(b"\r\nRING\r\n")
        buf = b""
        end = time.monotonic() + 5
        while b"ATA\r" not in buf and time.monotonic() < end:
            buf += b.read(100, 0.2)
        self.assertIn(b"ATA\r", buf)
        b.write(b"\r\nCONNECT 2400/ARQ\r\n")
        buf = b""
        while b"Choice: " not in buf and time.monotonic() < end + 5:
            buf += b.read(4096, 0.2)
        self.assertNotIn(b"\x1b", buf)     # TTY: no escape sequences
        self.assertEqual(line.connect, "CONNECT 2400/ARQ")
        b.write(b"g")
        t.join(5)
        self.assertEqual(out["calls"][0][0], "goodbye")
        self.assertEqual(a.hangups, 1)

    def test_paths_stay_inside(self):
        a, b = mem_pair()
        s = host.Session(a, self.served, Codepage("cp437"), "ansi")
        t = threading.Thread(target=s.run, daemon=True)
        t.start()
        b.write(b"d../../etc/passwd\r")
        buf = b""
        end = time.monotonic() + 5
        while b"No such file here." not in buf and time.monotonic() < end:
            buf += b.read(4096, 0.2)
        self.assertIn(b"No such file here.", buf)
        b.write(b"g")
        t.join(5)
        self.assertFalse(t.is_alive())

    def test_caller_gone_on_write(self):
        """A call whose line fails on a write (the caller dropped it) ends that call only: it is ended on
        the line and the host answers the next call."""
        class Gone:
            closed = False

            def describe(self):
                return "gone"

            def read(self, n, timeout):
                return b""

            def write(self, data):
                raise BrokenPipeError("the caller went away")

        class TwoCalls(host.Line):
            def __init__(self):
                self.calls, self.ended = [Gone(), Gone()], []

            def describe(self):
                return "test"

            def wait_call(self, cancel):
                return self.calls.pop(0) if self.calls else None

            def end_call(self, ch):
                self.ended.append(ch)
        line = TwoCalls()
        done = host.run_host(line, self.served, Codepage("cp437"), "ansi", calls=2)
        self.assertEqual(len(done), 2)
        self.assertEqual(len(line.ended), 2)
        self.assertIn("went away", done[0][0])


if __name__ == "__main__":
    unittest.main()
