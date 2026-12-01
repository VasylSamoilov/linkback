# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""Videotex: Viewdata / Prestel (HyperTerminal's "Viewdata", Procomm's Prestel) and Minitel / Teletel
(HyperTerminal's "Minitel", Procomm's Minitel): 40-column screens with block mosaics, drawn into a
dosscreen Screen with its videotex extras (Screen.enable_ext: a mosaic pattern and a double-height half
per cell; the VGA view draws mosaics as pixels, contiguous or separated, the term view as Unicode
sextants). The colours are the eight full videotex colours (the screen's palette is set to them).

Viewdata / Prestel, 40x24, after the Prestel terminal specification as the teletext level 1 display
rules carry it (ETS 300 706, "Enhanced Teletext specification", level 1 serial attributes; the Viewdata
cursor controls as BT's Prestel documentation lists them; as recalled, an assumption per detail):
- bytes are 7 bits; BS, HT, LF, VT move the cursor and wrap around the screen (no scrolling), CR, FF
  clears and homes, RS homes, DC1 / DC4 cursor on / off; ESC and 40h-5Fh is the serial attribute
  00h-1Fh, which takes a cell (shown as a space, or the held mosaic);
- attributes: alpha colours 01h-07h, mosaic colours 11h-17h, flash 08h / steady 09h, normal 0Ch /
  double height 0Dh, conceal 18h, contiguous 19h / separated 1Ah, black background 1Ch, new
  background 1Dh, hold 1Eh / release 1Fh mosaics; "set-at" and "set-after" as teletext defines them;
  each row starts white alpha, black background, steady, normal height, contiguous, released;
- the alpha set is the UK teletext G0 (23h £, 5Bh ←, 5Ch ½, 5Dh →, 5Eh ↑, 5Fh #, 60h ―, 7Bh ¼,
  7Ch ‖, 7Dh ¾, 7Eh ÷, 7Fh a block); in mosaic mode 20h-3Fh and 60h-7Fh are mosaics (bits b1..b5 and
  b7 = the six sextants), 40h-5Fh still alpha ("blast through");
- a row with double height draws its characters over the next row too (that row's own content is
  hidden). The page is kept as received codes and each changed row is rendered again, as a teletext
  decoder does, so an attribute written into a row changes what follows it.
Not done: boxes (0Ah/0Bh: shown as the page), the reveal key for concealed text (quirk reveal), the
ENQ identity answer, telesoftware, the dynamically redefinable characters (DRCS).

Minitel / Teletel, 40x25 (row 0 the status row, rows 1-24 the page), after the Videotex CEPT profile 2
as France Telecom's STUM 1B describes the Minitel 1B (as recalled; an assumption per detail):
- US row col (40h + row, 40h + col) addresses the cursor, RS homes to row 1, FF clears, CAN clears to the
  end of the row, BS HT LF VT move (LF at the bottom scrolls in roll mode: quirk minitel_scroll,
  default off = page mode, wrap to the top), SO / SI select the G1 mosaics / G0 alpha, SS2 a G2
  character (£ $ # arrows ° ± ÷ fractions Œ œ ß and the accents grave acute circumflex diaeresis
  cedilla combined with the next letter), REP repeats the last character (count - 40h), DC1 / DC4
  cursor on / off;
- ESC 40h-47h foreground, 50h-57h background, 48h flash, 49h steady, 4Ch normal size, 4Dh double
  height, 4Eh double width (drawn as normal width), 4Fh double size, 58h conceal, 5Fh reveal, 5Ch / 5Dh
  normal / inverse, 59h / 5Ah contiguous / separated mosaics (underline in alpha: not drawn); ESC 39h,
  3Ah, 3Bh (PRO1-3) take one, two, three bytes and are dropped; ESC [ with the CSI cursor moves and
  erases A B C D H J K, L M P @;
- attributes go with each character (the Minitel's alpha background is serial, taken here as with the
  character: a limit).
Not done: the PRO answers (ENQROM identity, status), the keyboard and modem routing commands, the
"mode mixte" switch to an ANSI 80-column terminal, DRCS.
"""
import unicodedata

from .emulation import Emulator

# videotex colour order: black red green yellow blue magenta cyan white
PALETTE = [(0, 0, 0), (255, 0, 0), (0, 255, 0), (255, 255, 0), (0, 0, 255), (255, 0, 255), (0, 255, 255),
           (255, 255, 255)] * 2
UK_G0 = {0x23: "£", 0x5B: "←", 0x5C: "½", 0x5D: "→", 0x5E: "↑", 0x5F: "#", 0x60: "―", 0x7B: "¼", 0x7C: "‖",
         0x7D: "¾", 0x7E: "÷", 0x7F: "■"}
MINITEL_G2 = {0x21: "¡", 0x22: "¢", 0x23: "£", 0x24: "$", 0x25: "¥", 0x26: "#", 0x27: "§", 0x2C: "←",
              0x2D: "↑", 0x2E: "→", 0x2F: "↓", 0x30: "°", 0x31: "±", 0x38: "÷", 0x3C: "¼", 0x3D: "½",
              0x3E: "¾", 0x6A: "Œ", 0x7A: "œ", 0x7B: "ß"}
MINITEL_ACCENT = {0x41: "̀", 0x42: "́", 0x43: "̂", 0x48: "̈", 0x4B: "̧"}


def sextants(code):
    """A mosaic character code -> its six sextant bits (b1..b5 and b7, teletext and Minitel alike)."""
    return (code & 0x1F) | ((code & 0x40) >> 1)


class Videotex(Emulator):
    name = "videotex"
    COLS, ROWS = 40, 24
    defaults = dict(Emulator.defaults, wrap="immediate", bce=False, reveal=False)
    palette = PALETTE

    def setup_screen(self):
        """Called by Terminal.set_emulation (and make): the 40-column geometry, the extras, the palette."""
        s = self.s
        if (s.cols, s.rows) != (self.COLS, self.ROWS) or s.ext is None:
            s.set_mode(1, self.COLS, self.ROWS)
            s.enable_ext(True)
        s.set_palette(self.palette)
        s.blink_enabled = True

    def __init__(self, screen, cp, reply=None, quirks=None):
        self.s = screen
        self.setup_screen()
        super().__init__(screen, cp, reply, quirks)

    def attr_of(self, fg, bg, flash):
        return (bg & 7) << 4 | (fg & 7) | (0x80 if flash else 0)


class Prestel(Videotex):
    """Viewdata / Prestel (see the module text)."""
    name = "prestel"
    KEYS = {"enter": "_", "up": "\x0b", "down": "\x0a", "left": "\x08", "right": "\x09", "bs": "\x08",
            "esc": "\x1b", "tab": "\x09"}

    def keymap(self, name):
        return self.KEYS.get(name)

    def reset(self):
        super().reset()
        self.page = [bytearray(b" " * self.COLS) for _ in range(self.ROWS)]
        self.dirty = set(range(self.ROWS))
        self.esc_on = False

    def write(self, data):
        with self.s.lock:
            for b in data:
                self.byte(b & 0x7F)
            self.render()
            self.s.cursor = (self.y, self.x)
        self.s.changed("all")

    def byte(self, b):
        if self.esc_on:
            self.esc_on = False
            if 0x40 <= b <= 0x5F:
                self.store(b - 0x40)
            return
        if b == 0x1B:
            self.esc_on = True
        elif b == 0x08:
            self.x -= 1
            if self.x < 0:
                self.x = self.COLS - 1
                self.y = (self.y - 1) % self.ROWS
        elif b == 0x09:
            self.advance()
        elif b == 0x0A:
            self.y = (self.y + 1) % self.ROWS
        elif b == 0x0B:
            self.y = (self.y - 1) % self.ROWS
        elif b == 0x0C:
            for r in range(self.ROWS):
                self.page[r][:] = b" " * self.COLS
            self.dirty = set(range(self.ROWS))
            self.x = self.y = 0
        elif b == 0x0D:
            self.x = 0
        elif b == 0x1E:
            self.x = self.y = 0
        elif b == 0x11:
            self.s.cursor_visible = True
        elif b == 0x14:
            self.s.cursor_visible = False
        elif b == 0x07:
            self.bell()
        elif b >= 0x20:
            self.store(b)
        # other controls (NUL, ENQ ...): nothing

    def erase_display(self, n=2):
        """The program's clear command: the received page goes too (else the next byte redraws it)."""
        for r in range(self.ROWS):
            self.page[r][:] = b" " * self.COLS
        self.dirty = set(range(self.ROWS))
        self.render()

    def store(self, code):
        self.page[self.y][self.x] = code
        self.dirty.add(self.y)
        self.advance()

    def advance(self):
        self.x += 1
        if self.x >= self.COLS:
            self.x = 0
            self.y = (self.y + 1) % self.ROWS

    # ---- rendering a row as a teletext level 1 decoder does
    def render(self):
        """The whole page, row by row (960 cells: cheap); a double-height row also draws the next."""
        if not self.dirty:
            return
        self.dirty = set()
        skip = False
        for r in range(self.ROWS):
            if skip:
                skip = False
                continue
            skip = self.render_row(r)

    def render_row(self, r):
        s = self.s
        fg, bg, flash, mosaic, sep, hold, conceal, double = 7, 0, False, False, False, False, False, False
        held = (0x20, False)
        cells = []
        for c in range(self.COLS):
            code = self.page[r][c]
            if code < 0x20:
                # set-at attributes act on this cell, set-after ones from the next
                if code == 0x09:
                    flash = False
                elif code == 0x0C:
                    if double:
                        held = (0x20, False)
                    double = False
                elif code == 0x18:
                    conceal = True
                elif code == 0x19:
                    sep = False
                elif code == 0x1A:
                    sep = True
                elif code == 0x1C:
                    bg = 0
                elif code == 0x1D:
                    bg = fg
                elif code == 0x1E:
                    hold = True
                shown = held if hold and mosaic else (0x20, False)
                cells.append((shown[0], fg, bg, flash, mosaic and hold, shown[1], conceal, double))
                if 0x01 <= code <= 0x07:
                    fg, mosaic, conceal = code, False, False
                    held = (0x20, False)
                elif 0x11 <= code <= 0x17:
                    fg, mosaic, conceal = code - 0x10, True, False
                elif code == 0x08:
                    flash = True
                elif code == 0x0D:
                    if not double:
                        held = (0x20, False)
                    double = True
                elif code == 0x1F:
                    hold = False
                continue
            is_mosaic = mosaic and not (0x40 <= code <= 0x5F)
            if is_mosaic:
                held = (code, sep)
            cells.append((code, fg, bg, flash, is_mosaic, sep, conceal, double))
        has_double = any(cell[7] for cell in cells)
        for c, (code, fg_, bg_, fl, is_m, sp, conc, dbl) in enumerate(cells):
            i = r * self.COLS + c
            hide = conc and not self.q["reveal"]
            if is_m and not hide:
                s.chars[i] = 0x20
                s.ext[i] = 0x80 | sextants(code) | (0x40 if sp else 0)
            else:
                s.ext[i] = 0
                s.chars[i] = 0x20 if hide else self.alpha(code)
            s.attrs[i] = self.attr_of(fg_, bg_, fl)
            s.dh[i] = 1 if dbl else 0
            if has_double and r + 1 < self.ROWS:
                j = i + self.COLS
                s.chars[j], s.attrs[j], s.ext[j] = s.chars[i], s.attrs[i], s.ext[i]
                s.dh[j] = 2 if dbl else 0
                if not dbl:            # the row below a double-height row is blank under normal cells
                    s.chars[j], s.ext[j] = 0x20, 0
                    s.attrs[j] = self.attr_of(fg_, bg_, False)
        return has_double and r + 1 < self.ROWS

    def alpha(self, code):
        ch = UK_G0.get(code)
        return self.glyph_byte(ch) if ch else code


class Minitel(Videotex):
    """Minitel / Teletel (see the module text)."""
    name = "minitel"
    ROWS = 25
    defaults = dict(Videotex.defaults, minitel_scroll=False)
    # Minitel keys: the function keys are SEP (13h) + a letter (STUM 1B "touches de fonction"); our PC
    # keys for them are our choice
    KEYS = {"enter": "\x13A", "pgup": "\x13B", "f4": "\x13C", "f1": "\x13D", "f3": "\x13E", "f2": "\x13F",
            "bs": "\x13G", "pgdn": "\x13H", "f10": "\x13I", "up": "\x1b[A", "down": "\x1b[B",
            "right": "\x1b[C", "left": "\x1b[D", "esc": "\x1b", "tab": "\x09"}

    def keymap(self, name):
        return self.KEYS.get(name)

    def reset(self):
        super().reset()
        self.top, self.bottom = 1, self.ROWS - 1
        self.y, self.x = 1, 0
        self.fg, self.bg, self.flash, self.g1, self.sep, self.dbl, self.inverse = 7, 0, False, False, False, 0, False
        self.conceal = False
        self.last = 0x20
        self.mstate = None
        self.margs = []

    def write(self, data):
        with self.s.lock:
            for b in data:
                self.byte(b & 0x7F)
            self.s.cursor = (self.y, self.x)
        self.s.changed("all")

    def byte(self, b):
        st = self.mstate
        if st is not None:
            return st(b)
        if b == 0x1B:
            self.mstate = self.m_esc
        elif b == 0x1F:
            self.margs, self.mstate = [], self.m_us
        elif b == 0x19:
            self.margs, self.mstate = [], self.m_ss2
        elif b == 0x12:
            self.mstate = self.m_rep
        elif b == 0x13:
            self.mstate = self.m_skip1
        elif b == 0x0E:
            self.g1 = True
        elif b == 0x0F:
            self.g1, self.sep = False, False
        elif b == 0x08:
            self.x -= 1
            if self.x < 0:
                self.x, self.y = self.COLS - 1, max(1, self.y - 1)
        elif b == 0x09:
            self.right()
        elif b == 0x0A:
            self.down()
        elif b == 0x0B:
            if self.y > 1:
                self.y -= 1
        elif b == 0x0C:
            self.fill(self.COLS, self.COLS * self.ROWS, 0x07)
            self.s.ext[self.COLS:] = bytes(self.COLS * (self.ROWS - 1))
            self.s.dh[self.COLS:] = bytes(self.COLS * (self.ROWS - 1))
            self.y, self.x = 1, 0
            self.attrs_reset()
        elif b == 0x0D:
            self.x = 0
        elif b == 0x1E:
            self.y, self.x = 1, 0
            self.attrs_reset()
        elif b == 0x18:
            i = self.y * self.COLS
            self.fill(i + self.x, i + self.COLS, self.attr_of(7, 0, False))
            self.s.ext[i + self.x:i + self.COLS] = bytes(self.COLS - self.x)
        elif b == 0x11:
            self.s.cursor_visible = True
        elif b == 0x14:
            self.s.cursor_visible = False
        elif b == 0x07:
            self.bell()
        elif b >= 0x20:
            self.char(b)

    def erase_display(self, n=2):
        super().erase_display(n)
        n_cells = self.COLS * self.ROWS
        self.s.ext[:] = bytes(n_cells)
        self.s.dh[:] = bytes(n_cells)

    def attrs_reset(self):
        self.fg, self.bg, self.flash, self.g1, self.sep, self.dbl, self.inverse = 7, 0, False, False, False, 0, False
        self.conceal = False

    def right(self):
        self.x += 1
        if self.x >= self.COLS:
            self.x = 0
            self.down()

    def down(self):
        if self.y == 0:
            return
        if self.y < self.ROWS - 1:
            self.y += 1
        elif self.q["minitel_scroll"]:
            self.s.scroll(1, self.ROWS - 1, 1, fill=0x07, notify=False)
        else:
            self.y = 1

    def char(self, b, glyph=None):
        s = self.s
        i = self.y * self.COLS + self.x
        fg, bg = (self.bg, self.fg) if self.inverse else (self.fg, self.bg)
        if self.g1 and b != 0x5F and not (0x40 <= b <= 0x5E):
            s.chars[i], s.ext[i] = 0x20, 0x80 | sextants(b) | (0x40 if self.sep else 0)
        elif self.g1 and b == 0x5F:
            s.chars[i], s.ext[i] = 0x20, 0x80 | 0x3F | (0x40 if self.sep else 0)
        else:
            s.ext[i] = 0
            s.chars[i] = 0x20 if self.conceal and not self.q["reveal"] else (
                self.glyph_byte(glyph) if glyph else b)
        s.attrs[i] = self.attr_of(fg, bg, self.flash)
        s.dh[i] = 0
        if self.dbl and self.y > 1:       # double height: the character's upper half on the row above
            j = i - self.COLS
            s.chars[j], s.attrs[j], s.ext[j] = s.chars[i], s.attrs[i], s.ext[i]
            s.dh[j], s.dh[i] = 1, 2
        self.last = (b, glyph)
        self.right()

    # ---- multi-byte sequences
    def m_us(self, b):
        self.margs.append(b)
        if len(self.margs) == 2:
            self.mstate = None
            r, c = self.margs
            if 0x30 <= r <= 0x39 and 0x30 <= c <= 0x39:
                r, c = (r - 0x30) * 10 + (c - 0x30), 1         # US 3x 3x: row in decimal, column 1
            else:
                r, c = r - 0x40, c - 0x40
            if 0 <= r < self.ROWS and 1 <= c <= self.COLS:
                self.y, self.x = r, c - 1
                self.attrs_reset()

    def m_ss2(self, b):
        self.margs.append(b)
        if b in MINITEL_ACCENT and len(self.margs) == 1:
            return                                             # an accent: the letter follows
        self.mstate = None
        if len(self.margs) == 2:
            acc, letter = self.margs
            ch = unicodedata.normalize("NFC", chr(letter) + MINITEL_ACCENT[acc])
            self.char(letter, ch)
        else:
            ch = MINITEL_G2.get(b)
            self.char(b, ch or "?")

    def m_rep(self, b):
        self.mstate = None
        code, glyph = self.last if isinstance(self.last, tuple) else (self.last, None)
        for _ in range(max(0, b - 0x40)):
            self.char(code, glyph)

    def m_skip1(self, b):
        self.mstate = None

    def m_esc(self, b):
        self.mstate = None
        if 0x40 <= b <= 0x47:
            self.fg = b - 0x40
        elif 0x50 <= b <= 0x57:
            self.bg = b - 0x50
        elif b == 0x48:
            self.flash = True
        elif b == 0x49:
            self.flash = False
        elif b == 0x4C:
            self.dbl = 0
        elif b in (0x4D, 0x4F):
            self.dbl = 1
        elif b == 0x4E:
            self.dbl = 0
        elif b == 0x58:
            self.conceal = True
        elif b == 0x5F:
            self.conceal = False
        elif b == 0x5C:
            self.inverse = False
        elif b == 0x5D:
            self.inverse = True
        elif b == 0x59:
            self.sep = False
        elif b == 0x5A:
            self.sep = True
        elif b in (0x39, 0x3A, 0x3B):
            self.margs, self.need = [], b - 0x38
            self.mstate = self.m_pro
        elif b == 0x5B:
            self.margs, self.mstate = [], self.m_csi
        elif b == 0x23:
            self.margs, self.need = [], 2
            self.mstate = self.m_pro

    def m_pro(self, b):
        self.margs.append(b)
        if len(self.margs) >= self.need:
            self.mstate = None

    def m_csi(self, b):
        if 0x30 <= b <= 0x3F:
            self.margs.append(b)
            return
        self.mstate = None
        ps = self.parse_params(bytes(self.margs).decode("latin-1"))
        n = max(1, ps[0]) if ps else 1
        f = chr(b)
        if f == "A":
            self.y = max(1, self.y - n)
        elif f == "B":
            self.y = min(self.ROWS - 1, self.y + n)
        elif f == "C":
            self.x = min(self.COLS - 1, self.x + n)
        elif f == "D":
            self.x = max(0, self.x - n)
        elif f == "H":
            r = ps[0] if ps and ps[0] else 1
            c = ps[1] if len(ps) > 1 and ps[1] else 1
            self.y, self.x = max(1, min(r, self.ROWS - 1)), max(0, min(c - 1, self.COLS - 1))
        elif f in "JK":
            p = ps[0] if ps else 0
            i = self.y * self.COLS + self.x
            if f == "J":
                start, end = {0: (i, self.COLS * self.ROWS), 1: (self.COLS, i + 1),
                              2: (self.COLS, self.COLS * self.ROWS)}.get(p, (i, i))
            else:
                row = self.y * self.COLS
                start, end = {0: (i, row + self.COLS), 1: (row, i + 1), 2: (row, row + self.COLS)}.get(p, (i, i))
            self.fill(start, end, self.attr_of(7, 0, False))
            self.s.ext[start:end] = bytes(end - start)
        elif f == "L":
            self.s.scroll(self.y, self.ROWS - 1, -n, fill=0x07, notify=False)
        elif f == "M":
            self.s.scroll(self.y, self.ROWS - 1, n, fill=0x07, notify=False)
        elif f == "P":
            self.delete_chars(n)
        elif f == "@":
            self.insert_chars(n)
