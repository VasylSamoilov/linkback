# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""Flow control: the choices, the line text, the live state (CTS low with output pending, a driver's
output not draining, our XON/XOFF on a pty pair), and XON/XOFF suspended for binary transfers."""
import os
import tempfile
import threading
import time
import unittest

from retroterm import flow
from retroterm.connection import Connection, SoftFlowConnection


class FakeSerial:
    def __init__(self, cts=True, dsr=True, out_waiting=0):
        self.cts, self.dsr, self.out_waiting = cts, dsr, out_waiting


class FakeLine(Connection):
    def __init__(self, f, ser=None, soft=None):
        self.f, self.ser, self.soft = f, ser, soft

    def flow_probe(self):
        return {"flow": self.f, "ser": self.ser, "soft": self.soft}


class Clock:
    t = 100.0

    def __call__(self):
        return self.t


class Choices(unittest.TestCase):
    def test_parse_and_text(self):
        self.assertEqual([flow.parse_flow(x) for x in ("RTS/CTS+XON/XOFF", "xonxoff,dsrdtr", None, "rtscts")],
                         ["rtscts+xonxoff", "dsrdtr+xonxoff", "none", "rtscts"])
        self.assertRaises(ValueError, flow.parse_flow, "rtscts+dsrdtr")
        serial = {"type": "serial", "target": "/dev/ttyUSB0", "baud": 19200, "data_bits": 8, "parity": "none",
                  "stop_bits": 1, "flow": "rtscts+xonxoff"}
        self.assertEqual(flow.line_text(serial), "/dev/ttyUSB0 · 19200 8N1 · RTS/CTS+XON/XOFF")
        self.assertEqual(flow.line_text(dict(serial, flow="none")), "/dev/ttyUSB0 · 19200 8N1 · no flow")
        self.assertEqual(flow.line_text({"type": "telnet", "target": "bbs:23", "telnet_binary": True}),
                         "bbs:23 · Telnet binary · no flow")
        self.assertEqual(flow.line_text({"type": "dosbox", "target": "127.0.0.1:7101", "flow": "xonxoff",
                                         "soft_flow": True}),
                         "127.0.0.1:7101 · DOSBox nullmodem · XON/XOFF (software)")
        self.assertEqual(flow.line_text({"type": "parallel", "target": "parport:/dev/parport0", "mode": "4-bit"}),
                         "parport:/dev/parport0 · parallel 4-bit")


class Monitor(unittest.TestCase):
    def test_cts_low_with_output_pending(self):
        clk, ser = Clock(), FakeSerial(cts=False, out_waiting=0)
        m = flow.FlowMonitor(clock=clk)
        line = FakeLine("rtscts", ser)
        self.assertFalse(m.poll(line)["held"])            # CTS low, nothing to send: not a hold
        self.assertEqual(flow.status_text(m.state), "CTS low")
        ser.out_waiting = 300
        m.poll(line)
        clk.t += 2.5
        st = m.poll(line)
        self.assertTrue(st["held"])
        self.assertEqual(st["text"], "TX held (CTS low) 2.5 s")
        self.assertEqual(flow.lights(st), ("err", "na"))
        self.assertEqual([e["state"] for e in m.events], ["start"])
        ser.cts = True
        clk.t += 0.5
        st = m.poll(line)
        self.assertEqual((st["held"], st["text"]), (False, "RTS/CTS ok"))
        self.assertEqual(m.events[-1], {"what": "tx-held", "state": "end", "duration": 3.0})
        self.assertAlmostEqual(m.total_hold(), 3.0)

    def test_driver_xonxoff_stalled_not_slow_drain(self):
        clk, ser = Clock(), FakeSerial(out_waiting=4000)
        m = flow.FlowMonitor(clock=clk)
        line = FakeLine("xonxoff", ser, soft="driver")
        for _ in range(10):                               # 300 baud: draining slowly is not a stall
            clk.t += 0.3
            ser.out_waiting -= 9
            self.assertFalse(m.poll(line)["stalled"])
        clk.t += 0.6                                      # not a byte left the queue for 0.6 s
        st = m.poll(line)
        self.assertTrue(st["stalled"])
        self.assertTrue(st["text"].startswith("TX stalled (XOFF?)"))   # inferred: never "XOFF received"
        self.assertIsNone(flow.FlowMonitor(clock=clk).poll(FakeLine("xonxoff", None, "driver")).get("pending"))


class SoftXonXoff(unittest.TestCase):
    def test_on_a_pty_pair(self):
        import tty
        master, slave = os.openpty()
        tty.setraw(master)
        tty.setraw(slave)

        class Fd(Connection):
            def read(self, n, timeout):
                import select
                r, _, _ = select.select([master], [], [], timeout)
                return os.read(master, n) if r else b""

            def write(self, data):
                os.write(master, bytes(data))
        try:
            c = SoftFlowConnection(Fd())
            os.write(slave, b"ab\x13")                     # the other end: XOFF
            self.assertEqual(c.read(10, 0.3), b"ab")
            self.assertTrue(c.flow_probe()["paused"])
            m = flow.FlowMonitor()
            self.assertTrue(m.poll(c)["text"].startswith("XOFF received, paused"))
            t = threading.Thread(target=c.write, args=(b"HELLO",))
            t.start()
            time.sleep(0.3)
            self.assertTrue(t.is_alive())                   # held while paused
            os.write(slave, b"cd\x11")                     # data, then XON
            t.join(2)
            self.assertFalse(t.is_alive())
            self.assertEqual(os.read(slave, 10), b"HELLO")
            self.assertEqual(c.read(10, 0.3), b"cd")        # what came while the write waited is kept
            self.assertEqual(m.poll(c)["text"], "XON/XOFF ok")
            c.flow_suspend(True)                           # a binary transfer: DC1 / DC3 are data
            os.write(slave, b"\x13\x11")
            self.assertEqual(c.read(10, 0.3), b"\x13\x11")
            self.assertEqual(m.poll(c)["text"], "XON/XOFF suspended for the transfer")
        finally:
            os.close(master)
            os.close(slave)


class Driver(unittest.TestCase):
    def test_xonxoff_suspended_in_the_driver(self):
        import termios
        import tty
        from retroterm.connection import open_connection
        master, slave = os.openpty()
        tty.setraw(master)
        try:
            c = open_connection(os.ttyname(slave), baud=9600, flow="rtscts+xonxoff")
            ixon = lambda: termios.tcgetattr(c.ser.fd)[0] & termios.IXON     # noqa: E731
            self.assertTrue(ixon())
            c.flow_suspend(True)
            self.assertFalse(ixon())
            self.assertTrue(c.ser.rtscts)                  # hardware flow stays on
            c.flow_suspend(False)
            self.assertTrue(ixon())
            c.close()
        finally:
            os.close(master)
            os.close(slave)

    def test_dsrdtr_waits_for_dsr(self):
        from retroterm.connection import SerialConnection

        class Ser(FakeSerial):
            def __init__(self):
                super().__init__(dsr=False)
                self.out = b""

            def write(self, data):
                self.out += bytes(data)
                return len(data)
        c = object.__new__(SerialConnection)
        c.ser, c.uart, c.flow, c.writing, c.suspended = Ser(), True, "dsrdtr", 0, False
        c.lock, c.wlock, c.closed = threading.Lock(), threading.Lock(), False
        t = threading.Thread(target=c.write, args=(b"x" * 40,))
        t.start()
        time.sleep(0.2)
        self.assertEqual((c.ser.out, c.writing), (b"", 40))     # held while DSR is low
        self.assertTrue(flow.FlowMonitor().poll(c)["held"])
        c.ser.dsr = True
        t.join(2)
        self.assertEqual(c.ser.out, b"x" * 40)

    def test_flow_off_live(self):
        """reconfigure(flow="none") on the open port: the driver's RTS/CTS, XON/XOFF and DSR/DTR all off, a
        transfer's XON/XOFF suspension gone, a write waiting for DSR goes on; a refused setting changes
        nothing."""
        from retroterm.connection import SerialConnection

        class Ser(FakeSerial):
            baudrate, rtscts, xonxoff, dsrdtr, refuse = 19200, False, True, True, False

            def __init__(self):
                super().__init__(dsr=False)
                self.out = b""

            def write(self, data):
                self.out += bytes(data)
                return len(data)

            def get_settings(self):
                return {k: getattr(self, k) for k in ("baudrate", "rtscts", "xonxoff", "dsrdtr")}

            def apply_settings(self, d):
                self.__dict__.update(d)

            def __setattr__(self, k, v):
                if k == "baudrate" and self.refuse:
                    raise OSError("refused")
                object.__setattr__(self, k, v)
        c = object.__new__(SerialConnection)
        c.ser, c.uart, c.flow, c.writing, c.suspended = Ser(), True, "dsrdtr+xonxoff", 0, False
        c.lock, c.wlock, c.closed = threading.Lock(), threading.Lock(), False
        c.target, c.bits, c.parity, c.stop = "/dev/ttyS9", 8, "none", 1.0
        self.assertTrue(c.flow_suspend(True))
        t = threading.Thread(target=c.write, args=(b"x" * 40,))
        t.start()
        time.sleep(0.2)
        self.assertEqual(c.ser.out, b"")                        # held: DSR low
        c.reconfigure(flow="none")
        t.join(2)
        self.assertEqual(c.ser.out, b"x" * 40)
        self.assertEqual((c.ser.rtscts, c.ser.xonxoff, c.ser.dsrdtr, c.suspended, c.flow),
                         (False, False, False, False, "none"))
        st = flow.FlowMonitor().poll(c)
        self.assertEqual((st["flow"], st["hw"], st["soft"], st["held"], st["suspended"]),
                         ("none", None, None, False, False))
        c.ser.refuse = True
        with self.assertRaises(OSError):
            c.reconfigure(baud=9600, flow="rtscts")
        self.assertEqual((c.ser.rtscts, c.ser.baudrate, c.flow), (False, 19200, "none"))

    def test_keys_wait_without_blocking_the_window(self):
        from dosscreen.model import Screen
        from retroterm.terminal import Terminal

        class Line(Connection):
            paused, out = True, b""

            def read(self, n, timeout):
                time.sleep(timeout)
                return b""

            def write(self, data):
                while self.paused:
                    time.sleep(0.01)
                self.out += bytes(data)

            def flow_probe(self):
                return {"flow": "xonxoff", "ser": None, "soft": "ours", "paused": self.paused}
        line = Line()
        term = Terminal(line, Screen(), "cp437")
        t0 = time.monotonic()
        term.send(b"a")
        term.send(b"b")
        self.assertLess(time.monotonic() - t0, 0.1)
        line.paused = False
        end = time.monotonic() + 2
        while line.out != b"ab" and time.monotonic() < end:
            time.sleep(0.02)
        self.assertEqual(line.out, b"ab")


class Transfers(unittest.TestCase):
    class Line(Connection):
        def __init__(self):
            self.calls = []

        def read(self, n, timeout):
            time.sleep(min(timeout, 0.01))
            return b""

        def write(self, data):
            pass

        def flow_suspend(self, on):
            self.calls.append(on)
            return True

    def run_send(self, protocol):
        from retroterm import transfer
        line, events = self.Line(), []
        with tempfile.NamedTemporaryFile() as f:
            f.write(b"x" * 100)
            f.flush()
            cancel = threading.Event()
            threading.Timer(0.3, cancel.set).start()
            res = transfer.send(line, [f.name], protocol, progress=events.append, options={"cancel": cancel})
        return line.calls, res, [e.get("quirk") for e in events if e.get("kind") == "quirk"]

    def test_xmodem_suspends_and_restores_on_cancel(self):
        calls, res, quirks = self.run_send("ymodem")
        self.assertFalse(res[0].ok)
        self.assertEqual(calls, [True, False])
        self.assertIn("XON/XOFF suspended for the transfer", quirks)

    def test_zmodem_keeps_xonxoff_and_escapes_it(self):
        from retroterm.transfer.zmodem import Escaper
        calls, _, quirks = self.run_send("zmodem")
        self.assertEqual((calls, quirks), ([], []))
        out = Escaper()(bytes(range(256)))
        self.assertFalse({0x11, 0x13, 0x91, 0x93} & set(out))


class ModemLines(unittest.TestCase):
    """The modem lines read back from the port (retroterm.modemlines) through fake ioctl / Windows layers
    (a pty has no modem lines), BREAK, the lights' tooltips."""

    class Ser:
        rts, dtr, fd = True, False, 7

    def test_tiocmget(self):
        import struct
        import termios
        from unittest import mock
        from retroterm import modemlines
        bits = termios.TIOCM_DTR | termios.TIOCM_CTS | termios.TIOCM_CAR
        calls = []

        def ioctl(fd, req, arg):
            calls.append((fd, req))
            return struct.pack("i", bits)
        with mock.patch("fcntl.ioctl", ioctl):
            got = modemlines.read_lines(self.Ser())
        self.assertEqual(calls, [(7, termios.TIOCMGET)])
        self.assertEqual(got, {"rts": False, "dtr": True, "cts": True, "dsr": False, "cd": True, "ri": False,
                               "set": []})          # RTS as the port has it, not as we set it (True)

        def refuse(fd, req, arg):
            raise OSError(25, "Inappropriate ioctl for device")
        with mock.patch("fcntl.ioctl", refuse):
            got = modemlines.read_lines(self.Ser())
        self.assertEqual((got["rts"], got["dtr"], got["set"]), (True, False, ["rts", "dtr"]))
        self.assertNotIn("cts", got)

    def kernel32(self, pending=False, refuse=False):
        """A stand-in for Windows' kernel32: GetCommModemStatus, DeviceIoControl (synchronous, pending then
        GetOverlappedResult, or refused), CreateEventW / CloseHandle."""
        from retroterm import modemlines
        test, log = self, []

        class K32:
            def GetCommModemStatus(self, handle, stat):
                log.append(("status", handle.value))
                stat._obj.value = modemlines.MS_CTS_ON | modemlines.MS_RLSD_ON
                return 1

            def CreateEventW(self, *a):
                return 4242

            def CloseHandle(self, h):
                log.append(("close", h.value))
                return 1

            def DeviceIoControl(self, handle, code, inbuf, inlen, out, outlen, got, ov):
                test.assertEqual((code, inbuf, inlen, outlen, ov._obj.hEvent), (0x001B0078, None, 0, 4, 4242))
                log.append(("ioctl", handle.value))
                if refuse:
                    self.err = 1                      # ERROR_INVALID_FUNCTION
                    return 0
                if pending:
                    self.err, self.out = 997, out
                    return 0
                out._obj.value = modemlines.SERIAL_DTR_STATE
                return 1

            def GetLastError(self):
                return self.err

            def GetOverlappedResult(self, handle, ov, got, wait):
                test.assertTrue(wait)
                self.out._obj.value = modemlines.SERIAL_RTS_STATE | modemlines.SERIAL_DTR_STATE
                return 1
        return K32(), log

    def test_windows(self):
        from retroterm import modemlines

        class Win:
            _port_handle, rts, dtr = 0x1F4, False, False
        k32, log = self.kernel32()
        self.assertEqual(modemlines.read_lines(Win(), kernel32=k32),
                         {"rts": False, "dtr": True, "cts": True, "dsr": False, "ri": False, "cd": True, "set": []})
        self.assertEqual(log, [("status", 0x1F4), ("ioctl", 0x1F4), ("close", 4242)])
        k32, log = self.kernel32(pending=True)
        got = modemlines.read_lines(Win(), kernel32=k32)
        self.assertEqual((got["rts"], got["dtr"], got["set"]), (True, True, []))
        k32, log = self.kernel32(refuse=True)                 # a driver without the request: as set
        got = modemlines.read_lines(Win(), kernel32=k32)
        self.assertEqual((got["rts"], got["dtr"], got["set"]), (False, False, ["rts", "dtr"]))
        self.assertEqual(log[-1], ("close", 4242))

    def test_break(self):
        import socket
        from retroterm.connection import SerialConnection
        from retroterm.telnet import TelnetConnection

        class Ser:
            def __init__(self):
                self.log = []

            def __setattr__(self, k, v):
                if k == "break_condition":
                    self.log.append((v, time.monotonic()))
                object.__setattr__(self, k, v)
        c = object.__new__(SerialConnection)
        c.ser, c.kind, c.closed = Ser(), "serial", False
        c.lock, c.wlock = threading.Lock(), threading.Lock()
        c.send_break(100)
        (on, t0), (off, t1) = c.ser.log
        self.assertEqual((on, off), (True, False))
        self.assertGreaterEqual(t1 - t0, 0.095)
        from unittest import mock
        with c.wlock, mock.patch("retroterm.connection.CLOSE_WAIT", 0.05):   # a write held by flow control
            with self.assertRaises(ValueError):
                c.send_break(100)
        self.assertEqual(len(c.ser.log), 2)
        c.kind = "socket"
        with self.assertRaises(ValueError):
            c.send_break(100)
        a, b = socket.socketpair()
        self.addCleanup(b.close)
        t = TelnetConnection("pair", sock=a)
        self.addCleanup(t.close)
        b.settimeout(2)
        b.recv(100)                                   # the negotiation
        t.send_break()
        self.assertEqual(b.recv(100), b"\xff\xf3")   # IAC BRK

    def test_tooltips(self):
        for k in flow.LIGHT_TIPS:
            self.assertTrue(flow.light_tip(k))
        lines = {"rts": True, "dtr": False, "cts": True, "set": ["dtr"]}
        self.assertEqual(flow.light_tip("rts", lines), "RTS (request to send): ours, click to toggle; read back from "
                         "the port")
        self.assertEqual(flow.light_tip("rts", lines, "rtscts+xonxoff"),
                         "RTS (request to send): held by the RTS/CTS flow control; read back from the port")
        self.assertEqual(flow.light_tip("dtr", lines), "DTR (data terminal ready): ours, click to toggle; as set, "
                         "the port cannot read it back")
        self.assertEqual(flow.light_tip("cts", lines), "CTS (clear to send): set by the other end")
        self.assertEqual(flow.light_tip("ri", lines), "RI (ring indicator): set by the other end; the port cannot "
                         "read it")
        self.assertEqual(flow.light_tip("cd", None), "DCD (carrier detect): not a serial line")
        self.assertEqual([flow.line_light(lines, k) for k in ("rts", "dtr", "cts", "ri")],
                         ["on", "set-off", "on", "na"])
        self.assertEqual(flow.line_light(None, "rts"), "na")
        # the web page says the same
        with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "llcore", "web",
                               "screens.js"), encoding="utf-8") as f:
            js = f.read()
        for k, tip in flow.LIGHT_TIPS.items():
            self.assertIn('%s: "%s"' % (k, tip), js)
        for s in ("held by the RTS/CTS flow control", "; as set, the port cannot read it back",
                  "; read back from the port", "; the port cannot read it", ": not a serial line"):
            self.assertIn(s, js)


if __name__ == "__main__":
    unittest.main()
