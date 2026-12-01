# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""US keyboard: characters and key names -> (char, scan, shift state) as the BIOS keyboard buffer holds them.

RCDOS's default key path (BIOS buffer, docs/protocols/laplink6-remote-control.md §4) stores scan << 8 | char, so the viewer
sends the exact BIOS pair: ASCII + scan for normal keys, 00 (or E0) + scan for function and cursor keys.
"""

SHIFT, CTRL, ALT = 0x02, 0x04, 0x08     # BIOS 40:17 bits (left shift)

_ROWS = [
    (0x02, "1!"), (0x03, "2@"), (0x04, "3#"), (0x05, "4$"), (0x06, "5%"), (0x07, "6^"), (0x08, "7&"),
    (0x09, "8*"), (0x0A, "9("), (0x0B, "0)"), (0x0C, "-_"), (0x0D, "=+"), (0x1A, "[{"), (0x1B, "]}"),
    (0x27, ";:"), (0x28, "'\""), (0x29, "`~"), (0x2B, "\\|"), (0x33, ",<"), (0x34, ".>"), (0x35, "/?"),
    (0x39, "  "),
]
_LETTERS = "qwertyuiop", 0x10, "asdfghjkl", 0x1E, "zxcvbnm", 0x2C

CHARS = {}
for scan, pair in _ROWS:
    CHARS[pair[0]] = (ord(pair[0]), scan, 0)
    if pair[1] != pair[0]:
        CHARS[pair[1]] = (ord(pair[1]), scan, SHIFT)
for i in range(0, len(_LETTERS), 2):
    row, first = _LETTERS[i], _LETTERS[i + 1]
    for k, ch in enumerate(row):
        CHARS[ch] = (ord(ch), first + k, 0)
        CHARS[ch.upper()] = (ord(ch.upper()), first + k, SHIFT)
        CHARS[chr(ord(ch) - 0x60)] = (ord(ch) - 0x60, first + k, CTRL)        # Ctrl+letter
CHARS["\r"] = (0x0D, 0x1C, 0)
CHARS["\n"] = (0x0D, 0x1C, 0)
CHARS["\t"] = (0x09, 0x0F, 0)
CHARS["\b"] = (0x08, 0x0E, 0)
CHARS["\x1b"] = (0x1B, 0x01, 0)

# named keys: (char, scan, extended)
NAMED = {
    "enter": (0x0D, 0x1C, False), "esc": (0x1B, 0x01, False), "tab": (0x09, 0x0F, False),
    "backspace": (0x08, 0x0E, False), "space": (0x20, 0x39, False),
    "up": (0xE0, 0x48, True), "down": (0xE0, 0x50, True), "left": (0xE0, 0x4B, True),
    "right": (0xE0, 0x4D, True), "home": (0xE0, 0x47, True), "end": (0xE0, 0x4F, True),
    "pgup": (0xE0, 0x49, True), "pgdn": (0xE0, 0x51, True), "ins": (0xE0, 0x52, True),
    "del": (0xE0, 0x53, True),
}
for n in range(1, 11):
    NAMED["f%d" % n] = (0, 0x3A + n, False)
NAMED["f11"] = (0, 0x85, False)
NAMED["f12"] = (0, 0x86, False)


_ESC = {"r": "\r", "n": "\n", "t": "\t", "e": "\x1b", "b": "\b", "\\": "\\"}


def unescape(text):
    """Backslash escapes as typed on a shell command line: \\r \\n \\t \\e \\b \\\\ and \\xNN."""
    out = []
    i = 0
    while i < len(text):
        c = text[i]
        if c == "\\" and i + 1 < len(text):
            n = text[i + 1]
            if n in _ESC:
                out.append(_ESC[n])
                i += 2
                continue
            hx = text[i + 2:i + 4]
            if n == "x" and len(hx) == 2 and all(h in "0123456789abcdefABCDEF" for h in hx):
                out.append(chr(int(hx, 16)))
                i += 4
                continue
        out.append(c)
        i += 1
    return "".join(out)


def parse_keys(text):
    """A string with {name} escapes ({enter}, {f1}, {up}, {{ for a brace) -> [(char, scan, extended, shift)]."""
    out = []
    i = 0
    while i < len(text):
        c = text[i]
        if c == "{":
            if text.startswith("{{", i):
                out.append((ord("{"), 0x1A, False, SHIFT))
                i += 2
                continue
            j = text.index("}", i)
            name = text[i + 1:j].lower()
            if name not in NAMED:
                raise ValueError("unknown key {%s}" % name)
            ch, scan, ext = NAMED[name]
            out.append((ch, scan, ext, 0))
            i = j + 1
            continue
        if c not in CHARS:
            raise ValueError("no key for %r" % c)
        ch, scan, sh = CHARS[c]
        out.append((ch, scan, False, sh))
        i += 1
    return out
