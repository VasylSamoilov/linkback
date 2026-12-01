# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""The palmtop's LCD, drawn from its own fonts (fonts/, converted from a palmtop ROM and KEYBEZ.FON).

The LCD is 640x200. Text modes, as the BIOS sets them:
    80x25  8x8 cells     64x18  10x11 cells    40x16  16x12 cells    40x25  8x8 drawn double width (guess)
Cursor scan lines per mode as the BIOS sets them (CRTC 0A/0B). Pixels are scaled by an integer only.

Rasterizer(screen, cp, mode, scale) draws a dosscreen Screen: bits() -> rows of 0/1 pixels at scale 1,
frame() -> rows of RGB; to_png writes bits() to a file;
dosscreen/tkview.py shows it with Tk. Fonts and the Unicode glyph lookup here are shared with dosscreen/vga.py.
"""
import json
import os
import struct
import zlib

FONT_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "fonts")
LCD_W, LCD_H = 640, 200
MODES = {               # COLSxROWS: (font cell, x repeat, cursor first..last scan line)
    "80x25": ("8x8", 1, (6, 7)),
    "64x18": ("10x11", 1, (9, 10)),
    "40x16": ("16x12", 1, (9, 11)),
    "40x25": ("8x8", 2, (6, 7)),
}
# LCD colours: an assumption (the palmtop's real LCD tint was not measured); retroterm's --lcd-colours overrides them
DEFAULT_COLOURS = ((0xB4, 0xBE, 0xA4), (0x22, 0x2A, 0x26))


def font_name(cp_name, cell):
    """The font that draws a codepage at a cell size: the palmtop's own (hp200lx-<set>: KEYBEZ, else ROM),
    a map's own font if one was extracted (<name>-<cell>.json, e.g. KEYRUS), the palmtop font of the same
    standard set (cp866 -> its cm866), else the ROM CP437 font (missing glyphs show as '?')."""
    n = cp_name.lower()
    have = lambda f: os.path.isfile(os.path.join(FONT_DIR, f + ".json"))
    sets = [n[len("hp200lx-"):]] if n.startswith("hp200lx-") else []
    std = {"cp866": "cm866", "cp862": "cm862", "cp852": "cm852"}.get(n, n)
    for cand in ([f"keybez-{s}-{cell}" for s in sets] + [f"rom-{cell}-{s}" for s in sets]
                 + [f"{n}-{cell}", f"keybez-{std}-{cell}", f"rom-{cell}-{std}"]):
        if have(cand):
            return cand
    return f"rom-{cell}-cp437"


class Font:
    def __init__(self, name):
        path = os.path.join(FONT_DIR, name + ".json")
        with open(path) as f:
            d = json.load(f)
        self.name, self.w, self.h = d["name"], d["width"], d["height"]
        # fonts that carry their own encoding (open-vga-*: fonts/openvga.py): the character of each byte, and
        # the bytes whose character the font has no glyph for or that have no character (blank glyphs)
        self.chars = d.get("chars")
        self.missing = {int(k, 16) for k in d.get("missing", {})}
        self.undefined = {int(k, 16) for k in d.get("undefined", [])}
        rb = d.get("row_bytes", (self.w + 7) // 8)
        self.glyphs = []
        for hexs in d["glyphs"]:
            raw = bytes.fromhex(hexs)
            rows = []
            for r in range(self.h):
                v = int.from_bytes(raw[r * rb:(r + 1) * rb], "big")
                rows.append([(v >> (rb * 8 - 1 - c)) & 1 for c in range(self.w)])
            self.glyphs.append(rows)


LOOKALIKE = {"і": "i", "І": "I", "ґ": "г", "Ґ": "Г", "ї": "ï", "Ї": "Ï", "ё": "ë", "Ё": "Ë"}
_CACHE = {}


def _font_map(font_file):
    """The map that goes with a font file: <prefix>-<set>-<cell>.json or rom-<cell>-<set>.json ->
    map-<prefix>-<set>.json."""
    stem = font_file[:-5]
    parts = stem.split("-")
    if parts[0] == "rom" and len(parts) == 3:
        return f"map-rom-{parts[2]}.json"
    return "map-" + "-".join(parts[:-1]) + ".json"


def glyphs_by_char(cell, first):
    """{unicode char: glyph rows} from every extracted font of this cell size. Order: `first` (the
    codepage's own font), then KEYRUS, MS-DOS, KEYBEZ, ROM, the others, and last the open VGA set
    (open-vga-*, its encoding in the font file); the first font that has a character wins."""
    key = (cell, first)
    if key in _CACHE:
        return _CACHE[key]
    files = [f for f in sorted(os.listdir(FONT_DIR)) if f.endswith(".json") and not f.startswith("map-")
             and (f.endswith(f"-{cell}.json") or f"-{cell}-" in f)]
    rank = lambda f: (0 if f[:-5] == first else 1 if f.startswith("keyrus") else
                      2 if f.startswith("msdos") else 3 if f.startswith("keybez") else
                      5 if f.startswith("open-") else 4, f)
    out = {}
    for f in sorted(files, key=rank):
        mp = os.path.join(FONT_DIR, _font_map(f))
        try:
            font = Font(f[:-5])
            if font.chars:
                # its own encoding; bytes without a glyph (missing) or without a character are left out
                m = {i: c for i, c in enumerate(font.chars) if i not in font.missing and i not in font.undefined}
            elif os.path.isfile(mp):
                with open(mp, encoding="utf-8") as fh:
                    m = json.load(fh).get("map", {})
            else:
                # a standard-codepage font (msdos-cp866-8x16: MS-DOS EGA.CPI): its map is the codec
                std = f[:-5].split("-")[1] if f.startswith("msdos-") else None
                if not std:
                    continue
                m = {i: bytes([i]).decode(std, "replace") for i in range(0x80, 0x100)}
        except (OSError, ValueError, KeyError, LookupError):
            continue
        for k, v in (m.items() if isinstance(m, dict) else enumerate(m)):
            i = int(k, 0) if isinstance(k, str) else int(k)
            if 0 < i < 256 and isinstance(v, str) and v and v not in out and i < len(font.glyphs):
                out[v[0]] = font.glyphs[i]
        for i in range(0x20, 0x7F):      # ASCII is ASCII in every one of them
            out.setdefault(chr(i), font.glyphs[i])
    out.setdefault(" ", [[0] * 8 for _ in range(8)])
    _CACHE[key] = out
    return out


def _lum(rgb):
    return rgb[0] * 299 + rgb[1] * 587 + rgb[2] * 114


def _light(rgb):
    """A colour the LCD takes as light: luminance above dark grey's (55h). Of the CGA 16 dark are
    black, blue, red, magenta and dark grey; green, cyan, brown, light grey and the bright ones are
    light, so black on cyan, green or brown (the usual DOS selection bars) stays inverse."""
    return _lum(rgb) > 90 * 1000


class Rasterizer:
    """A dosscreen Screen (text mode) as the LCD shows it. The LCD is monochrome: a cell is drawn inverse
    when its background is light and its foreground dark (an assumption, see _ink: how the palmtop's LCD
    shows attributes was not measured), blinking cells blink, other colours are dropped.

    It has the same drawing interface as dosscreen.vga.Raster (text_grid, cell_key, cell_rgb, factors,
    frame), so dosscreen.tkview.ScreenWindow can show either."""

    def __init__(self, screen, cp, mode="80x25", scale=1, font=None, colours=DEFAULT_COLOURS):
        if mode not in MODES:
            raise ValueError(f"screen {mode}: the palmtop has {', '.join(MODES)}")
        cell, self.xrep, self.cursor_lines = MODES[mode]
        self.s, self.cp, self.scale = screen, cp, scale
        self.colours = colours
        self.font = Font(font or font_name(cp.name, cell))
        self.cw, self.ch = self.font.w * self.xrep, self.font.h
        self.vc, self.vr = (int(v) for v in mode.split("x"))       # visible cells (a window in zoom modes)
        self.width, self.height = self.vc * self.cw, self.vr * self.ch
        self.by_char = glyphs_by_char(cell, self.font.name)
        self.vx = self.vy = 0

    def window(self):
        """The visible part in the palmtop's zoom modes (64x18, 40x16): the BIOS keeps the 80x25 buffer and
        the LCD shows a vc x vr window that follows the cursor. Returns (left, top)."""
        s = self.s
        if self.vc >= s.cols and self.vr >= s.rows:
            return 0, 0
        y, x = s.cursor
        vx, vy = self.vx, self.vy
        if x < vx:
            vx = x
        elif x >= vx + self.vc:
            vx = x - self.vc + 1
        if y < vy:
            vy = y
        elif y >= vy + self.vr:
            vy = y - self.vr + 1
        self.vx = max(0, min(vx, s.cols - self.vc))
        self.vy = max(0, min(vy, s.rows - self.vr))
        return self.vx, self.vy

    # ---- the drawing interface shared with vga.Raster
    def text_grid(self):
        """(rows, cols, cell width, cell height) of what is shown, scale 1."""
        return min(self.vr, self.s.rows), min(self.vc, self.s.cols), self.cw, self.ch

    def size(self):
        return self.width, self.height

    def factors(self):
        return self.scale, self.scale

    def _cell(self, row, col):
        ox, oy = self.window()
        r, c = row + oy, col + ox
        ch, attr = self.s.cell(r, c)
        cur = self.s.cursor_visible and self.s.cursor == (r, c) and not getattr(self.s, "view_offset", 0)
        return ch, attr, cur

    def _ink(self, attr, blink_on):
        # How the palmtop maps CGA colours to its 1-bit LCD is not known here. ASSUMPTION: foreground and background each become dark or light by
        # luminance (_light), and a cell is inverse only when its background is light and its foreground
        # dark (black on cyan, a selection bar). Light on dark, dark on dark and light on light draw
        # normally: a colour bar of spaces (light grey text) is blank, light text on it stays readable,
        # instead of the solid black block the earlier "background brighter than text" rule made.
        pal = self.s.palette
        fg, bg = attr & 0x0F, (attr >> 4) & (0x07 if self.s.blink_enabled else 0x0F)
        inverse = _light(pal[bg]) and not _light(pal[fg])
        hidden = fg == bg or (attr & 0x80 and self.s.blink_enabled and not blink_on)
        return inverse, hidden

    def cell_key(self, row, col, blink_on=True, cursor_on=True):
        ch, attr, cur = self._cell(row, col)
        return ch, self._ink(attr, blink_on), cur and cursor_on

    def cell_bits(self, row, col, blink_on=True, cursor_on=True):
        ch, attr, cur = self._cell(row, col)
        inverse, hidden = self._ink(attr, blink_on)
        rows = self.cell_pixels(" " if hidden else self.cp.screen[ch], cur and cursor_on)
        return [[p ^ 1 for p in r] for r in rows] if inverse else rows

    def cell_rgb(self, row, col, blink_on=True, cursor_on=True):
        bg, fg = self.colours
        return [[fg if p else bg for p in r] for r in self.cell_bits(row, col, blink_on, cursor_on)]

    def glyph(self, ch):
        """The pixels for a character: from the codepage's own font first, then any other extracted font of
        this cell size (KEYRUS, KEYBEZ, ROM) by Unicode; letters none has borrow a look-alike, as KEYBEZ
        itself does (Cyrillic і -> i, Ґ -> Г); else '?'."""
        g = self.by_char.get(ch)
        if g is None:
            g = self.by_char.get(LOOKALIKE.get(ch, ""), self.by_char.get("?"))
        return g

    def cell_pixels(self, ch, cursor=False):
        rows = self.glyph(ch)
        out = []
        a, b = self.cursor_lines
        for r, row in enumerate(rows):
            px = [p for p in row for _ in range(self.xrep)]
            if cursor and a <= r <= b:
                px = [1] * len(px)
            out.append(px)
        return out

    def bits(self, blink_on=True, cursor_on=True):
        """The LCD as rows of 0/1 (640x200 at most), scale 1."""
        img = [[0] * LCD_W for _ in range(LCD_H)]
        with self.s.lock:
            rows, cols, _, _ = self.text_grid()
            for y in range(rows):
                for x in range(cols):
                    for r, row in enumerate(self.cell_bits(y, x, blink_on, cursor_on)):
                        yy = y * self.ch + r
                        if yy < LCD_H:
                            img[yy][x * self.cw:x * self.cw + len(row)] = row
        return [r[:LCD_W] for r in img][:self.height]

    def frame(self, blink_on=True, cursor_on=True):
        """The picture as rows of (r,g,b), scale 1 (as vga.Raster.frame)."""
        bg, fg = self.colours
        return [[fg if p else bg for p in row[:self.width]] for row in self.bits(blink_on, cursor_on)]


def scaled(frame, s):
    return [[p for p in row for _ in range(s)] for row in frame for _ in range(s)]


def write_png(path, w, h, raw):
    """An 8-bit RGB PNG; raw = h scanlines, each a filter byte 0 and w RGB triples."""
    def chunk(t, d):
        c = struct.pack(">I", len(d)) + t + d
        return c + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) \
        + chunk(b"IDAT", zlib.compress(bytes(raw), 6)) + chunk(b"IEND", b"")
    with open(path, "wb") as f:
        f.write(png)


def to_png(frame, path, scale=1, colours=DEFAULT_COLOURS):
    rows = scaled(frame, scale)
    h, w = len(rows), len(rows[0])
    bg, fg = colours
    raw = bytearray()
    for row in rows:
        raw.append(0)
        for p in row:
            raw += bytes(fg if p else bg)
    write_png(path, w, h, raw)
