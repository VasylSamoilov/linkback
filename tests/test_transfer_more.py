# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""retroterm.transfer: the protocols and options the device terminals have beyond the first set:
XMODEM-1K-G, SEAlink, raw ASCII, Kermit transfer character sets, ZMODEM crash recovery modes. Ours against ours, and lrzsz / C-Kermit on a pty where they can play.

    python3 -m unittest tests.test_transfer_more
"""
import os
import unittest

from retroterm import transfer
from tests.test_transfer import (FAST, KERMIT, LRZSZ, POSIX, Base, Noise, in_thread, join, mem_pair)


class Xmodem1kG(Base):
    def test_ours(self):
        for name in ("Small.TXT", "Block128.bin", "Mid.Bin", "ctl.bin", "big.dat"):
            with self.subTest(name=name):
                s, r, d = self.ours("xmodem-1k-g", [name], ropts=dict(FAST, filename=name))
                self.assertTrue(s[0].ok and r[0].ok, (s, r))
                self.assertSame(name, os.path.join(d, name), padded=True)

    def test_streams_without_acks(self):
        """Only the EOT is ACKed: the receiver writes 'G' and one ACK, nothing per block."""
        a, b = mem_pair()
        wrote = []
        orig = b.write

        def spy(data):
            wrote.append(bytes(data))
            orig(data)
        b.write = spy
        d = self.newdir("g")
        prog = []
        rt, rbox = in_thread(transfer.receive, b, d, "xmodem-1k-g", options=dict(FAST, filename="m"))
        st, sbox = in_thread(transfer.send, a, [self.files["Mid.Bin"]], "xmodem-1k-g", progress=prog.append,
                             options=FAST)
        self.assertTrue(join(st, sbox)[0].ok)
        self.assertTrue(join(rt, rbox)[0].ok)
        sent = b"".join(wrote)
        self.assertEqual(sent.count(b"\x06"), 1, sent)
        self.assertTrue(sent.startswith(b"G"))
        self.assertTrue(prog[-1]["negotiated"]["streaming"])
        self.assertEqual(prog[-1]["negotiated"]["block_size"], "1024 (128 for short ends)")

    def test_noise_aborts(self):
        s, r, d = self.ours("xmodem-1k-g", ["Mid.Bin"], ropts=dict(FAST, filename="m"),
                            noise=(Noise(5, rate=1.0, skip=3), None))
        self.assertFalse(r[-1].ok)
        self.assertIn("XMODEM-1K-G", r[-1].error)
        self.assertFalse(s[-1].ok)

    def test_receiver_asks_c(self):
        """Our 1K-G sender to a plain XMODEM-1K receiver ('C'): ACKs, noted as a quirk."""
        a, b = mem_pair()
        d = self.newdir("gc")
        prog = []
        rt, rbox = in_thread(transfer.receive, b, d, "xmodem-1k", options=dict(FAST, filename="m"))
        st, sbox = in_thread(transfer.send, a, [self.files["Mid.Bin"]], "xmodem-1k-g", progress=prog.append,
                             options=FAST)
        self.assertTrue(join(st, sbox)[0].ok)
        self.assertTrue(join(rt, rbox)[0].ok)
        self.assertSame("Mid.Bin", os.path.join(d, "m"), padded=True)
        self.assertTrue(any("instead of 'G'" in q for q in prog[-1]["quirks"]), prog[-1]["quirks"])

    def test_sender_ignores_g(self):
        """Our 1K-G receiver to a sender that knows no 'G' (plain XMODEM-1K): falls back to 'C'."""
        a, b = mem_pair()
        d = self.newdir("gf")
        prog = []
        rt, rbox = in_thread(transfer.receive, b, d, "xmodem-1k-g", progress=prog.append,
                             options=dict(FAST, filename="m", crc_tries=2))
        st, sbox = in_thread(transfer.send, a, [self.files["Mid.Bin"]], "xmodem-1k", options=FAST)
        self.assertTrue(join(st, sbox)[0].ok)
        self.assertTrue(join(rt, rbox)[0].ok)
        self.assertSame("Mid.Bin", os.path.join(d, "m"), padded=True)
        self.assertIn("sender ignored 'G': fell back to 'C' (with ACKs)", prog[-1]["quirks"])


@unittest.skipUnless(LRZSZ and POSIX, "lrzsz not installed")
class Xmodem1kGLrzsz(Base):
    def test_sx_to_our_g(self):
        """lrzsz has no XMODEM-1K-G (rx never asks 'G'; sx takes 'G' as a start, then waits for an ACK per
        block): our 1K-G receiver notices the missing block 2, ACKs and goes on with ACKs."""
        prog = []
        d = self.newdir("sxg")
        p = self.tool(["sx", "-q", "-k", "Mid.Bin"], self.src, "sxg")
        res = transfer.receive(p, d, "xmodem-1k-g", progress=prog.append,
                               options=dict(filename="Mid.Bin", timeout=2))
        self.assertEqual(p.wait(60), 0)
        self.assertTrue(res[0].ok, res)
        self.assertSame("Mid.Bin", os.path.join(d, "Mid.Bin"), padded=True)
        self.assertIn("sender waits for ACKs after 'G': XMODEM-1K with ACKs", prog[-1]["quirks"])


class AsciiRaw(Base):
    def test_bytes_as_they_are(self):
        """No line-ending translation, no ^Z stripping, no codepage, even when the options ask for them."""
        data = b"one\r\ntwo\nthree\rfour\x00\xff\x80" + bytes(range(256)) * 9 + b"\x1a"
        p = self.add("raw.bin", data)
        a, b = mem_pair()
        prog = []
        s = transfer.send(a, [p, self.files["Small.TXT"]], "ascii-raw", progress=prog.append,
                          options={"eol": "lf", "char_delay": 0.5, "line_delay": 0.5, "text": "text",
                                   "text_codepage": "cp866"})
        self.assertTrue(all(r.ok for r in s), s)
        self.assertEqual(b.read(1 << 20, 0.2), data + self.data("Small.TXT"))
        self.assertEqual(prog[-1]["negotiated"]["eol"], "as in the file (raw)")

    def test_capture_and_cancel(self):
        a, b = mem_pair()
        d = self.newdir("rawcap")
        rt, rbox = in_thread(transfer.receive, b, d, "ascii-raw", options={"idle_timeout": 0.5, "filename": "r"})
        s = transfer.send(a, [self.files["ctl.bin"]], "ascii-raw")
        r = join(rt, rbox)
        self.assertTrue(s[0].ok and r[0].ok)
        self.assertSame("ctl.bin", r[0].path)
        a, b = mem_pair()
        s = transfer.send(a, [self.files["big.dat"]], "ascii-raw", options={"cancel": lambda: True})
        self.assertFalse(s[0].ok)


def put(d, name, data, mtime):
    p = os.path.join(d, name)
    with open(p, "wb") as f:
        f.write(data)
    os.utime(p, (mtime, mtime))
    return p


class ZmodemRecovery(Base):
    """Crash recovery by CRC, by date (Procomm's two modes) or by length, and the ZF1 management options."""
    MT = 1700000000

    def zm(self, d, names, opts=None, ropts=None):
        a, b = mem_pair()
        prog = []
        rt, rbox = in_thread(transfer.receive, b, d, "zmodem", progress=prog.append, options=dict(FAST, **(ropts or {})))
        st, sbox = in_thread(transfer.send, a, [self.files[n] for n in names], "zmodem",
                             options=dict(FAST, **(opts or {})))
        return join(st, sbox), join(rt, rbox), prog

    def test_resume_checks(self):
        data = self.data("Mid.Bin")
        bad = b"x" * 3000
        for check, part, mtime, resumed in (("crc", data, self.MT + 999, True), ("crc", bad, self.MT, False),
                                            ("date", bad, self.MT, True), ("date", data, self.MT + 600, False),
                                            ("length", bad, 0, True)):
            with self.subTest(check=check, good=part is data, mtime=mtime):
                d = self.newdir("zrc")
                put(d, "Mid.Bin", part[:3000], mtime)
                s, r, prog = self.zm(d, ["Mid.Bin"], {"resume": True}, {"resume_check": check})
                self.assertTrue(r[0].ok, r)
                self.assertEqual(r[0].offset, 3000 if resumed else 0)
                with open(r[0].path, "rb") as f:
                    got = f.read()
                self.assertEqual(got, (part[:3000] + data[3000:]) if resumed else data)

    def test_partial_gets_sender_date(self):
        """An interrupted download carries the sender's date: a later recovery by date continues it."""
        import threading
        ev = threading.Event()
        d = self.newdir("zpart")
        a, b = mem_pair()
        rt, rbox = in_thread(transfer.receive, b, d, "zmodem", progress=lambda e: e["bytes"] > 200000 and ev.set(),
                             options=dict(FAST, cancel=ev, progress_interval=0))
        st, sbox = in_thread(transfer.send, a, [self.files["big.dat"]], "zmodem", options=FAST)
        join(st, sbox)
        r = join(rt, rbox)
        self.assertFalse(r[0].ok)
        p = os.path.join(d, "big.dat")
        self.assertEqual(int(os.path.getmtime(p)), self.MT)
        have = os.path.getsize(p)
        self.assertGreater(have, 0)
        s, r, prog = self.zm(d, ["big.dat"], {"resume": True}, {"resume_check": "date"})
        self.assertTrue(r[0].ok, r)
        self.assertEqual(r[0].offset, have)
        self.assertSame("big.dat", p, mtime=True)
        self.assertEqual(prog[-1]["negotiated"]["resume_check"], "by date and time match")

    def test_management(self):
        old, new = self.MT - 1000, self.MT + 1000
        small = self.data("Small.TXT")
        for manage, local, mtime, want in (
                ("newer", b"old", old, "replace"), ("newer", b"old", new, "skip"),
                ("newer-or-longer", b"o", new, "replace"), ("newer-or-longer", small + b"more", new, "skip"),
                ("crc", small, new, "skip"), ("crc", small[:-1] + b"#", self.MT, "replace"),
                ("diff", small, self.MT, "skip"), ("diff", small, old, "replace"),
                ("protect", b"mine", old, "skip"), ("clobber", b"mine", new, "replace"),
                ("append", b"head:", old, "append"), ("rename", b"mine", old, "rename")):
            with self.subTest(manage=manage, mtime=mtime, local=local[:6]):
                d = self.newdir("zmg")
                p = put(d, "Small.TXT", local, mtime)
                s, r, prog = self.zm(d, ["Small.TXT"], {"manage": manage})
                with open(p, "rb") as f:
                    got = f.read()
                if want == "skip":
                    self.assertFalse(r[0].ok)
                    self.assertIn("skipped", r[0].error)
                    self.assertEqual(got, local)
                elif want == "replace":
                    self.assertTrue(r[0].ok, r)
                    self.assertEqual(got, small)
                elif want == "append":
                    self.assertTrue(r[0].ok, r)
                    self.assertEqual(got, local + small)
                else:
                    self.assertTrue(r[0].ok, r)
                    self.assertEqual(got, local)
                    self.assertSame("Small.TXT", os.path.join(d, "Small.1.TXT"))
        # ignored on request: our own policy (rename)
        d = self.newdir("zmg")
        put(d, "Small.TXT", b"mine", old)
        s, r, prog = self.zm(d, ["Small.TXT"], {"manage": "protect"}, {"manage_rx": "ignore"})
        self.assertTrue(r[0].ok)
        self.assertTrue(r[0].path.endswith("Small.1.TXT"))
        # ZMSKNOLOC: only files that are here
        d = self.newdir("zmg")
        s, r, prog = self.zm(d, ["Small.TXT"], {"manage": "clobber", "skip_no_local": True})
        self.assertFalse(r[0].ok)
        self.assertIn("ZMSKNOLOC", r[0].error)


@unittest.skipUnless(LRZSZ and POSIX, "lrzsz not installed")
class ZmodemManagementLrzsz(Base):
    MT = 1700000000

    def test_sz_flags_to_us(self):
        small = self.data("Small.TXT")
        for flags, local, mtime, want in ((["-n"], b"old", self.MT + 1000, b"old"),
                                          (["-n"], b"old", self.MT - 1000, small),
                                          (["-p"], b"mine", self.MT - 1000, b"mine"),
                                          (["-+"], b"head:", self.MT - 1000, b"head:" + small)):
            with self.subTest(flags=flags, mtime=mtime):
                d = self.newdir("szm")
                p = put(d, "Small.TXT", local, mtime)
                prog = []
                pt = self.tool(["sz", "-q"] + flags + ["Small.TXT"], self.src, "szm")
                transfer.receive(pt, d, "zmodem", progress=prog.append, options={})
                pt.wait(60)
                with open(p, "rb") as f:
                    self.assertEqual(f.read(), want)

    def test_we_send_newer_to_rz(self):
        """rz honours our ZMNEW: a newer local file stays."""
        small = self.data("Small.TXT")
        for mtime, want in ((self.MT + 1000, b"theirs"), (self.MT - 1000, small)):
            with self.subTest(mtime=mtime):
                d = self.newdir("rzm")
                p = put(d, "Small.TXT", b"theirs", mtime)
                res, rc, d = self.run_tool_recv(["rz", "-q"], "zmodem", ["Small.TXT"], {"manage": "newer"}, d=d)
                with open(p, "rb") as f:
                    self.assertEqual(f.read(), want)


class SmallExtras(Base):
    def test_xmodem_relaxed(self):
        prog = []
        a, b = mem_pair()
        d = self.newdir("relaxed")
        rt, rbox = in_thread(transfer.receive, b, d, "xmodem-relaxed", options=dict(filename="m"))
        st, sbox = in_thread(transfer.send, a, [self.files["Mid.Bin"]], "xmodem-relaxed", progress=prog.append)
        self.assertTrue(join(st, sbox)[0].ok)
        self.assertTrue(join(rt, rbox)[0].ok)
        self.assertSame("Mid.Bin", os.path.join(d, "m"), padded=True)
        self.assertEqual(prog[-1]["protocol"], "xmodem-relaxed")
        self.assertEqual(transfer._alias("xmodem-relaxed", {})[1]["timeout"], 30.0)

    def test_ascii_echo_wait(self):
        """Each character waits for its echo: a remote that echoes slowly paces the upload."""
        import threading
        import time as _t
        a, b = mem_pair()

        def echo():
            end = _t.monotonic() + 5
            while _t.monotonic() < end:
                d = b.read(1, 0.2)
                if d:
                    _t.sleep(0.01)
                    b.write(d)
        threading.Thread(target=echo, daemon=True).start()
        p = self.add("echo.txt", b"abc\r\nde\r\n")
        t = _t.monotonic()
        s = transfer.send(a, [p], "ascii", options={"echo_wait": True, "echo_timeout": 0.5})
        self.assertTrue(s[0].ok)
        self.assertGreaterEqual(_t.monotonic() - t, 0.07)          # 7 characters, 10 ms each


class Sealink(Base):
    def test_batch(self):
        names = ["Small.TXT", "Block128.bin", "Mid.Bin", "ctl.bin", "big.dat"]
        prog = []
        a, b = mem_pair()
        d = self.newdir("sea")
        rt, rbox = in_thread(transfer.receive, b, d, "sealink", options=FAST)
        st, sbox = in_thread(transfer.send, a, [self.files[n] for n in names], "sealink", progress=prog.append,
                             options=FAST)
        s, r = join(st, sbox, 120), join(rt, rbox, 120)
        self.assertEqual([x.ok for x in s], [True] * len(names), s)
        self.assertEqual([x.name for x in r], names, r)
        for n in names:
            self.assertSame(n, os.path.join(d, n), mtime=True)      # the length trims the padding
        self.assertEqual(prog[-1]["negotiated"]["streaming"], "window 6 (numbered ACK/NAK)")

    def test_empty_file_refused(self):
        s, r, d = self.ours("sealink", ["empty.bin", "Small.TXT"])
        self.assertFalse(s[0].ok)
        self.assertIn("empty", s[0].error)
        self.assertTrue(s[1].ok)
        self.assertEqual([x.name for x in r], ["Small.TXT"])

    def test_noise(self):
        for seed in (1, 2, 3):
            with self.subTest(seed=seed):
                n1, n2 = Noise(seed, rate=0.3, limit=8), Noise(seed + 10, rate=0.3, short_rate=0.1, skip=4)
                quick = {"timeout": 5, "char_timeout": 0.15, "start_interval": 0.5, "retries": 15}
                s, r, d = self.ours("sealink", ["Mid.Bin", "Small.TXT"], opts=quick, ropts=quick, noise=(n1, n2))
                self.assertGreater(n1.hits + n2.hits, 0)
                self.assertTrue(all(x.ok for x in r) and len(r) == 2, r)
                self.assertSame("Mid.Bin", os.path.join(d, "Mid.Bin"))
                self.assertSame("Small.TXT", os.path.join(d, "Small.TXT"))

    def test_overdrive(self):
        a, b = mem_pair()
        wrote = []
        orig = b.write
        b.write = lambda data: (wrote.append(bytes(data)), orig(data))
        d = self.newdir("seaod")
        rt, rbox = in_thread(transfer.receive, b, d, "sealink", options=FAST)
        st, sbox = in_thread(transfer.send, a, [self.files["big.dat"]], "sealink", options=dict(FAST, overdrive=True))
        self.assertTrue(join(st, sbox, 120)[0].ok)
        self.assertTrue(join(rt, rbox, 120)[0].ok)
        self.assertSame("big.dat", os.path.join(d, "big.dat"))
        acks = b"".join(wrote).count(b"\x06")
        self.assertLess(acks, 20)          # 8192 blocks: only block 0, EOT and the batch end are ACKed

    def test_wire_vectors(self):
        """Block 0 and the answers as SEALINK.DOC lays them out, built by hand."""
        from retroterm.transfer import sealink
        hdr = sealink.header_block(5000, 283996800 + 86400, b"MID.BIN", overdrive=True)
        want = (b"\x88\x13\x00\x00" + b"\x80\x51\x01\x00" + b"MID.BIN" + b"\0" * 10 + b"retroterm" + b"\0" * 6 +
                b"\x01" + b"\0" * 87)
        self.assertEqual(hdr, want)
        self.assertEqual(len(hdr), 128)
        info = sealink.parse_header(want)
        self.assertEqual((info["size"], info["mtime"], info["name"], info["overdrive"]),
                         (5000, 283996800 + 86400, b"MID.BIN", True))
        self.assertEqual(sealink.answer(0x06, 3), b"\x06\x03\xfc")
        self.assertEqual(sealink.answer(0x43, 0), b"C\x00\xff")
        blk = sealink.block(1, b"A", crc=False)
        self.assertEqual(blk[:4], b"\x01\x01\xfeA")
        self.assertEqual(len(blk), 3 + 128 + 1)
        self.assertEqual(blk[-1], (0x41 + 0x1A * 127) & 0xff)

    def test_cancel_mid_file_keeps_the_part(self):
        """A sender's cancel in the middle of a file: the part is closed (written out) before its size is
        reported."""
        from retroterm.transfer import sealink
        a, b = mem_pair()
        d = self.newdir("seacan")
        rt, rbox = in_thread(transfer.receive, b, d, "sealink", options=FAST)
        a.read(100, 2.0)                                  # our receiver's first 'C'
        a.write(sealink.block(0, sealink.header_block(5000, 283996800, b"PART.BIN"), crc=True))
        for n in (1, 2, 3):
            a.read(100, 2.0)
            a.write(sealink.block(n, bytes([n]) * 128, crc=True))
        a.read(100, 2.0)
        a.write(b"\x18" * 8)
        r = join(rt, rbox, 30)
        self.assertFalse(r[0].ok)
        self.assertEqual(os.path.getsize(os.path.join(d, "PART.BIN")), 384)
        self.assertEqual(r[0].bytes, 384)


CYR = "Привіт, світе! Єє Її Українська ґ\nline two\n" * 30


def WIRE_8859_5(text):
    """What survives ISO 8859-5 on the wire (ґ has no place there: a close substitute)."""
    from llra.codepage import Codepage
    cp = Codepage("iso8859-5")
    return cp.decode(cp.encode_lossy(text))


class KermitCharsets(Base):
    """Kermit transfer character sets (MS-DOS Kermit's SET TRANSFER CHARACTER-SET): the text on the wire in
    a standard set, the attribute packet's '*' naming it."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.add("cyr.txt", CYR.encode("utf-8"))

    def test_ours(self):
        from llra.codepage import Codepage
        dev = Codepage("cp866")
        for tcs in ("cyrillic-iso", "utf8", "latin1", "transparent"):
            with self.subTest(tcs=tcs):
                prog = []
                a, b = mem_pair()
                d = self.newdir("kcs")
                rt, rbox = in_thread(transfer.receive, b, d, "kermit", progress=prog.append,
                                     options=dict(FAST, text="auto", text_codepage=dev))
                st, sbox = in_thread(transfer.send, a, [self.files["cyr.txt"]], "kermit",
                                     options=dict(FAST, text="text", text_codepage=dev, kermit_charset=tcs))
                self.assertTrue(join(st, sbox)[0].ok)
                r = join(rt, rbox)
                self.assertTrue(r[0].ok, r)
                with open(r[0].path, encoding="utf-8") as f:
                    got = f.read()
                from llra.codepage import Codepage
                # what survives the set on the wire (transparent: the device codepage, cp866)
                cp = {"cyrillic-iso": "iso8859-5", "latin1": "latin-1", "transparent": "cp866"}.get(tcs)
                want = CYR if cp is None else Codepage(cp).decode(Codepage(cp).encode_lossy(CYR))
                self.assertEqual(got, want)
                ann = r[0].announced
                if tcs != "transparent":
                    self.assertEqual(ann["transfer_charset"], tcs)
                    self.assertIn("transfer_charset", prog[-1]["negotiated"])


@unittest.skipUnless(KERMIT and POSIX, "C-Kermit not installed")
class KermitCharsetsCKermit(Base):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.add("cyr.txt", CYR.encode("utf-8"))

    def ck(self, cmds):
        return [KERMIT, "-Y", "-H", "-q", "-C", cmds + ", exit"]

    def test_ckermit_sends(self):
        """C-Kermit: file character-set UTF-8, transfer character-set CYRILLIC-ISO (manual) or its automatic
        choice (UTF-8, CI190): our text-mode receiver writes the same UTF-8 text (LF lines)."""
        for cmds, des in ((", set transfer mode manual, set transfer character-set cyrillic-iso", "CI6/144"),
                          ("", "CI190")):
            with self.subTest(des=des):
                d = self.newdir("ckcs")
                p = self.tool(self.ck("set file type text, set file character-set utf8" + cmds + ", send cyr.txt"),
                              self.src, "ckcs")
                res = transfer.receive(p, d, "kermit", options={"text": "auto", "text_codepage": "cp437",
                                                                  "timeout": 5})
                self.assertEqual(p.wait(60), 0)
                self.assertTrue(res[0].ok, res)
                self.assertEqual(res[0].announced["attributes"]["*"], des)
                with open(res[0].path, encoding="utf-8") as f:
                    # C-Kermit's own stand-in for what ISO 8859-5 lacks (ґ) is '?'
                    self.assertEqual(f.read(), CYR if des == "CI190" else CYR.replace("ґ", "?"))

    def test_we_send(self):
        """Ours in CYRILLIC-ISO to C-Kermit storing UTF-8 or KOI8-U (a KOI8 device's file set). C-Kermit 10.0's
        KOI8-U table gives '?' for П (F0h), observed: that byte is not compared."""
        for fcs, codec in (("utf8", "utf-8"), ("koi8u", "koi8-u")):
            with self.subTest(fcs=fcs):
                d = self.newdir("ckr")
                p = self.tool(self.ck("set file character-set %s, receive" % fcs), d, "ckr")
                res = transfer.send(p, [self.files["cyr.txt"]], "kermit",
                                    options={"text": "text", "kermit_charset": "cyrillic-iso", "timeout": 5})
                self.assertEqual(p.wait(60), 0)
                self.assertTrue(res[0].ok, res)
                with open(os.path.join(d, "cyr.txt"), "rb") as f:
                    got = f.read()
                want = WIRE_8859_5(CYR).encode(codec)
                if fcs == "koi8u":
                    want = want.replace(b"\xf0", b"?")
                self.assertEqual(got, want)


if __name__ == "__main__":
    unittest.main()
