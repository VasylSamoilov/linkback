# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""Render a bitmap font to a 16x16 PNG sheet and a text dump (needs Pillow).
usage: render.py FILE OFFSET HEIGHT WIDTHBITS FIRST COUNT OUTBASE [msb|lsb]
Row-major, ceil(width/8) bytes per row, glyph = height rows.

build.py and kits.py use sheet() for a PNG preview next to each font they write."""
import sys
from PIL import Image, ImageDraw

def glyphs(d, off, h, w, first, count, order='msb'):
    bpr = (w + 7) // 8
    out = {}
    for i in range(count):
        rows = []
        for r in range(h):
            p = off + (i * h + r) * bpr
            v = int.from_bytes(d[p:p + bpr], 'big')
            nb = bpr * 8
            if order == 'msb':
                bits = [(v >> (nb - 1 - x)) & 1 for x in range(nb)]
            else:
                bits = [(v >> x) & 1 for x in range(nb)]
            rows.append(bits)
        out[first + i] = rows
    return out

def sheet(gl, out, scale=3):
    any_g = next(iter(gl.values()))
    h = len(any_g); w = len(any_g[0])
    cw, ch = (w + 2) * scale, (h + 2) * scale
    img = Image.new('L', (16 * cw + 24, 16 * ch + 14), 255)
    dr = ImageDraw.Draw(img)
    for i in range(16):
        dr.text((24 + i * cw, 1), '%X' % i, fill=0)
        dr.text((2, 14 + i * ch), '%X' % i, fill=0)
    for c, rows in gl.items():
        gx, gy = 24 + (c & 15) * cw, 14 + (c >> 4) * ch
        dr.rectangle([gx, gy, gx + cw - 1, gy + ch - 1], outline=200)
        for y, bits in enumerate(rows):
            for x, b in enumerate(bits):
                if b:
                    dr.rectangle([gx + (x + 1) * scale, gy + (y + 1) * scale,
                                  gx + (x + 2) * scale - 1, gy + (y + 2) * scale - 1], fill=0)
    img.save(out)

def text(gl, out, w=None):
    with open(out, 'w') as f:
        for c in sorted(gl):
            f.write('-- 0x%02X\n' % c)
            for bits in gl[c]:
                f.write(''.join('#' if b else '.' for b in bits[:w]) + '\n')

if __name__ == '__main__':
    fn, off, h, w, first, count, base = sys.argv[1:8]
    order = sys.argv[8] if len(sys.argv) > 8 else 'msb'
    d = open(fn, 'rb').read()
    gl = glyphs(d, int(off, 0), int(h), int(w), int(first, 0), int(count), order)
    sheet(gl, base + '.png')
    text(gl, base + '.txt', int(w))
