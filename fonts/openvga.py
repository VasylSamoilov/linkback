# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""Build the open VGA font set (open-vga-<codepage>-8x<h> and -9x<h>) from the Ultimate Oldschool PC Font Pack.

    python3 fonts/openvga.py DIR     (DIR: the pack's bitmap fonts, from oldschool_pc_font_pack_v2.2_FULL.zip
                                      "otb - Bm (linux bitmap)/": BmPlus_IBM_VGA_8x16.otb, BmPlus_IBM_VGA_8x14.otb,
                                      BmPlus_IBM_EGA_8x8.otb, BmPlus_IBM_VGA_9x16.otb, BmPlus_IBM_VGA_9x14.otb,
                                      BmPlus_IBM_VGA_9x8.otb and the Bm437_ files of the same six; needs fontTools)

The pack (c) 2016-2020 VileR, https://int10h.org/oldschool-pc-fonts/, CC BY-SA 4.0 (fonts/LICENSE-oldschool-
pc-font-pack.txt). The outputs are adapted material under the same licence, see fonts/README.md.

Per codepage (every name `--codepage list` gives) and cell height 8, 14, 16: byte b shows the character
Codepage(name).screen[b] (the glyph FontSet draws for it, 00-1F and 7F as the PC's symbols), taken from the
font by its Unicode value:
  - where the codepage has the same character as CP437 at that byte, the glyph comes from the Bm437 font (IBM's
    original glyph: the Plus fonts give U+03B1 etc. a redrawn Greek letter and keep IBM's CP437 E0-EF forms at
    other code points), else from the BmPlus font;
  - a byte with no character (undefined in the codepage, U+FFFD, or a C1 control) is blank, listed in
    "undefined";
  - a character the font lacks is blank and listed in "missing" (code point and name); nothing is substituted.
Sizes: VGA 8x16 and 8x14 are the IBM VGA ROM fonts (8-dot forms; the pack's EGA 8x14 is identical), 8x8 is
IBM EGA 8x8 (IBM BIOS 8x8 has the same glyphs).
9-dot (the forms the IBM VGA shows in its 9-dot text modes): VGA 9x16, 9x14 and 9x8, 9 columns as the pack has
them. The pack's 9th column is the line-drawing repeat (column 8 = column 7) baked in per character: on the
CP437 characters at C0-DF (and in the Plus fonts on U+2581 and U+FFFD), blank elsewhere. Re-encoded, a
codepage gets each character's own column 8 wherever the character sits, so it can differ from the VGA's
byte rule (C0-DF repeat); each 9-dot font lists those bytes in "ninth_not_byte_rule". 9x8's columns 0-7
equal EGA 8x8's.
Outputs in fonts/: <name>.psf (PSF2, 256 glyphs), <name>.json (glyphs as in build.py, plus "chars",
"missing", "undefined"); a coverage table on stdout (markdown).
"""
import json
import os
import struct
import sys
import unicodedata

from fontTools.ttLib import TTFont

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
from llra.codepage import Codepage, list_codepages  # noqa: E402

SIZES = {(8, 16): "IBM_VGA_8x16", (8, 14): "IBM_VGA_8x14", (8, 8): "IBM_EGA_8x8",
         (9, 16): "IBM_VGA_9x16", (9, 14): "IBM_VGA_9x14", (9, 8): "IBM_VGA_9x8"}
PACK = "The Ultimate Oldschool PC Font Pack v2.2 (2020-11-21) by VileR, https://int10h.org/oldschool-pc-fonts/"
LICENSE = "CC BY-SA 4.0 (fonts/LICENSE-oldschool-pc-font-pack.txt); adapted: re-encoded per codepage, see fonts/README.md"


def read_otb(path, cell_h, cell_w=8):
    """{code point: rows of 0/1, cell_w wide, cell_h high} from an OpenType bitmap font's one strike."""
    f = TTFont(path)
    cmap = f.getBestCmap()
    strike = f["EBLC"].strikes[0]
    data = f["EBDT"].strikeData[0]
    placed = {}
    for ist in strike.indexSubTables:
        for gn in ist.names:
            g = data[gn]
            m = getattr(ist, "metrics", None) or g.metrics
            bx = getattr(m, "horiBearingX", getattr(m, "BearingX", 0))
            by = getattr(m, "horiBearingY", getattr(m, "BearingY", 0))
            w, h, bits = m.width, m.height, g.imageData          # bit-aligned image (formats 2, 5, 7)
            rows = [[(bits[(r * w + c) // 8] >> (7 - (r * w + c) % 8)) & 1 for c in range(w)] for r in range(h)]
            placed[gn] = (bx, by, rows)
    ascent = max(by for bx, by, rows in placed.values())       # the cell's top is the highest glyph top
    out = {}
    for cp, gn in cmap.items():
        bx, by, rows = placed[gn]
        cell = [[0] * cell_w for _ in range(cell_h)]
        top = ascent - by
        for r, row in enumerate(rows):
            if not 0 <= top + r < cell_h:
                raise ValueError(f"{path}: U+{cp:04X} row {top + r} outside the {cell_h}-line cell")
            for c, v in enumerate(row):
                if v and not 0 <= bx + c < cell_w:
                    raise ValueError(f"{path}: U+{cp:04X} column {bx + c} outside {cell_w} dots")
                if v:
                    cell[top + r][bx + c] = 1
        out[cp] = cell
    return out


def to_bytes(rows, w):
    """Rows of 0/1 as (w + 7) // 8 bytes each, MSB first = leftmost pixel."""
    rb = (w + 7) // 8
    return b"".join(sum(v << (rb * 8 - 1 - c) for c, v in enumerate(r)).to_bytes(rb, "big") for r in rows)


def undefined(ch):
    return ch == "�" or unicodedata.category(ch) == "Cc"


def build(name, w, h, plus, b437):
    cp, ref = Codepage(name), Codepage("cp437")
    glyphs, missing, undef = [], {}, []
    for b in range(256):
        ch = cp.screen[b]
        if undefined(ch) and b:
            undef.append(b)
            g = None
        elif ch == ref.screen[b] and ord(ch) in b437:
            g = b437[ord(ch)]
        else:
            g = plus.get(ord(ch))
            if g is None:
                missing[b] = ch
        glyphs.append(g or [[0] * w for _ in range(h)])
    fname = f"open-vga-{cp.name}-{w}x{h}"
    rb = (w + 7) // 8
    data = [to_bytes(g, w) for g in glyphs]
    with open(os.path.join(HERE, fname + ".psf"), "wb") as f:
        f.write(struct.pack("<8I", 0x864AB572, 0, 32, 0, 256, h * rb, h, w) + b"".join(data))
    base = SIZES[(w, h)]
    j = {"name": fname, "width": w, "height": h, "row_bytes": rb,
         "bit_order": "MSB first = leftmost pixel; rows top to bottom; glyph = height*row_bytes bytes",
         "source": f"{PACK}: BmPlus_{base} (Bm437_{base} where the byte holds CP437's character)",
         "license": LICENSE, "codepage": cp.name,
         "note": "byte -> chars[byte] (llra.codepage screen glyphs) -> the font's glyph for that code point; "
                 "missing: the font has no glyph (blank here); undefined: no character at that byte (blank)",
         "missing": {"0x%02X" % b: "U+%04X %s" % (ord(c), unicodedata.name(c, "?")) for b, c in missing.items()},
         "undefined": ["0x%02X" % b for b in undef]}
    ninth = []
    if w == 9:
        # the pack's column 8 belongs to the character; the VGA's own rule belongs to the byte (C0-DF repeat)
        ninth = [b for b, g in enumerate(glyphs)
                 if [r[8] for r in g] != [r[7] if 0xC0 <= b <= 0xDF else 0 for r in g]]
        j["ninth"] = ("9-dot forms, 9 columns as the pack has them: column 8 is the line-drawing repeat the pack "
                      "gives each character (CP437's C0-DF line drawing and blocks), not the VGA's byte rule; "
                      "ninth_not_byte_rule: the bytes where the two differ")
        j["ninth_not_byte_rule"] = ["0x%02X" % b for b in ninth]
    j["chars"] = [cp.screen[b] for b in range(256)]
    j["glyphs"] = [d.hex() for d in data]
    with open(os.path.join(HERE, fname + ".json"), "w", encoding="utf-8") as f:
        json.dump(j, f, ensure_ascii=False, indent=0)
    return fname, missing, undef, ninth


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    src = sys.argv[1]
    names = [n for group in list_codepages().values() for n in group]
    table = {}
    for (w, h), base in SIZES.items():
        plus = read_otb(os.path.join(src, f"BmPlus_{base}.otb"), h, w)
        b437 = read_otb(os.path.join(src, f"Bm437_{base}.otb"), h, w)
        for n in names:
            fname, missing, undef, ninth = build(n, w, h, plus, b437)
            table.setdefault(n, {})[(w, h)] = (missing, undef, ninth)
    print("| codepage | " + " | ".join("%dx%d" % s for s in SIZES) + " | undefined bytes | missing (byte U+code) "
          "| 9th column not the byte rule (9x16) |")
    print("|---" * (len(SIZES) + 4) + "|")
    for n in names:
        cells = []
        for s in SIZES:
            missing, undef, _ = table[n][s]
            cells.append("%d/%d" % (256 - len(undef) - len(missing), 256 - len(undef)))
        missing, undef, ninth = table[n][(8, 16)]
        same = all(table[n][s][0] == missing for s in SIZES)
        miss = " ".join("%02X U+%04X" % (b, ord(c)) for b, c in sorted(missing.items())) or "-"
        ninth = " ".join("%02X" % b for b in table[n][(9, 16)][2]) or "-"
        print("| %s | %s | %s | %s | %s |%s" % (n, " | ".join(cells), len(undef), miss, ninth,
                                                 "" if same else " (sizes differ)"))


if __name__ == "__main__":
    main()
