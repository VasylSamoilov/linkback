# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""The palmtop's character set: bytes <-> Unicode, for file names, text and screen rendering. Our side is
always Unicode; the user chooses the palmtop side (--codepage); nothing is detected. `--codepage list`.

- Standard codepages (strict, Python's tables): cp437 cp850 cp852 cp866 cp1125 cp1251 koi8-u ... (STANDARD).
- The palmtop's own, from its ROM and KEYBEZ fonts: hp200lx-<set> (hp200lx-cm866 for the KEYBEZ cm866 kits,
  hp200lx-cp437, hp200lx-cm852 ...). Only these fold letters the set lacks the way the palmtop's keyboard
  kit writes them (KEYBEZ ur types Latin i for і), because that is the palmtop's convention.
- Other maps in fonts/ by their name (map-<name>.json, e.g. from KEYRUS), or a JSON file path
  {"map": {"0x80": "А", ...}}; bytes a map leaves out fall back to cp437.
- Devices' sets for names and data only (no screen font): fonts/map-device-<name>.json, e.g. zaurus.

decode()/encode() are for names and data (exact round trip). glyphs() is for the screen: control codes
show as the glyphs the PC font has for them (0x01 = ☺ ...), as DOS's TYPE shows them, except the ones the
console acts on (BEL, BS, TAB, LF, CR, and ESC when ANSI is on).
"""
import codecs
import json
import os
import unicodedata

CONTROL_GLYPHS = " ☺☻♥♦♣♠•◘○◙♂♀♪♫☼►◄↕‼¶§▬↨↑↓→←∟↔▲▼"
STANDARD = ("cp437", "cp737", "cp775", "cp850", "cp852", "cp855", "cp857", "cp858", "cp860", "cp861", "cp862",
            "cp863", "cp864", "cp865", "cp866", "cp869", "cp1125", "cp1250", "cp1251", "cp1252", "cp1253",
            "cp1254", "cp1255", "koi8-r", "koi8-u", "iso8859-5", "mac-cyrillic")
SUBST = {"‘": "'", "’": "'", "“": '"', "”": '"', "–": "-", "—": "-", "…": "...", "•": "*", "€": "EUR",
         "«": "<<", "»": ">>", " ": " ", "→": "->", "←": "<-", "✓": "v", "✗": "x",
         "і": "i", "І": "I", "ґ": "г", "Ґ": "Г"}
FONT_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "fonts")


def palmtop_sets():
    """{hp200lx-<set>: map file}: KEYBEZ maps first, then the ROM tables."""
    out = {}
    for prefix in ("keybez", "rom"):
        for f in sorted(os.listdir(FONT_DIR)) if os.path.isdir(FONT_DIR) else []:
            if f.startswith(f"map-{prefix}-") and f.endswith(".json"):
                out.setdefault("hp200lx-" + f[len(prefix) + 5:-5], os.path.join(FONT_DIR, f))
    return out


def other_maps():
    """Maps in fonts/ that are neither the palmtop's (keybez-, rom-) nor a device's: e.g. keyrus-*, by name."""
    if not os.path.isdir(FONT_DIR):
        return {}
    return {f[4:-5]: os.path.join(FONT_DIR, f) for f in sorted(os.listdir(FONT_DIR))
            if f.startswith("map-") and f.endswith(".json")
            and not f.startswith(("map-keybez-", "map-rom-", "map-device-"))}


def device_maps():
    """Character sets of devices we show no screen of (fonts/map-device-<name>.json, e.g. zaurus): for
    names and data only, so not listed with the screen codepages (list_codepages)."""
    if not os.path.isdir(FONT_DIR):
        return {}
    return {f[11:-5]: os.path.join(FONT_DIR, f) for f in sorted(os.listdir(FONT_DIR))
            if f.startswith("map-device-") and f.endswith(".json")}


def list_codepages():
    return {"palmtop (ROM/KEYBEZ fonts)": sorted(palmtop_sets()), "other maps": sorted(other_maps()),
            "standard": list(STANDARD)}


class Codepage:
    def __init__(self, name="cp437"):
        base = [bytes([b]).decode("cp437") for b in range(256)]
        screen_low = None
        given = name
        self.lx = False                      # the palmtop's own set: fold as its keyboard kit does
        sets, others = palmtop_sets(), other_maps()
        others.update(device_maps())
        if name.startswith(("keybez-", "rom-")) and "hp200lx-" + name.split("-", 1)[1] in sets:
            name = given = "hp200lx-" + name.split("-", 1)[1]      # older names of the palmtop sets
        if name in sets:
            name, self.lx = sets[name], True
        elif name in others:
            name = others[name]
        if name.replace("_", "-") in STANDARD or (not os.path.isfile(name) and _is_codec(name)):
            table = [bytes([b]).decode(name, "replace") for b in range(256)]
            self.name = name.replace("_", "-")
        elif os.path.isfile(name):
            with open(name, encoding="utf-8") as f:
                raw = json.load(f)
            m = raw.get("map", raw) if isinstance(raw, dict) else raw
            table = list(base)
            for k, v in (m.items() if isinstance(m, dict) else enumerate(m)):
                i = int(k, 0) if isinstance(k, str) else int(k)
                if 0 <= i < 256 and isinstance(v, str) and v:
                    table[i] = v[0]
            screen_low = table[:0x20] + [table[0x7F]]     # the font's own glyphs for control codes
            self.name = given if given in sets or given in others else os.path.basename(name)
            if self.lx and not self.name.startswith("hp200lx-"):
                self.name = "hp200lx-" + self.name.split("-", 1)[1]
        else:
            raise ValueError(f"unknown codepage {given!r}: see --codepage list")
        # names and data: 0x00-0x7F stay ASCII
        for b in range(0x80):
            table[b] = chr(b)
        self.table = table
        self.rev = {}
        for b, ch in enumerate(table):
            self.rev.setdefault(ch, b)
        self.screen = list(table)
        for b in range(0x20):
            g = screen_low[b] if screen_low and screen_low[b] not in ("", chr(b)) else CONTROL_GLYPHS[b]
            self.screen[b] = g if g.isprintable() else " "
        g = screen_low[0x20] if screen_low else "⌂"
        self.screen[0x7F] = g if g.isprintable() and g != "\x7f" else "⌂"

    # the palmtop's convention only (hp200lx-* sets): letters its set lacks, written as its Ukrainian
    # keyboard kit writes them (KEYBEZ ur: the [cyr] table types Latin i; cm866 has no Ґ/ґ or Cyrillic І/і)
    FOLD = {"і": "i", "І": "I", "ґ": "г", "Ґ": "Г"}

    def fold(self, text):
        if not self.lx:
            return text
        return "".join(ch if ch in self.rev else self.FOLD.get(ch, ch) for ch in text)

    def decode(self, data):
        return "".join(self.table[b] for b in data)

    def encode(self, text, errors="replace"):
        out = bytearray()
        for ch in self.fold(text):
            b = self.rev.get(ch)
            if b is None:
                b = self.rev.get(ch.upper()) if errors == "upper" else None
                if b is None:
                    if errors == "strict":
                        raise UnicodeEncodeError(self.name, text, 0, 1, f"{ch!r} not in the palmtop codepage")
                    b = 0x3F
            out.append(b)
        return bytes(out)

    def encode_lossy(self, text):
        """Text typed or sent to a device: characters the codepage lacks get a close substitute (accents
        dropped by NFKD, typographic quotes and dashes made plain, SUBST), else '?'."""
        out = bytearray()
        for ch in self.fold(text):
            b = self.rev.get(ch)
            if b is not None:
                out.append(b)
                continue
            s = SUBST.get(ch)
            if s is None:
                base = unicodedata.normalize("NFKD", ch)
                s = "".join(c for c in base if not unicodedata.combining(c)) or "?"
            out += self.encode(s)
        return bytes(out)

    def can_encode(self, text):
        return all(ch in self.rev for ch in self.fold(text))

    def glyphs(self, data):
        """Screen text for raw console output (TYPE): keeps BEL BS TAB LF CR ESC."""
        keep = {7, 8, 9, 10, 13, 27}
        return "".join(chr(b) if b in keep else self.screen[b] for b in data)


def _is_codec(name):
    if os.sep in name or name.endswith(".json"):
        return False
    try:
        codecs.lookup(name)
        return len(bytes(range(256)).decode(name, "replace")) == 256
    except LookupError:
        return False
