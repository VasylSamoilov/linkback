# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""Unit tests for the LapLink for Windows peer services in ll6: file-transfer packets and objects, chat."""
import random
import struct
import unittest

from ll6 import cable, chat, ft, ftpacket as fp, wincomp


class Packets(unittest.TestCase):
    def test_roundtrip(self):
        p = fp.Packet(fp.NEW, fp.OP_VOLUMES, 0, [struct.pack("<I", fp.ALL_DRIVES)])
        b = p.encode()
        self.assertEqual(b[:4], bytes.fromhex("0400 1600"))
        self.assertEqual(struct.unpack_from("<H", b, 0x10)[0], len(b))
        q = fp.Packet.decode(b)
        self.assertEqual((q.cmd, q.op, q.version, q.items), (fp.NEW, fp.OP_VOLUMES, 0x100, p.items))

    def test_volume_list(self):
        # a VolumeList request in the form a 6.0b guest sends it
        req = bytes.fromhex("04 00 16 00 01 00 03 00 00 00 01 01 01 00 00 00 1e 00 00 00 00 00 04 00 00 00 00 00 00 00")
        self.assertEqual(fp.Packet(fp.NEW, fp.OP_VOLUMES, 0, [bytes(4)], fp.VERSION_60B).encode(), req)
        v = fp.Volume(bytes.fromhex("03 00 00 00 f3 7f 00 80 ba 31 00 80 00 00 00 00 00 00 00 00"
                                    "56 4f 4c 55 4d 45 2d 43 31 00 8f 5b"))
        self.assertEqual((v.letter, v.n1, v.n2, v.n3, v.label), ("C", 0x7FF30000, 0x31BA8000, 0x8000, "VOLUME-C1"))

    def test_copy_record(self):
        # a host's WritePrep (copy record TYPE 2) for C:\AUTOEXEC.BAT, in the form a 6.0 host sends it
        raw = bytes.fromhex(
            "02 00 00 00 00 00 00 00 00 00 ff ff ff ff ff ff ff ff 00 00 02 00 00 00 00 00 00 00 1b 02 00 00"
            + " 00" * 24 + " e8 27 20 00 e7 80 7a 5d 1b 02 00 00 00 00 00 00"
            " 41 55 54 4f 45 58 45 43 2e 42 41 54 00 00 00 00" + " 00" * 58 +
            " 01 00 43 3a 5c 41 55 54 4f 45 58 45 43 2e 42 41 54 00 01 00 43 3a 5c 41 55 54 4f 45 58 45 43 2e 42 41 54 00")
        r = ft.CopyRecord.decode(raw)
        self.assertEqual((r.type, r.code, r.file_size, r.file.name, r.file.size, r.file.attr, r.bufsize),
                         (2, 2, 539, "AUTOEXEC.BAT", 539, 0x20, 0x27E8))
        self.assertEqual(r.dst, ("A", "C:\\AUTOEXEC.BAT"))
        self.assertEqual(r.encode(), raw)


class Cable(unittest.TestCase):
    def test_peer_frames(self):
        # frames in the form two LapLink 6.0b peers exchange them
        self.assertEqual(cable.build_frame(1, 0, 0, bytes.fromhex("0c 10 01 0a 08 06 00 00 00 00 00 00 00 02 00 21 ff 23")),
                         bytes.fromhex("01 00 00 00 00 12 c7 2e 0c 74 0c 10 01 0a 08 06 00 00 00 00 00 00 00 02 00 21 ff 23"))
        self.assertEqual(cable.build_frame(2, 1), bytes.fromhex("02 00 01 00 00 00 00 00 73 c8"))
        self.assertEqual(cable.build_frame(8, 2, 0xC0, bytes.fromhex("06 00 05 91 01 00")),
                         bytes.fromhex("08 00 02 c0 00 06 b4 a0 05 db 06 00 05 91 01 00"))
        p = cable.parse_params(bytes.fromhex("0c 10 01 0a 08 06 00 00 00 00 00 00 00 02 00 21 ff 23"))
        self.assertEqual((p["maxdata"], p["flags"], p["baud"]), (0x806, 0x21, 115200))
        self.assertEqual(cable.parse_params(cable.params())["flags"] & 8, 8)

    def test_link_with_fake_host(self):
        h = FakeHost()
        link = cable.CableLink(h)
        link.SETTLE = 0
        link.wait_up(5)
        link.send(b"hello")
        for _ in range(5):
            link.poll(0.01)
        frames = [v for k, v in h.log if k == "frame"]
        self.assertEqual([(f.type, f.b2) for f in frames], [(1, 0), (2, 1), (8, 2)])
        self.assertEqual(frames[-1].data, b"hello")
        self.assertEqual(link.role, "requester")

    def test_link_host_requests(self):
        # the host sends 01: we answer 03 (number 0), our data then starts at 1 (as between two 6.0b peers:
        # the responder's frames are numbered 0, 1, 2, ...; a repeated number is dropped as a duplicate)
        h = FakeHost(request=True)
        link = cable.CableLink(h)
        link.SETTLE = 0
        link.wait_up(5)
        link.send(b"hello")
        for _ in range(5):
            link.poll(0.01)
        frames = [v for k, v in h.log if k == "frame"]
        self.assertEqual([(f.type, f.b2) for f in frames], [(3, 0), (8, 1)])
        self.assertEqual(link.role, "responder")

    def test_stale_data_before_link(self):
        # a data frame from a link the peer still counts as up is acknowledged, but not delivered (and the
        # messages list does not grow while waiting for the link)
        h = FakeHost(request=True, stale=b"\x06\x09\x00\xb0\x00\x00")
        link = cable.CableLink(h)
        link.SETTLE = 0
        link.wait_up(5)
        self.assertEqual(link.poll(0.01), [])
        self.assertEqual(link.stats.get("stale"), 1)


class FakeHost:
    """The token side of a LapLink for Windows cable peer that answers a link request (or sends one: request=True) and
    acknowledges frames. stale: a data frame sent first, as from a link that is still up on the host's side."""

    def __init__(self, request=False, stale=None):
        self.out = bytearray()
        self.p = cable.Parser()
        self.q = []
        self.state = "idle"
        self.log = []
        if stale is not None:
            self.q.append(cable.build_frame(8, 23, 0xC0, stale))
        if request:
            self.q.append(cable.build_frame(1, 0, 0, cable.params()))
        if self.q:
            self.out.append(cable.REQ)
            self.state = "more"

    def write(self, data):
        for kind, v in self.p.feed(bytes(data)):
            self.log.append((kind, v))
            if kind == "tok":
                if v == cable.REQ and self.state == "idle":
                    self.out.append(cable.GO)
                    self.p.expect_frame = True
                elif v == cable.GO and self.state == "more":
                    self.out += self.q.pop(0)
                    self.state = "wait_ack"
                elif v in (cable.ACK_IDLE, cable.ACK_MORE) and self.state == "wait_ack":
                    if v == cable.ACK_MORE:
                        self.out.append(cable.GO)
                        self.p.expect_frame = True
                        self.state = "idle"
                    elif self.q:
                        self.out.append(cable.REQ)
                        self.state = "more"
                    else:
                        self.state = "idle"
            else:
                if v.type == 1:
                    self.q.append(cable.build_frame(3, 0, 0, cable.params()))
                elif v.type == 3:
                    self.q.append(cable.build_frame(2, 1))
                self.out.append(cable.ACK_MORE if self.q else cable.ACK_IDLE)
                self.state = "more" if self.q else "idle"

    def read(self, timeout):
        d = bytes(self.out)
        self.out.clear()
        return d


class Objects(unittest.TestCase):
    def test_objects(self):
        self.assertEqual(fp.path_obj("C", "\\DOS"), b"\x03\x00\\DOS\x00")
        self.assertEqual(fp.parse_path(b"\x03\x00\\DOS\x00"), ("C", "\\DOS"))
        self.assertEqual(fp.split_path("c:\\dos\\x"), ("C", "\\dos\\x"))
        self.assertEqual(fp.split_path("C:"), ("C", "\\"))
        t = fp.dos_datetime((1995, 7, 13, 10, 20, 30))
        self.assertEqual(fp.from_dos_datetime(t), (1995, 7, 13, 10, 20, 30))
        m = ft.dos_match
        self.assertTrue(m("*.*", "README") and m("*", "A.TXT") and m("*.txt", "A.TXT") and m("A?.B*", "AB.BAT"))
        self.assertFalse(m("*.TXT", "A.BAT") or m("A*", "ABC.TXT") or m("*.", "A.TXT"))
        self.assertTrue(m("A*", "ABC") and m("*.", "README"))
        e = fp.FileEntry("AUTOEXEC.BAT", 535, 0x20, t)
        (d,) = fp.FileEntry.decode_many(e.encode())
        self.assertEqual((d.name, d.size, d.attr, d.dostime), ("AUTOEXEC.BAT", 535, 0x20, t))


class Compression(unittest.TestCase):
    """Framing A blocks (ll6/wincomp.py). Vectors: the protocol document's, and what the original 6.0b
    compressor wrote for the same inputs; our encoder writes the same bytes for them."""
    ENGINE_LZS = [
        (b"", "c000"), (b"A", "20e000"), (b"AAAA", "20e05c00"), (b"ababab", "3098b05600"),
        (b"x" * 128, "3c607ffffffffb00"), (b"x" * 129, "3c607ffffffffc3000"),
        (b"Hello, LapLink history test! " * 20,
         "24194d86c378b0404c309c09869371ac4068349cce86f391e4407432e20108833bffffffffffffffffffffffffffffffffff"
         "ffe780")]

    def test_lzs_vectors(self):
        for raw, hx in self.ENGINE_LZS:
            z = bytes.fromhex(hx)
            self.assertEqual(wincomp.lzs_encode(raw), z, raw[:16])
            self.assertEqual(wincomp.lzs_decode(z, len(raw)), raw)

    def test_lzs_roundtrip(self):
        r = random.Random(4)
        words = [bytes(r.choice(b"abcdef") for _ in range(r.randint(1, 7))) for _ in range(50)]
        for d in (bytes(r.randrange(256) for _ in range(5000)), b"".join(r.choice(words) for _ in range(3000)),
                  bytes(3000) + b"\1" + bytes(2100), bytes(range(256)) * 12):
            z = wincomp.lzs_encode(d)
            self.assertEqual(wincomp.lzs_decode(z, len(d)), d)
        # an 11-bit offset of 0 ends a stream too
        self.assertEqual(wincomp.lzs_decode(bytes([0x20, 0xC0, 0x00, 0x00]), 5), b"A")

    def test_rle(self):
        enc = wincomp.rle_encode
        self.assertEqual(enc(b"x" * 128), bytes.fromhex("ff 78 01 78"))       # the protocol document's vector
        self.assertEqual(enc(b"x" * 127), bytes.fromhex("ff 78"))
        self.assertEqual(enc(b"x" * 130), bytes.fromhex("ff 78 83 78"))
        self.assertEqual(enc(b"aaaab"), bytes.fromhex("84 61 01 62"))
        self.assertEqual(enc(b"abcccccde"), bytes.fromhex("02 61 62 85 63 02 64 65"))
        for d in (b"ab", b"aaab", b"abcaaa", b"abcaaaaxyz", bytes(range(1, 130)) + b"zzzz"):
            self.assertIsNone(enc(d), d)                # not shorter: the engine returns 0
        # literal groups as the engine cuts them (a pair from 125 bytes on starts a new group, the 127th
        # byte is taken whatever it is)
        lit = bytes(range(1, 128))
        tail = b"\xdd" * 120
        for k, mid, groups in ((123, b"\xee\xee\xcc\xcc", [125, 22]), (125, b"\xee\xee", [125, 22]),
                               (126, b"\xee" * 3, [127, 22]), (126, b"\xee" * 4, [127, -3, 20]),
                               (124, b"\xee\xee\xcc\xcc", [127, 21]), (122, b"\xee" * 3, [122, -3, 20])):
            d = lit[:k] + mid + lit[:20] + tail
            e = enc(d)
            got, i = [], 0
            while i < len(e):
                got.append(e[i] if e[i] < 0x80 else -(e[i] & 0x7F))
                i += 1 + e[i] if e[i] < 0x80 else 2
            self.assertEqual(got, groups + [-120], (k, mid))
            self.assertEqual(wincomp.rle_decode(e), d)

    def test_blocks(self):
        text = b"LapLink for Windows block test\r\n" * 300
        z = wincomp.compress_block(text)
        self.assertEqual(struct.unpack_from("<HHH", z), (1, len(text), 0))
        self.assertEqual(wincomp.decompress_block(z), text)
        runs = b"A" * 500 + bytes(range(40)) + b"\0" * 3000
        z = wincomp.compress_block(runs)
        self.assertEqual(struct.unpack_from("<HH", z), (1, len(runs)))
        self.assertTrue(struct.unpack_from("<H", z, 4)[0] > 0)      # RLE length
        self.assertEqual(wincomp.decompress_block(z), runs)
        r = random.Random(2)
        self.assertIsNone(wincomp.compress_block(bytes(r.randrange(256) for _ in range(4000))))
        item = ft.block_item(wincomp.compress_block(text), True, True)
        self.assertEqual(item[:2], b"\1\0")
        self.assertEqual(ft.parse_block(item), (text, True, True))
        self.assertEqual(ft.parse_block(ft.block_item(b"abc", False)), (b"abc", False, False))
        with self.assertRaises(ValueError):
            wincomp.decompress_block(b"\xff\xff\x10\x00\x0b" + bytes(11))   # framing B


class Chat(unittest.TestCase):
    def test_encode(self):
        self.assertEqual(chat.encode("hi"), [b"\x02Dhi"])
        long = chat.encode("x" * (chat.MAX_TEXT + 5))
        self.assertEqual([len(m) for m in long], [chat.MAX_TEXT + 2, 7])
        self.assertTrue(all(m[1:2] == b"D" for m in long))

    def test_name_line(self):
        # LapLink for Windows 6.0b's own message form (its computer name in the dashed line) and ours
        host = bytes.fromhex("02 44") + b"---------- WIN95 ----------\r\nSecond line\r\n"
        r = chat.Receiver()
        self.assertEqual(r.feed(host), "Second line")
        self.assertEqual(r.name, "WIN95")
        self.assertEqual(chat.encode("Grüße", name="LINUX"),
                         [b"\x02D---------- LINUX ----------\r\nGr\xfc\xdfe\r\n"])
        long = chat.encode("y" * 5000, name="LINUX")
        self.assertTrue(all(m.startswith(b"\x02D---------- LINUX ----------\r\n") and m.endswith(b"y\r\n") and
                            len(m) <= chat.MAX_TEXT + 2 for m in long), [len(m) for m in long])
        self.assertEqual(sum(m.count(b"y") for m in long), 5000)
        self.assertEqual(chat.split_name("---------- A B ----------\r\nx\r\ny\r\n"), ("A B", "x\r\ny"))
        self.assertEqual(chat.split_name("-----------\r\n"), (None, "-----------\r\n"))

    def test_receive(self):
        r = chat.Receiver()
        self.assertEqual(r.feed(b"\x02Dhello\x00"), "hello")
        self.assertIsNone(r.feed(b"\x02Aab"))
        self.assertEqual(r.feed(b"\x02Ccd"), "abcd")


if __name__ == "__main__":
    unittest.main()
