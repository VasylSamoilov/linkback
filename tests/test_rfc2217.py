# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""retroterm over rfc2217://: a local RFC 2217 server inside the test (pyserial's PortManager on a TCP
socket, its serial port the slave of a pty); the pty's master is the far device. Baud, data bits,
parity and stop bits set over RFC 2217 are read back from the pty (termios); data goes both ways
(every byte value, IAC FFh doubled on the wire); ZMODEM and Kermit transfers go through it, Kermit also
on 7E1 (8th-bit prefixing).

    python3 -m unittest tests.test_rfc2217
"""
import os
import socket
import threading
import time
import unittest

from retroterm import transfer
from tests.test_kermit_server import PtyLine
from tests.test_transfer import FAST, POSIX, Base, in_thread, join

try:
    import serial
    import serial.rfc2217
except ImportError:
    serial = None

if serial is not None:
    class PtySerial(serial.Serial):
        """A pty has no modem lines (TIOCMGET fails): fixed ones for the PortManager's notifications,
        DTR and RTS changes ignored. A Linux pty keeps 8 data bits and no parity (measured: the first
        tcsetattr with CS7 / PARENB is taken but they read back cleared, and pyserial's later change of
        them fails with EINVAL; stop bits and baud it keeps): those two stay on this object, as the
        RFC 2217 server set them, and the pty itself is set 8N."""
        cts = dsr = cd = True
        ri = False

        def _reconfigure_port(self, *a, **kw):
            want = self._bytesize, self._parity
            self._bytesize, self._parity = serial.EIGHTBITS, serial.PARITY_NONE
            try:
                super()._reconfigure_port(*a, **kw)
            finally:
                self._bytesize, self._parity = want

        def _update_dtr_state(self):
            pass

        def _update_rts_state(self):
            pass


class Rfc2217Server:
    """One RFC 2217 client at a time on 127.0.0.1, as pyserial's examples/rfc2217_server.py."""

    def __init__(self, device):
        self.ser = PtySerial(device, 19200, timeout=0.05)
        self.ls = socket.socket()
        self.ls.bind(("127.0.0.1", 0))
        self.ls.listen(1)
        self.port = self.ls.getsockname()[1]
        self.alive = True
        self.sock = None
        self.lock = threading.Lock()
        self.wire_in = bytearray()      # what came over the socket, before the filter (IAC kept)
        threading.Thread(target=self._serve, daemon=True).start()

    def write(self, data):            # the PortManager's own telnet answers
        with self.lock:
            self.sock.sendall(data)

    def _serve(self):
        while self.alive:
            try:
                sock, _ = self.ls.accept()
            except OSError:
                return
            self.sock = sock
            self.pm = serial.rfc2217.PortManager(self.ser, self)
            threading.Thread(target=self._to_socket, args=(sock, self.pm), daemon=True).start()
            while self.alive:
                try:
                    data = sock.recv(4096)
                except OSError:
                    break
                if not data:
                    break
                self.wire_in += data
                out = b"".join(self.pm.filter(data))
                if out:
                    self.ser.write(out)
            sock.close()

    def _to_socket(self, sock, pm):
        while self.alive and self.sock is sock:
            try:
                data = self.ser.read(self.ser.in_waiting or 1)
                if data:
                    with self.lock:
                        sock.sendall(b"".join(pm.escape(data)))
            except (OSError, serial.SerialException):
                break

    def close(self):
        self.alive = False
        for s in (self.sock, self.ls):
            try:
                s and s.close()
            except OSError:
                pass
        time.sleep(0.1)
        self.ser.close()


@unittest.skipUnless(serial is not None and POSIX, "pyserial and a POSIX pty needed")
class Rfc2217(Base):
    def setUp(self):
        self.far = PtyLine()
        self.addCleanup(self.far.close)
        self.srv = Rfc2217Server(self.far.name)
        self.addCleanup(self.srv.close)
        self.url = "rfc2217://127.0.0.1:%d" % self.srv.port

    def open(self, **kw):
        from retroterm.connection import open_connection
        c = open_connection(self.url, **kw)
        self.addCleanup(c.close)
        return c

    def tty(self):
        import termios
        return termios.tcgetattr(self.far.slave)

    def wait_for(self, cond, what, timeout=5):
        end = time.monotonic() + timeout
        while not cond():
            if time.monotonic() > end:
                self.fail(what)
            time.sleep(0.05)

    def test_line_settings(self):
        import termios
        ser = self.srv.ser
        c = self.open(baud=4800, framing="7E1")
        # baud and stop bits on the pty itself; data bits and parity on the server's port (see PtySerial)
        self.wait_for(lambda: self.tty()[4] == termios.B4800, "baud 4800 not set")
        self.assertFalse(self.tty()[2] & termios.CSTOPB)
        self.assertEqual((ser.baudrate, ser.bytesize, ser.parity, ser.stopbits), (4800, 7, "E", 1))
        info = c.line_info()
        self.assertEqual((info["type"], info["baud"], info["data_bits"], info["parity"]), ("rfc2217", 4800, 7, "even"))
        self.assertTrue(c.seven_bit)
        # the port does the parity: no software parity layer on rfc2217
        self.assertNotIn("soft_parity", info)
        c.set_baud(9600)
        self.wait_for(lambda: self.tty()[4] == termios.B9600, "baud 9600 not set")
        c.close()
        c = self.open(baud=2400, framing="8O2")
        self.wait_for(lambda: self.tty()[4] == termios.B2400, "baud 2400 not set")
        self.assertTrue(self.tty()[2] & termios.CSTOPB)
        self.assertEqual((ser.bytesize, ser.parity, ser.stopbits), (8, "O", 2))
        c.close()
        c = self.open(baud=1200, framing="8N1", parity="mark")
        self.wait_for(lambda: self.tty()[4] == termios.B1200, "baud 1200 not set")
        self.assertEqual((ser.bytesize, ser.parity), (7, "M"))
        c.close()
        c = self.open(baud=300, framing="7S1")
        self.wait_for(lambda: self.tty()[4] == termios.B300, "baud 300 not set")
        self.assertEqual((ser.bytesize, ser.parity), (7, "S"))

    def test_modem_lines_and_break(self):
        """The modem lines over RFC 2217: CTS DSR DCD RI from the server's NOTIFY-MODEMSTATE (answers to our
        polls); DTR and RTS asked with SET-CONTROL requests 7 and 10, which pyserial's PortManager does not
        answer ("not implemented"): after RFC2217_GIVE_UP requests they stay "as set". An answer (a server
        that has them) is read back. BREAK: SET-CONTROL 5 then 6, each acknowledged."""
        from retroterm import modemlines
        c = self.open(baud=19200)
        self.wait_for(lambda: "cts" in (c.modem_lines() or {}), "no modem state", 5)
        got = c.modem_lines()
        self.assertEqual({k: got[k] for k in ("cts", "dsr", "cd", "ri")},
                         {"cts": True, "dsr": True, "cd": True, "ri": False})       # PtySerial's
        self.assertEqual(got["set"], ["rts", "dtr"])
        req = lambda v: b"\xff\xfa\x2c\x05" + bytes([v]) + b"\xff\xf0"            # noqa: E731
        self.wait_for(lambda: req(7) in self.srv.wire_in and req(10) in self.srv.wire_in, "no requests sent")
        end = time.monotonic() + modemlines.RFC2217_GIVE_UP * modemlines.RFC2217_ASK_EVERY + 1.5
        while time.monotonic() < end:
            got = c.modem_lines()
            time.sleep(0.1)
        self.assertEqual(got["set"], ["rts", "dtr"])
        self.assertEqual(self.srv.wire_in.count(req(7)), modemlines.RFC2217_GIVE_UP)    # then it stops asking
        # a server that answers: the reply to the request is the state in force (RFC 2217 section 3)
        watch = c.ser._retroterm_lines
        watch.unanswered["dtr"], watch.last = 0, 0
        c.modem_lines()
        c.ser._telnet_process_subnegotiation(b"\x2c\x69\x09")                      # SERVER SET-CONTROL: DTR off
        got = c.modem_lines()
        self.assertEqual((got["dtr"], got["set"]), (False, ["rts"]))
        self.assertTrue(c.ser.dtr)                                                   # what we set
        c.ser.dtr = False                       # the toggle: SET-CONTROL 9, acknowledged (pyserial waits for it)
        c.ser.dtr = True
        self.assertIn(req(9), self.srv.wire_in)
        self.assertEqual(c.modem_lines()["dtr"], True)                              # the server's confirmation
        c.send_break(50)
        self.assertIn(req(5), self.srv.wire_in)
        self.assertIn(req(6), self.srv.wire_in)
        self.assertLess(self.srv.wire_in.index(req(5)), self.srv.wire_in.index(req(6)))

    def test_data_both_ways(self):
        c = self.open(baud=19200)
        data = bytes(range(256)) * 8
        c.write(data)
        got = bytearray()
        end = time.monotonic() + 10
        while len(got) < len(data) and time.monotonic() < end:
            got += self.far.read(65536, 0.2)
        self.assertEqual(bytes(got), data)
        self.assertIn(b"\xff\xff", bytes(self.srv.wire_in))      # IAC doubled on the wire
        self.far.write(data)
        got = bytearray()
        end = time.monotonic() + 10
        while len(got) < len(data) and time.monotonic() < end:
            got += c.read(65536, 0.2)
        self.assertEqual(bytes(got), data)

    def test_reads_are_cheap(self):
        """Our read sets the pyserial timeout on every call; on rfc2217 a timeout change reconfigures
        the port. Measured: it sends nothing then (the settings are unchanged) and does not wait."""
        c = self.open(baud=19200)
        time.sleep(0.3)
        n = len(self.srv.wire_in)
        t = time.monotonic()
        for i in range(40):
            c.read(10, 0 if i % 2 else 0.01)
        self.assertLess(time.monotonic() - t, 1.5)
        self.assertEqual(len(self.srv.wire_in), n)

    def test_transfers(self):
        c = self.open(baud=115200)
        names = ["ctl.bin", "Mid.Bin", "Small.TXT", "empty.bin"]
        for protocol in ("zmodem", "kermit"):
            with self.subTest(protocol=protocol, way="send"):
                d = self.newdir("rfc-" + protocol)
                rt, rbox = in_thread(transfer.receive, self.far, d, protocol, options=FAST)
                res = transfer.send(c, [self.files[n] for n in names], protocol,
                                    options=dict(FAST, line=c.line_info()))
                self.assertTrue(all(r.ok for r in res), res)
                self.assertTrue(all(r.ok for r in join(rt, rbox)))
                for n in names:
                    self.assertSame(n, os.path.join(d, n), mtime=True)
            with self.subTest(protocol=protocol, way="receive"):
                d = self.newdir("rfc-" + protocol + "-in")
                st, sbox = in_thread(transfer.send, self.far, [self.files[n] for n in names], protocol, options=FAST)
                res = transfer.receive(c, d, protocol, options=dict(FAST, line=c.line_info()))
                self.assertTrue(all(r.ok for r in res), res)
                self.assertTrue(all(r.ok for r in join(st, sbox)))
                for n in names:
                    self.assertSame(n, os.path.join(d, n), mtime=True)

    def test_kermit_7e1(self):
        """7 data bits set over RFC 2217: Kermit prefixes the 8th bit, ZMODEM refuses."""
        from retroterm.terminal import transfer_options
        from llra.codepage import Codepage
        c = self.open(baud=9600, framing="7E1")
        opts = dict(transfer_options(c, Codepage("cp437")), **FAST)
        self.assertTrue(opts["seven_bit"])
        d = self.newdir("rfc-7e1")
        rt, rbox = in_thread(transfer.receive, self.far, d, "kermit", options=FAST)
        prog = []
        res = transfer.send(c, [self.files["ctl.bin"]], "kermit", progress=prog.append, options=opts)
        self.assertTrue(res[0].ok, res)
        self.assertTrue(join(rt, rbox)[0].ok)
        self.assertSame("ctl.bin", os.path.join(d, "ctl.bin"))
        self.assertIn("8th-bit prefixing for parity", prog[-1]["quirks"])
        res = transfer.send(c, [self.files["ctl.bin"]], "zmodem", options=opts)
        self.assertIn("8-bit clean", res[0].error)


if __name__ == "__main__":
    unittest.main()
