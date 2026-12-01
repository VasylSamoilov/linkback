# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""Build every KEYBEZ character set (all CharMapping sections of all D:\\BIN\\*.KIT) at all 4 sizes,
plus code page maps for them and for the 6 ROM font-block tables.

    python3 fonts/kits.py ROM.BIN [KEYBEZ_DIR [OUT_DIR]]

  ROM.BIN, KEYBEZ_DIR, OUT_DIR (and HP200LX_ROM, HP200LX_KEYBEZ, HP200LX_FONT_WORK) as for build.py;
  KEYBEZ_DIR holds FON.OUT (KEYBEZ.FON expanded) and every kit expanded as <NAME>.KTX (KEYBEZ.KTX,
  COUNTRY.KTX, LATIN.KTX ...). Run build.py first: this script rewrites its map-rom-* files (same rule).

Glyph sources (KEYBEZ.KIT doc, KEYBEZ.KTX lines 200-209):
  0..255   ROM font block CP437 glyphs, 256..356 ROM extra glyphs, 512.. KEYBEZ.FON chars (index-512+32).
A CharMapping lists changes to CP437 (row r, column k -> byte 16r+k); unlisted bytes keep the CP437 glyph.
Map rule: unchanged byte -> CP437 char; remapped byte -> char of the section's code page (codec), and the
glyph is checked against what the ROM tables / FON say that glyph is; disagreements are listed.
"""
import json, os, struct, sys, glob
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from fnt import find_fnts, parse
try:
    from render import sheet
except ImportError:             # no Pillow: no PNG previews
    sheet = None

ROMF = sys.argv[1] if len(sys.argv) > 1 else os.environ.get('HP200LX_ROM')
if not ROMF:
    sys.exit('usage: kits.py ROM.BIN [KEYBEZ_DIR [OUT_DIR]] (ROM.BIN: your palmtop ROM image), or set HP200LX_ROM')
D = (sys.argv[3] if len(sys.argv) > 3 else None) or os.environ.get('HP200LX_FONT_WORK') or os.getcwd()
KEYBEZ = (sys.argv[2] if len(sys.argv) > 2 else None) or os.environ.get('HP200LX_KEYBEZ') \
    or os.path.join(D, 'keybez')
os.makedirs(D, exist_ok=True)
rom = open(ROMF, 'rb').read()
H = 0x118260
hw = struct.unpack_from('<5H', rom, H)
CPT = H + hw[0]
FBASE = [H + x for x in hw[1:]]
SIZES = [(6, 8), (8, 8), (10, 11), (16, 12)]
TCP = ['cp437', 'cp850', 'cp852', 'cp860', 'cp863', 'cp865']
rtables = [list(struct.unpack_from('<128H', rom, CPT + i * 256)) for i in range(6)]
CTRL = '\u0000☺☻♥♦♣♠•◘○◙♂♀♪♫☼►◄↕‼¶§▬↨↑↓→←∟↔▲▼'

def u437(i):
    if i < 32: return CTRL[i]
    if i == 0x7F: return '⌂'
    return bytes([i]).decode('cp437')

def rom_glyph(f, i):
    w, h = SIZES[f]
    return [[(struct.unpack_from('>H', rom, FBASE[f] + (i * h + r) * 2)[0] >> (15 - x)) & 1 for x in range(w)]
            for r in range(h)]

# Unicode of ROM glyph indices (from the ROM tables, as build.py)
gu = {i: u437(i) for i in range(256)}
for t, cp in enumerate(TCP):
    for b in range(128, 256):
        g = rtables[t][b - 128]
        if g >= 256: gu.setdefault(g, bytes([b]).decode(cp))
gu[0x10C] = 'Ð'  # shared Ð/Đ glyph (cp850 D1 and cp852 D1)

fon = open(os.path.join(KEYBEZ, 'FON.OUT'), 'rb').read()
fnts = []
for o in find_fnts(fon):
    try: fnts.append((o, parse(fon, o)))
    except IndexError: pass
assert [(f['pixwidth'], f['pixheight']) for _, f in fnts] == SIZES

def parse_kit(path):
    txt = open(path, 'rb').read().decode('latin1').replace('\r', '')
    secs, cur = {}, None
    for ln in txt.split('\n'):
        s = ln.strip()
        if s.startswith('['):
            cur = s[1:s.index(']')]; secs[cur] = []
        elif cur and s and not s.startswith(';'):
            secs[cur].append(s)
    return secs

def charmap(lines):
    cm = {}
    for ln in lines:
        p = ln.split(',')
        row = int(p[0])
        for k, v in enumerate(p[1:]):
            if v.strip(): cm[row * 16 + k] = int(v)
    return cm

# collect every CharMapping section actually named in a [languages] line
kits = {}
for path in sorted(glob.glob(os.path.join(KEYBEZ, '*.KTX'))):
    kit = os.path.basename(path)[:-4] + '.KIT'
    secs = parse_kit(path)
    for ln in secs['languages']:
        p = [x.strip() for x in ln.split(',')]
        lang, cmname, cpid, lname = p[0], p[3], p[8], p[-1]
        cm = charmap(secs[cmname])
        key = cmname.lower()
        e = kits.setdefault(key, {'cm': cm, 'cpid': cpid, 'users': []})
        if e['cm'] != cm:
            raise SystemExit('charmap %s differs in %s' % (key, kit))
        e['users'].append('%s %s (%s)' % (kit, lang, lname))

# charmaps whose users the outputs summarize, naming one language: charmap -> language code
SUMMARY = {'cm866': 'ur'}

def users_text(key, users):
    """(separator, text): the kits that use a charmap, ': ', "KIT lang (name); ...", or for SUMMARY ' ',
    "the KIT <charmap> kits (incl. lang, name)"."""
    lang = SUMMARY.get(key)
    one = [u for u in users if u.split(' ')[1] == lang] if lang else []
    if not one:
        return ': ', '; '.join(users)
    kit, rest = one[0].split(' ', 1)
    return ' ', 'the %s %s kits (incl. %s)' % (kit, key, rest.replace(' (', ', ', 1).rstrip(')'))

CODEC = {'cp437': 'cp437', 'cp850': 'cp850', 'cp860': 'cp860', 'cp865': 'cp865', 'cm852': 'cp852',
         'cm866': 'cp866', 'pcgrk': 'cp737', 'pctrk': 'cp857', 'cm862': 'cp862'}

# FON glyph Unicode: from the code page of the section that uses it; k/m variants are k/m
fu = {589: 'm', 590: 'k'}
for key in ('cm866', 'pcgrk', 'cm862'):
    for b, g in kits[key]['cm'].items():
        if g >= 512 and g not in fu: fu[g] = bytes([b]).decode(CODEC[key])
for g in (354, 355, 356):  # Turkish extras, used only by pcTrk (98 İ, A6 Ğ, A7 ğ = cp857 positions)
    for b, gg in kits['pctrk']['cm'].items():
        if gg == g: gu[g] = bytes([b]).decode('cp857')

def to_bytes(rows, w):
    nb = (w + 7) // 8
    out = b''
    for bits in rows:
        v = 0
        for x in range(nb * 8): v = (v << 1) | (bits[x] if x < len(bits) else 0)
        out += v.to_bytes(nb, 'big')
    return out

def export(name, w, h, glyphs, source, note):
    data = [to_bytes(glyphs[c], w) for c in range(256)]
    hdr = struct.pack('<8I', 0x864AB572, 0, 32, 0, 256, len(data[0]), h, w)
    open(os.path.join(D, name + '.psf'), 'wb').write(hdr + b''.join(data))
    json.dump({'name': name, 'width': w, 'height': h, 'row_bytes': (w + 7) // 8,
               'bit_order': 'MSB first = leftmost pixel; rows top to bottom; glyph = height*row_bytes bytes',
               'source': source, 'note': note, 'glyphs': [d.hex() for d in data]},
              open(os.path.join(D, name + '.json'), 'w'), indent=0)
    if sheet:
        sheet({c: glyphs[c] for c in range(256)}, os.path.join(D, name + '.png'))

def glyph_uni(g):
    return fu.get(g) if g >= 512 else gu.get(g)

COMPARE = {'keybez-pctrk': 'cp437'}  # CP437 + 6 Turkish letters (taken at their cp857 positions)

def build_map(name, gidx, codec, source, extra):
    """gidx[b] = glyph index shown for byte b; unchanged (g == b) -> CP437 char."""
    m, homo, differs = {}, [], []
    for b in range(256):
        g = gidx[b]
        if g == b or b < 0x80 and g in (589, 590):
            m[b] = u437(b); continue
        std = bytes([b]).decode(codec, 'replace')
        m[b] = std
        shown = glyph_uni(g)
        if shown != std:
            rec = {'byte': '0x%02X' % b, 'char': std, 'glyph': '0x%03X' % g, 'glyph_is': shown}
            (homo if shown and shown.isalpha() and std.isalpha() else differs).append(rec)
    cmp = COMPARE.get(name, codec)
    std_dev = [{'byte': '0x%02X' % b, cmp: bytes([b]).decode(cmp, 'replace'), 'palmtop': m[b]}
               for b in range(0x80, 0x100) if m[b] != bytes([b]).decode(cmp, 'replace')]
    j = {'name': name, 'source': source, 'closest_standard': cmp,
         'note': '0x00-0x1F and 0x7F are the glyphs the palmtop draws (CP437 symbols), not control codes',
         'differs_from_standard': std_dev,
         'glyph_borrowed_from_other_letter': homo,
         'glyph_not_the_char': differs,
         'map': {'0x%02X' % b: m[b] for b in range(256)}}
    j.update(extra)
    json.dump(j, open(os.path.join(D, 'map-' + name + '.json'), 'w'), ensure_ascii=False, indent=1)
    return std_dev, differs

report = []
# 1. ROM tables (rebuilt maps with the same rule; fonts stay from build.py)
for t, cp in enumerate(TCP):
    gidx = list(range(128)) + rtables[t]
    sd, df = build_map('rom-' + cp, gidx, cp, 'ROM.BIN@0x%X (table %d of the font block at 0x%X)' % (CPT + t * 256, t + 1, H),
                       {'fonts': ['rom-%dx%d-%s' % (w, h, cp) for w, h in SIZES]})
    report.append(('rom-' + cp, cp, sd, df))

# 2. KIT CharMappings
for key, e in sorted(kits.items()):
    cm = e['cm']
    gidx = [cm.get(b, b) for b in range(256)]
    users = users_text(key, e['users'])
    names = []
    for f, (w, h) in enumerate(SIZES):
        o, fd = fnts[f]
        gl = {}
        for c in range(256):
            g = gidx[c]
            if g >= 512:
                rows = fd['glyphs'][fd['first'] + g - 512]
                gl[c] = [r + [0] * (w - len(r)) for r in rows]
            else:
                gl[c] = rom_glyph(f, g)
        name = 'keybez-%s-%dx%d' % (key, w, h)
        export(name, w, h, gl,
               'ROM.BIN@0x%X (font %d) + KEYBEZ.FON (expanded)@0x%X + [%s] CharMapping' % (FBASE[f], f + 1, o, key),
               'KEYBEZ build for%s%s. Glyph <512 from the ROM font block, >=512 = FON char (index-512+32)' % users)
        names.append(name)
    patched = {'0x%02X' % b: ('FON %d' % g if g >= 512 else 'ROM %d' % g) for b, g in sorted(cm.items())}
    sd, df = build_map('keybez-' + key, gidx, CODEC[key],
                       '[%s] CharMapping (iCodepageID %s), used by %s' % (key, e['cpid'], users[1]),
                       {'fonts': names, 'patched_bytes': patched})
    report.append(('keybez-' + key, CODEC[key], sd, df))

for name, cp, sd, df in report:
    print('%-16s vs %-6s differs at %d: %s | glyph mismatch: %s' % (
        name, cp, len(sd), ' '.join('%s=%s' % (d['byte'], d['palmtop']) for d in sd[:24]),
        ' '.join('%s(%s->%s)' % (d['byte'], d['char'], d['glyph_is']) for d in df)))
for k, e in sorted(kits.items()): print(k, e['cpid'], len(e['cm']), users_text(k, e['users'])[1])
