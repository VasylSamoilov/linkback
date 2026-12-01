# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""Pixels of a remote DOS screen as a VGA adapter shows them, from real PC fonts (fonts/: MS-DOS EGA.CPI
fonts per codepage where this copy has them, KEYRUS, the open IBM VGA set open-vga-* per codepage, and the
others by Unicode).

Text: 9-dot cells with the glyphs of FontSet(cp, h, 9): a 9-dot font (open-vga-<codepage>-9x<h>, the IBM VGA's
9-dot forms) brings its own 9th column; an 8-dot font gets the VGA's: for bytes C0h-DFh the 9th column repeats
the 8th (line drawing joins), else it is background. Attribute: low nibble foreground, bits 4-6 background, bit 7 blink (or a bright background
when blinking is off). Mode 7 follows MDA rules: 70h inverse, x1h underline, bit 3 intensity, 00h/08h/80h/88h
hidden. Blinking: cursor every 8 frames, characters every 16 frames at 70 Hz (about 4.4 and 2.2 Hz).
Display shape 4:3 with integer factors per axis (Raster.factors).
"""
import os

from .lcd import FONT_DIR, LOOKALIKE, Font, glyphs_by_char, write_png
from .model import CGA4

CURSOR_HALF_PERIOD = 8 / 70
BLINK_HALF_PERIOD = 16 / 70
MONO = {"normal": (0xAA, 0xAA, 0xAA), "bright": (0xFF, 0xFF, 0xFF), "black": (0, 0, 0)}


def text_cell_height(mode, rows):
    if mode == 7:
        return 14
    return {25: 16, 28: 14, 43: 8, 50: 8}.get(rows, 16)


def default_palette256():
    """VGA mode 13h default DAC: the 16 EGA colours, 16 greys, then hue rings (approximation of the BIOS
    table's structure; exact values are what the host sends with its palette message)."""
    from .model import VGA16
    pal = list(VGA16)
    pal += [(v * 17, v * 17, v * 17) for v in range(16)]
    import colorsys
    for sat, val in ((1.0, 1.0), (0.5, 1.0), (0.3, 1.0), (1.0, 0.45), (0.5, 0.45), (0.3, 0.45),
                     (1.0, 0.25), (0.5, 0.25), (0.3, 0.25)):
        for k in range(24):
            r, g, b = colorsys.hsv_to_rgb(k / 24, sat, val)
            pal.append((int(r * 255), int(g * 255), int(b * 255)))
    return (pal + [(0, 0, 0)] * 256)[:256]


class FontSet:
    """256 glyphs for a codepage at a cell height: the codepage's own PC font if there is one (the MS-DOS
    font when this copy has it, a map's own font, else the open VGA set: open-vga-<codepage>), else each
    character from any font of that height by its Unicode value (KEYRUS first), else a look-alike, else '?'.
    Bytes the open set lists as missing (its font has no glyph for that character) take the same by-Unicode
    path; self.missing lists them.

    dots 9 (the VGA's 9-dot text cells): every glyph 9 wide. Each source's 9-dot font comes before its 8-dot
    one (open-vga-<codepage>-9x<h>, IBM's 9-dot forms, with its own 9th column); an 8-dot glyph gets the VGA's
    9th column (C0h-DFh repeat column 8, else blank), once, here. The MS-DOS fonts have only 8-dot forms (as
    MS-DOS loads them into the VGA), so where this copy has them they still win. dots 8: 8 wide, as before."""

    def __init__(self, cp, height, dots=8):
        self.height, self.dots = height, dots
        own = stem = None
        widths = (9, 8) if dots == 9 else (8,)
        for s in (f"msdos-{cp.name}", cp.name, "keyrus-866" if cp.name in ("keyrus-866",) else None,
                  f"open-vga-{cp.name}"):
            cand = next((f"{s}-{w}x{height}" for w in widths if s
                         and os.path.isfile(os.path.join(FONT_DIR, f"{s}-{w}x{height}.json"))), None)
            if cand:
                own, stem = Font(cand), s
                break
        self.missing = sorted(own.missing) if own is not None else []
        # the by-Unicode table (every 8-dot font of this height) only when some byte needs it
        by_char = glyphs_by_char(f"8x{height}", f"{stem}-8x{height}" if own else "") \
            if own is None or own.missing else {}
        q = by_char.get("?")
        self.glyphs = []
        for b in range(256):
            if own is not None and b not in own.missing:
                g = own.glyphs[b]
            else:
                ch = cp.screen[b]
                g = by_char.get(ch) or by_char.get(LOOKALIKE.get(ch, "")) or q
            if dots == 9 and len(g[0]) == 8:
                g = [list(r) + [r[7] if 0xC0 <= b <= 0xDF else 0] for r in g]
            self.glyphs.append(g)
        self.source = own.name if own else "by Unicode"


def mosaic_row(code, r, h, w=9):
    """One pixel row (w dots) of a videotex mosaic cell (2 x 3 sextants; bits as Screen.ext): the cell is
    cut into 2 columns and 3 bands (h 16: 5, 6, 5 lines); separated mosaics leave a gap at the right and
    the bottom of each sextant (a dot on 9, a line or two on a band)."""
    bands = (h * 5 // 16, h - 2 * (h * 5 // 16))
    edges = (bands[0], bands[0] + bands[1], h)
    band = 0 if r < edges[0] else (1 if r < edges[1] else 2)
    sep = bool(code & 0x40)
    half = (w + 1) // 2
    if sep:
        if r >= edges[band] - (1 if h < 12 else 2):
            return [0] * w
    out = []
    for x in range(w):
        col = 0 if x < half else 1
        on = bool(code & (1 << (band * 2 + col)))
        if sep and (x == half - 1 or x == w - 1):
            on = False
        out.append(1 if on else 0)
    return out


class Raster:
    def __init__(self, screen, cp, aspect="4:3", scale=2):
        self.s, self.cp = screen, cp
        self.aspect, self.scale = aspect, scale
        self.fonts = {}
        self.pal256 = default_palette256()

    def font(self, height):
        f = self.fonts.get(height)
        if f is None:
            f = self.fonts[height] = FontSet(self.cp, height, 9)
        return f

    # ---- geometry
    def size(self):
        s = self.s
        if s.graphics:
            return s.width_px, s.height_px
        h = text_cell_height(s.mode, s.rows)
        cw = 18 if s.cols <= 40 else 9
        return s.cols * cw, s.rows * h

    def factors(self):
        """Integer pixel factors (sx, sy) that make the picture 4:3 as on a PC monitor (or square)."""
        w, h = self.size()
        sx = self.scale
        if self.aspect == "square":
            return sx, sx
        return sx, max(1, round(sx * (w / h) * 3 / 4))

    def text_grid(self):
        """(rows, cols, cell width, cell height) of a text mode, scale 1."""
        s = self.s
        return s.rows, s.cols, 18 if s.cols <= 40 else 9, text_cell_height(s.mode, s.rows)

    def cell_key(self, row, col, blink_on=True, cursor_on=True):
        """What a cell's pixels depend on, to redraw only cells that changed."""
        s = self.s
        ch, attr = s.cell(row, col)
        is_cur = s.cursor == (row, col) and s.cursor_visible and not s.view_offset
        return (ch, attr, blink_on if attr & 0x80 else None, cursor_on if is_cur else None,
                s.cursor_shape if is_cur else None, s.extra(row, col))

    # ---- text cells
    def colours(self, attr, blink_on):
        s = self.s
        if s.mode == 7:
            low = attr & 0x77
            if low in (0x00,) and not attr & 0x08 or attr in (0x00, 0x08, 0x80, 0x88):
                return MONO["black"], MONO["black"], False
            if low == 0x70:
                return MONO["black"], MONO["normal"], False
            fg = MONO["bright"] if attr & 0x08 else MONO["normal"]
            if attr & 0x80 and s.blink_enabled and not blink_on:
                fg = MONO["black"]
            return fg, MONO["black"], (attr & 0x07) == 0x01
        fg = attr & 0x0F
        if s.blink_enabled:
            bg = (attr >> 4) & 0x07
            if attr & 0x80 and not blink_on:
                fg = bg
        else:
            bg = (attr >> 4) & 0x0F
        return s.palette[fg], s.palette[bg], False

    def cell_rgb(self, row, col, blink_on=True, cursor_on=True):
        """Rows of (r,g,b) for one text cell, scale 1."""
        s = self.s
        ch, attr = s.cell(row, col)
        h = text_cell_height(s.mode, s.rows)
        glyph = self.font(h).glyphs[ch]
        fg, bg, underline = self.colours(attr, blink_on)
        cur = cursor_on and s.cursor_visible and s.cursor == (row, col) and not s.view_offset
        a, b = s.cursor_shape
        a, b = a & 0x1F, b & 0x1F
        wide = s.cols <= 40
        mosaic, dh = s.extra(row, col)
        out = []
        for r in range(h):
            if dh:                           # double height: this half of the glyph, each row twice
                r0 = (r // 2) + (h // 2 if dh == 2 else 0)
                g = glyph[r0] if r0 < len(glyph) else [0] * 9
            else:
                g = glyph[r] if r < len(glyph) else [0] * 9
            px = list(g[:9])                 # 9 wide: FontSet(dots=9) gives the 9th column
            if mosaic & 0x80:
                px = mosaic_row(mosaic, r if not dh else (r // 2) + (h // 2 if dh == 2 else 0), h)
            if underline and r == h - 1:
                px = [1] * 9
            if cur and a <= r <= b:
                px = [1] * 9
                line = [fg] * 9
            else:
                line = [fg if p else bg for p in px]
            if wide:
                line = [c for c in line for _ in range(2)]
            out.append(line)
        return out

    # ---- graphics
    def pixel_rgb(self, idx):
        s = self.s
        if s.mode in (4, 5):
            # LapLink 6's host sends the CGA palette itself and its pixel values index it directly
            # (observed); without a palette message use the BIOS default palette 1
            return s.palette[idx & 3] if s.palette_set else s.palette[CGA4[idx & 3]]
        if s.mode in (6, 0x11, 0x0F):
            return s.palette[15] if idx else s.palette[0]
        if s.mode == 0x13:
            return self.pal256[idx] if idx >= len(s.palette) else s.palette[idx]
        return s.palette[idx & 15]

    def frame(self, blink_on=True, cursor_on=True):
        """The whole picture as rows of (r,g,b), scale 1."""
        s = self.s
        with s.lock:
            if s.graphics:
                w = s.width_px
                return [[self.pixel_rgb(s.pixels[y * w + x]) for x in range(w)] for y in range(s.height_px)]
            rows = []
            for r in range(s.rows):
                cells = [self.cell_rgb(r, c, blink_on, cursor_on) for c in range(s.cols)]
                for line in range(len(cells[0])):
                    rows.append([p for cell in cells for p in cell[line]])
            return rows


def to_png(rows, path, sx=1, sy=1):
    h, w = len(rows), len(rows[0])
    raw = bytearray()
    for row in rows:
        line = bytearray()
        for p in row:
            line += bytes(p) * sx
        for _ in range(sy):
            raw.append(0)
            raw += line
    write_png(path, w * sx, h * sy, raw)
