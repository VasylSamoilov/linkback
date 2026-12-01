# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""retroterm emulations beyond the first set: VT220 / VT320, Heath-19, the debug (DEBUG_ASCII) view, auto
detect, DoorWay keys, videotex (Prestel, Minitel), Tektronix 4010, and the TeleVideo / Wyse / ADM family;
parsers against known sequences, keys, rendered PNGs.

    python3 -m unittest tests.test_emulations_more
"""
import os
import tempfile
import unittest

from dosscreen.model import Screen
from llra.codepage import Codepage
from retroterm import emulation
from retroterm.keys import key_bytes

SCRATCH = os.path.join(tempfile.gettempdir(), "linkback-tests", "screens")


def term(name, cp="cp437", quirks=None):
    s = Screen()
    out = []
    e = emulation.make(name, s, Codepage(cp), reply=out.append, quirks=quirks)
    return s, e, out


def text(s, row, cp="cp437"):
    return s.row_bytes(row).decode(cp).rstrip()


class Vt220(unittest.TestCase):
    def test_c1_controls(self):
        s, e, out = term("vt220")
        e.write(b"\x9b5;10Hx\x9b1;1HAB\x85C\x84\x8dD")      # 8-bit CSI, NEL, IND, RI
        self.assertEqual(s.cell(4, 9)[0], ord("x"))
        self.assertEqual(text(s, 0), "AB")
        self.assertEqual(text(s, 1), "CD")
        e.write(b"\x9bc")
        self.assertEqual(out[-1], b"\x1b[?62;1;2;6;7;8;9c")
        e.write(b"\x1b G\x9b>c")                             # S8C1T: replies with 8-bit CSI
        self.assertEqual(out[-1], b"\x9b>1;10;0c")
        e.write(b"\x1b F\x1b[5n")
        self.assertEqual(out[-1], b"\x1b[0n")
        e.write(b"\x1b[?15n\x1b[?25n\x1b[?26n")
        self.assertEqual(out[-3:], [b"\x1b[?13n", b"\x1b[?20n", b"\x1b[?27;1n"])
        s, e, out = term("vt320")
        e.write(b"\x1b[c\x1b[>c")
        self.assertEqual(out, [b"\x1b[?63;1;2;6;7;8;9c", b"\x1b[>24;0;0c"])

    def test_c1_off_keeps_codepage_bytes(self):
        s, e, _ = term("vt220", "cp866", quirks={"c1": False, "gr": "codepage"})
        e.write("Добрий день, Єва!".encode("cp866"))
        self.assertEqual(text(s, 0, "cp866"), "Добрий день, Єва!")

    def test_character_sets(self):
        s, e, _ = term("vt220", "cp850")
        # GR is G2 = DEC Supplemental: E9h is e acute, D7h OE (not in cp850: a look-alike or '?')
        e.write(b"\xe9\xe4\xa3")
        self.assertEqual(text(s, 0, "cp850"), "éä£")
        # G1 = German NRCS by ESC ) K, shifted in with SO: [ \ ] { | } ~ become umlauts
        e.write(b"\r\n\x1b)K\x0e[\\]{|}~\x0fab")
        self.assertEqual(text(s, 1, "cp850"), "ÄÖÜäöüßab")
        # G3 = DEC Special Graphics, single shift SS3 (8Fh and ESC O) for one character
        e.write(b"\r\n\x1b+0\x8fqq\x1bOx")
        row = text(s, 2, "cp850")
        self.assertEqual(row[0], "─")
        self.assertEqual(row[1], "q")
        self.assertEqual(row[2], "│")
        # LS2 (ESC n): G2 into GL; ESC - A: G1 as the 96-character Latin-1 set, LS1R (ESC ~) into GR
        e.write(b"\r\n\x1bnI\x1bo\x0f\x1b-A\x1b~\xe9")
        row = text(s, 3, "cp850")
        self.assertEqual(row[0], "É")       # GL = G2 (DEC Supplemental): 49h -> C9h
        self.assertEqual(row[1], "é")
        # %5 two-byte designator
        e.write(b"\r\n\x1b(%5i\x1b(B")
        self.assertEqual(text(s, 4, "cp850"), "é")

    def test_protection_and_selective_erase(self):
        s, e, _ = term("vt220")
        e.write(b"ab\x1b[1\"qPRO\x1b[0\"qcd\x1b[1;1H\x1b[?K")
        self.assertEqual(text(s, 0), "  PRO")
        e.write(b"\x1b[K")
        self.assertEqual(text(s, 0), "")
        e.write(b"\x1b[1\"qX\x1b[0\"q\r\nyy\x1b[?2J")
        self.assertEqual(text(s, 0), "X")
        self.assertEqual(text(s, 1), "")

    def test_decstr_and_strings(self):
        s, e, out = term("vt220")
        e.write(b"\x1b[5;10r\x1b[?6h\x1b[4h\x1b[1;31m\x1b)0\x0e\x1b[!p")
        self.assertEqual((e.top, e.bottom, e.origin, e.insert, e.gl, e.attr), (0, 24, False, False, 0, 0x07))
        self.assertFalse(e.autowrap)
        e.write(b"\x1b[H\x1bP1;1|17/616263\x1b\\ok\x1b]0;title\x07!\x90junk\x9c.")
        self.assertEqual(text(s, 0), "ok!.")

    def test_keys(self):
        s, e, _ = term("vt220")
        self.assertEqual(key_bytes("f6", e), b"\x1b[17~")
        self.assertEqual(key_bytes("f12", e), b"\x1b[24~")
        self.assertEqual(key_bytes("f15", e), b"\x1b[28~")
        self.assertEqual(key_bytes("f20", e), b"\x1b[34~")
        self.assertEqual(key_bytes("f1", e), b"\x1bOP")
        self.assertEqual(key_bytes("home", e), b"\x1b[1~")
        self.assertEqual(key_bytes("del", e), b"\x1b[3~")
        e.write(b"\x1b[?1h")
        self.assertEqual(key_bytes("up", e), b"\x1bOA")
        s, e, _ = term("vt100")
        self.assertEqual(key_bytes("f13", e), b"")


class Heath19(unittest.TestCase):
    def test_escapes(self):
        s, e, out = term("h19")
        e.write(b"\x1bEhello\x1bY\x25\x2aX\x1bHA\x1bC\x1bCB")
        self.assertEqual(text(s, 0), "AelBo")
        self.assertEqual(s.cell(5, 10)[0], ord("X"))
        e.write(b"\x1bY\x20\x22\x1bK")
        self.assertEqual(text(s, 0), "Ae")
        e.write(b"\x1bY\x21\x20abc\x1bY\x21\x21\x1b@XY\x1bOZ")
        self.assertEqual(text(s, 1), "aXYZc")
        e.write(b"\x1bN")
        self.assertEqual(text(s, 1), "aXYZ")
        e.write(b"\x1bpR\x1bqN")
        self.assertEqual(s.cell(1, 4)[1], 0x70)
        self.assertEqual(s.cell(1, 5)[1], 0x07)
        e.write(b"\x1bY\x22\x20\x1bFafb`\x1bGa")
        row = s.row_bytes(2).decode("cp437")
        self.assertEqual(row[:5], "─┌┼│a")            # H19 a f b ` = horizontal, top left, cross, vertical
        e.write(b"\x1bn")
        self.assertEqual(out[-1], bytes([0x1b, ord("Y"), 32 + 2, 32 + 5]))
        e.write(b"\x1bZ")
        self.assertEqual(out[-1], b"\x1b/K")

    def test_25th_line_and_lines(self):
        s, e, _ = term("h19")
        e.write(b"\x1bY\x38\x20status")             # row 24: off until ESC x 1
        self.assertEqual(text(s, 24), "")
        e.write(b"\x1bx1\x1bY\x38\x20status")
        self.assertEqual(text(s, 24), "status")
        e.write(b"\x1bE")
        self.assertEqual(text(s, 24), "status")      # clearing the screen keeps the 25th line
        e.write(b"\x1bY\x37\x20bottom\n")             # LF on row 23 scrolls rows 0..23 only
        self.assertEqual(text(s, 22), "bottom")
        self.assertEqual(text(s, 24), "status")
        e.write(b"\x1bH1\r\n2\r\n3\x1bY\x21\x20\x1bL")
        self.assertEqual([text(s, r) for r in range(4)], ["1", "", "2", "3"])
        e.write(b"\x1bM\x1bM")
        self.assertEqual([text(s, r) for r in range(2)], ["1", "3"])
        e.write(b"\x1by1")
        self.assertEqual(text(s, 24), "")

    def test_keys(self):
        s, e, _ = term("h19")
        self.assertEqual(key_bytes("up", e), b"\x1bA")
        self.assertEqual(key_bytes("f1", e), b"\x1bS")
        self.assertEqual(key_bytes("f6", e), b"\x1bP")
        self.assertEqual(key_bytes("home", e), b"\x1bH")


class DebugView(unittest.TestCase):
    def test_hex(self):
        s, e, out = term("debug")
        e.write(b"AT\r\nOK\x1b[5n\xe9")
        self.assertEqual(text(s, 0), "AT0D0A")
        self.assertEqual(text(s, 1), "OK1B[5nE9")
        self.assertEqual(s.cell(0, 2)[1], 0x1E)
        self.assertEqual(s.cell(0, 0)[1], 0x07)
        self.assertEqual(s.cell(1, 7)[1], 0x1B)
        self.assertEqual(out, [])                        # nothing is answered

    def test_glyph_and_dump(self):
        s, e, _ = term("debug", quirks={"debug_style": "glyph"})
        e.write(b"a\x01\x1b")
        self.assertEqual(s.row_bytes(0)[:3], b"a\x01\x1b")
        self.assertEqual(s.cell(0, 1)[1], 0x1E)
        s, e, _ = term("debug", quirks={"debug_style": "dump"})
        e.write(bytes(range(0x40, 0x50)) + b"\x00\xff")
        self.assertEqual(text(s, 0), "00000000  40 41 42 43 44 45 46 47 48 49 4A 4B 4C 4D 4E 4F  |@ABCDEFGHIJKLMNO|")
        self.assertEqual(text(s, 1), "00000010  00 FF")


class AutoDetect(unittest.TestCase):
    def test_switches(self):
        for data, want, check in ((b"hi\r\n\x1b[1;31mred\x1b[2;5Hx", "ansi", lambda s: s.cell(1, 4)[0] == ord("x")),
                                  (b"hi\r\n\x1b(0q\x1b(Bq", "vt100", lambda s: s.row_bytes(1)[:2] == b"\xc4q"),
                                  (b"hi\r\n\x1bY\x25\x2ax\x1bA", "vt52", lambda s: s.cell(5, 10)[0] == ord("x"))):
            with self.subTest(want=want):
                s, e, _ = term("auto")
                seen = []
                e.on_switch = seen.append
                e.write(data[:4])
                self.assertEqual(e.name, "auto")
                self.assertEqual(text(s, 0), "hi")
                e.write(data[4:])
                self.assertEqual(seen, [want])
                self.assertEqual(e.label, "auto:" + want)
                self.assertTrue(check(s), s.row_bytes(1)[:12])
        s, e, _ = term("auto")
        e.write(b"\x1b[A")
        self.assertEqual(key_bytes("home", e), b"\x1b[H")      # keys follow the detected emulation
        s, e, _ = term("auto")
        e.write(b"\x1bA")
        self.assertEqual(key_bytes("up", e), b"\x1bA")

    def test_neutral_hides_controls(self):
        s, e, _ = term("auto")
        e.write(b"a\x01b\x1b%c")
        self.assertEqual(text(s, 0), "abc")
        self.assertEqual(e.name, "auto")


class DoorWay(unittest.TestCase):
    def test_keys(self):
        from retroterm.keys import doorway_key
        self.assertEqual(doorway_key("f1"), b"\x00\x3b")
        self.assertEqual(doorway_key("f10"), b"\x00\x44")
        self.assertEqual(doorway_key("f12"), b"\x00\x86")
        self.assertEqual(doorway_key("up"), b"\x00\x48")
        self.assertEqual(doorway_key("del"), b"\x00\x53")
        self.assertEqual(doorway_key("alt-x"), b"\x00\x2d")
        self.assertEqual(doorway_key("alt-q"), b"\x00\x10")
        self.assertEqual(doorway_key("alt-m"), b"\x00\x32")
        self.assertEqual(doorway_key("alt-1"), b"\x00\x78")
        self.assertEqual(doorway_key("alt-0"), b"\x00\x81")
        self.assertEqual(doorway_key("shift-f1"), b"\x00\x54")
        self.assertEqual(doorway_key("ctrl-f10"), b"\x00\x67")
        self.assertEqual(doorway_key("alt-f1"), b"\x00\x68")
        self.assertIsNone(doorway_key("enter"))

    def test_terminal_toggle(self):
        from retroterm.terminal import Terminal
        from retroterm.termui import parse_host_keys

        class Line:
            sent = b""

            def write(self, data):
                Line.sent += data

            def describe(self):
                return "line"
        t = Terminal(Line(), Screen(), Codepage("cp437"), "ansi")
        t.send_key("up")
        t.send_key("alt-x")
        self.assertEqual(Line.sent, b"\x1b[A\x1bx")
        t.toggle_doorway()
        self.assertIn("DOORWAY", t.status())
        Line.sent = b""
        t.send_key("up")
        t.send_key("alt-x")
        t.send_key("enter")
        t.send_text("a")
        self.assertEqual(Line.sent, b"\x00\x48\x00\x2d\ra")
        self.assertEqual(parse_host_keys(b"\x1bx\x1b[A"), [("key", "alt-x"), ("key", "up")])


def png(s, cp, name, scale=1):
    from dosscreen.vga import Raster, to_png
    os.makedirs(SCRATCH, exist_ok=True)
    r = Raster(s, Codepage(cp))
    path = os.path.join(SCRATCH, name)
    sx, sy = r.factors()
    to_png(r.frame(), path, sx * scale, sy * scale)
    return path


# A Prestel-style page: a double-height title, colours, contiguous and separated mosaics, held mosaics,
# new background, flash, the UK characters
PRESTEL_PAGE = (b"\x0c"
                b"\x1bM\x1bA\x1b]\x1bG PRESTEL test \x1bC\xa3 \x1b\\\r\n\r\n"             # double height, red bg
                b"\x1bQ\x7f\x7f\x7f\x1bR\x7f\x7f\x7f\x1bS\x7f\x7f\x7f\x1bT\x7f\x7f\x7f"
                b"\x1bU\x7f\x7f\x7f\x1bV\x7f\x7f\x7f\x1bW\x7f\x7f\x7f\r\n"                   # mosaic colour bars
                b"\x1bW\x1bZ\x7f\x7f\x7f\x7f\x1bY\x7f\x7f\x7f\x7f \x1bC#[\\]^_{|}~\r\n"        # separated, contiguous
                b"\x1bW\x21\x22\x24\x28\x30\x60 \x23\x2c\x35\x3a\x6a\x7f\r\n"                 # single sextants
                b"\x1bF\x1b]\x1bD Blue on cyan \x1bHflash\x1bI steady\r\n"
                b"\x1bS\x1b^\x7f\x1bR\x7f\x1bU\x7f\x1b_\x1bW\x7f\r\n")                        # hold mosaics


class Videotex(unittest.TestCase):
    def test_prestel_page(self):
        s, e, out = term("prestel")
        self.assertEqual((s.cols, s.rows), (40, 24))
        e.write(PRESTEL_PAGE)
        # row 0: the title in double height, its lower half on row 1
        self.assertEqual(s.extra(0, 5), (0, 1))
        self.assertEqual(s.extra(1, 5), (0, 2))
        self.assertEqual(s.cell(0, 5)[0], ord("P"))
        self.assertEqual(s.cell(1, 5)[0], ord("P"))
        self.assertEqual(s.cell(0, 5)[1], 0x17)                    # white on red (new background)
        self.assertEqual(s.cell(0, 19)[0], 0x9C)                   # 23h in the UK set: the pound sign (cp437)
        # row 2: mosaic bars: attribute cells are spaces, 7Fh a full block in its colour
        self.assertEqual(s.extra(2, 1), (0x80 | 0x3F, 0))
        self.assertEqual(s.cell(2, 1)[1] & 7, 1)
        self.assertEqual(s.cell(2, 25)[1] & 7, 7)
        self.assertEqual(s.extra(2, 0), (0, 0))
        # row 3: separated then contiguous, then alpha with the UK replacements
        self.assertEqual(s.extra(3, 2), (0x80 | 0x40 | 0x3F, 0))
        self.assertEqual(s.extra(3, 7), (0x80 | 0x3F, 0))
        # £ ← ½ → ↑ # ¼ ‖ ¾ ÷ as cp437 glyph bytes (‖ and ¾ are not in cp437: '?')
        self.assertEqual(s.row_bytes(3)[13:23], bytes([0x9C, 0x1B, 0xAB, 0x1A, 0x18, 0x23, 0xAC, 0x3F, 0x3F, 0xF6]))
        # row 4: sextant bits b1..b5, b7
        self.assertEqual([s.extra(4, c)[0] & 0x3F for c in range(1, 7)], [1, 2, 4, 8, 16, 32])
        # row 5: new background, flash is set-after
        self.assertEqual(s.cell(5, 4)[1], 0x64)                    # blue on cyan
        self.assertTrue(s.cell(5, 18)[1] & 0x80)
        self.assertFalse(s.cell(5, 30)[1] & 0x80)
        # row 6: hold mosaics: the attribute cells repeat the last mosaic
        self.assertEqual(s.extra(6, 3)[0], 0x80 | 0x3F)
        self.assertEqual(s.extra(6, 7)[0], 0x80 | 0x3F)
        self.assertEqual(s.extra(6, 8)[0], 0)                      # after release (set-after: the code cell holds)
        path = png(s, "cp437", "prestel.png")
        self.assertTrue(os.path.getsize(path) > 1000)
        # attributes inserted later re-render the row
        e.write(b"\x1e\n\n\n\n\n\x1bB")
        self.assertEqual(s.cell(5, 2)[1] & 0x0F, 2)                # green from column 1 on

    def test_prestel_cursor_and_keys(self):
        s, e, _ = term("prestel")
        e.write(b"\x0cA\x08\x08B\x0b\x0bC")
        self.assertEqual(s.cell(0, 0)[0], ord("A"))
        self.assertEqual(s.cell(23, 39)[0], ord("B"))             # BS from home wraps to the last cell
        self.assertEqual(s.cell(22, 0)[0], ord("C"))              # B wrapped to home, VT VT: row 22
        self.assertEqual(key_bytes("enter", e), b"_")

    def test_minitel(self):
        s, e, out = term("minitel")
        self.assertEqual((s.cols, s.rows), (40, 25))
        e.write(b"\x0c\x1f\x41\x41\x1bA\x1bTRouge sur bleu\x1f\x42\x41\x0e\x1bB\x7f\x7f\x1bZ\x7f\x21\x0f"
                b"abc\x19\x42e\x19\x23\x1f\x43\x41x\x12\x45\x1f\x40\x41status\x1f\x46\x41\x1bMBIG")
        self.assertEqual(s.row_bytes(1)[:5], b"Rouge")
        self.assertEqual(s.cell(1, 0)[1], 0x41)                    # red on blue
        self.assertEqual(s.extra(2, 0)[0], 0x80 | 0x3F)
        self.assertEqual(s.cell(2, 0)[1] & 7, 2)
        self.assertEqual(s.extra(2, 2)[0], 0x80 | 0x40 | 0x3F)     # separated
        self.assertEqual(s.extra(2, 3)[0], 0x80 | 0x40 | 0x01)     # still separated
        self.assertEqual(s.row_bytes(2)[4:9].decode("cp437"), "abcé£")
        self.assertEqual(s.row_bytes(3)[:6], b"xxxxxx")             # REP 5
        self.assertEqual(s.row_bytes(0)[:6], b"status")
        self.assertEqual(s.extra(5, 0)[1], 1)                       # double height: upper half on row 5
        self.assertEqual(s.extra(6, 0)[1], 2)
        self.assertEqual(s.cell(5, 2)[0], ord("G"))
        self.assertEqual(key_bytes("enter", e), b"\x13A")
        png(s, "cp437", "minitel.png")

    def test_back_to_text(self):
        from retroterm.terminal import Terminal
        t = Terminal(None, Screen(), Codepage("cp437"), "ansi")
        t.set_emulation("prestel")
        self.assertEqual((t.s.cols, t.s.rows), (40, 24))
        t.set_emulation("ansi")
        self.assertEqual((t.s.cols, t.s.rows, t.s.ext), (80, 25, None))
        self.assertFalse(t.s.palette_set)

    def test_sextant_unicode(self):
        from dosscreen.termview import sextant
        self.assertEqual(sextant(0x80 | 1), "\U0001FB00")
        self.assertEqual(sextant(0x80 | 0x15), "▌")
        self.assertEqual(sextant(0x80 | 0x16), "\U0001FB14")
        self.assertEqual(sextant(0x80 | 0x3E), "\U0001FB3B")


class TeleVideoFamily(unittest.TestCase):
    def test_tvi925(self):
        s, e, _ = term("tvi925")
        e.write(b"\x1ahello\x1e\x0c\x0cX\x1b=\x25\x2aY\x16Z")
        self.assertEqual(text(s, 0), "heXlo")
        self.assertEqual(s.cell(5, 10)[0], ord("Y"))
        self.assertEqual(s.cell(6, 11)[0], ord("Z"))
        e.write(b"\x1e\x1bQ\x1bW\x1bW")
        self.assertEqual(text(s, 0), "eXlo")
        e.write(b"\x1b=\x20\x22\x1bT")
        self.assertEqual(text(s, 0), "eX")
        e.write(b"\x1b=\x21\x20A\r\nB\x1b=\x21\x20\x1bE")
        self.assertEqual([text(s, r) for r in (1, 2, 3)], ["", "A", "B"])
        e.write(b"\x1bR")
        self.assertEqual(text(s, 1), "A")
        e.write(b"\x1bG4R\x1bG0N\x1bG8U\x1bGpD")
        self.assertEqual(s.cell(1, 0)[1], 0x70)
        self.assertEqual(s.cell(1, 1)[1], 0x07)
        self.assertEqual(s.cell(1, 3)[1], 0x08)                   # dim
        e.write(b"\x1bfstatus text\r!")
        self.assertEqual(s.cell(1, 4)[0], ord("!"))               # the status line text is taken
        e.write(b"\x1bY")
        self.assertEqual(text(s, 1), "RNUD!")
        self.assertEqual(text(s, 2), "")
        self.assertEqual(key_bytes("f1", e), b"\x01@\r")
        self.assertEqual(key_bytes("f10", e), b"\x01I\r")
        self.assertEqual(key_bytes("down", e), b"\x16")
        self.assertEqual(key_bytes("ins", e), b"\x1bQ")

    def test_tvi950_wyse_adm(self):
        s, e, _ = term("tvi950")
        e.write(b"\x1b*\x1b$FKG\x1b%F")
        self.assertEqual(s.row_bytes(0)[:4], b"\xda\xc4\xbfF")    # graphics F K G = ┌─┐ (terminfo acsc)
        s, e, _ = term("wy50")
        e.write(b"\x1b+ab\x1bH\x022:3\x1bH\x03x\x1b`0")
        self.assertEqual(s.row_bytes(0)[:6], b"ab\xda\xc4\xbfx")
        self.assertFalse(s.cursor_visible)
        self.assertEqual(key_bytes("pgdn", e), b"\x1bK")
        self.assertEqual(key_bytes("f16", e), b"\x01O\r")
        s, e, _ = term("adm3a")
        e.write(b"\x1aab\x1b=\x22\x25c\x0b\x0bd")
        self.assertEqual(s.cell(2, 5)[0], ord("c"))
        self.assertEqual(s.cell(0, 6)[0], ord("d"))
        e.write(b"\x1bT")                                           # no such thing on an ADM-3a
        self.assertEqual(s.cell(0, 6)[0], ord("d"))
        s, e, _ = term("adm5")
        e.write(b"\x1aabc\x08\x08\x1bT\x1bGR\x1bGN")
        self.assertEqual(text(s, 0), "aRN")
        self.assertEqual(s.cell(0, 1)[1], 0x70)
        self.assertEqual(s.cell(0, 2)[1], 0x07)
        self.assertEqual(key_bytes("home", e), b"\x1e")


class Fixes(unittest.TestCase):
    def test_own_key_tables_send_nothing_else(self):
        for name in ("h19", "tvi925", "wy50", "adm3a", "prestel", "minitel"):
            s, e, _ = term(name)
            self.assertEqual(key_bytes("f12" if name != "wy50" else "f20", e), b"", name)
        s, e, _ = term("h19")
        self.assertEqual(key_bytes("end", e), b"")                 # not ANSI's ESC [ K (H19 hold screen)
        self.assertEqual(key_bytes("bs", e, backspace="del"), b"\x7f")
        self.assertEqual(key_bytes("enter", e, enter_crlf=True), b"\r\n")

    def test_clear_command_and_other_views(self):
        import io

        from dosscreen.lcd import Rasterizer
        from dosscreen.termview import TermView
        from retroterm.terminal import Terminal
        for name, data in (("prestel", b"\x1bQ\x7f\x7fhello"), ("minitel", b"\x0eab"),
                           ("tek4010", b"\x1d" + tek_xy(10, 10) + tek_xy(500, 500))):
            with self.subTest(name=name):
                t = Terminal(None, Screen(), Codepage("cp437"), name)
                t.emu.write(data)
                Rasterizer(t.s, Codepage("cp437")).frame()             # the LCD look does not fail
                out = io.StringIO()
                TermView(t.s, Codepage("cp437"), out=out, size=(100, 30)).draw()
                t.clear_screen()
                t.emu.write({"prestel": b"x", "minitel": b"\x0fx"}.get(name, b""))
                if t.s.graphics:
                    self.assertFalse(any(t.s.pixels))
                else:
                    self.assertFalse(any(t.s.ext))
                    self.assertNotIn(b"hello", bytes(t.s.chars))


def tek_xy(x, y):
    """A 10-bit Tek address: Hi-Y, Lo-Y, Hi-X, Lo-X."""
    return bytes([0x20 | y >> 5, 0x60 | y & 31, 0x20 | x >> 5, 0x40 | x & 31])


class Tektronix(unittest.TestCase):
    def test_vectors_text_png(self):
        s, e, _ = term("tek4010")
        self.assertTrue(s.graphics)
        self.assertEqual((s.width_px, s.height_px), (512, 390))
        box = b"\x1d" + tek_xy(100, 100) + tek_xy(900, 100) + tek_xy(900, 700) + tek_xy(100, 700) + tek_xy(100, 100)
        diag = b"\x1d" + tek_xy(100, 100) + tek_xy(900, 700)
        # a sine curve with Hi bytes left out when unchanged (only Lo-Y / Lo-X where possible)
        import math
        curve = b"\x1d"
        for i in range(0, 801, 8):
            curve += tek_xy(100 + i, 400 + int(250 * math.sin(i / 800 * 2 * math.pi)))
        text_ = b"\x1f\x1b\x0c" + b"\x1f" + b"TEK 4010 test" + b"\r\n" + b"second line"
        points = b"\x1c" + b"".join(tek_xy(500 + k * 4, 200) for k in range(10))
        incr = b"\x1d" + tek_xy(200, 200) + b"\x1eP" + b"A" * 40 + b"D" * 40 + b" " + b"A" * 10 + b"P" + b"A" * 20
        e.write(text_ + box + diag + curve + points + incr + b"\x1f")
        px = s.pixels
        on = lambda x, y: px[((779 - y) // 2) * 512 + x // 2] == 10      # noqa: E731
        self.assertTrue(on(500, 100) and on(900, 400) and on(100, 400) and on(500, 700))   # the box
        self.assertTrue(on(500, 400))                                                    # the diagonal centre
        self.assertTrue(on(500, 200) and on(536, 200))                                   # points
        self.assertFalse(on(502, 250))
        self.assertTrue(any(px[r * 512 + c] for r in range(0, 12) for c in range(0, 60)))  # text at the top
        path = png(s, "cp437", "tek4010.png")
        self.assertTrue(os.path.getsize(path) > 1000)
        e.write(b"\x1b\x0c")
        self.assertFalse(any(s.pixels))

    def test_address_shortcuts(self):
        s, e, _ = term("tek4010")
        # full address, then only Lo-X changes (a horizontal line), then Lo-Y + Lo-X
        e.write(b"\x1d" + tek_xy(64, 64) + bytes([0x40 | 20]) + bytes([0x60 | 10, 0x40 | 20]))
        self.assertEqual(e.tx, (64 >> 5 << 5) | 20)
        self.assertEqual(e.ty, (64 >> 5 << 5) | 10)

    def test_back_to_text(self):
        from retroterm.terminal import Terminal
        t = Terminal(None, Screen(), Codepage("cp437"), "tek4010")
        self.assertTrue(t.s.graphics)
        t.set_emulation("vt100")
        self.assertFalse(t.s.graphics)
        self.assertEqual((t.s.cols, t.s.rows), (80, 25))


if __name__ == "__main__":
    unittest.main()
