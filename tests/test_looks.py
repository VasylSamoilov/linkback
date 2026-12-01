# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""The three PC text looks (dosscreen.vga.LOOKS): "vga" the bare VGA (the open set's 9-dot fonts in 9-dot
cells, never an MS-DOS font), "vga-cp" a VGA after DOS loaded a codepage font (8-dot glyphs, the MS-DOS font
where this copy has one, in 9-dot cells with the VGA's 9th column), "ega" (8-dot glyphs in 8-dot cells, 14
lines for 25 rows, 8 for 43). Geometry per look and mode, the glyph source per look with and without the
MS-DOS fonts, the cursor in the EGA's shorter cell, the glyph table /api/font serves."""
import os
import unittest
from unittest import mock

from dosscreen import lcd, vga
from dosscreen.model import Screen
from llcore.screens import font_table
from llra.codepage import Codepage

HAVE_MSDOS = os.path.isfile(os.path.join(lcd.FONT_DIR, "msdos-cp437-8x16.json"))


def screen(cols, rows, mode):
    s = Screen(cols, rows, mode)
    s.set_mode(mode, cols, rows)
    return s


def without_msdos():
    real = os.path.isfile
    return mock.patch("dosscreen.vga.os.path.isfile",
                      side_effect=lambda p: real(p) and not os.path.basename(p).startswith("msdos-"))


class Geometry(unittest.TestCase):
    # (cols, rows, mode) -> picture size per look
    SIZES = {(80, 25, 3): {"vga": (720, 400), "vga-cp": (720, 400), "ega": (640, 350)},
             (80, 28, 3): {"vga": (720, 392), "vga-cp": (720, 392), "ega": (640, 392)},
             (80, 43, 3): {"vga": (720, 344), "vga-cp": (720, 344), "ega": (640, 344)},
             (80, 50, 3): {"vga": (720, 400), "vga-cp": (720, 400), "ega": (640, 400)},
             (40, 25, 1): {"vga": (720, 400), "vga-cp": (720, 400), "ega": (640, 350)},
             (80, 25, 7): {"vga": (720, 350), "vga-cp": (720, 350), "ega": (720, 350)}}

    def test_sizes_and_cells(self):
        for (cols, rows, mode), want in self.SIZES.items():
            for look, size in want.items():
                with self.subTest(look=look, cols=cols, rows=rows, mode=mode):
                    r = vga.Raster(screen(cols, rows, mode), Codepage("cp437"), look=look)
                    self.assertEqual(r.size(), size)
                    _, _, cw, ch = r.text_grid()
                    self.assertEqual((cols * cw, rows * ch), size)
                    self.assertEqual(r.cell()[0], 8 if look == "ega" and mode != 7 else 9)

    def test_factors_four_to_three(self):
        """Integer factors per axis as for the VGA: 720x400 and 640x350 both 2x3 at scale 2."""
        for look in vga.LOOKS:
            self.assertEqual(vga.Raster(screen(80, 25, 3), Codepage("cp437"), look=look).factors(), (2, 3))

    def test_cursor_lines(self):
        """The shape counts the VGA's lines: in the EGA's 14-line cell it keeps its distance from the bottom;
        where both have the same height nothing changes."""
        self.assertEqual(vga.cursor_lines((14, 15), 3, 25, "ega"), (12, 13))
        self.assertEqual(vga.cursor_lines((0, 15), 3, 25, "ega"), (0, 13))
        self.assertEqual(vga.cursor_lines((6, 7), 3, 25, "ega"), (4, 5))
        self.assertEqual(vga.cursor_lines((11, 12), 7, 25, "ega"), (11, 12))
        self.assertEqual(vga.cursor_lines((6, 7), 3, 43, "ega"), (6, 7))
        for look in ("vga", "vga-cp"):
            self.assertEqual(vga.cursor_lines((14, 15), 3, 25, look), (14, 15))

    def test_unknown_look(self):
        with self.assertRaises(ValueError):
            vga.Raster(screen(80, 25, 3), Codepage("cp437"), look="cga")
        with self.assertRaises(ValueError):
            font_table("cga", "cp437", 16)


class Glyphs(unittest.TestCase):
    def sources(self, cp, h):
        page = Codepage(cp)
        return {look: vga.FontSet(page, h, vga.cell_dots(look, 3), look) for look in vga.LOOKS}

    def check_widths(self, fs, dots):
        self.assertEqual({len(r) for g in fs.glyphs for r in g}, {dots})

    def test_vga_always_the_open_nine_dot_fonts(self):
        """The VGA look takes the open 9-dot font, with or without the MS-DOS fonts in this copy."""
        for cp in ("cp437", "cp866", "cp1125"):
            for h in (8, 14, 16):
                with self.subTest(cp=cp, h=h):
                    fs = vga.FontSet(Codepage(cp), h, 9, "vga")
                    self.assertEqual(fs.source, f"open-vga-{cp}-9x{h}")
                    self.assertEqual(fs.glyphs, lcd.Font(fs.source).glyphs)
                    with without_msdos():
                        self.assertEqual(vga.FontSet(Codepage(cp), h, 9, "vga").glyphs, fs.glyphs)

    def test_codepage_looks_take_the_msdos_fonts(self):
        """VGA + DOS codepage and EGA: the MS-DOS font where this copy has it, else the open 8-dot one; 9 wide
        with the VGA's 9th column for vga-cp, 8 wide for ega."""
        for cp in ("cp437", "cp866"):
            for h in (8, 14, 16):
                with self.subTest(cp=cp, h=h):
                    want = f"msdos-{cp}-8x{h}" if HAVE_MSDOS else f"open-vga-{cp}-8x{h}"
                    fs = self.sources(cp, h)
                    self.assertEqual(fs["vga-cp"].source, want)
                    self.assertEqual(fs["ega"].source, want)
                    self.check_widths(fs["vga-cp"], 9)
                    self.check_widths(fs["ega"], 8)
                    f8 = lcd.Font(want).glyphs
                    self.assertEqual(fs["ega"].glyphs, f8)
                    for b in (0x41, 0xB3, 0xC4, 0xCD, 0xDB, 0xDF, 0xE0):
                        self.assertEqual(fs["vga-cp"].glyphs[b],
                                         [list(r) + [r[7] if 0xC0 <= b <= 0xDF else 0] for r in f8[b]], hex(b))
                    with without_msdos():
                        fs = self.sources(cp, h)
                    self.assertEqual(fs["vga-cp"].source, f"open-vga-{cp}-8x{h}")
                    self.assertEqual(fs["ega"].source, f"open-vga-{cp}-8x{h}")

    def test_vga_and_vga_cp_differ_in_nine_dot_letters(self):
        """The bare VGA draws IBM's 9-dot forms (M W m w), the DOS codepage look the 8-dot ones with a blank
        9th column; line drawing joins in both."""
        page = Codepage("cp437")
        with without_msdos():
            v = vga.FontSet(page, 16, 9, "vga")
            c = vga.FontSet(page, 16, 9, "vga-cp")
        for ch in "MWmw":
            self.assertNotEqual(v.glyphs[ord(ch)], c.glyphs[ord(ch)], ch)
        self.assertTrue(all(r[8] for r in c.glyphs[0xCD] if r[7]))

    def test_served_tables(self):
        """/api/font per look: the glyph width, the cell, the font Raster draws with."""
        for look, dots in (("vga", 9), ("vga-cp", 9), ("ega", 8)):
            for h in (8, 14, 16):
                with self.subTest(look=look, h=h):
                    t = font_table(look, "cp1125", h)
                    fs = vga.FontSet(Codepage("cp1125"), h, dots, look)
                    self.assertEqual((t["look"], t["w"], t["h"], t["cell"], t["font"]),
                                     (look, dots, h, [dots, h], fs.source))
                    self.assertEqual(len(t["glyphs"]), 256)


if __name__ == "__main__":
    unittest.main()
