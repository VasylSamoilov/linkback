# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""Tektronix 4010 / 4014 graphics (MS-DOS Kermit's Tek4010/4014 terminal type): vectors drawn into a
dosscreen Screen in graphics mode, half the 4010's resolution (1024 x 780 addressable points -> 512 x 390
pixels; the 4014's 12-bit addresses are taken and their two extra bits dropped). The GUI view shows it;
the term view says to use the GUI.

After the 4010 / 4014 user manuals as their coding is commonly documented (xterm's Tek mode follows the
same; as recalled, an assumption per detail):
- alpha mode: characters at the beam position, 74 a line and 35 lines (14 x 22 points a cell), CR LF
  BS HT VT, BEL; ESC FF clears the page and homes;
- GS enters graph mode: the first address moves (dark), each further one draws a vector; FS point plot
  (each address a dot); RS incremental plot (4014: P pen down, space pen up, then A E D F B J H I
  for the eight directions, one point a step); US (and CR in graph mode) back to alpha;
- an address is up to five bytes: Hi-Y 20h-3Fh, the 4014 extra byte and Lo-Y 60h-7Fh (two in a row:
  the first was the extra byte), Hi-X 20h-3Fh (a Hi byte after a Lo-Y), Lo-X 40h-5Fh, which ends it;
  bytes left out keep their last value; Y counts up from the bottom;
- ESC and 38h-3Bh (character size), 60h-77h (line style: solid here), ESC ETB / ESC SO / SI and the
  like are taken and ignored.
Not done: GIN mode (ESC SUB, the crosshair) and the ESC ENQ status answer, write-through and the
storage-tube defocused modes, the 4014's four character sizes (one size here), dashed lines.
"""
from .emulation import Emulator

W, H = 512, 390            # pixels: Tek points / 2
INK = 10                    # bright green on black, as the phosphor (VGA palette index)
HOME_Y = 780 - 22           # the first alpha line's baseline


class Tek(Emulator):
    name = "tek4010"
    defaults = dict(Emulator.defaults)

    def setup_screen(self):
        s = self.s
        if not s.graphics or (s.width_px, s.height_px) != (W, H):
            s.enable_ext(False)
            s.set_mode(0x40, 80, 25, graphics=True, width_px=W, height_px=H)
        s.cursor_visible = False

    def __init__(self, screen, cp, reply=None, quirks=None):
        self.s = screen
        self.setup_screen()
        super().__init__(screen, cp, reply, quirks)
        from dosscreen.vga import FontSet
        self.font = FontSet(cp, 8)

    def reset(self):
        super().reset()
        self.mode = "alpha"
        self.tx, self.ty = 0, HOME_Y       # the beam, Tek points (alpha home: the top line)
        self.hiy = self.loy = self.hix = self.lox = 0
        self.got_loy = False
        self.addr_bytes = 0
        self.first = True
        self.pen = False
        self.esc_on = False
        self.s.cursor_visible = False

    def set_codepage(self, cp):
        super().set_codepage(cp)
        from dosscreen.vga import FontSet
        self.font = FontSet(cp, 8)

    def write(self, data):
        with self.s.lock:
            for b in data:
                self.byte(b & 0x7F)
        self.s.changed("all")

    # ---- drawing
    def plot(self, x, y):
        px, py = x // 2, (779 - y) // 2
        if 0 <= px < W and 0 <= py < H:
            self.s.pixels[py * W + px] = INK

    def line(self, x0, y0, x1, y1):
        x0, y0, x1, y1 = x0 // 2, (779 - y0) // 2, x1 // 2, (779 - y1) // 2
        dx, dy = abs(x1 - x0), -abs(y1 - y0)
        sx, sy = (1 if x0 < x1 else -1), (1 if y0 < y1 else -1)
        err = dx + dy
        pix = self.s.pixels
        while True:
            if 0 <= x0 < W and 0 <= y0 < H:
                pix[y0 * W + x0] = INK
            if x0 == x1 and y0 == y1:
                return
            e2 = 2 * err
            if e2 >= dy:
                err += dy
                x0 += sx
            if e2 <= dx:
                err += dx
                y0 += sy

    def glyph(self, b):
        g = self.font.glyphs[b]
        x0, y0 = self.tx // 2, (779 - self.ty) // 2 - 8
        pix = self.s.pixels
        for r in range(8):
            row = g[r] if r < len(g) else [0] * 8
            for c in range(8):
                if row[c]:
                    x, y = x0 + c, y0 + r
                    if 0 <= x < W and 0 <= y < H:
                        pix[y * W + x] = INK

    def erase_display(self, n=2):
        self.clear()                 # the program's clear command

    def clear(self):
        self.s.pixels[:] = bytes(W * H)
        self.tx, self.ty = 0, HOME_Y
        self.mode = "alpha"

    # ---- the byte loop
    def byte(self, b):
        if self.esc_on:
            self.esc_on = False
            if b == 0x0C:
                self.clear()
            return                     # character size, line style, other ESC codes: ignored
        if b == 0x1B:
            self.esc_on = True
            return
        if b == 0x1D:
            self.mode, self.first = "graph", True
            return
        if b == 0x1C:
            self.mode = "point"
            return
        if b == 0x1E:
            self.mode, self.pen = "incr", False
            return
        if b == 0x1F:
            self.mode = "alpha"
            return
        if b == 0x07:
            self.bell()
            return
        if self.mode in ("graph", "point"):
            if b == 0x0D:
                self.mode = "alpha"
                self.tx = 0
                return
            if b >= 0x20:
                self.address(b)
            return
        if self.mode == "incr":
            self.incremental(b)
            return
        self.alpha(b)

    def alpha(self, b):
        if b == 0x0D:
            self.tx = 0
        elif b == 0x0A:
            self.ty -= 22
            if self.ty < 0:
                self.ty = HOME_Y
        elif b == 0x08:
            self.tx = max(0, self.tx - 14)
        elif b == 0x09:
            self.tx += 14
        elif b == 0x0B:
            self.ty = min(HOME_Y, self.ty + 22)
        elif b >= 0x20:
            self.glyph(b)
            self.tx += 14
            if self.tx > 1023 - 14:
                self.tx = 0
                self.ty -= 22
                if self.ty < 0:
                    self.ty = HOME_Y

    def address(self, b):
        tag = b & 0x60
        v = b & 0x1F
        if tag == 0x20:                    # Hi-Y, or Hi-X after a Lo-Y
            if self.got_loy:
                self.hix = v
            else:
                self.hiy = v
        elif tag == 0x60:                  # Lo-Y (two in a row: the first was the 4014 extra byte)
            self.loy = v
            self.got_loy = True
        elif tag == 0x40:                  # Lo-X: the address is complete
            self.lox = v
            self.got_loy = False
            x, y = self.hix << 5 | self.lox, self.hiy << 5 | self.loy
            if self.mode == "point":
                self.plot(x, y)
            elif self.first:
                self.first = False
            else:
                self.line(self.tx, self.ty, x, y)
            self.tx, self.ty = x, y

    STEPS = {"A": (1, 0), "E": (1, 1), "D": (0, 1), "F": (-1, 1), "B": (-1, 0), "J": (-1, -1), "H": (0, -1),
             "I": (1, -1)}

    def incremental(self, b):
        c = chr(b)
        if c == "P":
            self.pen = True
        elif c == " ":
            self.pen = False
        elif c in self.STEPS:
            dx, dy = self.STEPS[c]
            self.tx, self.ty = max(0, min(1023, self.tx + dx)), max(0, min(779, self.ty + dy))
            if self.pen:
                self.plot(self.tx, self.ty)
