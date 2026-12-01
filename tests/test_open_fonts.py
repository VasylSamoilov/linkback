# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""The open VGA font set (fonts/open-vga-<codepage>-8x<h> and -9x<h>, built by fonts/openvga.py from VileR's
Oldschool PC Font Pack): one font per codepage and size, its encoding the codepage's own (llra.codepage screen
glyphs), every glyph the font lacks listed as missing and nothing else blank; the 9-dot fonts carry IBM's 9-dot
forms and their own 9th column; the VGA look uses the 9-dot fonts always, the codepage looks (VGA + DOS
codepage, EGA) the 8-dot ones where this copy has no MS-DOS font."""
import json
import os
import unicodedata
import unittest
from unittest import mock

from dosscreen import lcd, vga
from llra.codepage import Codepage, list_codepages

FONTS = lcd.FONT_DIR
SIZES = (8, 14, 16)
CELLS = [(w, h) for w in (8, 9) for h in SIZES]
# CP437 characters whose IBM VGA 9-dot form differs from the 8-dot one in columns 0-7 (none at 8 lines)
NINE_DOT_FORMS = {16: "0MTVWXYZmvwx¢¥¼½æ₧↔", 14: "\"+-MTVWXYZmvw¢¥±æ÷₧↔", 8: ""}
# the coverage the pack gives (same at every size): byte -> code point the font has no glyph for
MISSING = {
    "cp864": {0x99: 0xFEF7, 0x9A: 0xFEF8, 0x9D: 0xFEFB, 0x9E: 0xFEFC, 0xA2: 0xFE82, 0xA5: 0xFE84, 0xA8: 0xFE8E,
              0xA9: 0xFE8F, 0xAA: 0xFE95, 0xAB: 0xFE99, 0xAC: 0x060C, 0xAD: 0xFE9D, 0xAE: 0xFEA1, 0xAF: 0xFEA5,
              0xB0: 0x0660, 0xB1: 0x0661, 0xB2: 0x0662, 0xB3: 0x0663, 0xB4: 0x0664, 0xB5: 0x0665, 0xB6: 0x0666,
              0xB7: 0x0667, 0xB8: 0x0668, 0xB9: 0x0669, 0xBA: 0xFED1, 0xBB: 0x061B, 0xBC: 0xFEB1, 0xBD: 0xFEB5,
              0xBE: 0xFEB9, 0xBF: 0x061F, 0xC1: 0xFE80, 0xC2: 0xFE81, 0xC3: 0xFE83, 0xC4: 0xFE85, 0xC5: 0xFECA,
              0xC6: 0xFE8B, 0xC7: 0xFE8D, 0xC8: 0xFE91, 0xC9: 0xFE93, 0xCA: 0xFE97, 0xCB: 0xFE9B, 0xCC: 0xFE9F,
              0xCD: 0xFEA3, 0xCE: 0xFEA7, 0xCF: 0xFEA9, 0xD0: 0xFEAB, 0xD1: 0xFEAD, 0xD2: 0xFEAF, 0xD3: 0xFEB3,
              0xD4: 0xFEB7, 0xD5: 0xFEBB, 0xD6: 0xFEBF, 0xD7: 0xFEC1, 0xD8: 0xFEC5, 0xD9: 0xFECB, 0xDA: 0xFECF,
              0xDF: 0xFEC9, 0xE0: 0x0640, 0xE1: 0xFED3, 0xE2: 0xFED7, 0xE3: 0xFEDB, 0xE4: 0xFEDF, 0xE5: 0xFEE3,
              0xE6: 0xFEE7, 0xE7: 0xFEEB, 0xE8: 0xFEED, 0xE9: 0xFEEF, 0xEA: 0xFEF3, 0xEB: 0xFEBD, 0xEC: 0xFECC,
              0xED: 0xFECE, 0xEE: 0xFECD, 0xEF: 0xFEE1, 0xF0: 0xFE7D, 0xF1: 0x0651, 0xF2: 0xFEE5, 0xF3: 0xFEE9,
              0xF4: 0xFEEC, 0xF5: 0xFEF0, 0xF6: 0xFEF2, 0xF7: 0xFED0, 0xF8: 0xFED5, 0xF9: 0xFEF5, 0xFA: 0xFEF6,
              0xFB: 0xFEDD, 0xFC: 0xFED9, 0xFD: 0xFEF1},
    "cp1255": {0xC0: 0x05B0, 0xC1: 0x05B1, 0xC2: 0x05B2, 0xC3: 0x05B3, 0xC4: 0x05B4, 0xC5: 0x05B5, 0xC6: 0x05B6,
               0xC7: 0x05B7, 0xC8: 0x05B8, 0xC9: 0x05B9, 0xCB: 0x05BB, 0xCC: 0x05BC, 0xCD: 0x05BD, 0xCF: 0x05BF,
               0xD0: 0x05C0, 0xD1: 0x05C1, 0xD2: 0x05C2, 0xD3: 0x05C3, 0xFD: 0x200E, 0xFE: 0x200F},
    "parawin-866": {0xDE: 0x02CB},
}
# characters drawn blank on purpose (spaces)
BLANK_OK = {" ", " "}


def load(name):
    with open(os.path.join(FONTS, name + ".json"), encoding="utf-8") as f:
        return json.load(f)


def all_codepages():
    return [n for group in list_codepages().values() for n in group]


def rows(d, b):
    """Glyph b of a font .json as rows of 0/1."""
    rb, w, raw = d["row_bytes"], d["width"], bytes.fromhex(d["glyphs"][b])
    return [[(int.from_bytes(raw[y * rb:(y + 1) * rb], "big") >> (rb * 8 - 1 - x)) & 1 for x in range(w)]
            for y in range(d["height"])]


class OpenFontCoverage(unittest.TestCase):
    def test_every_codepage_every_size(self):
        """A font per codepage and size (8 and 9 dots); its chars are exactly what the screen shows for each
        byte."""
        for name in all_codepages():
            cp = Codepage(name)
            for w, h in CELLS:
                with self.subTest(cp=name, w=w, h=h):
                    d = load(f"open-vga-{cp.name}-{w}x{h}")
                    rb = (w + 7) // 8
                    self.assertEqual((d["width"], d["height"], d["row_bytes"]), (w, h, rb))
                    self.assertEqual(len(d["glyphs"]), 256)
                    self.assertTrue(all(len(g) == 2 * h * rb for g in d["glyphs"]))
                    self.assertEqual(d["chars"], cp.screen)
                    self.assertIn("CC BY-SA 4.0", d["license"])
                    psf = open(os.path.join(FONTS, d["name"] + ".psf"), "rb").read()
                    self.assertEqual(psf[24:32], bytes([h, 0, 0, 0, w, 0, 0, 0]))
                    self.assertEqual(psf[32:], b"".join(bytes.fromhex(g) for g in d["glyphs"]))

    def test_missing_listed_never_replaced(self):
        """Missing glyphs are exactly the expected ones and blank; undefined bytes have no character and are
        blank; every other byte with a visible character has pixels."""
        for name in all_codepages():
            cp = Codepage(name)
            for w, h in CELLS:
                with self.subTest(cp=name, w=w, h=h):
                    d = load(f"open-vga-{cp.name}-{w}x{h}")
                    missing = {int(k, 16): int(v.split()[0][2:], 16) for k, v in d["missing"].items()}
                    self.assertEqual(missing, MISSING.get(name, {}))
                    undefined = {int(k, 16) for k in d["undefined"]}
                    for b in range(256):
                        ch, blank = d["chars"][b], not any(bytes.fromhex(d["glyphs"][b]))
                        self.assertEqual(ord(ch), missing.get(b, ord(ch)))
                        if b in undefined:
                            self.assertTrue(ch == "�" or unicodedata.category(ch) == "Cc", hex(b))
                            self.assertTrue(blank, hex(b))
                        elif b in missing:
                            self.assertTrue(blank, hex(b))
                        elif ch not in BLANK_OK:
                            self.assertFalse(blank, f"{name} {w}x{h} byte {b:#04x} {ch!r} has no pixels")

    def test_cp437_keeps_ibm_forms(self):
        """CP437's E0h is IBM's alpha form (the Bm437 glyph), not the pack's redrawn Greek alpha that a Greek
        codepage gets; the same holds for every codepage that has CP437's character at that byte."""
        for w, h in CELLS:
            with self.subTest(w=w, h=h):
                ibm = load(f"open-vga-cp437-{w}x{h}")["glyphs"]
                greek = load(f"open-vga-cp737-{w}x{h}")
                self.assertEqual(greek["chars"][0x98], "α")
                self.assertNotEqual(ibm[0xE0], greek["glyphs"][0x98])
                self.assertEqual(load(f"open-vga-cp865-{w}x{h}")["glyphs"][0xE0], ibm[0xE0])

    def test_cyrillic_and_box_drawing(self):
        """The Cyrillic codepages have every letter and every box-drawing character the codepage defines."""
        for name in ("cp866", "cp855", "cp1125", "cp1251", "koi8-r", "koi8-u", "iso8859-5", "mac-cyrillic"):
            for w, h in CELLS:
                d = load(f"open-vga-{name}-{w}x{h}")
                self.assertEqual(d["missing"], {}, (name, w, h))
                for b, ch in enumerate(d["chars"]):
                    if "Ѐ" <= ch <= "ӿ" or "─" <= ch <= "▟":
                        self.assertTrue(any(bytes.fromhex(d["glyphs"][b])), (name, w, h, hex(b), ch))


class NineDotFonts(unittest.TestCase):
    def test_nine_dot_forms(self):
        """In CP437 the 9-dot fonts differ from the 8-dot ones in columns 0-7 exactly at IBM's 9-dot forms (M T V
        W X Y Z m v w x ...); 9x8 has the 8x8 glyphs."""
        for h in SIZES:
            with self.subTest(h=h):
                d8, d9 = load(f"open-vga-cp437-8x{h}"), load(f"open-vga-cp437-9x{h}")
                differ = "".join(d9["chars"][b] for b in range(256)
                                 if [r[:8] for r in rows(d9, b)] != rows(d8, b))
                self.assertEqual(sorted(differ), sorted(NINE_DOT_FORMS[h]))

    def test_ninth_column(self):
        """The 9th column: the pack's line-drawing repeat per character. The bytes where it is not the VGA's
        byte rule (C0h-DFh repeat column 8, else blank) are listed; on CP437-layout pages there are none (so
        these draw as the VGA would), and in KOI8-U the line drawing at 80h-BFh joins and the letters at
        C0h-DFh keep their 9th column blank."""
        for name in all_codepages():
            for h in SIZES:
                d = load(f"open-vga-{name}-9x{h}")
                listed = {int(k, 16) for k in d["ninth_not_byte_rule"]}
                for b in range(256):
                    g = rows(d, b)
                    rule = [r[7] if 0xC0 <= b <= 0xDF else 0 for r in g]
                    self.assertEqual([r[8] for r in g] != rule, b in listed, (name, h, hex(b)))
        for name in ("cp437", "cp850", "cp860", "cp863", "cp865", "cp866", "cp1125", "cp737", "cp862",
                     "hp200lx-cm866", "keyrus-866"):
            for h in SIZES:
                want = ["0xD7"] if (name, h) == ("cp850", 8) else []     # Î at 8 lines touches column 7
                self.assertEqual(load(f"open-vga-{name}-9x{h}")["ninth_not_byte_rule"], want, (name, h))
        d = load("open-vga-koi8-u-9x16")
        self.assertEqual(d["chars"][0x80], "─")
        self.assertEqual([r[8] for r in rows(d, 0x80)], [r[7] for r in rows(d, 0x80)])
        self.assertEqual(d["chars"][0xD6], "ж")
        self.assertEqual([r[8] for r in rows(d, 0xD6)], [0] * 16)
        self.assertTrue(any(r[7] for r in rows(d, 0xD6)))


class OpenFontRendering(unittest.TestCase):
    def without_msdos(self):
        real = os.path.isfile
        hide = lambda p: real(p) and not os.path.basename(p).startswith("msdos-")
        return mock.patch("dosscreen.vga.os.path.isfile", side_effect=hide)

    def test_used_where_msdos_is_absent(self):
        for name in ("cp437", "cp866", "koi8-r"):
            for h in SIZES:
                with self.subTest(cp=name, h=h), self.without_msdos():
                    fs = vga.FontSet(Codepage(name), h)
                    self.assertEqual(fs.source, f"open-vga-{name}-8x{h}")
                    self.assertEqual(fs.glyphs, lcd.Font(fs.source).glyphs)
                    self.assertEqual(fs.missing, [])

    def test_nine_dot_cells_use_nine_dot_fonts(self):
        """FontSet with 9 dots in the VGA look (vga.Raster's default): the open 9-dot font as it is, 9 wide;
        with 8 dots (retroterm's Tek text) the 8-dot font, unchanged."""
        for name in ("cp437", "cp1125", "koi8-u", "cp1251"):
            for h in SIZES:
                with self.subTest(cp=name, h=h), self.without_msdos():
                    fs = vga.FontSet(Codepage(name), h, 9, "vga")
                    self.assertEqual(fs.source, f"open-vga-{name}-9x{h}")
                    self.assertEqual(fs.glyphs, lcd.Font(fs.source).glyphs)
                    fs8 = vga.FontSet(Codepage(name), h)
                    self.assertEqual(fs8.source, f"open-vga-{name}-8x{h}")
                    self.assertEqual({len(r) for g in fs8.glyphs for r in g}, {8})
        with self.without_msdos():
            ras = vga.Raster(None, Codepage("cp1125"))
            self.assertEqual(ras.font(16).source, "open-vga-cp1125-9x16")

    def test_eight_dot_font_gets_the_vga_ninth_column(self):
        """An 8-dot font in 9-dot cells (VGA + DOS codepage: MS-DOS's, which has only 8-dot forms, else the
        open 8-dot one): the 9th column is the VGA's, C0h-DFh repeat column 8, else blank."""
        name = "msdos-cp437-8x16"
        if not os.path.isfile(os.path.join(FONTS, name + ".json")):
            name = "open-vga-cp437-8x16"
        fs = vga.FontSet(Codepage("cp437"), 16, 9, "vga-cp")
        self.assertEqual(fs.source, name)
        f8 = lcd.Font(name).glyphs
        for b in range(256):
            self.assertEqual([r[:8] for r in fs.glyphs[b]], f8[b], hex(b))
            self.assertEqual([r[8] for r in fs.glyphs[b]], [r[7] if 0xC0 <= b <= 0xDF else 0 for r in f8[b]])

    def test_msdos_preferred_when_present(self):
        """The codepage looks (VGA + DOS codepage, EGA) take the MS-DOS font; the VGA look never does."""
        if not os.path.isfile(os.path.join(FONTS, "msdos-cp437-8x16.json")):
            self.skipTest("no MS-DOS fonts in this copy")
        self.assertEqual(vga.FontSet(Codepage("cp437"), 16).source, "msdos-cp437-8x16")
        self.assertEqual(vga.FontSet(Codepage("cp437"), 16, 9, "vga-cp").source, "msdos-cp437-8x16")
        self.assertEqual(vga.FontSet(Codepage("cp437"), 14, 8, "ega").source, "msdos-cp437-8x14")
        self.assertEqual(vga.FontSet(Codepage("cp437"), 16, 9, "vga").source, "open-vga-cp437-9x16")

    def test_missing_falls_back_by_unicode(self):
        """A byte the open font lacks is drawn by the by-Unicode path (here the '?' glyph), and is listed."""
        fs = vga.FontSet(Codepage("cp1255"), 16)
        self.assertEqual(fs.source, "open-vga-cp1255-8x16")
        self.assertEqual(fs.missing, sorted(MISSING["cp1255"]))
        q = lcd.glyphs_by_char("8x16", fs.source)["?"]
        self.assertEqual(fs.glyphs[0xC0], q)
        self.assertEqual(fs.glyphs[0xE0], lcd.Font(fs.source).glyphs[0xE0])     # alef from the font
        fs = vga.FontSet(Codepage("cp1255"), 16, 9, "vga")
        self.assertEqual(fs.source, "open-vga-cp1255-9x16")
        self.assertEqual(fs.missing, sorted(MISSING["cp1255"]))
        self.assertEqual(fs.glyphs[0xC0], [list(r) + [r[7]] for r in q])         # '?', the VGA's 9th column
        self.assertEqual(fs.glyphs[0xE0], lcd.Font(fs.source).glyphs[0xE0])


if __name__ == "__main__":
    unittest.main()
