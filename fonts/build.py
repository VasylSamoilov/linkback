# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""Build the palmtop font exports and code page maps.

    python3 fonts/build.py ROM.BIN [KEYBEZ_DIR [OUT_DIR]]

  ROM.BIN     an image of your own palmtop's ROM (or HP200LX_ROM)
  KEYBEZ_DIR  the expanded KEYBEZ files FON.OUT (KEYBEZ.FON expanded) and KEYBEZ.KTX (KEYBEZ.KIT
              expanded); or HP200LX_KEYBEZ; default OUT_DIR/keybez. fonts/README.md says how to expand them.
  OUT_DIR     where the outputs go (or HP200LX_FONT_WORK); default the current directory

The helper modules next to this script: fnt.py (the Windows 2.0 .FNT resources in a .FON) and render.py
(a PNG preview sheet per font; written only when Pillow is installed).

Sources (ROM.BIN: an image of your own palmtop's ROM):
  ROM.BIN 0x118260  font block: header words (+0 cp tables, +2..+8 fonts 1-4, offsets from header),
                    6 tables of 128 LE words (glyph index for bytes 80h-FFh), 4 fonts x 357 glyphs,
                    rows big-endian 16-bit, MSB = leftmost pixel.
  ROM.BIN 0xC2E4    8x8 lower-half font the BIOS uses in its mode 20h.
  KEYBEZ.FON        (expanded) Windows 2.0 FNT x4 "CougCY", chars 32..137 = KIT index 512..617.
  KEYBEZ.KIT        (expanded) [cm866] CharMapping used by the cm866 kits (codepage 866).
Outputs in OUT_DIR: <name>.psf (PSF2), <name>.json (glyph bitmaps), map-<name>.json, <name>.png (with
Pillow) for rom-*, keybez-cm866-* and bios-mode20-8x8, and rom-fontblock-index.json (the font block's glyph
index to Unicode). This repository ships the rom-* and keybez-* fonts and maps, not bios-mode20-8x8.
"""
import json, struct, os, sys
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from fnt import find_fnts, parse
try:
    from render import sheet
except ImportError:             # no Pillow: no PNG previews
    sheet = None

ROMF = sys.argv[1] if len(sys.argv) > 1 else os.environ.get('HP200LX_ROM')
if not ROMF:
    sys.exit('usage: build.py ROM.BIN [KEYBEZ_DIR [OUT_DIR]] (ROM.BIN: your palmtop ROM image), or set HP200LX_ROM')
OUT = (sys.argv[3] if len(sys.argv) > 3 else None) or os.environ.get('HP200LX_FONT_WORK') or os.getcwd()
KEYBEZ = (sys.argv[2] if len(sys.argv) > 2 else None) or os.environ.get('HP200LX_KEYBEZ') \
    or os.path.join(OUT, 'keybez')
os.makedirs(OUT, exist_ok=True)
rom = open(ROMF, 'rb').read()
H = 0x118260
hw = struct.unpack_from('<5H', rom, H)
CPT = H + hw[0]
NG = 357
SIZES = [(6, 8), (8, 8), (10, 11), (16, 12)]
FBASE = [H + x for x in hw[1:]]
tables = [list(struct.unpack_from('<128H', rom, CPT + i * 256)) for i in range(6)]
TCP = ['cp437', 'cp850', 'cp852', 'cp860', 'cp863', 'cp865']

def rom_glyph(f, i):
    w, h = SIZES[f]
    rows = []
    for r in range(h):
        v = struct.unpack_from('>H', rom, FBASE[f] + (i * h + r) * 2)[0]
        rows.append([(v >> (15 - x)) & 1 for x in range(w)])
    return rows

# CP437 glyph names for 00-1F and 7F as displayed (IBM graphic forms)
CTRL = '\u0000☺☻♥♦♣♠•◘○◙♂♀♪♫☼►◄↕‼¶§▬↨↑↓→←∟↔▲▼'
def u437(i):
    if i < 32: return CTRL[i]
    if i == 0x7F: return '⌂'
    return bytes([i]).decode('cp437')

# Unicode of each ROM glyph index: 0-255 = CP437; 256+ derived from the tables' code pages
idx_uni = {i: u437(i) for i in range(256)}
conflicts = []
for t, cp in enumerate(TCP):
    for b in range(128, 256):
        g = tables[t][b - 128]
        u = bytes([b]).decode(cp)
        if g >= 256:
            if g in idx_uni and idx_uni[g] != u:
                conflicts.append((hex(g), idx_uni[g], u, cp, hex(b)))
            idx_uni.setdefault(g, u)

def deviations(t):
    cp = TCP[t]; dev = []
    for b in range(128, 256):
        g = tables[t][b - 128]; std = bytes([b]).decode(cp)
        if idx_uni.get(g) != std:
            dev.append({'byte': '0x%02X' % b, 'standard': std, 'shown_glyph': '0x%03X' % g, 'shown_as': idx_uni.get(g)})
    return dev

def to_bytes(rows, w):
    nb = (w + 7) // 8
    out = b''
    for bits in rows:
        v = 0
        for x in range(nb * 8):
            v = (v << 1) | (bits[x] if x < len(bits) else 0)
        out += v.to_bytes(nb, 'big')
    return out

def blank(w, h): return [[0] * w for _ in range(h)]

def export(name, w, h, glyphs, source, unicode_map=None, note=None):
    data = [to_bytes(glyphs[c], w) for c in range(256)]
    # PSF2
    hdr = struct.pack('<8I', 0x864AB572, 0, 32, 0, 256, len(data[0]), h, w)
    with open(os.path.join(OUT, name + '.psf'), 'wb') as f:
        f.write(hdr + b''.join(data))
    j = {'name': name, 'width': w, 'height': h, 'row_bytes': (w + 7) // 8,
         'bit_order': 'MSB first = leftmost pixel; rows top to bottom; glyph = height*row_bytes bytes',
         'source': source, 'glyphs': [d.hex() for d in data]}
    if note: j['note'] = note
    json.dump(j, open(os.path.join(OUT, name + '.json'), 'w'), indent=0)
    if sheet:
        sheet({c: glyphs[c] for c in range(256)}, os.path.join(OUT, name + '.png'))

def export_map(name, umap, source, extra=None):
    j = {'name': name, 'source': source,
         'note': '0x00-0x1F and 0x7F give the glyph the palmtop draws (CP437 symbols), not control codes',
         'map': {'0x%02X' % b: umap[b] for b in range(256)}}
    if extra: j.update(extra)
    json.dump(j, open(os.path.join(OUT, 'map-' + name + '.json'), 'w'), ensure_ascii=False, indent=1)

made = []
# 1. ROM font block, every size x every table
for t, cp in enumerate(TCP):
    umap = {b: idx_uni[b] for b in range(128)}
    for b in range(128, 256):
        g = tables[t][b - 128]
        # extra glyphs (>=256) take the code page's own character (one glyph may serve two, e.g. D/D-stroke);
        # a pointer into the CP437 range shows that CP437 glyph
        umap[b] = bytes([b]).decode(cp) if g >= 256 else u437(g)
    export_map('rom-%s' % cp, umap, 'ROM.BIN@0x%X (table %d of the font block at 0x%X)' % (CPT + t * 256, t + 1, H),
               {'deviations_from_python_codec': deviations(t)})
    for f, (w, h) in enumerate(SIZES):
        gl = {c: rom_glyph(f, c) for c in range(128)}
        for c in range(128, 256):
            gl[c] = rom_glyph(f, tables[t][c - 128])
        name = 'rom-%dx%d-%s' % (w, h, cp)
        export(name, w, h, gl, 'ROM.BIN@0x%X (font %d) + table ROM.BIN@0x%X' % (FBASE[f], f + 1, CPT + t * 256))
        made.append(name)

# 2. BIOS mode 20h lower-half font (ROM.BIN 0xC2E4)
gl = {}
for c in range(256):
    gl[c] = [[(rom[0xC2E4 + c * 8 + r] >> (7 - x)) & 1 for x in range(8)] for r in range(8)] if c < 128 else blank(8, 8)
export('bios-mode20-8x8', 8, 8, gl, 'ROM.BIN@0xC2E4 (128 glyphs)',
       note='BIOS lower-half font used in video mode 20h; glyphs 0x80-0xFF are blank here (upper half comes from INT 1Fh)')
made.append('bios-mode20-8x8')

# 3. KEYBEZ: FON glyphs + [cm866] CharMapping
fon = open(os.path.join(KEYBEZ, 'FON.OUT'), 'rb').read()
fnts = []
for o in find_fnts(fon):
    try: fnts.append((o, parse(fon, o)))
    except IndexError: pass
kit = open(os.path.join(KEYBEZ, 'KEYBEZ.KTX'), 'rb').read().decode('latin1').replace('\r', '')

def kit_section(name):
    lines = kit.split('\n[' + name + ']\n', 1)[1].split('\n\n', 1)[0].strip().split('\n')
    cm = {}
    for ln in lines:
        parts = ln.split(',')
        row = int(parts[0])
        for k, v in enumerate(parts[1:]):
            if v.strip():
                cm[row * 16 + k] = int(v)
    return cm

cm866 = kit_section('cm866')
fon_uni = {}
for f, (w, h) in enumerate(SIZES):
    o, fd = fnts[f]
    assert (fd['pixwidth'], fd['pixheight']) == (w, h), (fd['pixwidth'], fd['pixheight'])
    gl = {}
    for c in range(256):
        g = cm866.get(c, c)
        if g >= 512:
            rows = fd['glyphs'][fd['first'] + g - 512]
            gl[c] = [r + [0] * (w - len(r)) for r in rows]
        else:
            gl[c] = rom_glyph(f, g)
    name = 'keybez-cm866-%dx%d' % (w, h)
    export(name, w, h, gl, 'KEYBEZ.FON (expanded)@0x%X "CougCY" + ROM.BIN@0x%X (font %d) via KEYBEZ.KIT [cm866]' % (o, FBASE[f], f + 1),
           note='What the KEYBEZ cm866 kits build: glyph index <512 from the ROM font block, >=512 = FON char (index-512+32)')
    made.append(name)
    if f == 1:
        # also the FON itself (chars 32..137) for checking
        fg = {c: blank(w, h) for c in range(256)}
        for c, rows in fd['glyphs'].items():
            if c < 256: fg[c] = [r + [0] * (w - len(r)) for r in rows]
        if sheet:
            sheet(fg, os.path.join(OUT, 'keybez-fon-8x8-raw.png'))
umap = {}
for b in range(256):
    umap[b] = u437(b) if b < 128 else bytes([b]).decode('cp866')
export_map('keybez-cm866', umap, 'KEYBEZ.KIT [cm866] (iCodepageID 866) + KEYBEZ.FON',
           {'charmap_overrides': {'0x%02X' % k: v for k, v in sorted(cm866.items())},
            'glyph_shape_only': '0x6B k and 0x6D m use FON glyphs 590/589 (different k/m shapes); letters unchanged'})

json.dump({'rom_index_unicode': {'0x%03X' % k: v for k, v in sorted(idx_uni.items())},
           'conflicts': conflicts, 'tables': dict(zip(TCP, ['0x%X' % (CPT + i * 256) for i in range(6)]))},
          open(os.path.join(OUT, 'rom-fontblock-index.json'), 'w'), ensure_ascii=False, indent=1)
print('conflicts', conflicts)
print('unnamed rom indices', [hex(i) for i in range(NG) if i not in idx_uni])
for t in range(6): print(TCP[t], 'deviations', [(d['byte'], d['standard'], d['shown_as']) for d in deviations(t)])
print('\n'.join(made))
