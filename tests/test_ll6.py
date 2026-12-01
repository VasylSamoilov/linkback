# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""Unit tests for the LapLink 6 client (ll6): CRC, frames as the original DOS host sends them, the frame
parser, the link over a lossy in-memory line, session headers, RLE, the RC decoder, keys, and the capture
decoder on a synthetic recording."""
import io
import os
import random
import shutil
import struct
import tempfile
import unittest

from ll6 import rc
from ll6.capture import decode
from ll6.keys import SHIFT, parse_keys, unescape
from ll6.link import LACK, LREQ, FrameParser, Link, build_frame, crc16, link_params
from ll6.session import connect_data, header, parse


class Crc(unittest.TestCase):
    def test_check_value(self):
        # the host's link CRC (reflected CRC-16, poly 8408h, init FFFFh): check value of "123456789"
        self.assertEqual(crc16(b"123456789"), 0x6F91)

    def test_host_frames(self):
        # as the original DOS host sends them (in an emulator, COM1, 115200)
        c0 = bytes.fromhex("aa 00 c0 00 00 0d 41 80 36 10 0d 10 08 0a 02 06 00 c8 00 00 00 00 00")
        c0r = bytes.fromhex("aa 00 c0 80 00 0d 4d 6c 36 10 0d 10 08 0a 02 06 00 c8 00 00 00 00 00")
        d0 = bytes.fromhex("aa 00 d0 00 00 00 59 c4")
        self.assertEqual(build_frame(0, LREQ, 0, link_params(0, 200)), c0)
        self.assertEqual(build_frame(0, LREQ, 0x80, link_params(0, 200)), c0r)
        self.assertEqual(build_frame(0, LACK, 0), d0)

    def test_spec_examples(self):
        # docs/protocols/laplink6-link.md §11 (Examples)
        self.assertEqual(build_frame(0, 0x80, 0x01), bytes.fromhex("AA 00 80 01 00 00 D6 0E"))
        self.assertEqual(build_frame(0xC0, 0x01, 0x00, bytes.fromhex("06 00 00 16 00 03")),
                         bytes.fromhex("AA C0 01 00 00 06 93 46 71 5D 06 00 00 16 00 03"))


class Parser(unittest.TestCase):
    def test_frames_text_and_noise(self):
        text = []
        p = FrameParser(text.append)
        good = build_frame(0xC0, 1, 0, b"hello")
        bad = bytearray(build_frame(0xC0, 2, 0, b"world"))
        bad[-1] ^= 1
        stream = b"+++ATS0=0H\r" + good + bytes(bad) + b"\xaa\x00" + build_frame(0, 0x80, 1)
        out = []
        for i in range(0, len(stream), 3):          # in small pieces
            out += p.feed(stream[i:i + 3])
        self.assertEqual([(f.b2, f.data) for f in out], [(1, b"hello"), (0x80, None)])
        self.assertIn(b"ATS0=0H", b"".join(text))
        self.assertGreaterEqual(p.bad, 1)


class Pipe:
    """One direction of an in-memory line; drop(raw) -> True discards a write."""

    def __init__(self):
        self.inbox = bytearray()
        self.peer = None
        self.drop = None

    def write(self, data):
        if self.drop and self.drop(bytes(data)):
            return
        self.peer.inbox += data

    def read(self, timeout):
        d, self.inbox = bytes(self.inbox), bytearray()
        return d

    def set_carrier(self, on):
        pass


def pipe_pair():
    a, b = Pipe(), Pipe()
    a.peer, b.peer = b, a
    return a, b


class LinkLoopback(unittest.TestCase):
    def run_pair(self, drop_every=0, n=40, size=700):
        ta, tb = pipe_pair()
        count = [0]

        def dropper(raw):
            if raw[2] & 0x80 == 0:                  # I-frames only
                count[0] += 1
                return drop_every and count[0] % drop_every == 0
            return False
        ta.drop = dropper
        a, b = Link(ta, answer_modem=False), Link(tb, answer_modem=False)
        for _ in range(50):
            a.poll(0)
            b.poll(0)
            if a.up and b.up:
                break
            a.last_c0 = b.last_c0 = 0               # no real 2 s waits in a unit test
        self.assertTrue(a.up and b.up)
        rnd = random.Random(1)
        msgs = [bytes(rnd.randrange(256) for _ in range(rnd.randrange(1, size))) for _ in range(n)]
        for m in msgs:
            a.send(m)
        got = []
        for _ in range(4000):
            got += b.poll(0)
            a.poll(0)
            for e in a.unacked.values():            # age the timers instead of sleeping
                e[2] -= 0.25
            if len(got) == n:
                break
        self.assertEqual(got, msgs)
        return a, b

    def test_clean(self):
        a, b = self.run_pair()
        self.assertEqual(a.stats["retx"], 0)

    def test_lossy(self):
        a, b = self.run_pair(drop_every=5)
        self.assertGreater(a.stats["retx"] + a.stats["srej_rx"], 0)


class SerialOnPty(unittest.TestCase):
    """SerialTransport (RTS/CTS on, write timeout) over a pty: the modem answer and a link frame both ways."""

    def test_pty(self):
        import pty
        import select
        from ll6.transport import SerialTransport
        master, slave = pty.openpty()
        t = SerialTransport(os.ttyname(slave))
        try:
            os.write(master, b"ATZ\r")
            link = Link(t)
            link.poll(0.3)
            r, _, _ = select.select([master], [], [], 2)
            got = os.read(master, 4096) if r else b""
            self.assertIn(b"\r\nOK\r\n", got)
            self.assertIn(build_frame(0, LREQ, 0, link_params(0, 200)), got)    # our first C0
            os.write(master, build_frame(0, LREQ, 0, link_params(0, 200)) + build_frame(0, LACK, 0))
            for _ in range(20):
                link.poll(0.05)
                if link.up:
                    break
            self.assertTrue(link.up)
        finally:
            t.close()
            os.close(master)
            os.close(slave)


class SessionLayer(unittest.TestCase):
    def test_header(self):
        m = header(2, 0, 0x27, 4) + b"\x03\x0a\x00\x07"
        self.assertEqual(m.hex(" "), "06 02 00 27 00 04 03 0a 00 07")
        self.assertEqual(parse(m), (2, 0, 0x27, 4, b"\x03\x0a\x00\x07"))

    def test_connect_data(self):
        cd = connect_data("LINUX", "GUEST", "pw", 4)
        self.assertEqual(len(cd), 0x3E)
        self.assertEqual(cd[0x15:0x1A], b"GUEST")
        self.assertEqual(cd[0x2A:0x2C], b"pw")
        self.assertEqual(cd[0x35], 4)


class Rle(unittest.TestCase):
    def test_spec_rows(self):
        self.assertEqual(rc.rle_decode(bytes.fromhex("20 20 4e"))[0], b" " * 80)
        self.assertEqual(rc.rle_decode(bytes.fromhex("07 07 4e"))[0], b"\x07" * 80)

    def test_long_run_and_round_trip(self):
        self.assertEqual(rc.rle_decode(bytes.fromhex("00 00 ff 2c 01"))[0], bytes(302))
        rnd = random.Random(2)
        for _ in range(200):
            data = bytes(rnd.choice([0, 0, 1, 0x55, rnd.randrange(256)]) for _ in range(rnd.randrange(1, 900)))
            enc = rc.rle_encode(data)
            self.assertEqual(rc.rle_decode(enc), (data, len(enc)))


class Decoder(unittest.TestCase):
    def test_rows_and_delta(self):
        # docs/protocols/laplink6-remote-control.md §8: a blank row, then a row from cached slots with the trailing
        # attribute slot dropped by the delta coding
        s = rc.TextScreen()
        d = rc.Decoder(s)
        d.feed_data(bytes.fromhex("05 c4 01 20 20 4e 05 c9 d0 07 07 4e 05 15 00 00 01 d0"))
        d.feed_data(bytes.fromhex("05 c4 03 41 41 4e 04 15 03 00 03"))
        self.assertEqual(bytes(s.chars[0]), b" " * 80)
        self.assertEqual(bytes(s.attrs[0]), b"\x07" * 80)
        self.assertEqual(bytes(s.chars[3]), b"A" * 80)
        self.assertEqual(bytes(s.attrs[3]), b"\x07" * 80)
        self.assertEqual(d.problems, [])

    def test_continued_unit_and_tile(self):
        # one C1 tile (80x32, fmt 1: 320 bytes) split over units (FFh = continues), then a blit.
        # The tile header is sent raw, the pixels RLE coded (as the original host sends tiles).
        s = rc.TextScreen()
        d = rc.Decoder(s)
        rnd = random.Random(3)
        pix = bytes(rnd.randrange(256) for _ in range(320))
        msg = b"\xc1\x05" + struct.pack("<HHB", 80, 32, 1) + rc.rle_encode(pix)
        units = rc.units(msg)
        self.assertEqual(units[0][0], 0xFF)
        stream = b"".join(units)
        d.feed_data(stream[:100])                   # a unit may span data messages
        d.feed_data(stream[100:])
        d.feed_data(b"\x0f\x01" + struct.pack("<HHBHHHHB", 160, 32, 5, 0, 0, 80, 32, 0xCC))
        self.assertEqual(s.tiles[(160, 32)], (80, 32, pix, 1))
        self.assertEqual(d.problems, [])

    def test_hello_and_keys(self):
        h = rc.hello()
        self.assertEqual(len(h), 51)
        self.assertEqual(struct.unpack_from("<H", h, 1 + 8)[0], 0x000B)
        self.assertEqual(rc.key_msg(0x61, 0x1E).hex(" "), "31 00 61 1e 00 00")
        self.assertEqual(rc.units(b"\x31" + bytes(300))[0][0], 0xFF)

    def test_key_table(self):
        self.assertEqual(parse_keys("aA\r"), [(0x61, 0x1E, False, 0), (0x41, 0x1E, False, SHIFT),
                                              (0x0D, 0x1C, False, 0)])
        self.assertEqual(parse_keys("{up}{f1}"), [(0xE0, 0x48, True, 0), (0, 0x3B, False, 0)])
        # the CLI form: keys "dir\r" arrives with a backslash and an r
        self.assertEqual(unescape("dir\\r"), "dir\r")
        self.assertEqual(unescape("a\\\\b\\x41\\e\\q"), "a\\bA\x1b\\q")
        self.assertEqual(parse_keys(unescape("dir\\r"))[-1], (0x0D, 0x1C, False, 0))


def record(d, us, data):
    """One record of a recording (direction, microseconds, length, bytes); FFh in the data is doubled, as
    the recorder escapes it."""
    if d != 2:
        data = data.replace(b"\xff", b"\xff\xff")
    return struct.pack("<BQI", d, us, len(data)) + data


class Replay(unittest.TestCase):
    """ll6.capture on a synthetic recording: link setup, our hello, a host RC session (text slots, a row,
    TTY characters, a scroll with an FFh byte), a line-state byte, then a second viewer and a second session."""

    def session(self, d, ns, src, dst, msgs, code=0x27, us=0):
        data = b"".join(b"".join(rc.units(m)) for m in msgs) if code == 0x27 else b"".join(msgs)
        return record(d, us + ns * 100 + d, build_frame(0xC0, ns, 0, header(src, dst, code) + data))

    def test_replay(self):
        rec = (record(0, 0, build_frame(0, LREQ, 0, link_params(0, 200)))
               + record(1, 10, build_frame(0, LREQ, 0, link_params(0, 200)) + build_frame(0, LACK, 0))
               + record(0, 20, build_frame(0, LACK, 0))
               + self.session(0, 1, 1, 2, [rc.hello()])
               + record(1, 30, b"\xff\x03")                 # a line-state byte, not data
               + self.session(1, 1, 2, 1, [b"\x41" + bytes.fromhex("01 03 50 00 19 00") + bytes(8),
                                           b"\xc4\x01" + rc.rle_encode(b"A" * 80),
                                           b"\xc9\xd0" + rc.rle_encode(b"\x07" * 80),
                                           b"\x15" + bytes([3, 0, 1, 0xD0])])
               + self.session(1, 2, 2, 1, [bytes([0x13, c, 7]) for c in b"TTY-ECHO\r\n"]
                              + [b"\x14" + bytes.fromhex("ff 0e 0a 07 28 70")])
               + record(2, 3000, b"second viewer")
               + record(0, 3010, build_frame(0, LREQ, 0, link_params(0, 200)))
               + record(1, 3020, build_frame(0, LREQ, 0, link_params(0, 200)) + build_frame(0, LACK, 0))
               + self.session(0, 1, 1, 2, [connect_data("LINUX", "GUEST", "pw", 4)], code=0xB0, us=4000)
               + self.session(1, 1, 2, 1, [], code=0x91, us=4000)
               + self.session(1, 2, 2, 1, [b"\x10" + struct.pack("<BBHH", 0, 3, 80, 25)], us=4000))
        tmp = tempfile.mkdtemp(prefix="ll6-replay-")
        try:
            path = os.path.join(tmp, "session.bin")
            with open(path, "wb") as f:
                f.write(rec)
            out = io.StringIO()
            sides = decode(path, out)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        self.assertNotIn("!!", out.getvalue())
        self.assertIn("-- second viewer", out.getvalue())
        host = sides[1].sessions
        self.assertEqual(len(host), 2)                      # two RC sessions, the second after a new connect
        first = host[0][1]
        self.assertEqual(first.hello_reply[:6], bytes.fromhex("01 03 50 00 19 00"))
        self.assertIn("TTY-ECHO", first.sink.text())
        self.assertEqual(bytes(first.sink.chars[3]), b"A" * 80)
        self.assertEqual([b.hex(" ") for t, b in first.log if t == 0x14], ["ff 0e 0a 07 28 70"])
        self.assertEqual(bytes(b[0] for t, b in first.log if t == 0x13), b"TTY-ECHO\r\n")
        self.assertEqual(host[1][1].counts, {0x10: 1})
        self.assertEqual(sides[0].sessions[0][1].counts.get(0x40), 1)   # our hello


if __name__ == "__main__":
    unittest.main()
