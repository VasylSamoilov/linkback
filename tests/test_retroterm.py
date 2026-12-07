# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""retroterm, synthetic: the ANSI-BBS / AVATAR / VT100 / VT52 / TTY parsers against known sequences, the
key tables, Telnet negotiation on a socket pair, an ANSI art sample rendered to PNG (VGA and LCD looks),
and end to end on a pty: a shell printing ANSI, then sz (lrzsz) -> ZMODEM auto-download, and the whole
program in a pty driven by keys."""
import os
import pty
import re
import select
import shutil
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest

from dosscreen.model import Screen
from llra.codepage import Codepage
from retroterm import emulation
from retroterm.keys import key_bytes

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRATCH = os.path.join(tempfile.gettempdir(), "linkback-tests", "retroterm")


def term(name="ansi", cp="cp437", scrollback=100):
    s = Screen()
    s.set_scrollback(scrollback)
    out = []
    e = emulation.make(name, s, Codepage(cp), reply=out.append)
    return s, e, out


def text(s, row):
    return s.row_bytes(row).decode("cp437").rstrip()


class Ansi(unittest.TestCase):
    def test_cursor_moves(self):
        s, e, _ = term()
        e.write(b"\x1b[5;10Hx")
        self.assertEqual(s.cursor, (4, 10))
        self.assertEqual(s.cell(4, 9)[0], ord("x"))
        e.write(b"\x1b[2A\x1b[3D\x1b[B\x1b[C")
        self.assertEqual(s.cursor, (3, 8))
        e.write(b"\x1b[99;99H")
        self.assertEqual(s.cursor, (24, 79))
        e.write(b"\x1b[H\x1b[10Gy\x1b[s\x1b[20;1H\x1b[u")
        self.assertEqual(s.cursor, (0, 10))
        e.write(b"\x1b[3E")
        self.assertEqual(s.cursor, (3, 0))

    def test_sgr(self):
        s, e, _ = term()
        e.write(b"\x1b[1;33;44mA\x1b[0mB\x1b[31;5mC\x1b[7mD\x1b[0;94;101mE\x1b[38;2;255;85;85mF")
        attrs = [s.cell(0, c)[1] for c in range(6)]
        self.assertEqual(attrs[0], 0x1E)          # bright yellow on blue
        self.assertEqual(attrs[1], 0x07)
        self.assertEqual(attrs[2], 0x84)          # blinking red
        self.assertEqual(attrs[3], 0xC0)          # reversed: red background (blink kept), black text
        self.assertEqual(attrs[4], 0xC9)          # bright blue on bright red (blink bit = bright bg)
        self.assertEqual(attrs[5] & 0x0F, 0x0C)   # RGB -> the nearest VGA colour, bright red

    def test_erase(self):
        s, e, _ = term()
        e.write(b"0123456789\r\nabcdefghij\r\nABCDEFGHIJ")
        e.write(b"\x1b[2;5H\x1b[44m\x1b[K")
        self.assertEqual(text(s, 1), "abcd")
        self.assertEqual(s.cell(1, 70)[1], 0x17)  # ANSI.SYS erases with the current colour
        e.write(b"\x1b[1K")
        self.assertEqual(text(s, 1), "")
        e.write(b"\x1b[1;3H\x1b[0m\x1b[3X")
        self.assertEqual(text(s, 0), "01   56789")
        e.write(b"\x1b[1;1H\x1b[2P")
        self.assertEqual(text(s, 0), "   56789")
        e.write(b"\x1b[2@")
        self.assertEqual(text(s, 0), "     56789")
        e.write(b"\x1b[5;5H\x1b[2J")
        self.assertEqual(s.cursor, (0, 0))       # 2J homes the cursor (ANSI.SYS, CTerm)
        self.assertEqual(text(s, 2), "")

    def test_wrap_and_scroll(self):
        s, e, _ = term()
        e.write(b"\x1b[1;1H" + b"x" * 80)
        self.assertEqual(s.cursor, (1, 0))       # immediate wrap, as ANSI.SYS
        e.write(b"\x1b[2J")
        for i in range(30):
            e.write(b"line %d\r\n" % i)
        self.assertEqual(text(s, 0), "line 6")
        self.assertEqual(len(s.scrollback), 6)
        s.set_view_offset(6)
        self.assertEqual(text(s, 0), "line 0")
        s.set_view_offset(0)
        e.write(b"\x1b[2;1H\x1b[2M")
        self.assertEqual(text(s, 1), "line 9")
        e.write(b"\x1b[L")
        self.assertEqual(text(s, 1), "")
        self.assertEqual(text(s, 2), "line 9")
        e.write(b"\x1b?7l")
        e.write(b"\x1b[?7l\x1b[25;1H" + b"y" * 85)
        self.assertEqual(s.cursor, (24, 79))     # no wrap with ?7l

    def test_ice_and_dsr(self):
        s, e, out = term()
        self.assertTrue(s.blink_enabled)
        e.write(b"\x1b[?33h")
        self.assertFalse(s.blink_enabled)
        e.write(b"\x1b[?33l\x1b[12;40H\x1b[6n\x1b[5n\x1b[255n")
        self.assertTrue(s.blink_enabled)
        self.assertEqual(out, [b"\x1b[12;40R", b"\x1b[0n", b"\x1b[25;80R"])
        e.write(b"\x1b[c")
        self.assertEqual(len(out), 3)            # ANSI.SYS does not answer DA
        e.write(b"\x1b[?25l")
        self.assertFalse(s.cursor_visible)

    def test_form_feed_and_codepage_bytes(self):
        s, e, _ = term(cp="cp866")
        e.write(b"junk\x0c\x84\xae\xa1\xe0\xa8\xa9")
        self.assertEqual(s.row_bytes(0)[:6], b"\x84\xae\xa1\xe0\xa8\xa9")   # bytes stay codepage bytes
        self.assertEqual(Codepage("cp866").decode(s.row_bytes(0)[:6]), "Добрий")


class Avatar(unittest.TestCase):
    def test_avt0(self):
        s, e, _ = term("avatar")
        e.write(b"\x0c")                               # clear, attribute 3
        self.assertEqual(s.cell(10, 10)[1], 0x03)
        e.write(b"\x16\x08\x05\x0a\x16\x01\x1fAB\x19-\x05")   # goto 5,10; attr 1F; AB; repeat '-' x5
        self.assertEqual(text(s, 4), " " * 9 + "AB-----")
        self.assertEqual(s.cell(4, 9)[1], 0x1F)
        e.write(b"\x16\x02X")
        self.assertEqual(s.cell(4, 16)[1], 0x9F)       # blink
        e.write(b"\x16\x08\x05\x0a\x16\x07")           # clear to end of line
        self.assertEqual(text(s, 4), "")
        e.write(b"\x1b[0;1;31mZ")                      # ANSI still works
        self.assertEqual(s.cell(4, 9), (ord("Z"), 0x0C))
        e.write(b"\x16\x08\x01\x01\x16\x0d\x4e\xb0\x02\x03")   # fill 2x3 with B0h in 4Eh
        self.assertEqual(s.cell(1, 2), (0xB0, 0x4E))
        e.write(b"\x16\x08\x01\x01\x16\x19\x02ab\x03")        # pattern "ab" x3
        self.assertEqual(text(s, 0)[:6], "ababab")


class Vt100(unittest.TestCase):
    def test_region_origin_and_wrap(self):
        s, e, out = term("vt100")
        e.write(b"\x1b[5;10r")
        self.assertEqual(s.cursor, (0, 0))
        e.write(b"\x1b[?6h\x1b[1;1Htop")
        self.assertEqual(s.cursor, (4, 3))
        for i in range(8):
            e.write(b"\r\nr%d" % i)
        self.assertEqual(text(s, 4), "r2")
        self.assertEqual(text(s, 9), "r7")
        self.assertEqual(len(s.scrollback), 0)         # a partial region keeps no history
        e.write(b"\x1b[?6l\x1b[r\x1b[1;1H" + b"z" * 80)
        self.assertEqual(s.cursor, (0, 79))            # deferred wrap
        e.write(b"!")
        self.assertEqual(s.cursor, (1, 1))
        e.write(b"\x1b[c\x1b[6n")
        self.assertEqual(out, [b"\x1b[?6c", b"\x1b[2;2R"])
        e.write(b"\x1bM\x1bM")                          # reverse index scrolls at the top
        self.assertEqual(text(s, 0), "")
        self.assertEqual(text(s, 1), "z" * 80)
        self.assertEqual(text(s, 2), "!")

    def test_graphics_charset_and_keys(self):
        s, e, _ = term("vt100")
        e.write(b"\x1b(0lqqk\x1b(Bx")
        self.assertEqual(s.row_bytes(0)[:5], bytes([0xDA, 0xC4, 0xC4, 0xBF]) + b"x")
        e.write(b"\x1b)0\x0eq\x0fq")
        self.assertEqual(s.row_bytes(0)[5:7], bytes([0xC4]) + b"q")
        self.assertEqual(key_bytes("up", e), b"\x1b[A")
        e.write(b"\x1b[?1h")
        self.assertEqual(key_bytes("up", e), b"\x1bOA")
        self.assertEqual(key_bytes("bs", e), b"\x7f")
        self.assertEqual(key_bytes("pgdn", e), b"\x1b[6~")

    def test_vt52(self):
        s, e, out = term("vt100")
        e.write(b"\x1b[?2l\x1bY%*X\x1bA\x1bZ")
        self.assertEqual(s.cell(5, 10)[0], ord("X"))
        self.assertEqual(s.cursor, (4, 11))
        self.assertEqual(out, [b"\x1b/Z"])
        self.assertEqual(key_bytes("left", e), b"\x1bD")
        self.assertEqual(key_bytes("f1", e), b"\x1bP")
        e.write(b"\x1bH\x1bJ\x1b<\x1b[3;3H")
        self.assertEqual(s.cursor, (2, 2))
        s2, e2, _ = term("vt52")
        e2.write(b"\x1bY  Q")
        self.assertEqual(s2.cell(0, 0)[0], ord("Q"))

    def test_tty_and_keys(self):
        s, e, _ = term("tty")
        e.write(b"a\x1b[1mb\tc\r\nd")
        self.assertEqual(s.row_bytes(0)[:6], b"a\x1b[1mb")      # ESC is a glyph, nothing acts
        self.assertEqual(s.cell(0, 8)[0], ord("c"))
        self.assertEqual(text(s, 1), "d")
        s, e, _ = term("ansi")
        self.assertEqual(key_bytes("pgup", e), b"\x1b[V")
        self.assertEqual(key_bytes("end", e), b"\x1b[K")
        self.assertEqual(key_bytes("bs", e), b"\x08")
        self.assertEqual(key_bytes("bs", e, backspace="del"), b"\x7f")
        self.assertEqual(key_bytes("enter", e, enter_crlf=True), b"\r\n")
        # the whole table as SyncTERM's cterm.c ansi_keys has it (DECBKM set: Delete 7Fh)
        want = {"up": b"\x1b[A", "down": b"\x1b[B", "right": b"\x1b[C", "left": b"\x1b[D", "home": b"\x1b[H",
                "end": b"\x1b[K", "pgup": b"\x1b[V", "pgdn": b"\x1b[U", "ins": b"\x1b[@", "del": b"\x7f",
                "backtab": b"\x1b[Z", "f1": b"\x1b[11~", "f5": b"\x1b[15~", "f6": b"\x1b[17~", "f10": b"\x1b[21~",
                "f11": b"\x1b[23~", "f12": b"\x1b[24~"}
        self.assertEqual({k: key_bytes(k, e) for k in want}, want)

    def test_strip8_quirk(self):
        s = Screen()
        e = emulation.make("vt100", s, Codepage("cp437"), quirks={"strip8": True})
        e.write(b"\xc1")
        self.assertEqual(s.cell(0, 0)[0], 0x41)


class Telnet(unittest.TestCase):
    def test_negotiation(self):
        from retroterm.telnet import (BINARY, DO, ECHO, IAC, NAWS, SB, SE, SGA, TTYPE, WILL, WONT,
                                      TelnetConnection)
        a, b = socket.socketpair()
        t = TelnetConnection("bbs", 23, term_type="ANSI", size=(80, 25), sock=a)
        b.settimeout(2)
        hello = b.recv(100)
        self.assertEqual(hello, bytes([IAC, WILL, BINARY, IAC, DO, BINARY, IAC, DO, SGA]))
        b.sendall(bytes([IAC, DO, BINARY, IAC, WILL, BINARY, IAC, WILL, SGA, IAC, WILL, ECHO, IAC, DO, TTYPE,
                         IAC, SB, TTYPE, 1, IAC, SE, IAC, DO, NAWS, IAC, DO, 99]) + b"hi\xff\xffthere")
        got = b""
        end = time.monotonic() + 2
        while len(got) < 8 and time.monotonic() < end:
            got += t.read(100, 0.2)
        self.assertEqual(got, b"hi\xffthere")
        time.sleep(0.1)
        replies = b.recv(1000)
        # acks of our own requests are not answered; ECHO accepted, TTYPE and NAWS answered, 99 refused
        self.assertEqual(replies, bytes([IAC, DO, ECHO, IAC, WILL, TTYPE, IAC, SB, TTYPE, 0]) + b"ANSI"
                         + bytes([IAC, SE, IAC, WILL, NAWS, IAC, SB, NAWS]) + struct.pack(">HH", 80, 25)
                         + bytes([IAC, SE, IAC, WONT, 99]))
        t.write(b"\xff\r")
        self.assertEqual(b.recv(10), b"\xff\xff\r")       # binary: CR as it is
        b.sendall(bytes([IAC, DO, BINARY]))                # repeated: no answer (no loop)
        t.read(10, 0.2)
        b.setblocking(False)
        with self.assertRaises(BlockingIOError):
            b.recv(10)
        a.close()
        b.close()


class Lines(unittest.TestCase):
    def test_serial_on_a_pty(self):
        import tty
        from retroterm.connection import SerialConnection, open_connection
        master, slave = os.openpty()
        tty.setraw(master)
        tty.setraw(slave)
        try:
            c = open_connection(os.ttyname(slave), baud=9600, framing="8N1")
            self.assertIsInstance(c, SerialConnection)
            self.assertEqual(c.read(10, 0.1), b"")
            os.write(master, bytes(range(256)))
            got = b""
            end = time.monotonic() + 3
            while len(got) < 256 and time.monotonic() < end:
                got += c.read(4096, 0.2)
            self.assertEqual(got, bytes(range(256)))
            c.write(b"AT\r")
            self.assertEqual(os.read(master, 10), b"AT\r")
            c.close()
        finally:
            os.close(master)
            os.close(slave)

    def _pty_feeder(self):
        """A pty pair with the master side sending text all the time (until cleanup); -> slave's name."""
        import tty
        master, slave = os.openpty()
        tty.setraw(master)
        tty.setraw(slave)
        os.set_blocking(master, False)
        stop = threading.Event()

        def feed():
            while not stop.is_set():
                try:
                    os.write(master, b"line noise 0123456789\r\n")
                except BlockingIOError:
                    pass
                except OSError:
                    return
                time.sleep(0.001)
        th = threading.Thread(target=feed, daemon=True)
        th.start()

        def done():
            stop.set()
            th.join(2)
            os.close(master)
            os.close(slave)
        self.addCleanup(done)
        return os.ttyname(slave)

    def _excepthook(self):
        """Exceptions that escape a thread, collected (the hook restored at cleanup)."""
        escaped, old = [], threading.excepthook
        threading.excepthook = lambda args: escaped.append(args)
        self.addCleanup(setattr, threading, "excepthook", old)
        return escaped

    def test_serial_closed_while_reading(self):
        """A serial line closed by another thread while the reader is in pyserial's read (hang up,
        reconnect, line settings, session close): the read ends with ConnectionError, nothing escapes."""
        from retroterm.connection import open_connection
        name = self._pty_feeder()
        self._close_race(lambda: open_connection(name, baud=9600, framing="8N1"), 200)

    def test_other_lines_closed_while_reading(self):
        """The same on a program's pty (exec:) and on Telnet, both receiving all the time."""
        from retroterm.connection import open_connection
        from retroterm.telnet import TelnetConnection
        self._close_race(lambda: open_connection("exec:yes line noise"), 50)
        stop = threading.Event()
        ends = []

        def telnet():
            a, b = socket.socketpair()
            b.setblocking(False)
            ends.append(b)
            return TelnetConnection("pair", sock=a)

        def feed():
            while not stop.is_set():
                for b in list(ends):
                    try:
                        b.send(b"line noise\r\n")
                        b.recv(65536)
                    except OSError:
                        pass
                time.sleep(0.001)
        th = threading.Thread(target=feed, daemon=True)
        th.start()
        try:
            self._close_race(telnet, 50)
        finally:
            stop.set()
            th.join(2)
            for b in ends:
                b.close()

    def _close_race(self, make, rounds):
        escaped = self._excepthook()
        for i in range(rounds):
            c = make()
            errors = []

            def reader():
                try:
                    while True:
                        c.read(4096, 0.05 if i % 2 else 2.0)
                except ConnectionError as e:
                    errors.append(e)
            th = threading.Thread(target=reader)
            th.start()
            time.sleep(0.002 * (i % 7))
            c.close()
            th.join(3)
            self.assertFalse(th.is_alive(), "read %d still running after close" % i)
            self.assertEqual([str(e) for e in errors], ["line closed"], "read %d" % i)
            with self.assertRaises(ConnectionError):
                c.write(b"x")
        self.assertEqual(escaped, [])

    def test_reader_survives_a_closed_line(self):
        """The terminal's reader on a serial line closed under it, 200 times: the line shows disconnected,
        the reader goes on, Connect works again; a line replaced (reconnect) while read is no error."""
        from retroterm.connection import open_connection
        from retroterm.terminal import Terminal
        name = self._pty_feeder()
        escaped = self._excepthook()
        t = Terminal(None, Screen(), "cp437", "ansi", auto_transfer=False)
        t.start()
        self.addCleanup(t.stop)
        for i in range(200):
            c = open_connection(name, baud=9600, framing="8N1")
            t.connect(c)
            time.sleep(0.002 * (i % 7))
            if i % 2:
                t.connect(open_connection(name, baud=9600, framing="8N1"))    # the old one closed by connect
                time.sleep(0.002 * (i % 5))
                t.conn.close()
            else:
                c.close()
            end = time.monotonic() + 3
            while t.conn is not None and time.monotonic() < end:
                time.sleep(0.005)
            self.assertIsNone(t.conn, "round %d" % i)
            self.assertEqual(t.message, "disconnected: line closed", "round %d" % i)
            self.assertTrue(t.thread.is_alive(), "round %d" % i)
        t.connect(open_connection(name, baud=9600, framing="8N1"))
        t.hangup()                                  # a serial line: DTR dropped for a second, the line kept
        t.clear_screen()
        end = time.monotonic() + 5
        while not any("line noise" in text(t.s, r) for r in range(t.s.rows)) and time.monotonic() < end:
            time.sleep(0.05)
        self.assertTrue(any("line noise" in text(t.s, r) for r in range(t.s.rows)))
        self.assertIsNotNone(t.conn)
        self.assertEqual(escaped, [])

    def test_reader_survives_an_unexpected_error(self):
        """Any error out of a line's read: the line shows disconnected with its text, the reader goes on."""
        from retroterm.terminal import Terminal

        class Broken:
            closed = False

            def read(self, n, timeout):
                raise RuntimeError("broken line")

            def close(self):
                self.closed = True

        class Talking:
            def read(self, n, timeout):
                time.sleep(0.01)
                return b"hello\r\n"

            def close(self):
                pass
        escaped = self._excepthook()
        t = Terminal(None, Screen(), "cp437", "ansi", auto_transfer=False)
        t.start()
        self.addCleanup(t.stop)
        b = Broken()
        with self.assertLogs("retroterm", "ERROR"):          # the traceback goes to the log
            t.connect(b)
            end = time.monotonic() + 3
            while t.conn is not None and time.monotonic() < end:
                time.sleep(0.01)
        self.assertIsNone(t.conn)
        self.assertEqual(t.message, "disconnected: broken line")
        self.assertTrue(b.closed)
        self.assertTrue(t.thread.is_alive())
        t.connect(Talking())
        end = time.monotonic() + 3
        while "hello" not in text(t.s, 0) and time.monotonic() < end:
            time.sleep(0.01)
        self.assertEqual(text(t.s, 0), "hello")
        self.assertEqual(escaped, [])

    def test_targets_and_phonebook(self):
        from retroterm import phonebook
        from retroterm.connection import HOSTPORT
        self.assertTrue(HOSTPORT.match("bbs.example.org:2323"))
        self.assertFalse(HOSTPORT.match("/dev/ttyUSB0"))
        os.makedirs(SCRATCH, exist_ok=True)
        path = os.path.join(SCRATCH, "phonebook-test.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write("# my numbers\n"
                    "Palmtop | /dev/ttyUSB0 | baud=19200 codepage=hp200lx-cm866\n"
                    "Night line | 555-0123,,#12 | backspace=del\n"
                    "\n"
                    "BBS | telnet:bbs.example.org:23\n")
        e = phonebook.load(path)
        self.assertEqual([x.name for x in e], ["Palmtop", "Night line", "BBS"])
        self.assertEqual(e[0].options, {"baud": "19200", "codepage": "hp200lx-cm866"})
        self.assertFalse(e[0].is_number)
        self.assertTrue(e[1].is_number)
        self.assertEqual(e[1].target, "555-0123,,#12")
        self.assertEqual(e[2].target, "telnet:bbs.example.org:23")
        os.remove(path)


ART = (b"\x1b[0m\x1b[2J\x1b[?33h"
       b"\x1b[1;37;44m\xc9" + b"\xcd" * 38 + b"\xbb\x1b[0m\r\n"
       b"\x1b[1;37;44m\xba\x1b[1;33m  retroterm  \x1b[0;36;44mANSI-BBS  \x1b[5;31;47m iCE \x1b[0;44m"
       + b" " * 10 + b"\x1b[1;37m\xba\x1b[0m\r\n"
       b"\x1b[1;37;44m\xc8" + b"\xcd" * 38 + b"\xbc\x1b[0m\r\n\r\n"
       + b"".join(b"\x1b[%d;%dm\xdb\xdb\xb2\xb1\xb0" % (bold, 30 + c) for bold in (0, 1) for c in range(8))
       + b"\x1b[0m\r\n" + b"".join(b"\x1b[%dm  " % (40 + c) for c in range(8))
       + b"\x1b[5m" + b"".join(b"\x1b[%dm  " % (40 + c) for c in range(8)) + b"\x1b[0m\r\n"
       + b"\x1b[8;5H\x1b[1;32mcp437: \xda\xc4\xc2\xbf \xb3\xc5\xb3 \xc0\xc4\xc1\xd9 \x01\x02\x03\x04\x05\x06 "
         b"\xe0\xe1\xe2\xe3 \xf8\xf1\xfd\x1b[0m")


class Render(unittest.TestCase):
    def test_ansi_art_png(self):
        from dosscreen.lcd import Rasterizer
        from dosscreen.lcd import to_png as lcd_png
        from dosscreen.vga import Raster, to_png
        os.makedirs(SCRATCH, exist_ok=True)
        s, e, _ = term()
        e.write(ART)
        cp = Codepage("cp437")
        ras = Raster(s, cp)
        frame = ras.frame()
        self.assertEqual((len(frame[0]), len(frame)), (720, 400))
        path = os.path.join(SCRATCH, "ansi-art.png")
        to_png(frame, path, *ras.factors())
        self.assertGreater(os.path.getsize(path), 1000)
        # the top left corner cell (C9h, bright white on blue): blue background in its top row
        self.assertEqual(frame[0][0], (0x00, 0x00, 0xAA))
        # " iCE " on a bright background: the blink bit with ?33h is bright white (light grey + 8)
        col = text(s, 1).index("iCE")
        self.assertEqual(ras.colours(s.cell(1, col)[1], False)[1], (0xFF, 0xFF, 0xFF))
        lcd = Rasterizer(s, cp)
        lcd_png(lcd.bits(), os.path.join(SCRATCH, "ansi-art-lcd.png"), 2)
        self.assertEqual(len(lcd.bits()), 200)
        # the LCD's assumed mapping: inverse only for dark text on a light background
        ink = lambda attr: lcd._ink(attr, True)
        self.assertEqual(ink(0x07), (False, False))      # light grey on black: normal
        self.assertEqual(ink(0x30)[0], True)             # black on cyan: a selection bar, inverse
        self.assertEqual(ink(0x14)[0], False)            # red on blue: both dark, normal
        self.assertEqual(ink(0x1F)[0], False)            # white on blue: normal
        self.assertEqual(ink(0x70), (True, False))       # black on light grey: inverse
        s.blink_enabled = False                          # iCE: bright backgrounds
        self.assertEqual(ink(0xB0)[0], True)             # black on light cyan: inverse
        self.assertEqual(ink(0xBF)[0], False)            # white on light cyan: normal, not a solid block
        self.assertEqual(ink(0xE7)[0], False)            # a yellow bar behind light grey text
        self.assertEqual(ink(0x77)[1], True)             # same colours: hidden
        # the colour bars of the sample (spaces on each background, the second eight bright with iCE; the
        # 80-column shade row wraps at once, so they are on row 6): no solid black cells
        row = 6
        self.assertEqual(s.cell(row, 30)[1], 0xF7)       # light grey text on bright white
        self.assertFalse(any(lcd._ink(s.cell(row, c)[1], True)[0] for c in range(32)))


def _wait(pred, timeout):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.05)
    return False


def _have_zmodem():
    try:
        from retroterm.transfer import zmodem  # noqa: F401
        return True
    except ImportError:
        return False


@unittest.skipUnless(shutil.which("sz"), "lrzsz (sz) is not installed")
class EndToEnd(unittest.TestCase):
    def setUp(self):
        os.makedirs(SCRATCH, exist_ok=True)
        self.dir = tempfile.mkdtemp(prefix="e2e-", dir=SCRATCH)
        self.src = os.path.join(self.dir, "all256.bin")
        with open(self.src, "wb") as f:
            f.write(bytes(range(256)) * 200 + os.urandom(7000))
        self.dl = os.path.join(self.dir, "dl")
        os.makedirs(self.dl)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    @unittest.skipUnless(_have_zmodem(), "retroterm.transfer has no zmodem yet")
    def test_ansi_then_sz_auto_download(self):
        from retroterm.connection import ExecConnection
        from retroterm.terminal import Terminal
        script = (f"printf '\\033[2J\\033[1;31mHELLO\\033[0m \\033[44mBBS\\033[0m\\r\\n'; sz {self.src}; "
                  "echo after-transfer; sleep 2")
        conn = ExecConnection(["sh", "-c", script], env={"TERM": "ansi"})
        s = Screen()
        s.set_scrollback(100)
        t = Terminal(conn, s, "cp437", "ansi", download_dir=self.dl)
        t.start()
        try:
            self.assertTrue(_wait(lambda: t.results, 60), t.message)
            self.assertTrue(_wait(lambda: "after-transfer" in text(s, 1) + text(s, 2), 10))
        finally:
            t.stop()
        self.assertTrue(all(r.ok for r in t.results), t.results)
        with open(self.src, "rb") as a, open(os.path.join(self.dl, "all256.bin"), "rb") as b:
            self.assertEqual(a.read(), b.read())
        self.assertEqual(text(s, 0), "HELLO BBS")
        self.assertEqual(s.cell(0, 0)[1], 0x0C)

    @unittest.skipUnless(_have_zmodem(), "retroterm.transfer has no zmodem yet")
    def test_rz_auto_upload(self):
        from retroterm.connection import ExecConnection
        from retroterm.terminal import Terminal
        up = os.path.join(self.dir, "up")
        os.makedirs(up)
        conn = ExecConnection(["sh", "-c", f"cd {up} && rz; echo rz-done; sleep 2"], env={"TERM": "ansi"})
        asked = []

        class UI:
            def call(self, fn):
                return fn()

            def ask_files(ui, prompt):
                asked.append(prompt)
                return [self.src]
        s = Screen()
        t = Terminal(conn, s, "cp437", "ansi")
        t.ui = UI()
        t.start()
        try:
            self.assertTrue(_wait(lambda: t.results, 60), t.message)
            self.assertTrue(_wait(lambda: "rz-done" in text(s, 0), 10), text(s, 0))
        finally:
            t.stop()
        self.assertEqual(len(asked), 1)
        with open(self.src, "rb") as a, open(os.path.join(up, "all256.bin"), "rb") as b:
            self.assertEqual(a.read(), b.read())

    def test_program_in_a_pty(self):
        """python3 -m retroterm exec:sh in a pty: ANSI output reaches its screen, keys reach the shell,
        Ctrl-A X quits; with ZMODEM there, sz in the shell auto-downloads."""
        script = os.path.join(self.dir, "bbs.sh")
        with open(script, "w") as f:
            f.write("printf '\\033[1;32mWELCOME\\033[0m\\r\\n'\nread line\necho \"got:$line\"\n"
                    f"sz {self.src}\necho sent-done\nsleep 30\n")
        pid, fd = pty.fork()
        if pid == 0:
            # run in the script's folder with a short command, so the status line (the command, then the
            # emulation) fits in 100 columns whatever the temporary folder's path
            os.chdir(self.dir)
            os.environ["PYTHONPATH"] = ROOT + os.pathsep + os.environ.get("PYTHONPATH", "")
            os.environ["COLUMNS"], os.environ["LINES"] = "100", "30"
            os.execvp(sys.executable, [sys.executable, "-m", "retroterm", f"exec:sh {os.path.basename(script)}",
                                       "--download-dir", self.dl, "--log-dir", os.path.join(self.dir, "log")])
        out = bytearray()

        def pump(until, timeout):
            end = time.monotonic() + timeout
            while time.monotonic() < end:
                if select.select([fd], [], [], 0.1)[0]:
                    try:
                        out.extend(os.read(fd, 65536))
                    except OSError:
                        return False
                if until(re.sub(rb"\x1b\[[0-9;]*m", b"", bytes(out))):     # the cells without their colours
                    return True
            return False
        try:
            import fcntl
            import termios
            fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 100, 0, 0))
            self.assertTrue(pump(lambda o: b"WELCOME" in o, 15), bytes(out[-500:]))
            os.write(fd, "привіт\r".encode("utf-8"))
            # the shell echoes it in cp437: Cyrillic is not in cp437, so '?' (no NFKD form) is sent
            self.assertTrue(pump(lambda o: b"got:" in o, 10), bytes(out[-500:]))
            if _have_zmodem():
                self.assertTrue(pump(lambda o: b"sent-done" in o, 60), bytes(out[-500:]))
                with open(self.src, "rb") as a, open(os.path.join(self.dl, "all256.bin"), "rb") as b:
                    self.assertEqual(a.read(), b.read())
                # the status panel of the last transfer (Ctrl-A S), then the transfer log (Ctrl-A F)
                time.sleep(0.5)
                del out[:]
                os.write(fd, b"\x01s")
                self.assertTrue(pump(lambda o: b"Transfer status: (any key)" in o and b"CANFDX" in o, 10),
                                bytes(out[-800:]))
                os.write(fd, b" ")
                time.sleep(0.3)
                os.write(fd, b"\x01f")
                # (the view redraws only the cells that changed: look for text new on the screen)
                self.assertTrue(pump(lambda o: b"m apply mode" in o and b"t stats" in o, 10), bytes(out[-800:]))
                os.write(fd, b"t")
                self.assertTrue(pump(lambda o: b"transfers 1, files 1 (1 ok" in o, 10), bytes(out[-800:]))
                os.write(fd, b" ")
                time.sleep(0.5)
                os.write(fd, b"\x1b")
                time.sleep(1.0)
            os.write(fd, b"\x01t")                  # the emulation command: a prompt on the status line
            self.assertTrue(pump(lambda o: b"Emulation: 1 ansi" in o, 10),
                            re.sub(rb"\x1b\[[0-9;]*m", b"", bytes(out))[-1500:])
            os.write(fd, b"3\r")
            self.assertTrue(pump(lambda o: b"| vt100 |" in o, 10), bytes(out[-300:]))
            os.write(fd, b"\x01x")
            _, status = os.waitpid(pid, 0)
            pid = None
            self.assertEqual(os.waitstatus_to_exitcode(status), 0)
        finally:
            if pid:
                os.kill(pid, 9)
                os.waitpid(pid, 0)
            os.close(fd)


if __name__ == "__main__":
    unittest.main()
