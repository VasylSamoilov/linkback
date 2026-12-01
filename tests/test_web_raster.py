# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""The web canvas draws what dosscreen draws: the geometry and glyphs the core serves for the palmtop's LCD
(/api/font) against dosscreen.lcd.Rasterizer per mode, and, with node, llcore/web/raster.js's pixels for the
same screens (the core's screen stream as the page gets it) against dosscreen's own frames: the LCD in
80x25, 64x18 (its window following the cursor), 40x16 and 40x25, the VGA look in 80x25, 40x25 videotex with
mosaics and double height, mode 7, 50 rows, CGA and Tek graphics, blink and cursor phases, the open 9-dot
fonts (koi8-u, cp1125) at every cell height, and the three PC looks (VGA, VGA + DOS codepage, EGA) in cp437
and cp1125 at every row count."""
import base64
import json
import os
import shutil
import subprocess
import tempfile
import unittest

from dosscreen import lcd, vga
from dosscreen.model import Screen
from llcore.screens import ScreenStream, font_table
from llra.codepage import Codepage

RASTER = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "llcore", "web", "raster.js")
SCRATCH = os.path.join(tempfile.gettempdir(), "linkback-tests", "web-raster")

RUNNER = r"""
import fs from "node:fs";
const R = await import(process.argv[1]);
const cases = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
const b = s => s ? new Uint8Array(Buffer.from(s, "base64")) : null;
const out = cases.map(c => {
  const s = c.msg;
  const m = Object.assign({}, s, { chars: b(s.chars), attrs: b(s.attrs), ext: b(s.mosaic), dh: b(s.dh), px: b(s.px) });
  const f = c.font ? R.unpack(c.font) : null;
  const g = R.geometry(c.look, m, f);
  const origin = c.look === "lcd" && f && !(m.graphics && m.px) ? R.lcdWindow([0, 0], m, f.cols, f.rows) : [0, 0];
  const u = new Uint32Array(g.w * g.h);
  R.render(u, c.look, m, f, { blinkOn: c.blink, cursorOn: c.cursor, origin });
  const rgb = Buffer.alloc(g.w * g.h * 3);
  for (let i = 0; i < u.length; i++) { rgb[3 * i] = u[i] & 255; rgb[3 * i + 1] = (u[i] >>> 8) & 255; rgb[3 * i + 2] = (u[i] >>> 16) & 255; }
  return { w: g.w, h: g.h, factors: R.factors(c.look, g.w, g.h, 2, !!(m.graphics && m.px)), rgb: rgb.toString("base64") };
});
process.stdout.write(JSON.stringify(out));
"""


def text_screen(cols=80, rows=25, mode=3):
    s = Screen(cols, rows, mode)
    if (cols, rows, mode) != (80, 25, 3):
        s.set_mode(mode, cols, rows)
    for r in range(rows):
        attr = [0x07, 0x1F, 0x30, 0x4E, 0x70, 0x8F, 0x2A, 0x9E, 0x01, 0x0F, 0x87, 0x09, 0x88][r % 13]
        text = bytes((32 + (r * 7 + c) % 224) for c in range(cols))
        if r == 3:
            text = (b"\xc9" + b"\xcd" * (cols - 2) + b"\xbb")
        s.put_text(r, 0, text, bytes([attr]) * cols)
    return s


def frame_lcd(s, page, mode, blink, cursor):
    return lcd.Rasterizer(s, page, mode).frame(blink, cursor)


def frame_vga(s, page, blink, cursor, look="vga"):
    return vga.Raster(s, page, look=look).frame(blink, cursor)


# a line per codepage for the looks test: letters with 9-dot forms, line drawing at C0h-DFh, shading
LOOK_TEXT = {"cp437": "MW mw TVXYZ ÷± ╔══╦══╗ ║░▒▓█║ ┌─┬─┐ Hello, world!",
             "cp1125": "Привіт, світе! Їжак, щука, ґанок ЖМТШЩЮФ жмтшщюф ╔═╗ ┌─┐ │▓▒░│"}


class Geometry(unittest.TestCase):
    def test_lcd_modes_as_dosscreen(self):
        """The served table per LCD mode has dosscreen's geometry and the very glyphs Rasterizer draws (by
        Unicode from the palmtop's fonts where the codepage has no font of its own)."""
        s = Screen()
        for cp in ("cp437", "hp200lx-cm866", "cp1251"):
            page = Codepage(cp)
            for mode in lcd.MODES:
                t = font_table("lcd", cp, mode=mode)
                ras = lcd.Rasterizer(s, page, mode)
                self.assertEqual((t["width"], t["height"]), ras.size(), (cp, mode))
                self.assertEqual((t["rows"], t["cols"], t["cw"], t["h"]), ras.text_grid(), (cp, mode))
                self.assertEqual((t["xrep"], tuple(t["cursor"]), t["pixel"], t["lcd"]),
                                 (ras.xrep, ras.cursor_lines, [1, 1], [lcd.LCD_W, lcd.LCD_H]))
                self.assertEqual(t["width"], lcd.LCD_W)
                self.assertLessEqual(t["height"], lcd.LCD_H)
                rb = t["rb"]
                for b in range(256):
                    raw = bytes.fromhex(t["glyphs"][b])
                    rows = [[(int.from_bytes(raw[y * rb:(y + 1) * rb], "big") >> (rb * 8 - 1 - x)) & 1
                             for x in range(t["w"])] for y in range(t["h"])]
                    self.assertEqual(rows, ras.glyph(page.screen[b]), (cp, mode, b))
        self.assertEqual([font_table("lcd", "cp437", mode=m)["height"] for m in ("80x25", "64x18", "40x16")],
                         [200, 198, 192])


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class Pixels(unittest.TestCase):
    def render(self, cases):
        os.makedirs(SCRATCH, exist_ok=True)
        d = tempfile.mkdtemp(dir=SCRATCH)
        self.addCleanup(shutil.rmtree, d, True)
        path = os.path.join(d, "cases.json")
        with open(path, "w") as f:
            json.dump(cases, f)
        r = subprocess.run(["node", "--input-type=module", "-e", RUNNER, RASTER, path], capture_output=True,
                           timeout=300)
        self.assertEqual(r.returncode, 0, r.stderr.decode(errors="replace"))
        return json.loads(r.stdout)

    def check(self, items):
        """items: [(name, screen, look, cp, lcd mode, blink, cursor, dosscreen frame, factors or None)]"""
        cases = []
        for name, s, look, cp, mode, blink, cursor, _, _ in items:
            msg = ScreenStream(s).full()
            font = None
            if not s.graphics:
                font = font_table("lcd", cp, mode=mode) if look == "lcd" else \
                    font_table(look, cp, vga.text_cell_height(s.mode, s.rows, look))
            cases.append({"look": look, "msg": msg, "font": font, "blink": blink, "cursor": cursor})
        for (name, s, look, cp, mode, blink, cursor, want, fac), got in zip(items, self.render(cases)):
            self.assertEqual((got["w"], got["h"]), (len(want[0]), len(want)), name)
            rgb = base64.b64decode(got["rgb"])
            flat = bytes(c for row in want for p in row for c in p)
            if rgb != flat:
                i = next(k for k in range(len(flat)) if rgb[k] != flat[k]) // 3
                self.fail("%s: pixel (%d, %d) is %s, dosscreen %s" % (name, i % got["w"], i // got["w"],
                                                                     tuple(rgb[3 * i:3 * i + 3]), want[i // got["w"]][i % got["w"]]))
            if fac is not None:
                self.assertEqual(tuple(got["factors"]), fac, name)

    def test_lcd(self):
        items = []
        for cp in ("cp437", "cp1251"):
            page = Codepage(cp)
            for mode in lcd.MODES:
                for blink, cursor in ((True, True), (False, False)):
                    s = text_screen()
                    s.set_cursor(20, 70)            # the zoom modes' window moves to it
                    items.append(("lcd %s %s %s/%s" % (cp, mode, blink, cursor), s, "lcd", cp, mode, blink, cursor,
                                  frame_lcd(s, page, mode, blink, cursor), (2, 2)))
        # a 40-column (videotex) screen on the LCD: the rest of the 640 dots stay blank
        s = text_screen(40, 25, 1)
        items.append(("lcd 40 columns", s, "lcd", "cp437", "80x25", True, True,
                      frame_lcd(s, Codepage("cp437"), "80x25", True, True), (2, 2)))
        self.check(items)

    def test_vga(self):
        page = Codepage("cp437")
        items = []
        for blink, cursor in ((True, True), (False, False)):
            s = text_screen()
            s.set_cursor(5, 10)
            items.append(("vga 80x25 %s/%s" % (blink, cursor), s, "vga", "cp437", None, blink, cursor,
                          frame_vga(s, page, blink, cursor), (2, 3)))
        s = text_screen()
        s.blink_enabled = False                 # iCE: bit 7 a bright background
        items.append(("vga ice", s, "vga", "cp437", None, True, True, frame_vga(s, page, True, True), None))
        s = text_screen(80, 25, 7)
        s.set_cursor(2, 2)
        items.append(("vga mode 7", s, "vga", "cp437", None, False, True, frame_vga(s, page, False, True), None))
        s = text_screen(80, 50)
        items.append(("vga 50 rows", s, "vga", "cp437", None, True, True, frame_vga(s, page, True, True), None))
        # videotex: 40 columns, mosaics (contiguous and separated) and double height
        s = text_screen(40, 25, 1)
        s.enable_ext()
        for c in range(40):
            s.ext[2 * 40 + c] = 0x80 | (c % 64)
            s.ext[3 * 40 + c] = 0x80 | 0x40 | ((c * 5) % 64)
            s.dh[5 * 40 + c], s.dh[6 * 40 + c] = 1, 2
        s.set_cursor(10, 3)
        items.append(("vga videotex", s, "vga", "cp437", None, True, True, frame_vga(s, page, True, True), (2, 3)))
        # graphics: CGA mode 4 without a palette message, and Tek (512 x 390)
        s = Screen()
        s.set_mode(4, 40, 25)
        s.pixels[:] = bytes(i % 4 for i in range(len(s.pixels)))
        items.append(("vga cga", s, "vga", "cp437", None, True, True, frame_vga(s, page, True, True),
                      vga.Raster(s, page).factors()))
        s = Screen()
        s.set_mode(0x40, 80, 25, graphics=True, width_px=512, height_px=390)
        s.pixels[:] = bytes((i // 7) % 16 for i in range(len(s.pixels)))
        items.append(("tek", s, "vga", "cp437", None, True, True, frame_vga(s, page, True, True),
                      vga.Raster(s, page).factors()))
        self.check(items)

    def test_vga_nine_dot_fonts(self):
        """Codepages drawn from the open 9-dot fonts on every copy (no MS-DOS font for them): every byte (letters
        at C0h-DFh, line drawing at 80h-BFh in KOI8-U) at 16, 14 and 8 lines, 40 columns and mode 7; cp1251 too
        (an MS-DOS 8-dot font where this copy has one)."""
        items = []
        for cp in ("koi8-u", "cp1125", "cp1251"):
            page = Codepage(cp)
            for cols, rows, mode in ((80, 25, 3), (80, 28, 3), (80, 50, 3), (40, 25, 1), (80, 25, 7)):
                s = text_screen(cols, rows, mode)
                s.set_cursor(4, 6)
                items.append(("vga %s %dx%d mode %d" % (cp, cols, rows, mode), s, "vga", cp, None, True, True,
                              frame_vga(s, page, True, True), None))
        self.check(items)

    def test_pc_looks(self):
        """The three PC looks (VGA, VGA + DOS codepage, EGA), cp437 and cp1125 with Ukrainian text: every byte
        and a line of text at 25, 28, 43 and 50 rows, 40 columns, mode 7, cursor shapes in VGA lines (the EGA's
        14-line cell keeps their distance from the bottom), blink phases and the factors."""
        items = []
        for look in vga.LOOKS:
            for cp in ("cp437", "cp1125"):
                page = Codepage(cp)
                text = page.encode(LOOK_TEXT[cp])
                for cols, rows, mode in ((80, 25, 3), (80, 28, 3), (80, 43, 3), (80, 50, 3), (40, 25, 1), (80, 25, 7)):
                    for blink, cursor, shape in ((True, True, None), (False, True, (0, 15)), (True, True, (6, 7))):
                        s = text_screen(cols, rows, mode)
                        s.put_text(1, 0, text[:cols], bytes([0x1E]) * min(cols, len(text)))
                        s.set_cursor(1, 4)
                        if shape:
                            s.set_cursor_shape(*shape)
                        fac = vga.Raster(s, page, look=look).factors()
                        name = "%s %s %dx%d mode %d %s/%s %s" % (look, cp, cols, rows, mode, blink, cursor, shape)
                        items.append((name, s, look, cp, None, blink, cursor,
                                      frame_vga(s, page, blink, cursor, look), fac))
        self.check(items)


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class Fit(unittest.TestCase):
    """fitScale: whole factors in the look's shape, the closest whole pair when that is too tall, never below
    1x1 (pixel to pixel): when even 1x1 does not fit, 1x on that axis and the box scrolls."""
    def fit(self, *cases):
        js = ("const R = await import(process.argv[1]); process.stdout.write(JSON.stringify(%s.map(c => "
              "R.fitScale(...c))));" % json.dumps(cases))
        r = subprocess.run(["node", "--input-type=module", "-e", js, RASTER], capture_output=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr.decode(errors="replace"))
        return [tuple(x) for x in json.loads(r.stdout)]

    def test_fit(self):
        got = self.fit(["vga", 720, 400, 1600, 1300, False],     # the 4:3 pair 2x3 fits
                       ["vga", 720, 400, 1250, 800, False],      # 1x1, not the taller 1x2
                       ["vga", 720, 400, 1600, 1000, False],     # 2x3 too tall: 2x2, the shape kept
                       ["lcd", 640, 200, 1400, 500, False],      # square pixels
                       ["lcd", 640, 200, 1400, 300, False],
                       ["vga", 640, 200, 700, 300, False],       # CGA 1x2 too tall: 1x1
                       ["vga", 720, 400, 360, 1000, False],      # a phone: 1x1, the box scrolls sideways
                       ["lcd", 640, 192, 300, 1000, False],
                       ["vga", 720, 400, 600, 300, False],       # a short window: 1x1 both ways, scrolls
                       ["vga", 640, 200, 300, 500, False],       # too narrow for 1x but tall enough: CGA 1x2
                       ["vga", 720, 400, 2000, 300, False],      # too short for 1x: 1x1, not 2x1
                       ["lcd", 640, 200, 0, 0, False],           # a box of nothing: still 1x1
                       ["vga", 720, 400, 1, 1, True])
        self.assertEqual(got, [(2, 3), (1, 1), (2, 2), (2, 2), (1, 1), (1, 1), (1, 1), (1, 1), (1, 1), (1, 2),
                               (1, 1), (1, 1), (1, 1)])
        for sx, sy in got:
            self.assertTrue(isinstance(sx, int) and isinstance(sy, int) and sx >= 1 and sy >= 1, (sx, sy))


if __name__ == "__main__":
    unittest.main()
