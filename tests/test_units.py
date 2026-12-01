# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""Unit tests: checksums (docs/protocols/laplink-ra.md §4.6 vectors), hello, negotiation, 8.3 names, the
folder server."""
import os
import struct
import tempfile
import unittest

from llra.link import (CK_CRC, CK_FLETCHER, CK_SUM8, build_hello, crc16_x25, fletcher, negotiate_checksum,
                       trailer)
from llra.server import FolderServer, fcb_match, fcb_pattern, short_names


class Checksums(unittest.TestCase):
    def test_vectors(self):
        # docs/protocols/laplink-ra.md §4.6: h1 = 00, len = 5, data "HELLO"
        self.assertEqual(trailer(CK_SUM8, 0, 0, b"HELLO"), bytes([0x86]))
        self.assertEqual(trailer(CK_FLETCHER, 0, 0, b"HELLO"), bytes([0x17, 0x6E]))
        self.assertEqual(trailer(CK_CRC, 0, 0, b"HELLO"), bytes([0xD2, 0x66]))
        self.assertEqual(crc16_x25(b"123456789"), 0x906E)

    def test_stock_frames(self):
        # an ACK and a hello in the form the original programs exchange them, Fletcher-16 and 8-bit sum
        ack = bytes.fromhex("0000230003")
        self.assertEqual(trailer(CK_FLETCHER, 1, 0x00, ack), bytes.fromhex("458f"))
        hello = bytes.fromhex("010000000003000103010080000801000000190008000200050001000000010006000100"
                              "00000000000000000000")
        self.assertEqual(trailer(CK_SUM8, 3, 0x01, hello), bytes([0x0E]))

    def test_hello_and_negotiation(self):
        h = build_hello(CK_CRC, 1)
        self.assertEqual(len(h), 0x2E)
        self.assertEqual(struct.unpack_from("<HHHHHHH", h, 0x16), (2, 5, 1, 0, 1, 6, 1))
        self.assertEqual(h[0x14], CK_CRC)
        self.assertEqual(negotiate_checksum(0x19, 0x08, 0x19, 0x10), CK_CRC)     # palmtop side
        self.assertEqual(negotiate_checksum(0x19, 0x10, 0x19, 0x08), CK_CRC)     # our side
        self.assertEqual(negotiate_checksum(0x19, 0x08, 0x19, 0x08), CK_FLETCHER)
        self.assertEqual(fletcher(b""), bytes([0xFF, 0xFF]))


class Names(unittest.TestCase):
    def test_short_names(self):
        m = short_names(["readme.txt", "long name file.txt", "longname2.txt", "UPPER.DOC", "a.tar.gz"])
        self.assertEqual(m["README.TXT"], "readme.txt")
        self.assertEqual(m["UPPER.DOC"], "UPPER.DOC")
        self.assertEqual(m["LONGNA~1.TXT"], "long name file.txt")
        self.assertEqual(m["LONGNA~2.TXT"], "longname2.txt")
        self.assertEqual(m["ATAR~1.GZ"], "a.tar.gz")         # inner dots dropped, as Windows does

    def test_fcb(self):
        self.assertTrue(fcb_match(fcb_pattern("*.*"), "HELLO.TXT"))
        self.assertTrue(fcb_match(fcb_pattern("*.TXT"), "HELLO.TXT"))
        self.assertFalse(fcb_match(fcb_pattern("*.TXT"), "HELLO.BIN"))
        self.assertTrue(fcb_match(fcb_pattern("H?LLO.*"), "HALLO.X"))
        self.assertTrue(fcb_match(fcb_pattern("????????.???"), "A"))
        self.assertTrue(fcb_match(fcb_pattern("HELLO"), "HELLO"))
        self.assertFalse(fcb_match(fcb_pattern("HELLO"), "HELLO.TXT"))


def req(op, path, rest_before=b"\0\0", extra=b""):
    return bytes([op & 0xFF, ord(path[0])]) + rest_before + path.encode() + b"\0" + extra


def open_req(op, path, action, attr, mode):
    return (bytes([op & 0xFF, ord(path[0])]) + b"\0\0" + (path.encode() + b"\0").ljust(0x50, b"\0")
            + struct.pack("<HHH", action, attr, mode))


class Server(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="llra-test-")
        with open(os.path.join(self.dir, "hello.txt"), "wb") as f:
            f.write(b"hi there")
        os.mkdir(os.path.join(self.dir, "sub"))
        self.s = FolderServer({"E": self.dir})

    def tearDown(self):
        import shutil
        shutil.rmtree(self.dir)

    def st(self, reply):
        return struct.unpack_from("<H", reply[0], 0)[0]

    def test_find(self):
        r = self.s.handle(req(0x1B, "E:\\*.*", struct.pack("<H", 0x16)), b"")
        names = []
        while self.st(r) == 0:
            names.append(r[0][0x20:].split(b"\0")[0].decode())
            r = self.s.handle(bytes([0x1C, ord("E")]) + r[0][2:0x17], b"")
        self.assertEqual(self.st(r), 0x12)
        self.assertEqual(names, ["HELLO.TXT", "SUB"])
        r = self.s.handle(req(0x1B, "E:\\SUB\\*.*", struct.pack("<H", 0x16)), b"")
        self.assertEqual(r[0][0x20:0x22], b".\0")
        r = self.s.handle(req(0x1B, "E:\\NOPE.TXT", struct.pack("<H", 0)), b"")
        self.assertEqual(self.st(r), 2)

    def test_files(self):
        r = self.s.handle(open_req(0x16, "E:\\HELLO.TXT", 1, 0, 0), b"")
        self.assertEqual(self.st(r), 0)
        self.assertEqual(struct.unpack_from("<I", r[0], 7)[0], 8)
        h = struct.unpack_from("<H", r[0], 0x39)[0]
        r = self.s.handle(bytes([0x08, 0x45]) + struct.pack("<HHHH", h, 0x800, 3, 0), b"")
        self.assertEqual(r[1], b"there")
        self.assertEqual(self.st(self.s.handle(bytes([0x06, 0x45]) + struct.pack("<HHHH", h, 0, 0, 0), b"")), 0)
        r = self.s.handle(open_req(0x17, "E:\\SUB\\NEW.BIN", 0x12, 0x20, 2), b"")
        h = struct.unpack_from("<H", r[0], 0x39)[0]
        self.s.handle(bytes([0x09, 0x45]) + struct.pack("<HHHH", h, 4, 0, 0), b"abcd")
        self.s.handle(bytes([0x09, 0x45]) + struct.pack("<HHHH", h, 0, 2, 0), b"")     # truncate to 2
        t, d = (12 << 11) | (34 << 5) | 28, ((2000 - 1980) << 9) | (5 << 5) | 6
        self.s.handle(bytes([0x06, 0x45]) + struct.pack("<HHHH", h, 0x4000, t, d), b"")
        p = os.path.join(self.dir, "sub", "new.bin")          # new names are lower case on Linux
        self.assertEqual(open(p, "rb").read(), b"ab")
        import datetime
        self.assertEqual(datetime.datetime.fromtimestamp(os.path.getmtime(p)),
                         datetime.datetime(2000, 5, 6, 12, 34, 56))
        rn = (bytes([0x11, 0x45]) + b"\0\0" + b"E:\\SUB\\NEW.BIN".ljust(0x50, b"\0")
              + b"E:\\RENAMED.BIN".ljust(0x50, b"\0"))
        self.assertEqual(self.st(self.s.handle(rn, b"")), 0)
        self.assertTrue(os.path.exists(os.path.join(self.dir, "renamed.bin")))
        r = self.s.handle(req(0x0F, "E:\\RENAMED.BIN"), b"")
        self.assertEqual(struct.unpack_from("<HHHH", r[0]), (0, 0x20, 0, 2))
        self.assertEqual(self.st(self.s.handle(req(0x13, "E:\\*.BIN", struct.pack("<H", 0)), b"")), 0)
        self.assertFalse(os.path.exists(os.path.join(self.dir, "renamed.bin")))

    def test_dirs_and_escape(self):
        self.assertEqual(self.st(self.s.handle(req(0x03, "E:\\NEWD"), b"")), 0)
        self.assertEqual(self.st(self.s.handle(req(0x03, "E:\\NEWD"), b"")), 5)
        self.assertEqual(self.st(self.s.handle(req(0x05, "E:\\NEWD"), b"")), 0)
        self.assertEqual(self.st(self.s.handle(req(0x05, "E:\\HELLO.TXT"), b"")), 3)
        self.assertEqual(self.st(self.s.handle(req(0x01, "E:\\NEWD"), b"")), 0)
        self.assertEqual(self.st(self.s.handle(req(0x0F, "E:\\..\\..\\ETC"), b"")), 3)
        self.assertEqual(self.st(self.s.handle(req(0x0F, "F:\\X"), b"")), 3)
        ro = FolderServer({"E": self.dir}, read_only=True)
        self.assertEqual(self.st(ro.handle(req(0x03, "E:\\NEWD"), b"")), 5)
        r = self.s.handle(bytes([0x0C, 0x45, 5]), b"")
        self.assertEqual(self.st(r), 0)

    def test_short_bodies(self):
        """A truncated request gets an error status; it must not raise into the session's loop."""
        with self.assertLogs("llra.server", "WARNING"):
            for op in (0x06, 0x08, 0x09, 0x0C, 0x1C, 0x21, 0x0E, 0x80):
                self.assertNotEqual(self.st(self.s.handle(bytes([op, 0x11]), b"")), 0)

    def test_new_name_through_a_link_out(self):
        """A new file or folder through a symlinked folder that points outside the drive is refused."""
        outside = tempfile.mkdtemp(prefix="llra-out-")
        self.addCleanup(__import__("shutil").rmtree, outside)
        os.symlink(outside, os.path.join(self.dir, "out"))
        self.assertEqual(self.st(self.s.handle(open_req(0x17, "E:\\OUT\\NEW.BIN", 0x12, 0x20, 2), b"")), 5)
        self.assertEqual(self.st(self.s.handle(req(0x03, "E:\\OUT\\NEWD"), b"")), 5)
        self.assertEqual(os.listdir(outside), [])

    def test_unknown(self):
        self.assertEqual(self.st(self.s.handle(bytes([0x99, 0x11]), b"")), 0x1199)
        r = self.s.handle(bytes([0x82, 0x45, 4, 0]), b"")          # 1182 drive info for E:
        self.assertEqual(r[0][:5], bytes([0, 0, 4, 3, 0]))


class StubLink:
    def __init__(self):
        self.sent = []
        self.inbox = []

    def send(self, t, h1, data, **kw):
        self.sent.append((t, h1, data))
        return True

    def poll(self, timeout):
        return None


class Duplicates(unittest.TestCase):
    def test_same_cc_new_seq_is_delivered(self):
        from llra.session import Session
        s = Session(StubLink(), "X")
        s.out_peer = 2

        def desc(seq):
            return struct.pack("<HBBBHHHB", 0, 0x52, 0xFF, 0xFF, seq, 0, 2, 2) + b"\0\0"
        s._handle((0x03, 0x40, desc(1)))
        s._handle((0x03, 0x40, desc(1)))           # a real resend: ACKed again, dropped
        s._handle((0x03, 0x40, desc(2)))           # same T, cc and h1 (cc wrapped), new message
        self.assertEqual([m.seq for m in s.messages], [1, 2])
        self.assertEqual(len(s.link.sent), 3)       # every copy was ACKed

    def test_sequence_wrap(self):
        from llra.session import Session, S_CLIENT
        s = Session(StubLink(), "X")
        s.in_seq[S_CLIENT] = 0x7FFF
        s._handle((0x03, 0x40, struct.pack("<HBBBHHHB", 0, 0x12, 0xFF, 0xFF, 0x7FFF, 0, 2, 2) + b"\0\0"))
        self.assertEqual(s.in_seq[S_CLIENT], 0)     # as the palmtop counts: increment, high byte & 7Fh


class LocalNames(unittest.TestCase):
    def test_peer_names_stay_one_component(self):
        from llra.files import local_name_check
        for bad in ("", ".", "..", "../x", "a/b", "A\\B", "C:X", "a\0b"):
            with self.assertRaises(ValueError):
                local_name_check(bad)
        self.assertEqual(local_name_check("README.TXT"), "README.TXT")
        from llra.__main__ import Shell
        with self.assertRaises(ValueError):
            Shell(None).local_name("..\\AUTOEXEC.BAT")
        from tcport.__main__ import Shell as TcShell

        class C:
            short = False
        with self.assertRaises(ValueError):
            TcShell(C()).local_name("../evil")


class Background(unittest.TestCase):
    def test_unexpected_error_closes_the_session(self):
        """An unexpected error in the background thread ends the session (serve waits on closed)."""
        from llra.session import Session

        class Broken(StubLink):
            def poll(self, timeout):
                raise ValueError("boom")
        s = Session(Broken(), "X")
        s.last_request = 0
        with self.assertLogs("llra.session", "ERROR"):
            s.start_background()
            s._bg.join(3)
        self.assertTrue(s.closed)
        self.assertFalse(s._bg.is_alive())


if __name__ == "__main__":
    unittest.main()
