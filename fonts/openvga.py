# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""Build the open VGA font set (open-vga-<codepage>-8x<h>) from the Ultimate Oldschool PC Font Pack.

    python3 fonts/openvga.py DIR     (DIR: the pack's bitmap fonts, from oldschool_pc_font_pack_v2.2_FULL.zip
                                      "otb - Bm (linux bitmap)/": BmPlus_IBM_VGA_8x16.otb, BmPlus_IBM_VGA_8x14.otb,
                                      BmPlus_IBM_EGA_8x8.otb and the Bm437_ files of the same three; needs fontTools)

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
IBM EGA 8x8 (the pack's VGA 9x8 has the same 8 columns, and IBM BIOS 8x8 the same glyphs).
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

SIZES = {16: "IBM_VGA_8x16", 14: "IBM_VGA_8x14", 8: "IBM_EGA_8x8"}
PACK = "The Ultimate Oldschool PC Font Pack v2.2 (2020-11-21) by VileR, https://int10h.org/oldschool-pc-fonts/"
LICENSE = "CC BY-SA 4.0 (fonts/LICENSE-oldschool-pc-font-pack.txt); adapted: re-encoded per codepage, see fonts/README.md"


def read_otb(path, cell_h):
    """{code point: rows of 0/1, 8 wide, cell_h high} from an OpenType bitmap font's one strike."""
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
        cell = [[0] * 8 for _ in range(cell_h)]
        top = ascent - by
        for r, row in enumerate(rows):
            if not 0 <= top + r < cell_h:
                raise ValueError(f"{path}: U+{cp:04X} row {top + r} outside the {cell_h}-line cell")
            for c, v in enumerate(row):
                if v and not 0 <= bx + c < 8:
                    raise ValueError(f"{path}: U+{cp:04X} column {bx + c} outside 8 dots")
                if v:
                    cell[top + r][bx + c] = 1
        out[cp] = cell
    return out


def to_bytes(rows):
    return bytes(sum(v << (7 - c) for c, v in enumerate(r)) for r in rows)


def undefined(ch):
    return ch == "�" or unicodedata.category(ch) == "Cc"


def build(name, h, plus, b437):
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
        glyphs.append(g or [[0] * 8 for _ in range(h)])
    fname = f"open-vga-{cp.name}-8x{h}"
    data = [to_bytes(g) for g in glyphs]
    with open(os.path.join(HERE, fname + ".psf"), "wb") as f:
        f.write(struct.pack("<8I", 0x864AB572, 0, 32, 0, 256, h, h, 8) + b"".join(data))
    j = {"name": fname, "width": 8, "height": h, "row_bytes": 1,
         "bit_order": "MSB first = leftmost pixel; rows top to bottom; glyph = height*row_bytes bytes",
         "source": f"{PACK}: BmPlus_{SIZES[h]} (Bm437_{SIZES[h]} where the byte holds CP437's character)",
         "license": LICENSE, "codepage": cp.name,
         "note": "byte -> chars[byte] (llra.codepage screen glyphs) -> the font's glyph for that code point; "
                 "missing: the font has no glyph (blank here); undefined: no character at that byte (blank)",
         "missing": {"0x%02X" % b: "U+%04X %s" % (ord(c), unicodedata.name(c, "?")) for b, c in missing.items()},
         "undefined": ["0x%02X" % b for b in undef],
         "chars": [cp.screen[b] for b in range(256)],
         "glyphs": [d.hex() for d in data]}
    with open(os.path.join(HERE, fname + ".json"), "w", encoding="utf-8") as f:
        json.dump(j, f, ensure_ascii=False, indent=0)
    return fname, missing, undef


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    src = sys.argv[1]
    names = [n for group in list_codepages().values() for n in group]
    table = {}
    for h, base in SIZES.items():
        plus = read_otb(os.path.join(src, f"BmPlus_{base}.otb"), h)
        b437 = read_otb(os.path.join(src, f"Bm437_{base}.otb"), h)
        for n in names:
            fname, missing, undef = build(n, h, plus, b437)
            table.setdefault(n, {})[h] = (missing, undef)
    print("| codepage | 8x8 | 8x14 | 8x16 | undefined bytes | missing (byte U+code) |")
    print("|---|---|---|---|---|---|")
    for n in names:
        cells = []
        for h in (8, 14, 16):
            missing, undef = table[n][h]
            cells.append("%d/%d" % (256 - len(undef) - len(missing), 256 - len(undef)))
        missing, undef = table[n][16]
        same = all(table[n][h][0] == missing for h in (8, 14))
        miss = " ".join("%02X U+%04X" % (b, ord(c)) for b, c in sorted(missing.items())) or "-"
        print("| %s | %s | %s | %s |%s" % (n, " | ".join(cells), len(undef), miss, "" if same else " (sizes differ)"))


if __name__ == "__main__":
    main()
