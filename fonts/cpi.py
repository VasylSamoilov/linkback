# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""Convert the screen fonts of an MS-DOS codepage information file (EGA.CPI and the like, "FONT" format)
from your own copy into msdos-cp<codepage>-8x<height> fonts for the VGA look.

    python3 fonts/cpi.py EGA.CPI [OUT_DIR]          (OUT_DIR: default this fonts/ folder)
    python3 fonts/cpi.py EGA.CPI --list

Writes <name>.psf (PSF2) and <name>.json (hex rows, MSB = leftmost pixel) for every 8-dot-wide font of
every screen codepage in the file. When present, msdos-<codepage>-8x<h> is preferred over open-vga-*
(dosscreen.vga.FontSet). The MS-DOS fonts are not redistributable: keep them in your own copy.
"""
import json
import os
import struct
import sys

HERE = os.path.dirname(os.path.abspath(__file__))


def fonts(data):
    """Yield (codepage, width, height, offset of the glyph data, glyph bytes) for each screen font."""
    if data[:8] != b"\xffFONT   ":
        raise ValueError("not an MS-DOS FONT-format .CPI file")
    fih = struct.unpack_from("<I", data, 0x13)[0]
    count = struct.unpack_from("<H", data, fih)[0]
    p = fih + 2
    for _ in range(count):
        _size, nxt, dev_type = struct.unpack_from("<HIH", data, p)
        cp = struct.unpack_from("<H", data, p + 16)[0]
        info = struct.unpack_from("<I", data, p + 24)[0]
        if dev_type == 1:                          # 1 = screen, 2 = printer
            _ver, nfonts, _len = struct.unpack_from("<HHH", data, info)
            q = info + 6
            for _ in range(nfonts):
                h, w, _ya, _xa, n = struct.unpack_from("<BBBBH", data, q)
                q += 6
                size = n * h * ((w + 7) // 8)
                yield cp, w, h, q, data[q:q + size]
                q += size
        if not nxt or nxt >= len(data):
            break
        p = nxt


def export(out, name, w, h, glyph_data, source):
    rb = (w + 7) // 8
    per = h * rb
    glyphs = [glyph_data[i * per:(i + 1) * per] for i in range(256)]
    hdr = struct.pack("<8I", 0x864AB572, 0, 32, 0, 256, per, h, w)
    with open(os.path.join(out, name + ".psf"), "wb") as f:
        f.write(hdr + b"".join(glyphs))
    j = {"name": name, "width": w, "height": h, "row_bytes": rb,
         "bit_order": "MSB first = leftmost pixel; rows top to bottom; glyph = height*row_bytes bytes",
         "source": source, "glyphs": [g.hex() for g in glyphs], "note": "MS-DOS screen font"}
    with open(os.path.join(out, name + ".json"), "w") as f:
        json.dump(j, f, indent=0)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        sys.exit(__doc__)
    path = argv[0]
    with open(path, "rb") as f:
        data = f.read()
    listing = "--list" in argv[1:]
    out = next((a for a in argv[1:] if a != "--list"), HERE)
    for cp, w, h, off, glyph_data in fonts(data):
        if w != 8 or len(glyph_data) < 256 * h:
            print("skipped: codepage %d, %dx%d" % (cp, w, h))
            continue
        name = "msdos-cp%d-8x%d" % (cp, h)
        if listing:
            print(name)
            continue
        export(out, name, w, h, glyph_data[:256 * h],
               "%s@0x%X (codepage %d, %dx%d)" % (os.path.basename(path), off, cp, w, h))
        print(name)


if __name__ == "__main__":
    main()
