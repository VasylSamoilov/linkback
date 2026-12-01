# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""Parse Windows 2.0 .FNT resources inside a .FON (NE) file: find them by the 0x0200 version +
copyright text, decode header and glyphs (v2: char table of (width u16, offset u16), column-major
8-pixel strips).

    python3 fonts/fnt.py FILE.FON      (lists the fonts in it)

Used by build.py and kits.py for the expanded KEYBEZ.FON."""
import struct, sys

def find_fnts(d):
    out = []
    i = 0
    while True:
        i = d.find(b'(c) Copyright', i)
        if i < 0: break
        o = i - 6
        if struct.unpack_from('<H', d, o)[0] in (0x200, 0x300):
            out.append(o)
        i += 1
    return out

def parse(d, o):
    f = {}
    (f['version'], f['size']) = struct.unpack_from('<HI', d, o)
    f['copyright'] = d[o + 6:o + 66].split(b'\0')[0].decode('latin1')
    p = o + 66
    (f['type'], f['points'], f['vres'], f['hres'], f['ascent'], f['intlead'], f['extlead']) = struct.unpack_from('<7H', d, p); p += 14
    (f['italic'], f['underline'], f['strikeout']) = d[p:p + 3]; p += 3
    f['weight'] = struct.unpack_from('<H', d, p)[0]; p += 2
    f['charset'] = d[p]; p += 1
    (f['pixwidth'], f['pixheight']) = struct.unpack_from('<HH', d, p); p += 4
    f['pitch'] = d[p]; p += 1
    (f['avgwidth'], f['maxwidth']) = struct.unpack_from('<HH', d, p); p += 4
    (f['first'], f['last'], f['default'], f['break']) = d[p:p + 4]; p += 4
    f['widthbytes'] = struct.unpack_from('<H', d, p)[0]; p += 2
    (f['device'], f['face'], f['bitsptr'], f['bitsoff']) = struct.unpack_from('<4I', d, p); p += 16
    if f['version'] == 0x200:
        p += 1  # dfReserved
        n = f['last'] - f['first'] + 2
        tab = [struct.unpack_from('<HH', d, p + 4 * k) for k in range(n)]
    f['face_name'] = d[o + f['face']:o + f['face'] + 32].split(b'\0')[0].decode('latin1')
    h = f['pixheight']
    glyphs = {}
    for k in range(n - 1):
        w, off = tab[k]
        rows = []
        for r in range(h):
            bits = []
            for s in range((w + 7) // 8):
                b = d[o + off + s * h + r]
                bits += [(b >> (7 - x)) & 1 for x in range(8)]
            rows.append(bits[:w])
        glyphs[f['first'] + k] = rows
    f['glyphs'] = glyphs
    return f

if __name__ == '__main__':
    d = open(sys.argv[1], 'rb').read()
    for o in find_fnts(d):
        try:
            f = parse(d, o)
        except IndexError:
            print('0x%X: header only (FONTDIR entry)' % o); continue
        print('FNT at 0x%X v%x %r face=%s %dx%d first=%d last=%d default=%d avgw=%d maxw=%d ascent=%d charset=%d' % (
            o, f['version'], f['copyright'], f['face_name'], f['pixwidth'], f['pixheight'], f['first'], f['last'],
            f['default'], f['avgwidth'], f['maxwidth'], f['ascent'], f['charset']))
