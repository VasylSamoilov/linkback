# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""A remote DOS text screen inside this terminal: a frame of exactly cols x rows, each cell drawn with its
Unicode glyph (through the chosen codepage) in true colour (24-bit SGR) from the screen's palette, blinking
cells with SGR 5, the cursor as an inverse cell. Graphics modes are not drawn here (use the Tk view).
Only changed cells are redrawn."""
import shutil
import sys

from .vga import Raster


def sextant(code):
    """A videotex mosaic cell (Screen.ext) as a Unicode 2x3 sextant (Symbols for Legacy Computing,
    U+1FB00-1FB3B: the 64 patterns less empty, full and the two half blocks, which are space, U+2588,
    U+258C and U+2590). Separated mosaics look contiguous here (a limit of a character cell)."""
    bits = code & 0x3F
    if bits == 0:
        return " "
    if bits == 0x3F:
        return "█"
    if bits == 0x15:
        return "▌"
    if bits == 0x2A:
        return "▐"
    n = bits - 1
    if bits > 0x15:
        n -= 1
    if bits > 0x2A:
        n -= 1
    return chr(0x1FB00 + n)


class TermView:
    def __init__(self, screen, cp, out=None, status=None, size=None):
        self.s, self.cp = screen, cp
        self.ras = Raster(screen, cp)
        self.out = out or sys.stdout
        self.status = status or (lambda: "")
        self.size = size
        self.shown = None

    def open(self):
        self.out.write("\x1b[?1049h\x1b[?25l\x1b[2J")
        self.s.listeners.append(lambda what: self.draw())
        self.draw()

    def close(self):
        self.out.write("\x1b[0m\x1b[?25h\x1b[?1049l")
        self.out.flush()

    def draw(self):
        s = self.s
        tw, th = self.size or shutil.get_terminal_size((80, 24))
        with s.lock:
            if s.graphics:
                self.out.write(f"\x1b[H\x1b[0m(graphics mode {s.mode:02X}h {s.width_px}x{s.height_px}: "
                               f"use the GUI view)\x1b[K")
                self.out.flush()
                return
            cols, rows = s.cols, s.rows
            ox, oy = max(0, (tw - cols - 2) // 2), max(0, (th - rows - 3) // 2)
            buf = []
            full = self.shown is None or self.shown[0] != (tw, th, cols, rows)
            if full:
                buf.append("\x1b[0m\x1b[2J")
                buf.append(f"\x1b[{oy + 1};{ox + 1}H┌" + "─" * cols + "┐")
                for r in range(rows):
                    buf.append(f"\x1b[{oy + 2 + r};{ox + 1}H│\x1b[{oy + 2 + r};{ox + cols + 2}H│")
                buf.append(f"\x1b[{oy + rows + 2};{ox + 1}H└" + "─" * cols + "┘")
                old = {}
            else:
                old = self.shown[1]
            cells = {}
            for r in range(rows):
                line = []
                changed = False
                for c in range(cols):
                    ch, attr = s.cell(r, c)
                    cur = s.cursor_visible and s.cursor == (r, c) and not s.view_offset
                    mosaic, _dh = s.extra(r, c)
                    key = (ch, attr, cur, mosaic)
                    cells[(r, c)] = key
                    changed |= old.get((r, c)) != key
                    fg, bg, under = self.ras.colours(attr, True)
                    sgr = f"\x1b[0;38;2;{fg[0]};{fg[1]};{fg[2]};48;2;{bg[0]};{bg[1]};{bg[2]}"
                    if attr & 0x80 and s.blink_enabled:
                        sgr += ";5"
                    if under:
                        sgr += ";4"
                    if cur:
                        sgr += ";7"
                    line.append(sgr + "m" + (sextant(mosaic) if mosaic & 0x80 else self.cp.screen[ch]))
                if changed or full:
                    buf.append(f"\x1b[{oy + 2 + r};{ox + 2}H" + "".join(line))
            buf.append(f"\x1b[0m\x1b[{oy + rows + 3};{ox + 1}H\x1b[2m{self.status()[:tw]}\x1b[0m\x1b[K")
            self.shown = ((tw, th, cols, rows), cells)
        self.out.write("".join(buf))
        self.out.flush()
