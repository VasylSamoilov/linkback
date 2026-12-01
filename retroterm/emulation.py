# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""Terminal emulations writing into a dosscreen Screen: ANSI-BBS, AVATAR (AVT/0+ over ANSI-BBS),
VT100/VT102 (with its VT52 mode) and TTY.

    emu = make("ansi", screen, cp, reply=conn.write)
    emu.write(received_bytes)        # cells, attributes, cursor; the renderers are told once per call

Received bytes are codepage bytes and go into the cells as they are; the renderers draw them through the
codepage (dosscreen.vga / lcd / termview). Answers (CSI 6n, VT100 DA, VT52 ESC Z) go to `reply`.

Per-device differences are quirk flags (`quirks`, a dict) on top of an emulation, so a profile of a real
terminal program can be added later without a new parser. Flags known now:
    wrap        "immediate" (ANSI.SYS, CTerm: the cursor moves on when the last column is written) or
                "deferred" (VT100: on the next character)
    bce         erase with the current background (ANSI.SYS) instead of the default attribute (VT100)
    ff_clears   form feed clears the screen (BBS terminals)
    answer_da   answer CSI c (VT100: ESC [ ? 6 c); ANSI.SYS never answers it
    strip8      AND every received byte with 7Fh (the HP 200LX Datacomm's VT100 does this)

ANSI-BBS is the ANSI.SYS subset BBSes use, plus what CTerm/SyncTERM documents: CSI A B C D E F G H f J K
(2J homes the cursor) L M P @ X S T m s u n (6n -> ESC [ row ; col R, 5n, 255n), ?7 h/l and =7 h/l wrap,
?25 cursor, ?33 h/l iCE colours (attribute bit 7 = bright background instead of blink). SGR 0 1 2 22 5 6
25 7 27 8 28 30-37 39 40-47 49 90-97 100-107; 38/48;5;n and ;2;r;g;b are reduced to the 16 colours.
Not done: ANSI music (CSI M is delete line), RIP, sixel, DECDHL.
"""

DEC_GRAPHICS = dict(zip(range(0x5F, 0x7F), " ◆▒␉␌␍␊°±␤␋┘┐┌└┼⎺⎻─⎼⎽├┤┴┬│≤≥π≠£·"))
GRAPHICS_FALLBACK = {"◆": "♦", "⎺": "─", "⎻": "─", "⎼": "─", "⎽": "_", "␉": "→", "␌": "↨", "␍": "←",
                     "␊": "↓", "␤": "↓", "␋": "↕", "·": "∙", "≠": "=", "┘": "+", "┐": "+", "┌": "+",
                     "└": "+", "┼": "+", "├": "+", "┤": "+", "┴": "+", "┬": "+", "─": "-", "│": "|"}
# ANSI colour order (red = 1) -> PC attribute order (blue = 1)
ANSI_TO_PC = [0, 4, 2, 6, 1, 5, 3, 7]
XTERM16 = [(0, 0, 0), (205, 0, 0), (0, 205, 0), (205, 205, 0), (0, 0, 238), (205, 0, 205), (0, 205, 205),
           (229, 229, 229), (127, 127, 127), (255, 0, 0), (0, 255, 0), (255, 255, 0), (92, 92, 255),
           (255, 0, 255), (0, 255, 255), (255, 255, 255)]


def _xterm256(n):
    if n < 16:
        return XTERM16[n]
    if n < 232:
        n -= 16
        lv = [0, 95, 135, 175, 215, 255]
        return lv[n // 36], lv[n // 6 % 6], lv[n % 6]
    v = 8 + 10 * (n - 232)
    return v, v, v


def nearest16(rgb):
    """(PC colour 0..7, bright) nearest to an RGB value, from the VGA palette."""
    from dosscreen.model import VGA16
    best = min(range(16), key=lambda i: sum((a - b) ** 2 for a, b in zip(VGA16[i], rgb)))
    return best & 7, bool(best & 8)


class Emulator:
    """The screen operations every emulation shares, and the byte loop. Subclasses give `ground(b)` and
    their escape states."""
    name = "tty"
    vt_level = 0                 # 1 VT100/VT102, 2 VT220, 3 VT320: the keys follow it
    defaults = {"wrap": "immediate", "bce": True, "ff_clears": False, "answer_da": False, "strip8": False}

    def __init__(self, screen, cp, reply=None, quirks=None):
        self.s, self.cp = screen, cp
        self.reply = reply or (lambda data: None)
        self.q = dict(self.defaults, **(quirks or {}))
        self.bell = lambda: None
        self._screen_rev = None
        self.reset()

    # ---- state
    def reset(self):
        s = self.s
        self.x = self.y = 0
        self.top, self.bottom = 0, s.rows - 1
        self.fg, self.bg, self.bold, self.blink, self.reverse, self.conceal = 7, 0, False, False, False, False
        self.underline = False
        self.attr = 0x07
        self.wrap_pending = False
        self.autowrap = True
        self.origin = False
        self.insert = False
        self.lnm = False
        self.decckm = False
        self.keypad_app = False
        self.vt52 = False
        self.saved = None
        self.tabs = set(range(8, 256, 8))
        self.g = ["B", "B"]
        self.gl = 0
        self.state = self.ground
        self.params = ""
        s.cursor_visible = True
        s.blink_enabled = True

    def set_codepage(self, cp):
        self.cp, self._screen_rev = cp, None

    # ---- the byte loop
    def write(self, data):
        if self.q["strip8"]:
            data = bytes(b & 0x7F for b in data)
        with self.s.lock:
            for b in data:
                self.state(b)
            self.s.cursor = (self.y, self.x)
        self.s.changed("all")

    def ground(self, b):
        if b < 0x20 and self.control(b):
            return
        self.put(b)

    def control(self, b):
        """C0 controls every emulation acts on; True if handled (others print as glyphs in TTY)."""
        if b == 0x0D:
            self.x, self.wrap_pending = 0, False
        elif b == 0x0A:
            self.linefeed()
            if self.lnm:
                self.x = 0
        elif b == 0x08:
            if self.x > 0:
                self.x -= 1
            self.wrap_pending = False
        elif b == 0x09:
            self.x = min(next((t for t in sorted(self.tabs) if t > self.x), self.s.cols - 1), self.s.cols - 1)
        elif b == 0x07:
            self.bell()
        elif b == 0x0C and self.q["ff_clears"]:
            self.erase_display(2)
            self.x = self.y = 0
        elif b == 0x00:
            pass
        else:
            return False
        return True

    # ---- cells
    def blank_attr(self):
        return self.attr if self.q["bce"] else 0x07

    def put(self, b):
        s = self.s
        if self.wrap_pending:
            self.wrap_pending = False
            self.x = 0
            self.linefeed()
        if self.insert:
            self.insert_chars(1)
        i = self.y * s.cols + self.x
        s.chars[i] = b
        s.attrs[i] = self.attr
        if self.x < s.cols - 1:
            self.x += 1
        elif self.autowrap:
            if self.q["wrap"] == "deferred":
                self.wrap_pending = True
            else:
                self.x = 0
                self.linefeed()

    def linefeed(self):
        self.wrap_pending = False
        if self.y == self.bottom:
            self.s.scroll(self.top, self.bottom, 1, fill=self.blank_attr(), keep=True, notify=False)
        elif self.y < self.s.rows - 1:
            self.y += 1

    def reverse_index(self):
        if self.y == self.top:
            self.s.scroll(self.top, self.bottom, -1, fill=self.blank_attr(), notify=False)
        elif self.y > 0:
            self.y -= 1

    def fill(self, start, end, attr=None):
        s = self.s
        a = self.blank_attr() if attr is None else attr
        s.chars[start:end] = b" " * (end - start)
        s.attrs[start:end] = bytes([a]) * (end - start)

    def erase_display(self, n):
        s = self.s
        i = self.y * s.cols + self.x
        if n == 0:
            self.fill(i, s.cols * s.rows)
        elif n == 1:
            self.fill(0, i + 1)
        elif n in (2, 3):
            self.fill(0, s.cols * s.rows)

    def erase_line(self, n):
        s = self.s
        row = self.y * s.cols
        if n == 0:
            self.fill(row + self.x, row + s.cols)
        elif n == 1:
            self.fill(row, row + self.x + 1)
        elif n == 2:
            self.fill(row, row + s.cols)

    def erase_chars(self, n):
        s = self.s
        i = self.y * s.cols + self.x
        self.fill(i, i + min(n, s.cols - self.x))

    def insert_chars(self, n):
        s = self.s
        row = self.y * s.cols
        n = min(n, s.cols - self.x)
        for arr in (s.chars, s.attrs):
            line = arr[row + self.x:row + s.cols]
            arr[row + self.x + n:row + s.cols] = line[:len(line) - n]
        self.fill(row + self.x, row + self.x + n)

    def delete_chars(self, n):
        s = self.s
        row = self.y * s.cols
        n = min(n, s.cols - self.x)
        for arr in (s.chars, s.attrs):
            arr[row + self.x:row + s.cols - n] = arr[row + self.x + n:row + s.cols]
        self.fill(row + s.cols - n, row + s.cols)

    def insert_lines(self, n):
        if self.top <= self.y <= self.bottom:
            self.s.scroll(self.y, self.bottom, -min(n, self.bottom - self.y + 1), fill=self.blank_attr(),
                          notify=False)
            self.x = 0

    def delete_lines(self, n):
        if self.top <= self.y <= self.bottom:
            self.s.scroll(self.y, self.bottom, min(n, self.bottom - self.y + 1), fill=self.blank_attr(),
                          notify=False)
            self.x = 0

    def scroll_up(self, n):
        self.s.scroll(self.top, self.bottom, min(n, self.bottom - self.top + 1), fill=self.blank_attr(),
                      keep=True, notify=False)

    def scroll_down(self, n):
        self.s.scroll(self.top, self.bottom, -min(n, self.bottom - self.top + 1), fill=self.blank_attr(),
                      notify=False)

    def goto(self, row, col):
        """Absolute 0-based position (relative to the scroll region in origin mode), clamped."""
        if self.origin:
            row = max(self.top, min(row + self.top, self.bottom))
        self.y = max(0, min(row, self.s.rows - 1))
        self.x = max(0, min(col, self.s.cols - 1))
        self.wrap_pending = False

    def move(self, dy, dx):
        top, bottom = (self.top, self.bottom) if self.top <= self.y <= self.bottom else (0, self.s.rows - 1)
        self.y = max(top, min(self.y + dy, bottom))
        self.x = max(0, min(self.x + dx, self.s.cols - 1))
        self.wrap_pending = False

    def save_cursor(self):
        self.saved = (self.x, self.y, self.fg, self.bg, self.bold, self.blink, self.reverse, self.conceal,
                      self.underline, self.origin, list(self.g), self.gl)

    def restore_cursor(self):
        if self.saved is None:
            self.x = self.y = 0
            return
        (self.x, self.y, self.fg, self.bg, self.bold, self.blink, self.reverse, self.conceal,
         self.underline, self.origin, g, self.gl) = self.saved
        self.g = list(g)
        self.wrap_pending = False
        self._attr()

    # ---- attributes
    def _attr(self):
        fg = self.fg | (8 if self.bold else 0)
        bg = self.bg | (8 if self.blink else 0)          # bit 7: blink, or bright background (iCE)
        if self.reverse:
            fg, bg = (bg & 7) | (fg & 8), (fg & 7) | (bg & 8)
        if self.conceal:
            fg = bg & 7
        self.attr = ((bg & 0x0F) << 4) | (fg & 0x0F)

    def sgr(self, ps):
        ps = ps or [0]
        i = 0
        while i < len(ps):
            p = ps[i]
            if p == 0:
                self.fg, self.bg = 7, 0
                self.bold = self.blink = self.reverse = self.conceal = self.underline = False
            elif p == 1:
                self.bold = True
            elif p in (2, 22):
                self.bold = False
            elif p == 4:
                self.underline = True
            elif p == 24:
                self.underline = False
            elif p in (5, 6):
                self.blink = True
            elif p == 25:
                self.blink = False
            elif p == 7:
                self.reverse = True
            elif p == 27:
                self.reverse = False
            elif p == 8:
                self.conceal = True
            elif p == 28:
                self.conceal = False
            elif 30 <= p <= 37:
                self.fg = ANSI_TO_PC[p - 30]
            elif p == 39:
                self.fg = 7
            elif 40 <= p <= 47:
                self.bg = ANSI_TO_PC[p - 40]
            elif p == 49:
                self.bg = 0
            elif 90 <= p <= 97:
                self.fg, self.bold = ANSI_TO_PC[p - 90], True
            elif 100 <= p <= 107:
                self.bg, self.blink = ANSI_TO_PC[p - 100], True
            elif p in (38, 48) and i + 1 < len(ps):
                if ps[i + 1] == 5 and i + 2 < len(ps):
                    rgb, i = _xterm256(ps[i + 2]), i + 2
                elif ps[i + 1] == 2 and i + 4 < len(ps):
                    rgb, i = tuple(ps[i + 2:i + 5]), i + 4
                else:
                    rgb, i = None, len(ps)
                if rgb is not None:
                    c, bright = nearest16(rgb)
                    if p == 38:
                        self.fg, self.bold = c, bright
                    else:
                        self.bg, self.blink = c, bright
            i += 1
        self._attr()

    # ---- helpers
    def glyph_byte(self, ch):
        """The codepage byte whose screen glyph is `ch` (control-code glyphs included), or a fallback."""
        if self._screen_rev is None:
            rev = {}
            for b in range(255, -1, -1):
                rev[self.cp.screen[b]] = b
            for b in range(0x20, 0x7F):
                rev[chr(b)] = b
            self._screen_rev = rev
        b = self._screen_rev.get(ch)
        if b is None:
            b = self._screen_rev.get(GRAPHICS_FALLBACK.get(ch, "?"), 0x3F)
        return b

    def answer(self, text):
        self.reply(text.encode("ascii"))

    @staticmethod
    def parse_params(text):
        out = []
        for part in text.split(";"):
            try:
                out.append(int(part) if part else 0)
            except ValueError:
                out.append(0)
        return out


class Tty(Emulator):
    """Plain teletype: CR, LF, BS, TAB, BEL act; every other byte, ESC included, shows as its glyph."""
    name = "tty"


class Ansi(Emulator):
    """ANSI-BBS (ANSI.SYS-compatible, CTerm extensions in the module text)."""
    name = "ansi"
    defaults = dict(Emulator.defaults, ff_clears=True)

    def ground(self, b):
        if b == 0x1B:
            self.state = self.esc
            return
        if b < 0x20 and self.control(b):
            return
        self.put(b)

    def esc(self, b):
        self.state = self.ground
        if b == 0x5B:                      # [
            self.params, self.state = "", self.csi
        elif b == 0x37:
            self.save_cursor()
        elif b == 0x38:
            self.restore_cursor()
        elif b == 0x44:
            self.linefeed()
        elif b == 0x45:
            self.x = 0
            self.linefeed()
        elif b == 0x4D:
            self.reverse_index()
        elif b == 0x63:
            self.reset()
            self.erase_display(2)
        elif b == 0x1B:
            self.state = self.esc

    def csi(self, b):
        if 0x30 <= b <= 0x3F:
            if len(self.params) < 64:
                self.params += chr(b)
            return
        if 0x20 <= b <= 0x2F:
            return                          # intermediates: none used
        self.state = self.ground
        if 0x40 <= b <= 0x7E:
            self.csi_final(chr(b), self.params)
        elif b == 0x1B:
            self.state = self.esc

    def csi_final(self, f, raw):
        priv = raw[:1] if raw[:1] in "?=<>" else ""
        ps = self.parse_params(raw[len(priv):])
        n = max(1, ps[0]) if ps else 1
        if priv:
            if f in "hl":
                on = f == "h"
                for p in ps:
                    self.mode(priv, p, on)
            elif f == "c" and priv == "?" or f == "n" and priv == "?":
                pass
            return
        if f == "A":
            self.move(-n, 0)
        elif f == "B":
            self.move(n, 0)
        elif f in "Ca":
            self.move(0, n)
        elif f == "D":
            self.move(0, -n)
        elif f == "E":
            self.move(n, 0)
            self.x = 0
        elif f == "F":
            self.move(-n, 0)
            self.x = 0
        elif f in "G`":
            self.goto(self.y - (self.top if self.origin else 0), n - 1)
        elif f == "d":
            self.goto(n - 1, self.x)
        elif f in "Hf":
            r = ps[0] if ps else 1
            c = ps[1] if len(ps) > 1 else 1
            self.goto(max(1, r) - 1, max(1, c) - 1)
        elif f == "J":
            self.erase_display(ps[0] if ps else 0)
            if (ps[0] if ps else 0) == 2 and self.home_on_clear:
                self.x = self.y = 0
        elif f == "K":
            self.erase_line(ps[0] if ps else 0)
        elif f == "L":
            self.insert_lines(n)
        elif f == "M":
            self.delete_lines(n)
        elif f == "P":
            self.delete_chars(n)
        elif f == "@":
            self.insert_chars(n)
        elif f == "X":
            self.erase_chars(n)
        elif f == "S":
            self.scroll_up(n)
        elif f == "T":
            self.scroll_down(n)
        elif f == "m":
            self.sgr(ps)
        elif f == "s":
            self.save_cursor()
        elif f == "u":
            self.restore_cursor()
        elif f == "n":
            self.dsr(ps[0] if ps else 0)
        elif f == "r":
            self.set_region(ps)
        elif f == "c":
            if self.q["answer_da"]:
                self.answer("\x1b[?1;0c")
        elif f == "Z":
            for _ in range(n):
                self.x = max((t for t in self.tabs if t < self.x), default=0)
        elif f == "g":
            if (ps[0] if ps else 0) == 0:
                self.tabs.discard(self.x)
            elif ps[0] == 3:
                self.tabs.clear()
        elif f in "hl":
            for p in ps:
                self.mode("", p, f == "h")

    home_on_clear = True

    def set_region(self, ps):
        top = (ps[0] if ps and ps[0] else 1) - 1
        bottom = (ps[1] if len(ps) > 1 and ps[1] else self.s.rows) - 1
        if 0 <= top < bottom < self.s.rows:
            self.top, self.bottom = top, bottom
            self.goto(0, 0)

    def dsr(self, p):
        if p == 6:
            row = self.y - (self.top if self.origin else 0)
            self.answer(f"\x1b[{row + 1};{self.x + 1}R")
        elif p == 5:
            self.answer("\x1b[0n")
        elif p == 255:
            self.answer(f"\x1b[{self.s.rows};{self.s.cols}R")

    def mode(self, priv, p, on):
        if (priv, p) in (("?", 7), ("=", 7)):
            self.autowrap = on
        elif (priv, p) == ("?", 25):
            self.s.cursor_visible = on
        elif (priv, p) == ("?", 33):
            self.s.blink_enabled = not on          # iCE colours: bit 7 is a bright background
        elif (priv, p) == ("?", 6):
            self.origin = on
            self.goto(0, 0)
        elif (priv, p) == ("?", 1):
            self.decckm = on
        elif (priv, p) == ("", 4):
            self.insert = on
        elif (priv, p) == ("", 20):
            self.lnm = on


class Avatar(Ansi):
    """AVATAR level 0+ (AVT/0+, as DOS BBSes send it), on top of ANSI-BBS: ^L clears to attribute 3,
    ^Y c n repeats, ^V commands: ^A attr, ^B blink, ^C ^D ^E ^F cursor moves, ^G clear to end of line,
    ^H row col, ^I insert mode, ^J/^K scroll an area, ^L clear an area, ^M fill an area, ^N delete char,
    ^Y repeat a pattern."""
    name = "avatar"
    ARGS = {0x01: 1, 0x02: 0, 0x03: 0, 0x04: 0, 0x05: 0, 0x06: 0, 0x07: 0, 0x08: 2, 0x09: 0, 0x0A: 5,
            0x0B: 5, 0x0C: 3, 0x0D: 4, 0x0E: 0}

    def ground(self, b):
        if b == 0x16:
            self.state, self.avt = self.avt_cmd, []
            return
        if b == 0x19:
            self.state, self.avt = self.avt_repeat, []
            return
        if b == 0x0C:
            self.insert = False
            self.set_attr(0x03)
            self.erase_display(2)
            self.x = self.y = 0
            return
        super().ground(b)

    def set_attr(self, a):
        self.fg, self.bold, self.bg, self.blink = a & 7, bool(a & 8), (a >> 4) & 7, bool(a & 0x80)
        self.reverse = self.conceal = False
        self._attr()

    def avt_repeat(self, b):
        self.avt.append(b)
        if len(self.avt) == 2:
            self.state = self.ground
            for _ in range(self.avt[1]):
                self.put(self.avt[0])

    def avt_cmd(self, b):
        if b == 0x19:
            self.state, self.avt = self.avt_pattern, []
            return
        if b not in self.ARGS:
            self.state = self.ground
            return
        self.cmd, self.avt = b, []
        if self.ARGS[b] == 0:
            self.avt_run()
        else:
            self.state = self.avt_args

    def avt_args(self, b):
        self.avt.append(b)
        if len(self.avt) == self.ARGS[self.cmd]:
            self.avt_run()

    def avt_pattern(self, b):
        self.avt.append(b)
        if len(self.avt) > 1 and len(self.avt) == self.avt[0] + 2:
            self.state = self.ground
            pat, count = self.avt[1:-1], self.avt[-1]
            for _ in range(count):
                for c in pat:
                    self.put(c)

    def avt_run(self):
        self.state = self.ground
        c, a = self.cmd, self.avt
        if c != 0x09:
            self.insert = False
        if c == 0x01:
            self.set_attr(a[0] & 0x7F)
        elif c == 0x02:
            self.blink = True
            self._attr()
        elif c == 0x03:
            self.move(-1, 0)
        elif c == 0x04:
            self.move(1, 0)
        elif c == 0x05:
            self.move(0, -1)
        elif c == 0x06:
            self.move(0, 1)
        elif c == 0x07:
            self.erase_line(0)
        elif c == 0x08:
            self.goto(a[0] - 1, a[1] - 1)
        elif c == 0x09:
            self.insert = True
        elif c in (0x0A, 0x0B):
            n, top, left, bottom, right = a
            self.scroll_area(n, top - 1, left - 1, bottom - 1, right - 1, up=c == 0x0A)
        elif c == 0x0C:
            self.fill_area(a[0], 0x20, a[1], a[2])
        elif c == 0x0D:
            self.fill_area(a[0], a[1], a[2], a[3])
        elif c == 0x0E:
            self.delete_chars(1)

    def fill_area(self, attr, ch, rows, cols):
        s = self.s
        self.set_attr(attr & 0x7F)
        for r in range(self.y, min(s.rows, self.y + rows)):
            for col in range(self.x, min(s.cols, self.x + cols)):
                i = r * s.cols + col
                s.chars[i], s.attrs[i] = ch, self.attr

    def scroll_area(self, n, top, left, bottom, right, up):
        s = self.s
        top, bottom = max(0, top), min(s.rows - 1, bottom)
        left, right = max(0, left), min(s.cols - 1, right)
        if top > bottom or left > right:
            return
        h = bottom - top + 1
        rows = [bytes(s.chars[r * s.cols + left:r * s.cols + right + 1]) for r in range(top, bottom + 1)]
        attrs = [bytes(s.attrs[r * s.cols + left:r * s.cols + right + 1]) for r in range(top, bottom + 1)]
        blank = (b" " * (right - left + 1), bytes([self.attr]) * (right - left + 1))
        if n == 0 or n >= h:
            moved = [blank] * h
        elif up:
            moved = list(zip(rows[n:], attrs[n:])) + [blank] * n
        else:
            moved = [blank] * n + list(zip(rows[:h - n], attrs[:h - n]))
        for k, (ch, at) in enumerate(moved):
            i = (top + k) * s.cols + left
            s.chars[i:i + len(ch)], s.attrs[i:i + len(at)] = ch, at


class Vt100(Ansi):
    """VT100/VT102: scroll region, origin mode, deferred wrap, tab stops, G0/G1 with DEC special graphics,
    SO/SI, IND/NEL/RI, DECSC/DECRC, DECALN, insert mode and IL/DL/ICH/DCH (VT102), DA (ESC [ ? 6 c), DSR,
    DECCKM, DECKPAM, LNM, and the VT52 mode (CSI ? 2 l .. ESC <). SGR colours are accepted too."""
    name = "vt100"
    vt_level = 1
    defaults = dict(Emulator.defaults, wrap="deferred", bce=False, answer_da=True)
    home_on_clear = False

    def ground(self, b):
        if self.vt52:
            return self.vt52_ground(b)
        if b == 0x1B:
            self.state = self.esc
            return
        if b == 0x0E:
            self.gl = 1
            return
        if b == 0x0F:
            self.gl = 0
            return
        if b in (0x0B, 0x0C):
            self.linefeed()                 # VT and FF are LF on a VT100
            if self.lnm:
                self.x = 0
            return
        if b < 0x20 and self.control(b):
            return
        if b == 0x7F:
            return
        if self.g[self.gl] == "0" and b in DEC_GRAPHICS:
            b = self.glyph_byte(DEC_GRAPHICS[b])
        self.put(b)

    def esc(self, b):
        self.state = self.ground
        if b in (0x28, 0x29):                # ( )
            self.which, self.state = b - 0x28, self.designate
        elif b == 0x23:                      # #
            self.state = self.esc_hash
        elif b == 0x48:
            self.tabs.add(self.x)
        elif b == 0x3D:
            self.keypad_app = True
        elif b == 0x3E:
            self.keypad_app = False
        elif b == 0x5A:
            self.answer("\x1b[?6c")
        else:
            super().esc(b)

    def designate(self, b):
        self.state = self.ground
        self.g[self.which] = chr(b)

    def esc_hash(self, b):
        self.state = self.ground
        if b == 0x38:                        # DECALN: fill with E
            s = self.s
            s.chars[:] = b"E" * (s.cols * s.rows)
            s.attrs[:] = bytes([0x07]) * (s.cols * s.rows)
            self.goto(0, 0)

    def csi_final(self, f, raw):
        if raw[:1] == "?" and f == "l" and 2 in self.parse_params(raw[1:]):
            self.vt52 = True
            self.state = self.ground
        if f == "c" and not raw.startswith(("?", ">", "=")):
            if self.q["answer_da"]:
                self.answer("\x1b[?6c")
            return
        super().csi_final(f, raw)

    def mode(self, priv, p, on):
        if (priv, p) == ("?", 3):
            self.erase_display(2)            # 80/132 columns: the screen is cleared, we stay at 80
            self.top, self.bottom = 0, self.s.rows - 1
            self.goto(0, 0)
        elif (priv, p) == ("?", 33):
            pass                             # no iCE on a VT100
        else:
            super().mode(priv, p, on)

    def dsr(self, p):
        if p in (5, 6):
            super().dsr(p)

    # ---- VT52 mode
    def vt52_ground(self, b):
        if b == 0x1B:
            self.state = self.vt52_esc
            return
        if b < 0x20 and self.control(b):
            return
        if b == 0x7F:
            return
        if self.vt52_graphics and b in DEC_GRAPHICS:
            b = self.glyph_byte(DEC_GRAPHICS[b])
        self.put(b)

    vt52_graphics = False

    def vt52_esc(self, b):
        self.state = self.ground
        c = chr(b)
        if c == "A":
            self.move(-1, 0)
        elif c == "B":
            self.move(1, 0)
        elif c == "C":
            self.move(0, 1)
        elif c == "D":
            self.move(0, -1)
        elif c == "F":
            self.vt52_graphics = True
        elif c == "G":
            self.vt52_graphics = False
        elif c == "H":
            self.goto(0, 0)
        elif c == "I":
            self.reverse_index()
        elif c == "J":
            self.erase_display(0)
        elif c == "K":
            self.erase_line(0)
        elif c == "Y":
            self.avt, self.state = [], self.vt52_y
        elif c == "Z":
            self.answer("\x1b/Z")
        elif c == "=":
            self.keypad_app = True
        elif c == ">":
            self.keypad_app = False
        elif c == "<":
            self.vt52 = False

    def vt52_y(self, b):
        self.avt.append(b)
        if len(self.avt) == 2:
            self.state = self.ground
            o, self.origin = self.origin, False
            self.goto(self.avt[0] - 32, self.avt[1] - 32)
            self.origin = o


# ---- VT220 / VT320
# National replacement character sets (94 characters, in GL): the positions each one changes. From the
# VT220 Programmer Reference Manual (EK-VT220-RM), chapter 2 "National Replacement Character Sets" and
# its designators (ESC ( F ...), as recalled and as xterm's charsets.c carries them; not checked
# against a scan of the manual (an assumption for any single cell).
NRCS = {
    "A": {0x23: "£"},                                                               # United Kingdom
    "4": dict(zip((0x23, 0x40, 0x5B, 0x5C, 0x5D, 0x7B, 0x7C, 0x7D, 0x7E), "£¾ĳ½|¨ƒ¼´")),   # Dutch
    "C": dict(zip((0x5B, 0x5C, 0x5D, 0x5E, 0x60, 0x7B, 0x7C, 0x7D, 0x7E), "ÄÖÅÜéäöåü")),   # Finnish
    "R": dict(zip((0x23, 0x40, 0x5B, 0x5C, 0x5D, 0x7B, 0x7C, 0x7D, 0x7E), "£à°ç§éùè¨")),   # French
    "Q": dict(zip((0x40, 0x5B, 0x5C, 0x5D, 0x5E, 0x60, 0x7B, 0x7C, 0x7D, 0x7E), "àâçêîôéùèû")),  # Fr. Canadian
    "K": dict(zip((0x40, 0x5B, 0x5C, 0x5D, 0x7B, 0x7C, 0x7D, 0x7E), "§ÄÖÜäöüß")),        # German
    "Y": dict(zip((0x23, 0x40, 0x5B, 0x5C, 0x5D, 0x60, 0x7B, 0x7C, 0x7D, 0x7E), "£§°çéùàòèì")),  # Italian
    "E": dict(zip((0x40, 0x5B, 0x5C, 0x5D, 0x5E, 0x60, 0x7B, 0x7C, 0x7D, 0x7E), "ÄÆØÅÜäæøåü")),  # Norw./Danish
    "Z": dict(zip((0x23, 0x40, 0x5B, 0x5C, 0x5D, 0x7B, 0x7C, 0x7D), "£§¡Ñ¿°ñç")),        # Spanish
    "H": dict(zip((0x40, 0x5B, 0x5C, 0x5D, 0x5E, 0x60, 0x7B, 0x7C, 0x7D, 0x7E), "ÉÄÖÅÜéäöåü")),  # Swedish
    "=": dict(zip((0x23, 0x40, 0x5B, 0x5C, 0x5D, 0x5E, 0x5F, 0x60, 0x7B, 0x7C, 0x7D, 0x7E),
                  "ùàéçêîèôäöüû")),                                                 # Swiss
}
for _alias, _set in (("5", "C"), ("f", "R"), ("9", "Q"), ("6", "E"), ("`", "E"), ("7", "H")):
    NRCS[_alias] = NRCS[_set]
# DEC Supplemental Graphic (the VT220's default G2/G3, in GR): ISO Latin-1 but for these positions
# (VT220 manual, "DEC Supplemental Graphic Character Set"; as recalled): A8 is the currency sign, D7/F7
# OE/oe, DD/FD Y/y diaeresis; the reserved ones show as a blank here (an assumption: a VT220 shows a
# reversed question mark box).
DEC_SUPP_DIFF = {0xA4: " ", 0xA6: " ", 0xA8: "¤", 0xAC: " ", 0xAD: " ", 0xAE: " ", 0xAF: " ", 0xB4: " ",
                 0xB8: " ", 0xBE: " ", 0xD0: " ", 0xD7: "Œ", 0xDD: "Ÿ", 0xDE: " ", 0xF0: " ", 0xF7: "œ",
                 0xFD: "ÿ", 0xFE: " "}


def dec_supplemental(code):
    """A GR code (A0h-FFh) of DEC Supplemental Graphic -> the character."""
    return DEC_SUPP_DIFF.get(code, bytes([code]).decode("latin-1"))


class Vt220(Vt100):
    """VT220 (and VT320: `vt320`, level 3): on top of the VT102, from the VT220 Programmer Reference Manual
    and the VT320 / VT330 / VT340 manuals (DEC; as recalled, each detail below an assumption until checked
    against a device program's code): 8-bit C1 controls (IND NEL HTS RI SS2 SS3 DCS CSI ST OSC PM APC,
    quirk c1), G0-G3 designated with ESC ( ) * + (94-character sets) and ESC - . / (96: Latin-1), the
    sets ASCII, DEC Special Graphics, DEC Supplemental (< and %5) and the national replacement sets
    (NRCS), locking shifts SI SO LS2 LS3 LS1R LS2R LS3R and single shifts SS2 SS3, GL = G0 and GR = G2 at
    reset; DECSCA (CSI 1 " q) with the selective erases DECSED / DECSEL (CSI ? J, CSI ? K), ECH, ICH /
    DCH / IL / DL, DECSTR (CSI ! p), DECSCL (CSI 6x " p; level 1 or ;1 = 7-bit replies), S7C1T / S8C1T
    (ESC SP F / G: replies with 7-bit ESC [ or 8-bit CSI), DA (VT220: CSI ? 62 ; 1 ; 2 ; 6 ; 7 ; 8 ;
    9 c, VT320: 63), DA2 (CSI > c: VT220 CSI > 1 ; 10 ; 0 c, VT320 CSI > 24 ; 0 ; 0 c; the firmware
    versions are an assumption), DSR printer (?15n -> ?13n, no printer), UDK (?25n -> ?20n), keyboard
    (?26n -> ?27;1n). DCS (UDK, DECRQSS ...), OSC, PM and APC strings are read up to ST and dropped.

    Characters go into the cells as codepage bytes: a character of a national or the supplemental set
    becomes the codepage's byte for it (one the codepage lacks becomes a look-alike or '?': a limit of
    the byte cells). quirk gr "dec" (default) reads A0h-FFh through GR (G2, DEC Supplemental); gr
    "codepage" shows them as the codepage's own glyphs (a host sending cp866 text); c1 False leaves
    80h-9Fh to the codepage too (8-bit text that is no C1). Not done: UDK, DECDLD soft fonts, double
    width / height lines, 132 columns, the status line (DECSSDT), printer controls, DECRQM."""
    name = "vt220"
    vt_level = 2
    defaults = dict(Vt100.defaults, c1=True, gr="dec")

    def reset(self):
        super().reset()
        self.g = ["B", "B", "<", "<"]
        self.gl, self.gr = 0, 2
        self.single = None
        self.inter = ""
        self.c1_replies = False
        self.prot_on = False
        self.prot = bytearray(self.s.cols * self.s.rows)

    # ---- the byte loop
    C1 = {0x84: "IND", 0x85: "NEL", 0x88: "HTS", 0x8D: "RI", 0x8E: "SS2", 0x8F: "SS3", 0x90: "DCS",
          0x9B: "CSI", 0x9C: "ST", 0x9D: "OSC", 0x9E: "PM", 0x9F: "APC", 0x98: "SOS"}

    def ground(self, b):
        if self.vt52:
            return self.vt52_ground(b)
        if 0x80 <= b <= 0x9F and self.q["c1"]:
            return self.c1(self.C1.get(b))
        if b == 0x1B:
            self.state = self.esc
            return
        if b == 0x0E:
            self.gl = 1
            return
        if b == 0x0F:
            self.gl = 0
            return
        if b in (0x0B, 0x0C):
            self.linefeed()
            if self.lnm:
                self.x = 0
            return
        if b < 0x20 and self.control(b):
            return
        if b == 0x7F:
            return
        self.put(self.map_char(b))

    def map_char(self, b):
        """A received printable byte -> the codepage byte to store, through GL / GR and a single shift."""
        if b >= 0x80 and (self.q["gr"] == "codepage" or (b < 0xA0)):
            self.single = None
            return b
        if self.single is not None:
            which, self.single = self.single, None
        else:
            which = self.gr if b >= 0xA0 else self.gl
        cs = self.g[which]
        code = b & 0x7F
        if cs in ("<", "%5") or (cs == "A" and which in self.g96):
            if code == 0x20 or code == 0x7F:
                return 0x20 if code == 0x20 else b
            ch = dec_supplemental(code | 0x80) if cs != "A" else bytes([code | 0x80]).decode("latin-1")
            return self.glyph_byte(ch)
        if cs == "0" and code in DEC_GRAPHICS:
            return self.glyph_byte(DEC_GRAPHICS[code])
        if cs in NRCS and code in NRCS[cs]:
            return self.glyph_byte(NRCS[cs][code])
        return code if b >= 0x80 else b

    g96 = ()

    def c1(self, what):
        if what == "IND":
            self.linefeed()
        elif what == "NEL":
            self.x = 0
            self.linefeed()
        elif what == "HTS":
            self.tabs.add(self.x)
        elif what == "RI":
            self.reverse_index()
        elif what == "SS2":
            self.single = 2
        elif what == "SS3":
            self.single = 3
        elif what == "CSI":
            self.params, self.inter, self.state = "", "", self.csi
        elif what in ("DCS", "OSC", "PM", "APC", "SOS"):
            self.state = self.string
            self.string_kind = what

    def string(self, b):
        """DCS / OSC / PM / APC / SOS content up to ST (ESC \\ or 9Ch; OSC also BEL): dropped."""
        if b == 0x9C or (b == 0x07 and self.string_kind == "OSC"):
            self.state = self.ground
        elif b == 0x1B:
            self.state = self.string_esc

    def string_esc(self, b):
        self.state = self.ground if b == 0x5C else self.string

    def esc(self, b):
        self.state = self.ground
        if 0x28 <= b <= 0x2B or 0x2D <= b <= 0x2F:      # ( ) * +  - . /
            self.which = (b - 0x28) if b <= 0x2B else (b - 0x2C)
            self.set96 = b >= 0x2D
            self.state = self.designate
            return
        if b == 0x20:
            self.state = self.esc_space
            return
        c = chr(b)
        if c == "n":
            self.gl = 2
        elif c == "o":
            self.gl = 3
        elif c == "~":
            self.gr = 1
        elif c == "}":
            self.gr = 2
        elif c == "|":
            self.gr = 3
        elif c == "N":
            self.single = 2
        elif c == "O":
            self.single = 3
        elif c in "P]^_X":
            self.state, self.string_kind = self.string, {"P": "DCS", "]": "OSC", "^": "PM", "_": "APC",
                                                       "X": "SOS"}[c]
        elif c == "\\":
            pass                                         # a lone ST
        elif c == "[":
            self.params, self.inter, self.state = "", "", self.csi
        else:
            super().esc(b)

    def esc_space(self, b):
        self.state = self.ground
        if b == 0x46:                                    # S7C1T
            self.c1_replies = False
        elif b == 0x47:                                  # S8C1T
            self.c1_replies = True

    def designate(self, b):
        if b == 0x25 and not getattr(self, "pct", False):  # %: a two-byte final (%5 DEC Supplemental Graphic)
            self.pct = True
            return
        name = ("%" if getattr(self, "pct", False) else "") + chr(b)
        self.pct = False
        self.state = self.ground
        self.g[self.which] = name
        g96 = set(self.g96)
        (g96.add if self.set96 else g96.discard)(self.which)
        self.g96 = tuple(g96)

    def csi(self, b):
        if 0x30 <= b <= 0x3F:
            if len(self.params) < 64:
                self.params += chr(b)
            return
        if 0x20 <= b <= 0x2F:
            self.inter += chr(b)
            return
        self.state = self.ground
        if 0x40 <= b <= 0x7E:
            inter, self.inter = self.inter, ""
            if inter:
                self.csi_inter(chr(b), self.params, inter)
            else:
                self.csi_final(chr(b), self.params)
        elif b == 0x1B:
            self.state = self.esc

    def csi_inter(self, f, raw, inter):
        ps = self.parse_params(raw)
        if (inter, f) == ('"', "q"):                     # DECSCA
            self.prot_on = (ps[0] if ps else 0) == 1
        elif (inter, f) == ("!", "p"):                   # DECSTR
            self.soft_reset()
        elif (inter, f) == ('"', "p"):                   # DECSCL
            level = ps[0] if ps else 62
            self.c1_replies = level >= 62 and (len(ps) < 2 or ps[1] != 1) and self.c1_replies
            if len(ps) > 1 and ps[1] == 1:
                self.c1_replies = False
        # anything else with an intermediate (DECRQM $p, DECSASD $}, DECSSDT $~ ...): ignored

    def soft_reset(self):
        """DECSTR as the VT220 manual lists it: cursor on, replace mode, absolute origin, no autowrap,
        normal cursor keys and keypad, full scroll region, the character sets and shifts, normal SGR,
        unprotected, the saved cursor at home."""
        self.s.cursor_visible = True
        self.insert = self.origin = False
        self.autowrap = False
        self.decckm = self.keypad_app = False
        self.top, self.bottom = 0, self.s.rows - 1
        self.g, self.gl, self.gr, self.single, self.g96 = ["B", "B", "<", "<"], 0, 2, None, ()
        self.sgr([0])
        self.prot_on = False
        self.saved = None

    def csi_final(self, f, raw):
        priv = raw[:1] if raw[:1] in "?=<>" else ""
        ps = self.parse_params(raw[len(priv):])
        if f == "c" and priv == ">":
            self.answer("\x1b[>1;10;0c" if self.vt_level == 2 else "\x1b[>24;0;0c")
            return
        if f == "c" and not priv:
            if self.q["answer_da"]:
                self.answer("\x1b[?%d;1;2;6;7;8;9c" % (60 + self.vt_level))
            return
        if f == "n" and priv == "?":
            p = ps[0] if ps else 0
            reply = {15: "\x1b[?13n", 25: "\x1b[?20n", 26: "\x1b[?27;1n"}.get(p)
            if reply:
                self.answer(reply)
            return
        if f in "JK" and priv == "?":                    # DECSED / DECSEL: unprotected cells only
            n = ps[0] if ps else 0
            (self.erase_display if f == "J" else self.erase_line)(n, selective=True)
            return
        if f in "JK" and not priv:
            (self.erase_display if f == "J" else self.erase_line)(ps[0] if ps else 0)
            return
        super().csi_final(f, raw)

    def answer(self, text):
        if self.c1_replies:
            text = text.replace("\x1b[", "\x9b")
            return self.reply(text.encode("latin-1"))
        super().answer(text)

    # ---- protection (DECSCA): a mark per cell; ED / EL / ECH erase everything, DECSED / DECSEL not the
    # protected cells. Limit: the marks do not move with scrolling or IL / DL / ICH / DCH.
    def put(self, b):
        if self.wrap_pending:
            self.wrap_pending = False
            self.x = 0
            self.linefeed()
        i = self.y * self.s.cols + self.x
        super().put(b)
        if i < len(self.prot):
            self.prot[i] = 1 if self.prot_on else 0

    def fill(self, start, end, attr=None, selective=False):
        if not selective:
            self.prot[start:end] = bytes(end - start)
            return super().fill(start, end, attr)
        s = self.s
        a = self.blank_attr() if attr is None else attr
        for i in range(start, end):
            if not self.prot[i]:
                s.chars[i], s.attrs[i] = 0x20, a

    def erase_display(self, n, selective=False):
        s = self.s
        i = self.y * s.cols + self.x
        rng = {0: (i, s.cols * s.rows), 1: (0, i + 1), 2: (0, s.cols * s.rows), 3: (0, s.cols * s.rows)}.get(n)
        if rng:
            self.fill(*rng, selective=selective)

    def erase_line(self, n, selective=False):
        s = self.s
        row = self.y * s.cols
        rng = {0: (row + self.x, row + s.cols), 1: (row, row + self.x + 1), 2: (row, row + s.cols)}.get(n)
        if rng:
            self.fill(*rng, selective=selective)


class Vt320(Vt220):
    name = "vt320"
    vt_level = 3


class Debug(Emulator):
    """A line monitor, as Qmodem's DEBUG_ASCII (the look is ours, not a copy of
    Qmodem's): every byte stays visible. Printable ASCII as it is; control bytes,
    DEL and 80h-FFh as two hex digits in a highlighted cell pair (quirk debug_style "hex", the default),
    or as the codepage's glyph for the byte in a highlighted cell ("glyph": cp437 has glyphs for 00h-1Fh
    too), or the whole stream as a hex dump, 16 bytes a line with offset and ASCII ("dump"). In "hex" and
    "glyph" a LF also starts a new line (after it is shown), so text stays readable."""
    name = "debug"
    defaults = dict(Emulator.defaults, debug_style="hex", wrap="immediate")
    HILITE = 0x1E            # yellow on blue: control bytes
    HIGH = 0x1B              # light cyan on blue: 80h-FFh

    def reset(self):
        super().reset()
        self.offset = 0
        self.dump_line = bytearray()

    def ground(self, b):
        style = self.q["debug_style"]
        if style == "dump":
            return self.dump(b)
        if 0x20 <= b < 0x7F:
            self.attr = 0x07
            self.put(b)
            return
        self.attr = self.HILITE if b < 0x20 or b == 0x7F else self.HIGH
        if style == "glyph":
            self.put(b)
        else:
            for c in b"%02X" % b:
                self.put(c)
        self.attr = 0x07
        if b == 0x0A:
            self.x = 0
            self.linefeed()

    def dump(self, b):
        self.dump_line.append(b)
        if self.x == 0 and len(self.dump_line) == 1:
            for c in b"%08X  " % self.offset:
                self.put(c)
        self.attr = self.HILITE if b < 0x20 or b == 0x7F else (self.HIGH if b >= 0x80 else 0x07)
        for c in b"%02X " % b:
            self.put(c)
        self.attr = 0x07
        self.offset += 1
        if len(self.dump_line) == 16:
            self.x = 10 + 48
            for c in b" |" + bytes(c if 0x20 <= c < 0x7F else 0x2E for c in self.dump_line) + b"|":
                self.put(c)
            self.dump_line = bytearray()
            self.x = 0
            self.linefeed()


class Auto(Emulator):
    """Auto detect, after HyperTerminal's "Auto detect" emulation (the rules are
    ours, not HyperTerminal's): it starts neutral (as TTY, but an ESC
    is held, other control bytes are not shown) and becomes ANSI-BBS on the first CSI (ESC [), VT100 on
    the VT100-only ESC ( ESC ) ESC # (character sets, DECALN ...), VT52 on a VT52 cursor or erase
    command (ESC A B C D H I J K Y). The sequence that decided is then read by the new emulation; the
    choice stays until the emulation is set again. on_switch(name) is told."""
    name = "auto"
    defaults = dict(Emulator.defaults)
    DECIDE = {0x5B: "ansi", 0x28: "vt100", 0x29: "vt100", 0x23: "vt100",
              **{ord(c): "vt52" for c in "ABCDHIJKY"}}

    def __init__(self, screen, cp, reply=None, quirks=None):
        self.user_quirks = dict(quirks or {})
        self.on_switch = lambda name: None
        super().__init__(screen, cp, reply, quirks)

    def ground(self, b):
        if b == 0x1B:
            self.state = self.decide
            return
        if b < 0x20:
            self.control(b)
            return
        if b != 0x7F:
            self.put(b)

    def decide(self, b):
        self.state = self.ground
        target = self.DECIDE.get(b)
        if target is None:
            return                       # an ESC we cannot place: dropped
        self.switch(target, bytes([0x1B, b]))

    def switch(self, target, replay=b""):
        cls = EMULATIONS[target]
        self.__class__ = cls
        self.q = dict(cls.defaults, **self.user_quirks)
        if cls is Vt100 and target == "vt52":
            self.vt52 = True
        self.label = "auto:" + target
        self.state = self.ground
        for c in replay:
            self.state(c)
        self.on_switch(target)


from .emu_simple import H19, Adm3a, Adm5, Tvi925, Tvi950, Wyse50  # noqa: E402  (they build on Emulator)
from .videotex import Minitel, Prestel  # noqa: E402
from .tek import Tek  # noqa: E402

EMULATIONS = {"ansi": Ansi, "ansi-bbs": Ansi, "avatar": Avatar, "avt": Avatar, "vt100": Vt100,
              "vt102": Vt100, "vt52": Vt100, "tty": Tty, "vt220": Vt220, "vt200": Vt220, "vt320": Vt320,
              "h19": H19, "z19": H19, "heath19": H19, "debug": Debug, "debug_ascii": Debug, "hex": Debug,
              "auto": Auto, "prestel": Prestel, "viewdata": Prestel, "minitel": Minitel, "tek4010": Tek,
              "tek4014": Tek, "tek": Tek, "tvi925": Tvi925, "tvi910": Tvi925, "tvi912": Tvi925, "tvi920": Tvi925,
              "tvi950": Tvi950, "tvi955": Tvi950, "wy50": Wyse50, "wyse50": Wyse50, "wy75": Wyse50, "wy100": Wyse50,
              "adm3a": Adm3a, "adm5": Adm5}
NAMES = ("ansi", "avatar", "vt100", "vt220", "vt320", "vt52", "h19", "tvi925", "tvi950", "wy50", "adm3a", "adm5",
         "prestel", "minitel", "tek4010", "tty", "debug", "auto")
# The Telnet terminal type each announces (RFC 1091 names; DUMB for TTY)
TERM_TYPES = {"ansi": "ANSI", "avatar": "ANSI", "vt100": "VT100", "vt220": "VT220", "vt320": "VT320",
              "vt52": "VT52", "h19": "H19", "tty": "DUMB", "debug": "DUMB", "auto": "ANSI", "prestel": "VIEWDATA",
              "minitel": "MINITEL", "tek4010": "TEK4010", "tvi925": "TVI925", "tvi950": "TVI950", "wy50": "WY50",
              "adm3a": "ADM3A", "adm5": "ADM5"}


def plain_screen(screen):
    """Back to the 80x25 text screen with the VGA palette after a videotex (or graphics) emulation."""
    from dosscreen.model import VGA16
    if screen.ext is not None or (screen.cols, screen.rows) != (80, 25) or screen.graphics:
        screen.enable_ext(False)
        screen.set_mode(3, 80, 25)
    screen.palette, screen.palette_set = list(VGA16), False


def make(name, screen, cp, reply=None, quirks=None):
    try:
        cls = EMULATIONS[name.lower()]
    except KeyError:
        raise ValueError(f"unknown emulation {name!r}: one of {', '.join(NAMES)}") from None
    emu = cls(screen, cp, reply, quirks)
    if name.lower() == "vt52":
        emu.vt52 = True
    emu.label = name.lower()
    return emu
