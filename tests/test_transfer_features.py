# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""retroterm.transfer, the tool features: text conversion, file metadata (mode bits, dates, Kermit
attributes), parity (7-bit lines: Kermit 8th-bit prefixing, X/Y/ZMODEM refusing), the structured
progress events (negotiated, peer, quirk, stats) and the status renderer; against our own side, lrzsz
and C-Kermit (also with C-Kermit's software parity, even and mark, over a pty).

    python3 -m unittest tests.test_transfer_features
"""
import io
import os
import stat
import unittest

from llra.codepage import Codepage
from retroterm import transfer
from retroterm.transfer.common import (ParityChannel, Progress, TextWriter, add_parity, parity_table,
                                       text_to_local, text_to_remote)
from retroterm.transfer.status import TransferStatus, compact, fmt_line
from tests.test_transfer import (FAST, KERMIT, LRZSZ, MTIME, POSIX, Base, Noise, in_thread, join, mem_pair)

CP437 = Codepage("cp437")
UTF8_TEXT = "café ¢ — “quoted”\nline two\nпривіт\n".encode("utf-8")
# what the remote keeps: cp437 bytes, CR LF lines; the dash and quotes become close substitutes, the
# Cyrillic (not in cp437) '?', except the Ukrainian i, which has a Latin look-alike
REMOTE_TEXT = b"caf\x82 \x9b - \"quoted\"\r\nline two\r\n????i?\r\n"


class TextConversion(unittest.TestCase):
    def test_to_remote_and_back(self):
        self.assertEqual(text_to_remote(UTF8_TEXT, CP437.encode_lossy), REMOTE_TEXT)
        self.assertEqual(text_to_local(REMOTE_TEXT, CP437.decode),
                         "café ¢ - \"quoted\"\nline two\n????i?\n".encode("utf-8"))
        # a DOS end of file and XMODEM padding are dropped, a ^Z inside the text is kept
        self.assertEqual(text_to_local(b"a\r\n\x1a\x1a\x1a", CP437.decode), b"a\n")
        self.assertEqual(text_to_local(b"a\x1ab\r\n", CP437.decode), b"a\x1ab\n")

    def test_writer_chunks(self):
        data = REMOTE_TEXT + b"\x1a" * 100
        for cut in range(1, 12):
            buf = io.BytesIO()
            buf.close = lambda: None
            w = TextWriter(buf, CP437.decode)
            for i in range(0, len(data), cut):
                w.write(data[i:i + cut])
            w.close()
            self.assertEqual(buf.getvalue(), text_to_local(REMOTE_TEXT, CP437.decode), cut)


class Parity(unittest.TestCase):
    def test_tables(self):
        for c in range(128):
            ones = bin(c).count("1")
            self.assertEqual(parity_table("even")[c] >> 7, ones & 1)
            self.assertEqual(bin(parity_table("even")[c]).count("1") % 2, 0)
            self.assertEqual(bin(parity_table("odd")[c]).count("1") % 2, 1)
            self.assertEqual(parity_table("mark")[c], c | 0x80)
            self.assertEqual(parity_table("space")[c], c)
        self.assertEqual(add_parity(b"\x01A", "even"), b"\x81A")      # SOH has one bit: 81h
        self.assertIsNone(parity_table("none"))

    def test_channel(self):
        a, b = mem_pair()
        pa = ParityChannel(a, "odd")
        pa.write(b"\x01\x81Hi")
        self.assertEqual(b.read(10, 1), bytes([0x01 | 0x00, 0x01, 0x48, 0x69 | 0x00]).translate(parity_table("odd")))
        b.write(b"\xc1\x41")              # 'A' with odd parity is C1h; 41h has the wrong parity
        self.assertEqual(pa.read(10, 1), b"AA")
        self.assertEqual(pa.parity_errors, 1)

    def test_eight_bit_protocols_refuse(self):
        a, _ = mem_pair()
        for p in ("xmodem", "xmodem-crc", "xmodem-1k", "ymodem", "ymodem-g", "zmodem"):
            ev = []
            res = transfer.send(a, [__file__], p, progress=ev.append,
                                options={"line": {"data_bits": 7, "parity": "even"}})
            self.assertFalse(res[0].ok)
            self.assertIn("8-bit clean", res[0].error)
            self.assertEqual(ev[-1]["kind"], "refused")
            res = transfer.receive(a, ".", p, options={"parity": "mark"})
            self.assertIn("Kermit", res[0].error)
        # 8 data bits with parity is 8-bit clean
        self.assertIsNone(transfer.line_check("zmodem", {"line": {"data_bits": 8, "parity": "even"}}))
        self.assertIsNotNone(transfer.line_check("zmodem", {"line": {"data_bits": 8, "parity": "even",
                                                                     "soft_parity": True}}))


class ZfileFlags(unittest.TestCase):
    def test_decode(self):
        """ZF0..ZF3 names as lrzsz's zmodem.h defines them (ZF0 = hdr[3] ... ZF3 = hdr[0])."""
        from retroterm.transfer.zmodem import decode_zfile
        z = decode_zfile(bytes([0x40, 3, 0x80 | 6, 3]))
        self.assertEqual((z["conversion"], z["management"], z["transport"], z["extended"]),
                         ("ZCRESUM (resume)", "ZMDIFF +ZMSKNOLOC", "ZTRLE", "ZXSPARS"))
        z = decode_zfile(bytes([0, 0, 8, 2]))
        self.assertEqual((z["conversion"], z["management"], z["transport"], z["extended"]),
                         ("ZCNL (text: convert newlines)", "ZMCHNG", "none", "none"))


class Events(unittest.TestCase):
    def test_progress_keys(self):
        ev = []
        p = Progress(ev.append, "zmodem", "send", line={"baud": 9600, "data_bits": 8, "parity": "none"})
        p.batch(2, 2000)
        p.new_file("a", 1000)
        p.advance(500)
        p.error("NAK", "naks", resent=128)
        p.set_negotiated(check="CRC-16")
        p.set_peer(zrinit=["CANFDX"])
        p.quirk("q1")
        p.quirk("q1")
        p.file_done()
        kinds = [e["kind"] for e in ev]
        self.assertEqual(kinds, ["file", "progress", "error", "negotiated", "peer", "quirk", "done"])
        last = ev[-1]
        for k in ("protocol", "direction", "file", "bytes", "total", "cps", "errors", "state"):
            self.assertIn(k, last)
        self.assertEqual((last["errors"], last["stats"]["naks"], last["stats"]["bytes_resent"]), (1, 1, 128))
        self.assertEqual(last["quirks"], ["q1"])
        self.assertEqual((last["files_total"], last["batch_total"], last["files_done"]), (2, 2000, 1))
        self.assertEqual(last["state"], "done")
        self.assertIsNotNone(last["efficiency"])

    def test_status_render(self):
        st = TransferStatus()
        p = Progress(st.feed, "kermit", "receive", line={"type": "serial", "target": "/dev/ttyS0", "baud": 2400,
                                                         "data_bits": 7, "parity": "even", "stop_bits": 1,
                                                         "flow": "none", "number": "5550123",
                                                         "connect": "CONNECT 2400/ARQ"})
        p.new_file("f.txt", 100)
        p.set_negotiated(check="type 3", detection="Kermit type 3", recovery="retransmission")
        p.announce(size=100, mtime=MTIME, mode=0o100644, type="AMJ", system="U1", system_name="UNIX")
        p.quirk("8th-bit prefixing for parity")
        p.advance(100)
        p.file_done()
        st.finish([transfer.Result("f.txt", "/x/f.txt", 100, True, mode=0o100644,
                                   announced={"mode": 0o100644})])
        text = st.summary()
        for want in ("KERMIT download", "/dev/ttyS0 · 2400 7E1 · no flow", "dialled 5550123", "CONNECT 2400/ARQ",
                     "caught by Kermit type 3", "mode 100644", "system U1 (UNIX)", "Quirk:     8th-bit",
                     "1 of 1 file(s) ok", "not applied"):
            self.assertIn(want, text)
        self.assertEqual(fmt_line({"type": "telnet", "target": "bbs:23", "telnet_binary": True}),
                         "bbs:23 · Telnet binary · no flow")

    def test_speed_and_eta(self):
        """File and batch averages, both ETAs, labelled; the compact line in a status bar width."""
        ev = []
        p = Progress(ev.append, "zmodem", "receive", interval=0)
        p.batch(2, 4000)
        p.t0 -= 4.0                       # the session started 4 s ago (negotiation)
        p.new_file("first.bin", 2000)
        p.start -= 2.0                    # this file 2 s ago
        p.advance(1000)
        e = ev[-1]
        self.assertAlmostEqual(e["avg_cps"], 500, delta=5)        # 1000 bytes in 2 s
        self.assertAlmostEqual(e["eta"], 2.0, delta=0.1)          # 1000 more at 500 cps
        self.assertAlmostEqual(e["batch_cps"], 250, delta=5)      # 1000 bytes over the whole 4 s
        self.assertAlmostEqual(e["batch_eta"], 12.0, delta=0.5)   # 3000 more at 250 cps
        e = dict(e, cps=500, avg_cps=500, batch_cps=250)          # int() of the timing: 499 or 500
        line = compact(e)
        for want in ("first.bin 1,000/2,000 50%", "(avg 500)", "ETA 0:02", "file 1/2", "batch avg 250 cps",
                     "batch ETA 0:12"):
            self.assertIn(want, line)
        self.assertLessEqual(len(compact(e, 50)), 60)
        self.assertIn("ETA 0:02", compact(e, 50))                # the file's ETA is never dropped
        st = TransferStatus()
        for x in ev[:-1]:
            st.feed(x)
        st.feed(e)
        text = "\n".join(st.progress_lines())
        self.assertIn("file average 500 cps", text)
        self.assertIn("batch average 250 cps over the whole 0:04 (negotiation included)", text)
        p.file_done()
        st.feed(dict(ev[-1], avg_cps=500))
        st.finish([transfer.Result("first.bin", "/x/first.bin", 2000, True)])
        self.assertIn("500 cps file average in 0:02", st.summary())
        self.assertIn("transfer average (whole time)", st.summary())


class Features(Base):
    def run_pair(self, protocol, names, sopts=None, ropts=None, sch=None, rch=None):
        a, b = mem_pair()
        d = self.newdir(protocol)
        sev, rev = [], []
        rt, rbox = in_thread(transfer.receive, rch(b) if rch else b, d, protocol, progress=rev.append,
                             options=dict(FAST, **(ropts or {})))
        st, sbox = in_thread(transfer.send, sch(a) if sch else a, [self.files[n] for n in names], protocol,
                             progress=sev.append, options=dict(FAST, **(sopts or {})))
        return join(st, sbox), join(rt, rbox), d, sev, rev

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.add("note.txt", UTF8_TEXT)
        os.chmod(cls.files["note.txt"], 0o751)

    def test_text_modes(self):
        for protocol in ("zmodem", "kermit", "ymodem", "xmodem-crc"):
            with self.subTest(protocol=protocol):
                s, r, d, sev, rev = self.run_pair(protocol, ["note.txt"], {"text": "text", "text_codepage": CP437},
                                                  {"text": "text", "text_codepage": CP437, "filename": "note.txt"})
                self.assertTrue(s[0].ok and r[0].ok, (s, r))
                self.assertTrue(s[0].text and r[0].text)
                with open(r[0].path, "rb") as f:
                    self.assertEqual(f.read(), text_to_local(REMOTE_TEXT, CP437.decode))
        # the sender marks it as text (ZCNL / Kermit A): "auto" converts, the default stores byte-exact
        for protocol in ("zmodem", "kermit"):
            with self.subTest(protocol=protocol, receiver="auto"):
                s, r, d, sev, rev = self.run_pair(protocol, ["note.txt"], {"text": "text", "text_codepage": CP437},
                                                  {"text": "auto", "text_codepage": CP437})
                self.assertTrue(r[0].text)
                self.assertEqual(r[0].announced["type"][:1] if protocol == "kermit" else r[0].announced["type"],
                                 "A" if protocol == "kermit" else "text (ZCNL)")
            with self.subTest(protocol=protocol, receiver="binary"):
                s, r, d, sev, rev = self.run_pair(protocol, ["note.txt"], {"text": "text", "text_codepage": CP437})
                self.assertFalse(r[0].text)
                with open(r[0].path, "rb") as f:
                    self.assertEqual(f.read(), REMOTE_TEXT)
                self.assertTrue(any("stored byte-exact" in q for q in rev[-1]["quirks"]), rev[-1]["quirks"])

    def test_binary_stays_exact(self):
        for protocol in ("zmodem", "kermit", "ymodem"):
            with self.subTest(protocol=protocol):
                s, r, d, _, _ = self.run_pair(protocol, ["note.txt", "ctl.bin"], ropts={"text": "auto"})
                self.assertSame("note.txt", r[0].path)
                self.assertSame("ctl.bin", r[1].path)

    def test_mode_and_mtime(self):
        for protocol in ("zmodem", "kermit", "ymodem"):
            with self.subTest(protocol=protocol):
                s, r, d, _, rev = self.run_pair(protocol, ["note.txt"])
                self.assertEqual(r[0].mode & 0o777, 0o751)
                self.assertEqual(rev[-1]["info"]["mode"] & 0o777, 0o751)
                info = [e for e in rev if e["kind"] == "info"]
                self.assertTrue(info and info[-1]["info"]["mtime"] == MTIME, info[-1:])
                self.assertNotEqual(stat.S_IMODE(os.stat(r[0].path).st_mode), 0o751)   # shown, not applied
                self.assertNotIn("mode", r[0].applied)
                self.assertEqual(int(os.path.getmtime(r[0].path)), MTIME)              # the date: applied
                s, r, d, _, _ = self.run_pair(protocol, ["note.txt"], ropts={"apply_mode": True,
                                                                             "apply_mtime": False})
                self.assertEqual(stat.S_IMODE(os.stat(r[0].path).st_mode), 0o751)
                self.assertEqual(r[0].applied["mode"], 0o751)
                self.assertNotEqual(int(os.path.getmtime(r[0].path)), MTIME)

    def test_kermit_over_parity(self):
        for parity in ("even", "odd", "mark", "space"):
            with self.subTest(parity=parity):
                o = {"parity": parity, "seven_bit": True}
                s, r, d, sev, rev = self.run_pair("kermit", ["ctl.bin", "Mid.Bin"], o, o,
                                                  sch=lambda c: ParityChannel(c, parity),
                                                  rch=lambda c: ParityChannel(c, parity))
                self.assertTrue(all(x.ok for x in r), r)
                self.assertSame("ctl.bin", r[0].path)
                self.assertSame("Mid.Bin", r[1].path)
                self.assertIn("8th-bit prefixing for parity", sev[-1]["quirks"])
                self.assertEqual(sev[-1]["negotiated"]["eighth_bit"], "prefixed with &")

    def test_kermit_detects_peer_parity(self):
        """The sender adds parity, the receiver was told nothing: it finds the parity in the packet's
        bytes and strips bit 7 (even: SOH 81h; odd: SOH 01h, the other bytes show it)."""
        for parity in ("even", "odd", "mark"):
            with self.subTest(parity=parity):
                s, r, d, sev, rev = self.run_pair("kermit", ["ctl.bin"], {"parity": parity, "seven_bit": True},
                                                  sch=lambda c: ParityChannel(c, parity))
                self.assertTrue(r[0].ok, r)
                self.assertSame("ctl.bin", r[0].path)
                self.assertTrue(any(q.startswith("peer sends with %s parity" % parity) for q in rev[-1]["quirks"]),
                                rev[-1]["quirks"])
                self.assertTrue(rev[-1]["negotiated"]["parity"].startswith(parity))

    def test_kermit_resume(self):
        """Our "resume" against our receiver: disposition R, the receiver's length in the ACK; a text
        upload (converted) is never resumed."""
        a, b = mem_pair()
        d = self.newdir("kresume")
        with open(os.path.join(d, "Mid.Bin"), "wb") as f:
            f.write(self.data("Mid.Bin")[:1234])
        rt, rbox = in_thread(transfer.receive, b, d, "kermit", options=FAST)
        st, sbox = in_thread(transfer.send, a, [self.files["Mid.Bin"]], "kermit", options=dict(FAST, resume=True))
        s, r = join(st, sbox), join(rt, rbox)
        self.assertEqual((s[0].offset, r[0].offset, r[0].bytes), (1234, 1234, 5000 - 1234))
        self.assertSame("Mid.Bin", os.path.join(d, "Mid.Bin"))
        s, r, d2, sev, rev = self.run_pair("kermit", ["Mid.Bin"], {"resume": True, "resend": False})
        self.assertEqual(s[0].offset, 0)                 # not negotiated: sent whole
        self.assertTrue(r[0].ok)

    def test_kermit_8bit_data_is_not_parity(self):
        """On an 8-bit line without prefixing D packets carry bytes with bit 7: never taken as parity."""
        s, r, d, sev, rev = self.run_pair("kermit", ["ctl.bin", "Mid.Bin"], {"eightbit": "off"}, {"eightbit": "off"})
        self.assertTrue(all(x.ok for x in r), r)
        self.assertSame("Mid.Bin", r[1].path)
        self.assertFalse(any("parity" in q for q in rev[-1]["quirks"] + sev[-1]["quirks"]))

    def test_negotiated_events(self):
        s, r, d, sev, rev = self.run_pair("xmodem-crc", ["Mid.Bin"], ropts={"filename": "m"})
        self.assertEqual(sev[-1]["negotiated"]["start"], "'C' (CRC-16)")
        self.assertIn("receiver asked 'C' -> 128-byte blocks (Windows Terminal compatible)", sev[-1]["quirks"])
        self.assertEqual(rev[-1]["negotiated"]["block_size"], "128")
        s, r, d, sev, rev = self.run_pair("zmodem", ["Mid.Bin"], {"escape_all": True})
        self.assertEqual(sev[-1]["peer"]["zrinit"], ["CANFDX", "CANOVIO", "CANFC32"])
        self.assertEqual(rev[-1]["peer"]["zsinit"], ["TESCCTL"])
        self.assertEqual(rev[-1]["negotiated"]["check"], "CRC-32")
        s, r, d, sev, rev = self.run_pair("kermit", ["Mid.Bin"], {"check": 2})
        self.assertEqual(sev[-1]["peer"]["send_init"]["CHKT"], 3)
        self.assertEqual(rev[-1]["peer"]["send_init"]["CHKT"], 2)
        self.assertTrue(any(q.startswith("block check: we asked") for q in sev[-1]["quirks"]))
        s, r, d, sev, rev = self.run_pair("ymodem", ["Mid.Bin", "Small.TXT"])
        first_header = [e for e in rev if e["kind"] == "peer"][0]["peer"]["header"]
        self.assertIn("files left 2", first_header)
        self.assertEqual(rev[-1]["files_total"], 2)

    def test_stats_with_noise(self):
        n1, n2 = Noise(3, rate=0.2), Noise(103, rate=0.2)
        a, b = mem_pair(n1, n2)
        d = self.newdir("znoise")
        rev, sev = [], []
        rt, rbox = in_thread(transfer.receive, b, d, "zmodem", progress=rev.append, options=FAST)
        st, sbox = in_thread(transfer.send, a, [self.files["Mid.Bin"]], "zmodem", progress=sev.append,
                             options=dict(FAST, block_size=256))
        join(st, sbox), join(rt, rbox)
        self.assertGreater(n1.hits + n2.hits, 0)
        tot = sev[-1]["stats"]
        rtot = rev[-1]["stats"]
        self.assertGreater(sev[-1]["errors"] + rev[-1]["errors"], 0)
        self.assertEqual(sev[-1]["errors"], sum(v for k, v in tot.items() if k not in ("bytes_resent", "resends")))
        self.assertGreaterEqual(tot["bytes_resent"], 0)
        self.assertGreater(sum(rtot.values()) + sum(tot.values()), 0)

    def test_ascii_text(self):
        """ASCII upload in text mode: UTF-8 in the remote codepage, CR line ends; the capture back to
        UTF-8 with LF lines."""
        a, b = mem_pair()
        d = self.newdir("asc")
        rt, rbox = in_thread(transfer.receive, b, d, "ascii",
                             options={"idle_timeout": 1, "text": "text", "text_codepage": CP437,
                                      "filename": "cap.txt"})
        s = transfer.send(a, [self.files["note.txt"]], "ascii", options={"text": "text", "text_codepage": CP437,
                                                                         "eol": "crlf"})
        r = join(rt, rbox)
        self.assertTrue(s[0].ok and s[0].text and r[0].text)
        with open(r[0].path, "rb") as f:
            self.assertEqual(f.read(), text_to_local(REMOTE_TEXT, CP437.decode))
        # without text: the capture keeps the bytes as they came
        a, b = mem_pair()
        rt, rbox = in_thread(transfer.receive, b, d, "ascii", options={"idle_timeout": 1, "filename": "raw.txt"})
        transfer.send(a, [self.files["note.txt"]], "ascii", options={"text": "text", "text_codepage": CP437,
                                                                     "eol": "crlf"})
        r = join(rt, rbox)
        with open(r[0].path, "rb") as f:
            self.assertEqual(f.read(), REMOTE_TEXT)

    def test_kermit_7bit_without_prefixing(self):
        """A 7-bit line, the peer refuses 8th-bit prefixing: a file with bytes over 7Fh (also a text file
        converted to the codepage) is not sent, a plain ASCII one is."""
        o = {"parity": "even", "seven_bit": True}
        s, r, d, sev, rev = self.run_pair("kermit", ["note.txt"], dict(o, text="text", text_codepage=CP437),
                                          {"eightbit": "off"})
        self.assertFalse(s[0].ok)
        self.assertIn("8th-bit prefixing", s[0].error)
        self.assertTrue(any("refused 8th-bit prefixing" in q for q in sev[-1]["quirks"]))
        s, r, d, sev, rev = self.run_pair("kermit", ["Small.TXT"], o, {"eightbit": "off"})
        self.assertTrue(s[0].ok and r[0].ok, (s, r))
        self.assertSame("Small.TXT", r[0].path)

    def test_cancel_quirk(self):
        ev = []
        a, b = mem_pair()
        st, sbox = in_thread(transfer.send, a, [self.files["Mid.Bin"]], "xmodem-crc", progress=ev.append,
                             options=dict(FAST, start_timeout=3))
        b.write(b"C")
        b.read(1, 3)
        b.write(bytes([0x18] * 5 + [0x08] * 5))
        join(st, sbox)
        self.assertIn("Datacomm cancel 5xCAN+5xBS seen", ev[-1]["quirks"])


@unittest.skipUnless(LRZSZ and POSIX, "lrzsz not found")
class FeaturesLrzsz(Base):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.add("note.txt", b"one\ntwo\n\xe9\n")

    def test_rz_zrinit(self):
        ev = []
        d = self.newdir("rzcap")
        p = self.tool(["rz", "-q"], d, "rzcap")
        res = transfer.send(p, [self.files["Mid.Bin"]], "zmodem", progress=ev.append)
        self.assertEqual(p.wait(60), 0)
        self.assertTrue(res[0].ok)
        # what lrzsz rz announces (observed with GNU lrzsz 0.12.21rc on this machine)
        self.assertEqual(ev[-1]["peer"]["zrinit"], ["CANFDX", "CANOVIO", "CANFC32"])
        self.assertEqual(ev[-1]["peer"]["buffer"], 0)
        self.assertEqual(ev[-1]["negotiated"]["check"], "CRC-32")

    def test_rz_resume_quirk(self):
        """rz -r restarts at the last whole 1 KB of its partial file: the offset says so (a guess)."""
        from tests.test_transfer import partial
        d = self.newdir("rzres")
        with open(self.files["big.dat"], "rb") as f:
            partial(d, "big.dat", f.read(), 400000)
        p = self.tool(["rz", "-q", "-r"], d, "rzres")
        ev = []
        res = transfer.send(p, [self.files["big.dat"]], "zmodem", progress=ev.append)
        self.assertEqual(p.wait(60), 0)
        self.assertEqual(res[0].offset, 400000 // 1024 * 1024)
        self.assertEqual(ev[-1]["negotiated"]["resume"], "from %d" % res[0].offset)
        self.assertIn("resume at a 1 KB boundary (likely rz restart at 1 KB boundary)", ev[-1]["quirks"])

    def test_text_to_rz(self):
        """Our text upload: CR LF lines in the remote codepage, ZCNL set. lrzsz rz (without -a) takes
        the file and keeps the bytes as they came (observed: it does not strip the CRs)."""
        d = self.newdir("rztext")
        p = self.tool(["rz", "-q"], d, "rztext")
        res = transfer.send(p, [self.files["note.txt"]], "zmodem",
                            options={"text": "text", "text_codepage": "latin-1"})
        self.assertEqual(p.wait(60), 0)
        self.assertTrue(res[0].ok)
        with open(os.path.join(d, "note.txt"), "rb") as f:
            # the invalid UTF-8 byte E9 in the source became U+FFFD, then '?' in latin-1
            self.assertEqual(f.read(), b"one\r\ntwo\r\n?\r\n")

    def test_sz_ascii_to_us(self):
        """sz -a marks the file ZCNL (observed: with the LF lines unchanged): "auto" converts it (the
        codepage to UTF-8), the default stores the bytes as sent."""
        for mode, want in (("auto", b"one\ntwo\n\xc3\xa9\n"), ("binary", b"one\ntwo\n\xe9\n")):
            with self.subTest(mode=mode):
                ev = []
                d = self.newdir("sza")
                p = self.tool(["sz", "-q", "-a", "note.txt"], self.src, "sza")
                res = transfer.receive(p, d, "zmodem", progress=ev.append,
                                       options={"text": mode, "text_codepage": "latin-1"})
                self.assertEqual(p.wait(60), 0)
                self.assertTrue(res[0].ok)
                with open(res[0].path, "rb") as f:
                    self.assertEqual(f.read(), want)
                self.assertEqual(res[0].announced["type"], "text (ZCNL)")
                self.assertEqual(res[0].mode & 0o777, os.stat(self.files["note.txt"]).st_mode & 0o777)


KSET = ("set delay 0, set file names literal, set transfer mode manual, set file collision overwrite, "
        "set transfer character-set transparent")


@unittest.skipUnless(KERMIT and POSIX, "C-Kermit not found")
class FeaturesCKermit(Base):
    BOUND = {"timeout": 5, "retries": 4}

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.add("cp.txt", b"caf\x82 \x9b\nline2\n")
        cls.add("note.txt", UTF8_TEXT)

    def ck(self, cmds, action):
        return [KERMIT, "-Y", "-H", "-q", "-C", cmds + ", " + action + ", exit"]

    def test_capabilities(self):
        ev = []
        d = self.newdir("ckcap")
        p = self.tool(self.ck(KSET + ", set file type binary", "receive"), d, "ckcap")
        res = transfer.send(p, [self.files["Mid.Bin"]], "kermit", progress=ev.append, options=self.BOUND)
        self.assertEqual(p.wait(60), 0)
        self.assertTrue(res[0].ok, res)
        si = ev[-1]["peer"]["send_init"]
        # C-Kermit's ACK to our Send-Init (as observed with C-Kermit 10.0.416 Beta.12 here): all five bits
        self.assertEqual(si["CAPAS"], ["long packets", "sliding windows", "attributes",
                                       "resend (recovery; bit 16, C-Kermit's)", "bit 32 (reserved; C-Kermit: locking shifts)"])
        self.assertEqual((si["QCTL"], si["CHKT"], si["REPT"]), ("#", 3, "~"))
        self.assertGreater(si["MAXLX"], 1000)
        self.assertGreater(si["WINDO"], 1)

    def test_text_from_ckermit(self):
        for mode, want in (("binary", b"caf\x82 \x9b\r\nline2\r\n"), ("auto", "café ¢\nline2\n".encode("utf-8"))):
            with self.subTest(mode=mode):
                d = self.newdir("cktext")
                p = self.tool(self.ck(KSET + ", set file type text", "send cp.txt"), self.src, "cktext")
                res = transfer.receive(p, d, "kermit", options=dict(self.BOUND, text=mode, text_codepage=CP437))
                self.assertEqual(p.wait(60), 0)
                self.assertTrue(res[0].ok, res)
                with open(res[0].path, "rb") as f:
                    self.assertEqual(f.read(), want)
                a = res[0].announced
                self.assertEqual((a["type"], a["system"], a["system_name"]), ("AMJ", "U1", "UNIX"))
                self.assertEqual(a["mode"], os.stat(self.files["cp.txt"]).st_mode & 0o777)

    def test_text_to_ckermit(self):
        """Our type AMJ: C-Kermit stores the text with LF lines, the bytes in the remote codepage."""
        d = self.newdir("cktext2")
        p = self.tool(self.ck(KSET + ", set file type binary", "receive"), d, "cktext2")
        res = transfer.send(p, [self.files["note.txt"]], "kermit",
                            options=dict(self.BOUND, text="text", text_codepage=CP437))
        self.assertEqual(p.wait(60), 0)
        self.assertTrue(res[0].ok, res)
        with open(os.path.join(d, "note.txt"), "rb") as f:
            self.assertEqual(f.read(), REMOTE_TEXT.replace(b"\r\n", b"\n"))

    def test_resend(self):
        """Recovery: C-Kermit's "resend" to us (disposition R, our ACK with the length we have), and our
        "resume" to C-Kermit's receive (its ACK with its length); the partial file is continued."""
        data = self.data("big.dat")[:60000]
        self.add("part.bin", data)
        with self.subTest(way="C-Kermit resends"):
            d = self.newdir("ckresend")
            with open(os.path.join(d, "part.bin"), "wb") as f:
                f.write(data[:21000])
            p = self.tool(self.ck(KSET + ", set file type binary", "resend part.bin"), self.src, "ckresend")
            ev = []
            res = transfer.receive(p, d, "kermit", progress=ev.append, options=self.BOUND)
            self.assertEqual(p.wait(60), 0)
            self.assertTrue(res[0].ok, res)
            self.assertEqual((res[0].offset, res[0].bytes, res[0].path), (21000, 39000, os.path.join(d, "part.bin")))
            self.assertSame("part.bin", res[0].path)
            self.assertIn("from 21000", ev[-1]["negotiated"]["resume"])
        with self.subTest(way="we resume"):
            d = self.newdir("ckresend2")
            with open(os.path.join(d, "part.bin"), "wb") as f:
                f.write(data[:33333])
            p = self.tool(self.ck(KSET + ", set file type binary", "receive"), d, "ckresend2")
            ev = []
            res = transfer.send(p, [self.files["part.bin"]], "kermit", progress=ev.append,
                                options=dict(self.BOUND, resume=True))
            self.assertEqual(p.wait(60), 0)
            self.assertTrue(res[0].ok, res)
            self.assertEqual((res[0].offset, res[0].bytes), (33333, 60000 - 33333))
            self.assertSame("part.bin", os.path.join(d, "part.bin"))
            self.assertEqual(ev[-1]["bytes"], 60000)

    def test_parity(self):
        """C-Kermit's own "set parity even|odd|mark|space" (software parity on the pty); our side adds and
        strips parity in software too. Both directions, 8-bit data through 8th-bit prefixing."""
        for parity in ("even", "odd", "mark", "space"):
            o = dict(self.BOUND, parity=parity, seven_bit=True)
            with self.subTest(parity=parity, way="we send"):
                d = self.newdir("ckpar")
                p = self.tool(self.ck(KSET + ", set file type binary, set parity " + parity, "receive"), d, "ckpar")
                ev = []
                res = transfer.send(ParityChannel(p, parity), [self.files["ctl.bin"], self.files["Mid.Bin"]],
                                    "kermit", progress=ev.append, options=o)
                self.assertEqual(p.wait(60), 0)
                self.assertTrue(all(x.ok for x in res), res)
                self.assertSame("ctl.bin", os.path.join(d, "ctl.bin"))
                self.assertSame("Mid.Bin", os.path.join(d, "Mid.Bin"))
                self.assertIn("8th-bit prefixing for parity", ev[-1]["quirks"])
            with self.subTest(parity=parity, way="C-Kermit sends"):
                d = self.newdir("ckpar2")
                p = self.tool(self.ck(KSET + ", set file type binary, set parity " + parity,
                                      "msend ctl.bin Mid.Bin"), self.src, "ckpar2")
                ch = ParityChannel(p, parity)
                res = transfer.receive(ch, d, "kermit", options=o)
                self.assertEqual(p.wait(60), 0)
                self.assertTrue(all(x.ok for x in res), res)
                self.assertSame("ctl.bin", os.path.join(d, "ctl.bin"))
                self.assertSame("Mid.Bin", os.path.join(d, "Mid.Bin"))
                self.assertEqual(ch.parity_errors, 0)
        # detected, no parity set on our side: from C-Kermit's packets (even and mark: SOH 81h; odd: SOH
        # 01h, the other bytes tell; space: bit 7 clear, only its request for 8th-bit prefixing shows)
        for parity, want in (("even", "peer sends with even parity (SOH arrives as 81h)"),
                             ("mark", "peer sends with mark parity (SOH arrives as 81h)"),
                             ("odd", "peer sends with odd parity (SOH 01h, bit 7 set on other bytes)"),
                             ("space", "space parity, a 7-bit line or just its choice")):
            for way in ("C-Kermit sends", "we send"):
                with self.subTest("detected", parity=parity, way=way):
                    d = self.newdir("ckpar3")
                    ev = []
                    if way == "C-Kermit sends":
                        p = self.tool(self.ck(KSET + ", set file type binary, set parity " + parity,
                                              "send ctl.bin"), self.src, "ckpar3")
                        res = transfer.receive(p, d, "kermit", progress=ev.append, options=self.BOUND)
                    else:
                        p = self.tool(self.ck(KSET + ", set file type binary, set parity " + parity, "receive"),
                                      d, "ckpar3")
                        res = transfer.send(p, [self.files["ctl.bin"]], "kermit", progress=ev.append,
                                            options=self.BOUND)
                    self.assertEqual(p.wait(60), 0)
                    self.assertTrue(res[0].ok, res)
                    self.assertSame("ctl.bin", os.path.join(d, "ctl.bin"))
                    self.assertTrue(any(want in q for q in ev[-1]["quirks"]), ev[-1]["quirks"])
                    self.assertEqual(ev[-1]["negotiated"]["eighth_bit"], "prefixed with &")


if __name__ == "__main__":
    unittest.main()
