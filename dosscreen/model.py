# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""The remote PC's screen as its video memory holds it: text cells (character byte + attribute byte) or
an indexed-colour framebuffer, the cursor and its shape, the palette. Screen implements the ScreenSink
interface the protocol clients call; renderers read it and are told about changes through listeners.

BIOS video modes and their VGA geometry (what a VGA adapter shows):
  text  0/1 40x25  9x16 cells, doubled width -> 720x400     2/3 80x25 9x16 -> 720x400
        7   80x25  9x14 mono (MDA-style attributes) -> 720x350
        other row counts on a colour adapter: 28 rows 9x14, 43 or 50 rows 9x8 (400 lines; 43 rows: 350)
  graphics 4/5 320x200 4 colours, 6 640x200 2, 0Dh 320x200 16, 0Eh 640x200 16, 0Fh 640x350 mono,
        10h 640x350 16, 11h 640x480 2, 12h 640x480 16, 13h 320x200 256
"""
import collections
import threading

GRAPHICS = {4: (320, 200, 2), 5: (320, 200, 2), 6: (640, 200, 1), 0x0D: (320, 200, 4), 0x0E: (640, 200, 4),
            0x0F: (640, 350, 1), 0x10: (640, 350, 4), 0x11: (640, 480, 1), 0x12: (640, 480, 4),
            0x13: (320, 200, 8)}
# EGA/VGA default 16 colours (what the BIOS loads; brown is AA5500)
VGA16 = [(0x00, 0x00, 0x00), (0x00, 0x00, 0xAA), (0x00, 0xAA, 0x00), (0x00, 0xAA, 0xAA),
         (0xAA, 0x00, 0x00), (0xAA, 0x00, 0xAA), (0xAA, 0x55, 0x00), (0xAA, 0xAA, 0xAA),
         (0x55, 0x55, 0x55), (0x55, 0x55, 0xFF), (0x55, 0xFF, 0x55), (0x55, 0xFF, 0xFF),
         (0xFF, 0x55, 0x55), (0xFF, 0x55, 0xFF), (0xFF, 0xFF, 0x55), (0xFF, 0xFF, 0xFF)]
CGA4 = [0, 3, 5, 7]           # mode 4 default palette 1 (black, cyan, magenta, white) as VGA16 indexes


class Screen:
    def __init__(self, cols=80, rows=25, mode=3):
        self.lock = threading.RLock()
        self.listeners = []
        self.palette = list(VGA16)
        self.palette_set = False
        self.blink_enabled = True             # attribute bit 7 = blink (the BIOS default), not bright background
        self.cursor = (0, 0)
        self.cursor_visible = True
        self.cursor_shape = (14, 15)
        self.scrollback = collections.deque(maxlen=0)
        self.view_offset = 0
        # Optional per-cell extras for videotex (retroterm.videotex), None unless enable_ext(): ext = a
        # mosaic cell (bit 7 set; bits 0-5 the sextants, top-left = bit 0 .. bottom-right = bit 5; bit 6
        # separated), dh = double height (1 the top half of the character, 2 its bottom half)
        self.ext = self.dh = None
        self.set_mode(mode, cols, rows, False)

    # ---- ScreenSink
    def set_mode(self, mode, cols, rows, graphics=False, width_px=None, height_px=None):
        with self.lock:
            self.mode, self.cols, self.rows = mode, cols, rows
            self.graphics = graphics or mode in GRAPHICS
            self.chars = bytearray(b" " * (cols * rows))
            self.attrs = bytearray([0x07] * (cols * rows))
            if self.ext is not None:
                self.ext, self.dh = bytearray(cols * rows), bytearray(cols * rows)
            if self.graphics:
                w, h, _bpp = GRAPHICS.get(mode, (width_px or 640, height_px or 480, 4))
                self.width_px, self.height_px = width_px or w, height_px or h
                self.pixels = bytearray(self.width_px * self.height_px)
            else:
                self.width_px = self.height_px = None
                self.pixels = None
            self.cursor_shape = (11, 12) if mode == 7 else (14, 15)
        self._changed("mode")

    def enable_ext(self, on=True):
        """The videotex extras (mosaic cells, double height) on or off."""
        with self.lock:
            n = self.cols * self.rows
            self.ext, self.dh = (bytearray(n), bytearray(n)) if on else (None, None)
        self._changed("all")

    def put_text(self, row, col, chars, attrs):
        with self.lock:
            if not (0 <= row < self.rows):
                return
            n = min(len(chars), len(attrs), self.cols - col)
            i = row * self.cols + col
            self.chars[i:i + n] = chars[:n]
            self.attrs[i:i + n] = attrs[:n]
        self._changed(("row", row))

    def put_pixels(self, x, y, w, h, data, bpp):
        """Indexed pixels, row by row; bpp 1/2/4/8 packed MSB first per byte (as the client decoded it)."""
        with self.lock:
            if self.pixels is None:
                return
            per = 8 // bpp
            stride = (w + per - 1) // per
            mask = (1 << bpp) - 1
            for r in range(h):
                yy = y + r
                if yy >= self.height_px:
                    break
                row = data[r * stride:(r + 1) * stride]
                base = yy * self.width_px
                for c in range(w):
                    xx = x + c
                    if xx >= self.width_px:
                        break
                    b = row[c // per] if c // per < len(row) else 0
                    self.pixels[base + xx] = (b >> (8 - bpp * (c % per + 1))) & mask
        self._changed(("rect", x, y, w, h))

    def set_cursor(self, row, col, visible=True):
        with self.lock:
            self.cursor, self.cursor_visible = (row, col), visible
        self._changed("cursor")

    def set_cursor_shape(self, start_line, end_line):
        with self.lock:
            self.cursor_shape = (start_line, end_line)
            self.cursor_visible = not (start_line & 0x20)     # CRTC bit 5: cursor off
        self._changed("cursor")

    def set_palette(self, entries):
        with self.lock:
            self.palette_set = True
            for i, rgb in enumerate(entries[:len(self.palette)]):
                self.palette[i] = tuple(rgb)
        self._changed("palette")

    def scroll(self, top, bottom, lines, fill=None, keep=False, notify=True):
        """Scroll rows top..bottom up (lines > 0) or down. New rows are blank; with `fill` their attribute
        is set to it (without, the old attributes stay, as the ScreenSink clients expect). With `keep`, rows
        scrolled off the top of the screen go to the scrollback."""
        with self.lock:
            c = self.cols
            if keep and lines > 0 and top == 0 and self.scrollback.maxlen:
                for r in range(min(lines, bottom + 1)):
                    self.scrollback.append((bytes(self.chars[r * c:(r + 1) * c]),
                                            bytes(self.attrs[r * c:(r + 1) * c])))
            extras = [a for a in (self.ext, self.dh) if a is not None]
            if lines > 0:
                for r in range(top, bottom + 1):
                    src = r + lines
                    if src <= bottom:
                        self.chars[r * c:(r + 1) * c] = self.chars[src * c:(src + 1) * c]
                        self.attrs[r * c:(r + 1) * c] = self.attrs[src * c:(src + 1) * c]
                        for a in extras:
                            a[r * c:(r + 1) * c] = a[src * c:(src + 1) * c]
                    else:
                        self.chars[r * c:(r + 1) * c] = b" " * c
                        for a in extras:
                            a[r * c:(r + 1) * c] = bytes(c)
                        if fill is not None:
                            self.attrs[r * c:(r + 1) * c] = bytes([fill]) * c
            elif lines < 0:
                for r in range(bottom, top - 1, -1):
                    src = r + lines
                    if src >= top:
                        self.chars[r * c:(r + 1) * c] = self.chars[src * c:(src + 1) * c]
                        self.attrs[r * c:(r + 1) * c] = self.attrs[src * c:(src + 1) * c]
                        for a in extras:
                            a[r * c:(r + 1) * c] = a[src * c:(src + 1) * c]
                    else:
                        self.chars[r * c:(r + 1) * c] = b" " * c
                        for a in extras:
                            a[r * c:(r + 1) * c] = bytes(c)
                        if fill is not None:
                            self.attrs[r * c:(r + 1) * c] = bytes([fill]) * c
        if notify:
            self._changed("all")

    # ---- scrollback (a terminal's history; ScreenSink clients leave it empty)
    def set_scrollback(self, lines):
        with self.lock:
            self.scrollback = collections.deque(self.scrollback, maxlen=lines)

    def set_view_offset(self, n):
        """Show the screen n rows back into the scrollback (0 = the live screen)."""
        with self.lock:
            self.view_offset = max(0, min(n, len(self.scrollback)))
        self._changed("all")

    def changed(self, what="all"):
        """For a writer that changed cells directly (under the lock): tell the renderers once."""
        self._changed(what)

    # ---- reading
    def cell(self, row, col):
        if self.view_offset:
            k = len(self.scrollback) - self.view_offset + row
            if k < len(self.scrollback):
                chars, attrs = self.scrollback[k]
                return (chars[col], attrs[col]) if col < len(chars) else (0x20, 0x07)
            row = k - len(self.scrollback)
        i = row * self.cols + col
        return self.chars[i], self.attrs[i]

    def extra(self, row, col):
        """(mosaic, double height) of a cell; (0, 0) without the videotex extras or in the scrollback."""
        if self.ext is None or self.view_offset:
            return 0, 0
        i = row * self.cols + col
        return self.ext[i], self.dh[i]

    def row_bytes(self, row):
        """The character bytes of a row as shown (scrollback included)."""
        return bytes(self.cell(row, c)[0] for c in range(self.cols))

    def _changed(self, what):
        for f in list(self.listeners):
            f(what)
