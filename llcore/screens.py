# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""A dosscreen Screen as messages for the clients, and the glyph tables their canvas draws with.

ScreenStream marks the screen dirty from its listener (any thread, nothing else) and diff() (the core's
ticker) compares the cells with a shadow copy: changed rows go out whole, a new geometry, mode, palette
or scrollback view as a full screen. Cells are base64: one byte per character, one per attribute, and
with videotex's extras one each for the mosaic and double height. Graphics modes (LapLink 6's host in a
graphics mode, Tek) send the changed band of rows of indexed pixels and each value's colour as dosscreen.vga
draws it (gpal). The page draws all of it as dosscreen does (llcore/web/raster.js, tests/test_web_raster.py)."""
import base64
import threading

from dosscreen import lcd, vga
from llra.codepage import Codepage


def b64(data):
    return base64.b64encode(bytes(data)).decode("ascii")


class ScreenStream:
    def __init__(self, screen):
        self.s = screen
        self.dirty = True
        self.lock = threading.Lock()
        self.shadow = None
        self.ras = None
        screen.listeners.append(self._mark)

    def _mark(self, what=None):
        self.dirty = True

    def detach(self):
        try:
            self.s.listeners.remove(self._mark)
        except ValueError:
            pass

    def _cells(self):
        s = self.s
        if not s.view_offset:
            return bytes(s.chars), bytes(s.attrs)
        ch, at = bytearray(), bytearray()
        for r in range(s.rows):
            for c in range(s.cols):
                a, b = s.cell(r, c)
                ch.append(a)
                at.append(b)
        return bytes(ch), bytes(at)

    def _state(self):
        s = self.s
        with s.lock:
            chars, attrs = self._cells()
            st = {"cols": s.cols, "rows": s.rows, "mode": s.mode, "graphics": bool(s.graphics),
                  "w": s.width_px, "h": s.height_px, "cursor": list(s.cursor), "cv": bool(s.cursor_visible),
                  "shape": list(s.cursor_shape), "blink": bool(s.blink_enabled),
                  "palette": [list(p) for p in s.palette], "view": s.view_offset,
                  "scrollback": len(s.scrollback), "ext": s.ext is not None and not s.view_offset}
            px = bytes(s.pixels) if s.pixels is not None else None
            # videotex: mosaic and double-height bytes per cell (dosscreen Screen.extra), after the attributes
            if st["ext"]:
                attrs += bytes(s.ext) + bytes(s.dh)
            if st["graphics"]:
                # the colour of each pixel value as dosscreen.vga draws it (CGA palette rules, mode 13h's DAC)
                if self.ras is None:
                    self.ras = vga.Raster(s, None)
                st["gpal"] = [list(self.ras.pixel_rgb(i)) for i in range(256)]
        if st["graphics"] and st["mode"] == 0x13 and not self.s.palette_set:
            st["palette"] = [list(p) for p in vga.default_palette256()]
        return st, chars, attrs, px

    @staticmethod
    def _msg(st, chars, attrs, px):
        msg = dict(st, full=True, chars=b64(chars), attrs=b64(attrs[:len(chars)]))
        if st["ext"]:
            n = len(chars)
            msg["mosaic"], msg["dh"] = b64(attrs[n:2 * n]), b64(attrs[2 * n:])
        if px is not None:
            msg["px"] = b64(px)
        return msg

    def full(self, update=False):
        """The whole screen. update: it becomes the shadow the next diff() compares with (only for the
        stream every client gets; a new client's snapshot leaves the shadow alone)."""
        with self.lock:
            st, chars, attrs, px = self._state()
            if update:
                self.shadow = (st, chars, attrs, px)
                self.dirty = False
            else:
                # what changed between the shadow and this moment and back again would leave the new
                # client behind: the next diff sends everything once
                self.shadow, self.dirty = None, True
        return self._msg(st, chars, attrs, px)

    def diff(self):
        """The changes since the last full() / diff(), or None. A changed row: [row, chars, attrs] and, with
        the videotex extras, its mosaic and double-height bytes."""
        if not self.dirty:
            return None
        with self.lock:
            self.dirty = False
            st, chars, attrs, px = self._state()
            old = self.shadow
            self.shadow = (st, chars, attrs, px)
        if old is None:
            return self._msg(st, chars, attrs, px)
        ost, ochars, oattrs, opx = old
        geo = ("cols", "rows", "mode", "graphics", "w", "h", "blink", "palette", "view", "ext", "gpal")
        if any(st.get(k) != ost.get(k) for k in geo) or len(chars) != len(ochars) or (px is None) != (opx is None):
            return self._msg(st, chars, attrs, px)
        msg = {}
        cols, n = st["cols"], len(chars)
        rows = []
        for r in range(st["rows"]):
            a, b = r * cols, (r + 1) * cols
            parts = [(chars, ochars, 0)] + [(attrs, oattrs, k * n) for k in ((0, 1, 2) if st["ext"] else (0,))]
            if any(new[o + a:o + b] != was[o + a:o + b] for new, was, o in parts):
                rows.append([r] + [b64(new[o + a:o + b]) for new, _, o in parts])
        if rows:
            msg["rows"] = rows
        if px is not None and px != opx:
            w = st["w"]
            y0 = next(y for y in range(st["h"]) if px[y * w:(y + 1) * w] != opx[y * w:(y + 1) * w])
            y1 = next(y for y in range(st["h"] - 1, -1, -1) if px[y * w:(y + 1) * w] != opx[y * w:(y + 1) * w])
            msg["band"] = [y0, y1 + 1, b64(px[y0 * w:(y1 + 1) * w])]
        for k in ("cursor", "cv", "shape", "scrollback"):
            if st[k] != ost[k]:
                msg[k] = st[k]
        return msg or None


def screen_text(screen, cp, scrollback=False):
    """The screen (and the scrollback before it) as Unicode lines, for copying and searching."""
    lines = []
    with screen.lock:
        if scrollback:
            for chars, _ in screen.scrollback:
                lines.append("".join(cp.screen[b] for b in chars).rstrip())
        for r in range(screen.rows):
            i = r * screen.cols
            lines.append("".join(cp.screen[b] for b in screen.chars[i:i + screen.cols]).rstrip())
    return lines


_FONTS = {}


def font_table(look="vga", cp="cp437", height=16, mode="80x25"):
    """{w, h, xrep, glyphs: [hex rows]} for the canvas: 256 glyphs indexed by the screen byte. The PC looks
    (vga, vga-cp, ega: dosscreen.vga.LOOKS): the codepage's PC font as dosscreen.vga.Raster draws it in that
    look, and the cell [width at 80 columns, height]: vga and vga-cp 9 wide (FontSet with 9 dots: the 9th
    column from the 9-dot font, or the VGA's C0h-DFh repeat for an 8-dot one), ega 8 wide (in mode 7 the
    page gives its 9-dot cells the VGA's 9th column); LCD: the
    palmtop's own font for the mode (dosscreen.lcd) and the mode's geometry: cols x rows cells of cw x h,
    width x height pixels (640 x 200, 198 or 192), pixel [1, 1] (square: the panel's pixel aspect is in none
    of our notes)."""
    key = (look, cp, height, mode)
    if key in _FONTS:
        return _FONTS[key]
    page = Codepage(cp)
    geo = {}
    if look == "lcd":
        if mode not in lcd.MODES:
            raise ValueError("LCD modes: " + ", ".join(lcd.MODES))
        # what dosscreen.lcd.Rasterizer draws: each byte's character from the mode's font, or by Unicode from
        # the other palmtop fonts of that cell (as Rasterizer.glyph), and its geometry
        ras = lcd.Rasterizer(None, page, mode)
        glyphs = [ras.glyph(page.screen[b]) for b in range(256)]
        w, h, name, xrep, cursor = ras.font.w, ras.font.h, ras.font.name, ras.xrep, ras.cursor_lines
        geo = {"mode": mode, "cols": ras.vc, "rows": ras.vr, "cw": ras.cw, "width": ras.width,
               "height": ras.height, "lcd": [lcd.LCD_W, lcd.LCD_H], "pixel": [1, 1]}
    else:
        if look not in vga.LOOKS:
            raise ValueError("look: one of " + ", ".join(list(vga.LOOKS) + ["lcd"]))
        if height not in (8, 14, 16):
            raise ValueError("PC cell heights: 8, 14, 16")
        dots = vga.cell_dots(look, 3)
        fs = vga.FontSet(page, height, dots, look)
        glyphs, w, h, name, xrep, cursor = fs.glyphs, dots, height, fs.source, 1, None
        geo = {"cell": [dots, height]}
    rb = (w + 7) // 8
    out = []
    for g in glyphs:
        raw = bytearray()
        for row in (g or [])[:h]:
            v = 0
            for bit in row[:w]:
                v = (v << 1) | (1 if bit else 0)
            v <<= rb * 8 - min(len(row), w)
            raw += v.to_bytes(rb, "big")
        raw += bytes(rb * h - len(raw))
        out.append(raw.hex())
    t = dict(geo, look=look, codepage=page.name, font=name, w=w, h=h, rb=rb, xrep=xrep,
             cursor=list(cursor) if cursor else None, glyphs=out)
    if look == "lcd":
        t["colours"] = [list(c) for c in lcd.DEFAULT_COLOURS]
    _FONTS[key] = t
    return t
