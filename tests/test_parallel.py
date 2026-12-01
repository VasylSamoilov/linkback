# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""The parallel 4-BIT link over the simulated LapLink cable (llra/parport.FakeCable).

- The byte and block primitives against literal line sequences from docs/protocols/laplink-ra-parallel.md
  §3 and §4, both roles, so a mistake made the same way at both ends cannot pass.
- A scripted DOS-style peer written from the protocol document (wake pulses, single-write data words
  with junk on D5..D7, a late timer poll), sending and receiving a hello.
- Two of our Links: hello, frames of 1, odd and 1000h bytes, collisions; then a Session with our client
  and our FolderServer, as tests/test_loop.py does over a socket pair.
- The ppdev and InpOut32 backends with stand-ins for ioctl and the DLL.

Nothing here touches a real port."""
import io
import os
import random
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from llra import parport
from llra.files import Palmtop
from llra.link import CK_SUM8, Link, block_header, build_parallel_hello, trailer
from llra.parallel import ParallelTransport
from llra.parport import FakeCable, InpoutPort, PpdevPort
from llra.server import FolderServer
from llra.session import Session


def pair(**kw):
    cable = FakeCable()
    return cable, ParallelTransport(cable.a, **kw), ParallelTransport(cable.b, **kw)


def nibbles_out(b):
    """Our writes for one block byte: low nibble then D4 = 0, high nibble then D4 = 1."""
    return [b | 0xF0, (b & 0x0F) | 0xE0, b >> 4, (b >> 4) | 0xF0]


def run(fn, *args):
    out = {}

    def body():
        try:
            out["v"] = fn(*args)
        except Exception as e:          # noqa: BLE001 - reported to the test thread
            out["e"] = e
    t = threading.Thread(target=body, daemon=True)
    t.start()
    return t, out


class Ioctls(unittest.TestCase):
    @unittest.skipUnless(parport._ioc_layout()[3] == 14, "generic _IOC layout only")
    def test_numbers_match_linux_ppdev_h(self):
        # printed by a C program built against /usr/include/linux/ppdev.h on x86-64 (2026-11-26)
        want = {"PPSETMODE": 0x40047080, "PPRSTATUS": 0x80017081, "PPRCONTROL": 0x80017083,
                "PPWCONTROL": 0x40017084, "PPRDATA": 0x80017085, "PPWDATA": 0x40017086, "PPCLAIM": 0x708B,
                "PPRELEASE": 0x708C, "PPEXCL": 0x708F, "PPDATADIR": 0x40047090, "IEEE1284_MODE_COMPAT": 0x100}
        self.assertEqual({k: getattr(parport, k) for k in want}, want)

    def test_import_is_lazy(self):
        """No fcntl or ctypes at import time, so the module loads on Windows and Linux alike."""
        code = ("import sys; sys.modules['fcntl'] = None; sys.modules['ctypes'] = None; "
                "import llra.parport, llra.parallel, llra.transport; print('ok')")
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                           cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        self.assertEqual(r.stdout.strip(), "ok", r.stderr)

    def test_ppdev_order(self):
        calls = []

        def ioctl(fd, req, arg=0, mutate=False):
            calls.append((req, bytes(arg) if isinstance(arg, (bytes, bytearray)) else arg))
            if req == parport.PPRSTATUS:
                arg[0] = 0x87
            return 0
        fake_fcntl = mock.MagicMock(ioctl=ioctl)
        with mock.patch.dict(sys.modules, {"fcntl": fake_fcntl}), mock.patch("os.open", return_value=99), \
                mock.patch("os.close"):
            p = PpdevPort("/dev/parport0")
            p.claim()
            p.write_control(0x04)
            p.write_data(0xFF)
            self.assertEqual(p.read_status(), 0x87)
            p.close()
        reqs = [c[0] for c in calls]
        self.assertEqual(reqs, [parport.PPEXCL, parport.PPCLAIM, parport.PPSETMODE, parport.PPDATADIR,
                                parport.PPWCONTROL, parport.PPWDATA, parport.PPRSTATUS, parport.PPRELEASE])
        self.assertEqual(calls[2][1], struct.pack("i", 0x100))
        self.assertEqual(calls[3][1], struct.pack("i", 0))
        self.assertEqual(calls[4][1], b"\x04")
        self.assertEqual(calls[5][1], b"\xff")

    def test_inpout(self):
        class Dll:
            def __init__(self):
                self.io = []
                self.regs = {0x378: 0, 0x379: 0x7F, 0x37A: 0}

            def IsInpOutDriverOpen(self):
                return 1

            def DlPortWritePortUchar(self, port, v):
                self.io.append((port, v))
                self.regs[port] = v

            def DlPortReadPortUchar(self, port):
                return self.regs[port]
        d = Dll()
        p = InpoutPort(0x378, dll=d)
        p.write_data(0x5A)
        p.write_control(0x24)           # C5 is ours to set, through data_dir only
        p.data_dir(True)
        self.assertEqual(p.read_status(), 0x7F)
        self.assertEqual(d.io, [(0x378, 0x5A), (0x37A, 0x04), (0x37A, 0x24)])

    def test_inpout_dll_missing_on_windows(self):
        import ctypes

        def nodll(name):
            raise OSError(f"could not find {name}")
        with mock.patch.object(ctypes, "WinDLL", nodll, create=True), \
                mock.patch.dict(os.environ, {"INPOUT_DLL": ""}):
            with self.assertRaises(parport.PortError) as cm:
                parport.InpoutPort(0x378)
        self.assertIn("inpout32.dll", str(cm.exception))
        self.assertIn("highrez", str(cm.exception))

    def test_inpout_missing(self):
        if sys.platform == "win32":
            self.skipTest("Windows may have the DLL")
        with self.assertRaises(parport.PortError) as cm:
            parport.open_port("lpt:0x378")
        self.assertIn("Windows", str(cm.exception))


class Primitives(unittest.TestCase):
    def test_cable(self):
        c = FakeCable()
        c.a.write_data(0xEF)            # nibble 1111, D4 = 0
        self.assertEqual(c.b.read_status(), 0xFF)
        c.a.write_data(0x15)            # nibble 0101, D4 = 1
        self.assertEqual(c.b.read_status(), (5 << 3) | 0x07)

    def test_t_byte_both_ways(self):
        for t in (0x12, 0x30, 0x05):
            cable, a, b = pair()
            cable.a.record = cable.b.record = True
            th, out = run(a.send_t, t)
            self.assertEqual(b.read_byte(1), t)
            th.join(2)
            self.assertTrue(out.get("v"), out)
            self.assertEqual(cable.a.log, [t | 0xF0, (t & 0x0F) | 0xE0, t >> 4, (t >> 4) | 0xF0, 0xFF])
            self.assertEqual(cable.b.log, [0x0F, 0xFF])

    def test_r_then_block_odd(self):
        """Receiver: R, then F0h; sender: the block with a pad byte. Literal sequences."""
        cable, a, b = pair()
        data = b"\xa5\x3c\x01"
        hdr = block_header(0x41, len(data))
        tr = trailer(CK_SUM8, 2, 0x41, data)
        cable.a.record = cable.b.record = True

        def receiver():
            assert b.send_r(0x91)
            return b.read_block(1)
        th, out = run(receiver)
        self.assertEqual(a.read_byte(1), 0x91)
        self.assertTrue(a.send_block(hdr, data, tr))
        th.join(2)
        self.assertEqual(out.get("v"), (0x41, data, tr), out)
        sent = hdr + data + b"\0" + tr
        self.assertEqual(cable.a.log, [0x0F, 0xFF] + sum((nibbles_out(x) for x in sent), []) + [0xF0, 0xFF])
        self.assertEqual(cable.b.log, [0xF1, 0xE1, 0x09, 0xF9, 0xF0] + [0x00, 0xF0] * len(sent) + [0xFF])

    def test_collision(self):
        """Both start a T at once: each sees the other's channel nibble, not 1111, and backs off."""
        cable, a, b = pair(hold=0.05)
        barrier = threading.Barrier(2)

        def go(tp, t):
            barrier.wait()
            return tp.send_t(t)
        ta, oa = run(go, a, 0x02)
        tb, ob = run(go, b, 0x13)
        ta.join(2)
        tb.join(2)
        self.assertFalse(oa["v"] and ob["v"])
        self.assertEqual(cable.a.data, 0xFF)
        self.assertEqual(cable.b.data, 0xFF)

    def test_stuck_strobe(self):
        cable = FakeCable()
        cable.b.data = 0x00                     # a peer holding D4 = 0 (off, calibrating, a printer)
        a = ParallelTransport(cable.a)
        t0 = time.monotonic()
        self.assertIsNone(a.read_byte(0.3))
        self.assertLess(time.monotonic() - t0, 0.6)
        link = Link(a)
        with self.assertRaises(TimeoutError) as cm:
            link.establish(0.5)
        self.assertIn("strobe", str(cm.exception))


# ---- a DOS-style peer written from the protocol document's description of the DOS side, not from our engine

class Dos:
    def __init__(self, port, poll_delay=0.03, tick=None):
        self.p = port
        self.poll_delay = poll_delay       # the timer poll: DOS sees a strobe only on its next tick
        self.tick = tick                    # set: the tick-sampled poll model instead (poll_strobe)
        self.last = 0

    def poll_strobe(self, timeout=3.0):
        """The DOS side's timer poll: the callback runs only when bit 7 differs from the
        previous tick's sample, stored before the callback. On a falling edge the receive waits 2000h
        polls for a strobe and is usually wasted."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            time.sleep(self.tick)
            s = self.st() & 0x80
            if s == self.last:
                continue
            self.last = s
            if s or self.p.wait_status(0x80, 0x80, 0.002) is not None:
                return
        raise TimeoutError("DOS peer: its poll saw no strobe")

    def st(self):
        return self.p.read_status()

    def wait(self, mask, want, timeout=1.0):
        if self.p.wait_status(mask, want, timeout) is None:
            raise TimeoutError(f"DOS peer: status never {want:02x}/{mask:02x}")

    def wake(self):                         # wake pulses
        for _ in range(4):
            for v in (0xFC,) * 4 + (0xF4,) * 4:
                self.p.write_data(v)

    def send_byte(self, b, check=True):     # one byte, 4-BIT
        if self.st() & 0x80:
            raise RuntimeError("peer strobing")
        self.wake()
        self.p.write_data(b | 0xF0)
        self.p.write_data((b | 0xF0) & 0xEF)
        self.wait(0xF8 if check else 0x80, 0xF8 if check else 0x80)
        self.p.write_data((b >> 4) & 0xEF)
        self.p.write_data(((b >> 4) & 0xEF) | 0xF0)
        self.wait(0xF8 if check else 0x80, 0x78 if check else 0x00)
        self.p.write_data(0xFF)

    def recv_byte(self):                    # from the poll callback
        if self.tick:
            self.poll_strobe()
        else:
            self.wait(0x80, 0x80)
            time.sleep(self.poll_delay)
        self.p.write_data(0xFF)
        lo = (self.st() << 1 & 0xFF) >> 4
        self.p.write_data(0x0F)
        self.wait(0x80, 0x00)
        hi = (self.st() << 1) & 0xF0
        self.p.write_data(0xFF)
        return hi | lo

    def block_byte_out(self, b, word=False):    # header/trailer form, or a data word byte
        if word:
            self.p.write_data((b & 0x0F) | 0x60)            # D = lo with D4 = 0, junk on D5..D7
        else:
            self.p.write_data(b | 0xF0)
            self.p.write_data((b | 0xF0) & 0xEF)
        self.wait(0x80, 0x80)
        if word:
            self.p.write_data((b >> 4) | 0x10 | 0xA0)       # D4 = 1, junk above
        else:
            self.p.write_data((b >> 4) & 0xEF)
            self.p.write_data(((b >> 4) & 0xEF) | 0xF0)
        self.wait(0x80, 0x00)

    def block_byte_in(self):                # block receive: ack 00h / F0h
        self.wait(0x80, 0x80)
        lo = (self.st() << 1 & 0xFF) >> 4
        self.p.write_data(0x00)
        self.wait(0x80, 0x00)
        hi = (self.st() << 1) & 0xF0
        self.p.write_data(0xF0)
        return hi | lo

    def send_frame(self, t, h1, data, tr):
        self.send_byte(t)
        r = self.recv_byte()
        assert r & 0xC7 == 0x80 | (t >> 4), hex(r)
        for b in block_header(h1, len(data)):
            self.block_byte_out(b)
        padded = data + (b"\x77" if len(data) & 1 else b"")    # the pad is whatever is in memory
        for b in padded:
            self.block_byte_out(b, word=True)
        for b in tr:
            self.block_byte_out(b)
        self.p.write_data(0xF0)

    def recv_frame(self, ntrail):
        t = self.recv_byte()
        self.wake()
        r = 0x80 | (t & 0x0F) << 3 | t >> 4
        self.send_byte(r, check=False)
        self.p.write_data(0xF0)
        hdr = [self.block_byte_in() for _ in range(4)]
        ln = hdr[1] << 8 | hdr[2]
        body = bytes(self.block_byte_in() for _ in range((ln + 1) & ~1))
        tr = bytes(self.block_byte_in() for _ in range(ntrail))
        self.p.write_data(0xF0)
        return t, hdr, body[:ln], tr


class AgainstDosPeer(unittest.TestCase):
    def test_dos_hello_to_us(self):
        cable = FakeCable()
        ours = ParallelTransport(cable.a)
        link = Link(ours)
        hello = build_parallel_hello()
        dos = Dos(cable.b)
        cable.a.record = True
        th, out = run(dos.send_frame, 0x30, 0x01, hello, trailer(CK_SUM8, 3, 0x01, hello))
        self.assertIsNone(link.poll(2))         # a hello is consumed by the link
        th.join(2)
        self.assertNotIn("e", out)
        self.assertEqual(link.peer_hello, hello)
        self.assertEqual(link.stats["bad"], 0)
        n = 4 + len(hello) + 1
        self.assertEqual(cable.a.log, [0x0F, 0xFF, 0xF3, 0xE3, 0x08, 0xF8, 0xF0] + [0x00, 0xF0] * n + [0xFF])

    def test_dos_odd_frame_to_us(self):
        cable = FakeCable()
        link = Link(ParallelTransport(cable.a))
        link.connected = True
        data = bytes(range(1, 8))               # 7 bytes: one pad byte on the wire
        th, out = run(Dos(cable.b).send_frame, 0x02, 0x40, data, trailer(CK_SUM8, 0, 0x40, data))
        f = link.poll(2)
        th.join(2)
        self.assertNotIn("e", out)
        self.assertEqual(f, (0x02, 0x40, data))

    def test_dos_h1_low_nibble_1111(self):
        """DOS starts h1 right after its FFh ack of our R; with h1 = 4Fh the lines then look like its 0Fh
        ack, so we rely on ack_grace."""
        for _ in range(5):
            cable = FakeCable()
            link = Link(ParallelTransport(cable.a))
            link.connected = True
            data = b"\x10\x20\x30"
            th, out = run(Dos(cable.b, poll_delay=0.005).send_frame, 0x13, 0x4F, data,
                          trailer(CK_SUM8, 1, 0x4F, data))
            f = link.poll(2)
            th.join(2)
            self.assertNotIn("e", out)
            self.assertEqual(f, (0x13, 0x4F, data))

    def test_reply_right_after_a_dos_frame(self):
        """Our ACK right after DOS's frame: DOS's poll took our R, so its stored bit 7 is 1 and it sees our
        T only after a tick has sampled the line idle. poll_gap waits for that; without it T times out
        once and goes through on a retry."""
        data = b"\x11\x22\x33\x44\x55"
        ack = b"\x00\x00\x23\x00\x03"
        for gap, retried in ((0.06, False), (0.0, True)):
            cable = FakeCable()
            link = Link(ParallelTransport(cable.a, poll_gap=gap))
            link.connected = True
            dos = Dos(cable.b, tick=0.02)

            def script():
                dos.send_frame(0x02, 0x40, data, trailer(CK_SUM8, 0, 0x40, data))
                return dos.recv_frame(1)
            th, out = run(script)
            self.assertEqual(link.poll(2), (0x02, 0x40, data))
            self.assertTrue(link.send(0x13, 0x00, ack))
            th.join(5)
            self.assertNotIn("e", out)
            self.assertEqual(out["v"][2], ack)
            self.assertEqual(link.stats["t_retry"] > 0, retried, (gap, link.stats))

    def test_our_hello_to_dos(self):
        cable = FakeCable()
        link = Link(ParallelTransport(cable.a))
        hello = build_parallel_hello()
        dos = Dos(cable.b)
        th, out = run(dos.recv_frame, 1)
        self.assertTrue(link.send(0x30, 0x01, hello, attempts=1))
        th.join(2)
        t, hdr, body, tr = out["v"]
        self.assertEqual((t, bytes(hdr), body, tr),
                         (0x30, block_header(0x01, 0x2E), hello, trailer(CK_SUM8, 3, 0x01, hello)))
        self.assertEqual(struct.unpack_from("<HHHHHHHH", body, 0x16), (0, 2, 1, 0, 0x46, 1, 0xFFFF, 0xFFFF))
        self.assertEqual(body[4], 0)
        self.assertEqual(struct.unpack_from("<H", body, 0x0C)[0], 0x1000)


class TwoLinks(unittest.TestCase):
    def connect(self):
        cable, a, b = pair()
        la, lb = Link(a), Link(b)
        th, out = run(lb.establish, 10)
        la.establish(10)
        th.join(10)
        self.assertNotIn("e", out)
        self.assertTrue(la.connected and lb.connected)
        self.assertEqual(la.line, "parallel 4-BIT")
        return la, lb

    def test_frames(self):
        la, lb = self.connect()
        rnd = random.Random(7)
        frames = [bytes(rnd.randrange(256) for _ in range(n)) for n in (1, 3, 0x7FF, 0x800, 0x1000)]
        got = []

        def recv():
            end = time.monotonic() + 30
            while len(got) < len(frames) and time.monotonic() < end:
                f = lb.poll(0.5)
                if f:
                    got.append(f[2])
        th, out = run(recv)
        for d in frames:
            self.assertTrue(la.send(0x02, 0x40, d))
        th.join(30)
        self.assertEqual(got, frames)
        self.assertEqual(la.stats["bad"] + lb.stats["bad"], 0)

    def test_both_send_at_once(self):
        la, lb = self.connect()
        n = 15
        res = {}

        def side(link, chan, key):
            got = []
            for i in range(n):
                if not link.send(chan, 0x40, bytes([key, i]) * 3):
                    raise AssertionError("send failed")
                while link.inbox:
                    got.append(link.inbox.pop(0)[2])
            end = time.monotonic() + 20
            while len(got) < n and time.monotonic() < end:
                f = link.poll(0.2)
                if f:
                    got.append(f[2])
            # keep answering until the other side has all of ours too
            end = time.monotonic() + 5
            while time.monotonic() < end and not res.get(key ^ 1):
                f = link.poll(0.05)
                if f:
                    got.append(f[2])
            res[key] = got
        ta, oa = run(side, la, 0x02, 0)
        tb, ob = run(side, lb, 0x03, 1)
        ta.join(40)
        tb.join(40)
        self.assertNotIn("e", oa)
        self.assertNotIn("e", ob)
        self.assertEqual(res[0], [bytes([1, i]) * 3 for i in range(n)])
        self.assertEqual(res[1], [bytes([0, i]) * 3 for i in range(n)])


class SessionOverCable(unittest.TestCase):
    def test_client_and_server(self):
        folder = tempfile.mkdtemp(prefix="llra-lpt-")
        try:
            self._run(folder)
        finally:
            shutil.rmtree(folder)

    def _run(self, folder):
        data = bytes(random.Random(2).randrange(256) for _ in range(6001))     # odd: a padded last frame
        with open(os.path.join(folder, "data.bin"), "wb") as f:
            f.write(data)
        cable, ta, tb = pair()
        a = Session(Link(ta), "CLIENT")
        b = Session(Link(tb), "SERVER", server=FolderServer({"E": folder}))
        errors = []

        def run_b():
            try:
                b.connect(30)
                b.start_background()
            except Exception as e:      # noqa: BLE001
                errors.append(e)
        tb_thread = threading.Thread(target=run_b, daemon=True)
        tb_thread.start()
        a.connect(30)
        end = time.monotonic() + 30
        while tb_thread.is_alive() and time.monotonic() < end:
            a.serve()
            a.pump(0.1)
        self.assertFalse(errors, errors)
        self.assertEqual(a.peer_drives, {"E": "E:\\"})
        pt = Palmtop(a)
        self.assertEqual([e.name for e in pt.listdir("E:\\")], ["DATA.BIN"])
        out = io.BytesIO()
        pt.read_file("E:\\DATA.BIN", out)
        self.assertEqual(out.getvalue(), data)
        pt.write_file("E:\\BACK.BIN", io.BytesIO(data[::-1]))
        self.assertEqual(open(os.path.join(folder, "back.bin"), "rb").read(), data[::-1])
        a.close()
        b.closed = True


if __name__ == "__main__":
    unittest.main()
