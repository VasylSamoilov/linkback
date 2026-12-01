# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""Table-driven emulations of the simple escape-letter terminals the device programs offer: Heath-19 /
Zenith Z-19 (MS-DOS Kermit, Procomm) and the TeleVideo / Wyse / ADM family (Qmodem's TVI925, Procomm's
TVI 910-955, Wyse 50/75/100, ADM 3a/5). Each terminal is data: which control bytes act (CTRL), which
ESC letters do what and how many argument bytes they take (ESC), the cursor address order, the
graphics-mode character map and the keys, so that a later reading of a device program's own code can
change a cell of a table instead of the parser.

Sources: the ncurses terminfo database as installed here (infocmp h19, tvi925, tvi950, wy50, adm3a,
adm5; read 2026-11-27) for every sequence named there; the rest (marked "manual" in the tables) as the
terminals' manuals are commonly summarised (Heath H19 Operation Manual escape list, as MS-DOS Kermit's
documentation of its H19 emulation repeats it) and is an assumption until a device program is read.
"""
import collections

from .emulation import DEC_GRAPHICS, Emulator

# An ESC action that reads n argument bytes after its letter (n = -1: text up to CR)
Arg = collections.namedtuple("Arg", "action n")


# terminfo acsc gives (VT100 character, the terminal's character) pairs: here the terminal's byte ->
# the glyph of the VT100 line-drawing character
def _acsc(pairs):
    out = {}
    for i in range(0, len(pairs) - 1, 2):
        vt, own = ord(pairs[i]), ord(pairs[i + 1])
        glyph = {ord("+"): "→", ord(","): "←", ord("-"): "↑", ord("."): "↓", ord("0"): "▮",
                 ord("~"): "·"}.get(vt) or DEC_GRAPHICS.get(vt)
        if glyph:
            out[own] = glyph
    return out


class Table(Emulator):
    """The engine: subclasses fill the tables.

    CTRL   {byte: action} for control bytes beyond CR LF BS TAB BEL (an action is a method name a_NAME,
           or a (name, fixed args...) tuple)
    ESC    {char: action}, or {char: Arg(name, n)}: n argument bytes are read after the letter and
           passed on (n = -1: the text up to CR)
    CUP    "rc" or "cr": the order of ESC Y / ESC = arguments (both + 32)
    GRAPHICS  {byte: glyph} in graphics mode
    KEYS   {key name: bytes as str}
    LINES  rows of the main screen (the rest is a status line, e.g. the H19's 25th)
    """
    name = "table"
    CTRL, ESC, KEYS, GRAPHICS = {}, {}, {}, {}
    CUP = "rc"
    LINES = 24
    defaults = dict(Emulator.defaults, wrap="immediate", bce=False)

    def reset(self):
        super().reset()
        self.bottom = min(self.LINES, self.s.rows) - 1
        self.gfx = False
        self.status_line = False
        self.cr_lf = self.lf_cr = False
        self.esc_args = []

    def keymap(self, name):
        return self.KEYS.get(name)

    def ground(self, b):
        if b == 0x1B:
            self.state = self.esc
            return
        act = self.CTRL.get(b)
        if act is not None:
            return self.do(act, ())
        if b < 0x20:
            if b == 0x0D and self.cr_lf:
                self.control(0x0D)
                self.linefeed()
                return
            if b == 0x0A and self.lf_cr:
                self.x = 0
            if self.control(b):
                return
            return                   # other controls: not shown
        if b == 0x7F:
            return
        if self.gfx and b in self.GRAPHICS:
            b = self.glyph_byte(self.GRAPHICS[b])
        self.put(b)

    def esc(self, b):
        self.state = self.ground
        act = self.ESC.get(chr(b))
        if act is None:
            return
        if isinstance(act, Arg):
            self.pending, self.esc_args = act.action, []
            self.need = act.n
            if self.need == -1:          # text up to CR (a status line message)
                self.state = self.esc_text
            else:
                self.state = self.esc_arg
            return
        self.do(act, ())

    def esc_arg(self, b):
        self.esc_args.append(b)
        if len(self.esc_args) >= self.need:
            self.state = self.ground
            self.do(self.pending, tuple(self.esc_args))

    def esc_text(self, b):
        if b in (0x0D, 0x1B) or len(self.esc_args) > 200:
            self.state = self.ground
            self.do(self.pending, tuple(self.esc_args))
            return
        self.esc_args.append(b)

    def do(self, act, args):
        if isinstance(act, tuple):
            act, extra = act[0], act[1:]
            args = tuple(extra) + tuple(args)
        getattr(self, "a_" + act)(*args)

    # ---- the actions
    def a_up(self):
        self.y = max(0, self.y - 1)

    def a_down(self):
        if self.y < self.bottom:
            self.y += 1

    def a_down_scroll(self):
        self.linefeed()

    def a_right(self):
        self.x = min(self.s.cols - 1, self.x + 1)

    def a_left(self):
        self.x = max(0, self.x - 1)

    def a_home(self):
        self.x = self.y = 0

    def a_cup(self, a, b):
        r, c = (a, b) if self.CUP == "rc" else (b, a)
        r, c = r - 32, c - 32
        if r == self.LINES and self.status_line and self.LINES < self.s.rows:
            self.y, self.x = r, max(0, min(c, self.s.cols - 1))
            return
        if 0 <= r <= self.bottom and 0 <= c < self.s.cols:
            self.y, self.x = r, c

    def a_clear(self):
        self.fill(0, (self.bottom + 1) * self.s.cols)
        self.x = self.y = 0

    def a_eos(self):
        i = self.y * self.s.cols + self.x
        self.fill(i, (self.bottom + 1) * self.s.cols)

    def a_bos(self):
        self.fill(0, self.y * self.s.cols + self.x + 1)

    def a_eol(self):
        self.erase_line(0)

    def a_bol(self):
        self.erase_line(1)

    def a_line(self):
        self.erase_line(2)

    def a_il(self):
        self.insert_lines(1)

    def a_dl(self):
        self.delete_lines(1)

    def a_ich(self):
        self.insert_chars(1)

    def a_dch(self):
        self.delete_chars(1)

    def a_insert(self, on=True):
        self.insert = on

    def a_ri(self):
        self.reverse_index()

    def a_save(self):
        self.save_cursor()

    def a_restore(self):
        self.restore_cursor()

    def a_rev(self, on=True):
        self.reverse = on
        self._attr()

    def a_gfx(self, on=True):
        self.gfx = on

    def a_wrap(self, on=True):
        self.autowrap = on

    def a_reset(self):
        self.reset()
        self.a_clear()

    def a_answer(self, text):
        self.answer(text)

    def a_cpr(self):
        """Cursor position report as ESC Y row col (+32), the H19's ESC n answer."""
        self.answer("\x1bY%c%c" % (self.y + 32, self.x + 32))

    def a_tab_set(self):
        self.tabs.add(self.x)

    def a_tabs_clear(self):
        self.tabs.clear()

    def a_backtab(self):
        self.x = max((t for t in self.tabs if t < self.x), default=0)

    def a_cursor(self, on=True):
        self.s.cursor_visible = on

    def a_ignore(self, *args):
        pass


class H19(Table):
    """Heath H19 / Zenith Z-19 in its own (VT52-like) mode: 80x24 plus the 25th line (enabled with ESC x 1),
    ESC Y row col addressing, insert-character mode, graphics mode (ESC F / G) with the H19's own map.
    terminfo h19: clear ESC E, home ESC H, cuu/cud/cuf/cub ESC A B C D (and BS), ed ESC J, el ESC K, dch1
    ESC N, ri ESC I, smir ESC @, rmir ESC O, smso ESC p, rmso ESC q, smacs ESC F, rmacs ESC G, cvvis ESC x 4,
    cnorm ESC y 4, tsl/fsl ESC j ESC x 5 ... ESC k ESC y 5 (save, cursor off, restore, on), its acsc; keys
    F1-F5 ESC S..W, blue/red/white (F6-F8 here) ESC P Q R. From the manual (an assumption): ESC b erase to
    the beginning of the display, ESC l erase the line, ESC o erase to its beginning, ESC L / M insert /
    delete line, ESC n cursor position report (ESC Y r c), ESC Z identify (ESC / K), ESC z reset, ESC x / y
    modes 1 (25th line), 5 (cursor off), 8 (LF on CR), 9 (CR on LF), ESC v / w wrap on / off; keypad,
    keyboard, hold-screen and baud-rate escapes are taken and ignored. Not done: ESC < (the H19's ANSI
    mode: use vt100), the keypad's shifted and alternate codes."""
    name = "h19"
    LINES = 24
    CTRL = {}
    ESC = {"A": "up", "B": "down", "C": "right", "D": "left", "H": "home", "I": "ri", "J": "eos", "K": "eol",
           "E": "clear", "b": "bos", "l": "line", "o": "bol", "L": "il", "M": "dl", "N": "dch",
           "@": ("insert", True), "O": ("insert", False), "j": "save", "k": "restore", "n": "cpr",
           "p": ("rev", True), "q": ("rev", False), "F": ("gfx", True), "G": ("gfx", False),
           "x": Arg("mode_set", 1), "y": Arg("mode_reset", 1), "z": "reset", "Z": ("answer", "\x1b/K"),
           "Y": Arg("cup", 2), "v": ("wrap", True), "w": ("wrap", False), "[": "ignore", "\\": "ignore",
           "=": "ignore", ">": "ignore", "t": "ignore", "u": "ignore", "{": "ignore", "}": "ignore",
           "r": Arg("ignore", 1), "<": "ignore"}
    GRAPHICS = _acsc("+h.kaiggjdkclfmenbozqas{tvutvuwsx`~^")
    KEYS = {"up": "\x1bA", "down": "\x1bB", "right": "\x1bC", "left": "\x1bD", "home": "\x1bH",
            "f1": "\x1bS", "f2": "\x1bT", "f3": "\x1bU", "f4": "\x1bV", "f5": "\x1bW", "f6": "\x1bP",
            "f7": "\x1bQ", "f8": "\x1bR", "bs": "\x08", "del": "\x7f", "ins": "\x1b@", "enter": "\r",
            "tab": "\t", "esc": "\x1b"}

    def a_mode_set(self, m):
        self._mode(m, True)

    def a_mode_reset(self, m):
        self._mode(m, False)

    def _mode(self, m, on):
        c = chr(m)
        if c == "1":
            self.status_line = on
            if not on:
                self.fill(self.LINES * self.s.cols, self.s.rows * self.s.cols)
        elif c == "5":
            self.s.cursor_visible = not on
        elif c == "8":
            self.cr_lf = on
        elif c == "9":
            self.lf_cr = on
        # 2 key click, 3 hold screen, 4 block cursor, 6 keypad shifted, 7 keypad alternate: no effect here

    def put(self, b):
        if self.y >= self.LINES:          # the 25th line: no wrap, no scroll
            i = self.y * self.s.cols + self.x
            self.s.chars[i], self.s.attrs[i] = b, self.attr
            self.x = min(self.x + 1, self.s.cols - 1)
            return
        super().put(b)


# ---- the TeleVideo / Wyse / ADM family: control-key cursor moves, ESC = row col, ESC letters for edits

def _fkeys(n):
    """F1..Fn as these terminals send them: SOH, '@' + n - 1, CR (terminfo kf1=^A@\\r ...)."""
    return {f"f{i}": "\x01%c\r" % (0x40 + i - 1) for i in range(1, n + 1)}


ADM_CTRL = {0x0B: "up", 0x0C: "right", 0x1A: "clear", 0x1E: "home"}
ADM_KEYS = {"up": "\x0b", "down": "\n", "right": "\x0c", "left": "\x08", "bs": "\x08", "enter": "\r",
            "tab": "\t", "esc": "\x1b", "del": "\x7f"}


class Adm3a(Table):
    """Lear Siegler ADM-3a (terminfo adm3a): ^K up, ^L right, BS left, LF down, ^Z clear, ^^ home, ESC = row
    col; nothing else."""
    name = "adm3a"
    CTRL = ADM_CTRL
    ESC = {"=": Arg("cup", 2)}
    KEYS = ADM_KEYS


class Adm5(Adm3a):
    """ADM-5 (terminfo adm5): the ADM-3a plus ESC Y erase to the end of the screen, ESC T to the end of
    the line, ESC G standout (terminfo gives the same ESC G for on and off: a toggle here, an assumption);
    Home sends ^^."""
    name = "adm5"
    ESC = {"=": Arg("cup", 2), "Y": "eos", "T": "eol", "G": "rev_toggle"}
    KEYS = dict(ADM_KEYS, home="\x1e")

    def a_rev_toggle(self):
        self.a_rev(not self.reverse)


class Tvi925(Table):
    """TeleVideo 925 (Qmodem's TVI925, Procomm's TVI 925; terminfo tvi925): ^K up, ^V down, ^L right, BS
    left, ^Z clear, ^^ home, ESC = row col, ESC E / R insert / delete line, ESC Q / W insert / delete
    character, ESC Y / T erase to the end of the page / line, ESC I back tab, ESC 1 / 3 set / clear tabs,
    ESC j reverse linefeed, ESC G n attributes (n - 30h: 1 blank, 2 blink, 4 reverse, 8 underline; 70h
    and up: dim), ESC . n cursor style, ESC f text CR / ESC g / ESC h the status line (taken, not shown),
    ESC b / d screen reverse and normal (ignored), ESC l / " keyboard lock (ignored). F1-F10 ^A @..I CR.
    A limit: on the terminal an ESC G attribute takes a cell (terminfo xmc#1, a "magic cookie"); here it
    is a plain attribute change that takes none."""
    name = "tvi925"
    CTRL = {0x0B: "up", 0x16: "down", 0x0C: "right", 0x1A: "clear", 0x1E: "home"}
    ESC = {"=": Arg("cup", 2), "E": "il", "R": "dl", "Q": "ich", "W": "dch", "Y": "eos", "T": "eol", "y": "eos",
           "t": "eol", "I": "backtab", "1": "tab_set", "3": "tabs_clear", "j": "ri", "G": Arg("attr", 1),
           ".": Arg("ignore", 1), "f": Arg("ignore", -1), "g": "ignore", "h": "ignore", "b": "ignore",
           "d": "ignore", "l": "ignore", '"': "ignore", "*": "clear", "+": "clear", ":": "clear",
           ")": "ignore", "(": "ignore", "&": "ignore", "'": "ignore"}
    KEYS = {"up": "\x0b", "down": "\x16", "right": "\x0c", "left": "\x08", "home": "\x1e", "ins": "\x1bQ",
            "del": "\x1bW", "bs": "\x08", "enter": "\r", "tab": "\t", "backtab": "\x1bI", "esc": "\x1b",
            **_fkeys(10)}

    def a_attr(self, n):
        bits = (n - 0x30) & 0x0F if n < 0x70 else (n - 0x70) & 0x0F
        self.conceal, self.blink = bool(bits & 1), bool(bits & 2)
        self.reverse, self.underline = bool(bits & 4), bool(bits & 8)
        self.fg = 7
        self.bold = False
        if n >= 0x70:
            self.fg = 0
            self.bold = True                  # dim: dark grey (intensity bit on black)
        self._attr()


class Tvi950(Tvi925):
    """TeleVideo 950 (Procomm's TVI 950; terminfo tvi950): the 925's set with LF down (not ^V on
    output), ESC * clear, ESC y / t erase, ESC q / r insert mode on / off, ESC $ / % graphics on / off
    (its acsc), the deferred wrap (xenl), F1-F11. Not done: split screens, the function-key programming
    (ESC | ...), pages, the 950's protected fields."""
    name = "tvi950"
    defaults = dict(Table.defaults, wrap="deferred")
    CTRL = {0x0B: "up", 0x0C: "right", 0x1A: "clear", 0x1E: "home", 0x16: "down"}
    ESC = dict(Tvi925.ESC, q=("insert", True), r=("insert", False), **{"$": ("gfx", True), "%": ("gfx", False)})
    GRAPHICS = _acsc("jHkGlFmEnIqKtMuLvOwNxJ")
    KEYS = dict(Tvi925.KEYS, **_fkeys(11))


class Wyse50(Tvi925):
    """Wyse 50 (Procomm's Wyse 50, MS-DOS Kermit's Wyse-50; terminfo wy50): the TVI-compatible set with LF
    down, ESC + clear, ESC ` n display modes (` 0 / ` 1 cursor off / on; the rest taken), ESC H ^B / ^C
    graphics on / off (its acsc), ESC A n m field attributes (taken, not shown); keys F1-F16 ^A @..O CR,
    PgUp ESC J, PgDn ESC K. The Wyse 75 and 100 are close to it (taken as the same here: an
    assumption)."""
    name = "wy50"
    CTRL = {0x0B: "up", 0x0C: "right", 0x1A: "clear", 0x1E: "home"}
    ESC = dict(Tvi925.ESC, **{"+": "clear", "`": Arg("display", 1), "H": Arg("gfx_code", 1),
                              "A": Arg("ignore", 2)})
    GRAPHICS = _acsc("a;j5k3l2m1n8q:t4u9v=w0x6")
    KEYS = dict(Tvi925.KEYS, down="\n", pgup="\x1bJ", pgdn="\x1bK", **_fkeys(16))

    def a_display(self, n):
        if n in (0x30, 0x31):
            self.s.cursor_visible = n == 0x31

    def a_gfx_code(self, n):
        if n in (0x02, 0x03):
            self.gfx = n == 0x02
