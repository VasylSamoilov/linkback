# fonts/

Glyph data for the screen renderers (`dosscreen/lcd.py`, `dosscreen/vga.py`, the web canvas through `llcore/screens.py`) and the codepage maps (`map-*.json`, read by `llra/codepage.py`). Each font is `<name>.psf` (PSF2, 256 glyphs) and `<name>.json` (the same glyphs as hex rows, MSB = leftmost pixel, plus where they came from).

## Open VGA set: `open-vga-<codepage>-8x<h>`

The IBM PC VGA/EGA text-mode fonts, one font per codepage and cell height (8x8, 8x14, 8x16), for every codepage `--codepage list` gives. The VGA look uses them where this copy has no MS-DOS font (`msdos-*`, converted from MS-DOS EGA.CPI, which cannot be redistributed); when `msdos-<codepage>-8x<h>` is present it still wins (`dosscreen.vga.FontSet`: msdos, a map's own font, then open-vga).

- Source: [The Ultimate Oldschool PC Font Pack](https://int10h.org/oldschool-pc-fonts/) v2.2 (2020-11-21) by VileR, `oldschool_pc_font_pack_v2.2_FULL.zip` (SHA-256 21b3c0a3770ef0afc46564760613d7b078f4fcc9ed93db4b829a440b68822e08), its bitmap fonts in `otb - Bm (linux bitmap)/`:
  - 8x16: `BmPlus_IBM_VGA_8x16.otb` and `Bm437_IBM_VGA_8x16.otb` (IBM VGA ROM 8x16)
  - 8x14: `BmPlus_IBM_VGA_8x14.otb` and `Bm437_IBM_VGA_8x14.otb` (IBM VGA ROM 8x14; the pack's EGA 8x14 is identical)
  - 8x8: `BmPlus_IBM_EGA_8x8.otb` and `Bm437_IBM_EGA_8x8.otb` (IBM EGA/VGA 8x8; the pack's VGA 9x8 has the same 8 columns, IBM BIOS 8x8 the same glyphs)
- Licence: Creative Commons Attribution-ShareAlike 4.0 International, full text in `LICENSE-oldschool-pc-font-pack.txt` (the pack's `LICENSE.TXT`, unchanged). Attribution: The Ultimate Oldschool PC Font Pack, (c) 2016-2020 VileR, https://int10h.org/oldschool-pc-fonts/. The pack's author claims no rights in the original IBM raster charsets it reproduces. The `open-vga-*` files are adapted material (the same glyphs, re-encoded per codepage as described below) and are under the same licence, CC BY-SA 4.0. They are data shipped next to the program, not part of it: the program's GPL-2.0-or-later does not cover them, and CC BY-SA 4.0 does not cover the program.
- Built by `python3 fonts/openvga.py DIR` (DIR: the pack's `otb - Bm (linux bitmap)` folder; needs fontTools at build time only). For each codepage and byte: the character is `Codepage(name).screen[byte]` (what the screen shows for that byte, 00-1F and 7F as the PC symbols), and the glyph is the font's glyph for that Unicode code point:
  - where the codepage has the same character as CP437 at that byte, the `Bm437` glyph (IBM's original form; the Plus fonts give the Greek letters at E0-EF of CP437 a redrawn Greek shape and keep IBM's forms at other code points); else the `BmPlus` glyph;
  - a byte with no character (undefined, U+FFFD, a C1 control) is blank and listed in the font's `"undefined"`;
  - a character the font has no glyph for is blank and listed in the font's `"missing"` (byte, code point, name). Nothing is substituted in the font. The renderer draws listed bytes by the usual by-Unicode lookup (another font of the same height that has the character, else `?`), and `FontSet.missing` lists them.
  - Each `.json` also has `"chars"`, the 256 characters, so the font carries its own encoding; no `map-open-*.json` is written (it would become a selectable codepage).
- Checked: `open-vga-cp437-8x{8,14,16}` equals the pack's `Bm437_IBM_*.FON` (decoded separately, by byte) at all 256 bytes. `tests/test_open_fonts.py` checks every codepage and size: chars equal the codepage's screen characters, the missing lists below, blank only where listed or a space.
- 8-dot forms: the IBM VGA draws some letters (M, T, V, W, X, Y, Z, m, v, w, x, and Cyrillic Ж М Т Ш ...) differently in its 9-dot text modes (the pack's `IBM_VGA_9x16`/`9x14`). This set uses the 8-dot forms, as the MS-DOS fonts do; the 9th column is the renderer's (C0h-DFh repeat column 8).
- Compared with the MS-DOS EGA.CPI fonts (measured, glyphs that differ): 8x16 27-34 for cp437/850/852/860/863/865, 59 in cp866, 94 in cp855, 120 in cp1251; 8x14: MS-DOS's cp437/850/860/863/865 sit one row lower (about 150 glyphs differ by that shift alone); 8x8: 91-138 per codepage. Of the Plus glyphs beyond CP437 the pack's documentation says they come partly from other code pages of the original fonts and mostly from the author's additions in the original style; it does not say which applies to Cyrillic.
- CGA: the pack's `IBM CGA` font differs from the EGA/VGA 8x8 in 4 of the 256 CP437 glyphs (♣ ♠ ☼ S) and `IBM BIOS` (the graphics-mode font) in none; no renderer here draws a CGA text ROM (graphics modes arrive as pixels, 40-column text uses the 16-line font), so no CGA set is built.

Coverage (glyphs present / bytes with a character, the same at 8x8, 8x14 and 8x16):

| codepage | present | undefined bytes | missing (byte: code point) |
|---|---|---|---|
| cp437 cp737 cp775 cp850 cp852 cp855 cp858 cp860 cp861 cp862 cp863 cp865 cp866 cp1125 koi8-r koi8-u mac-cyrillic | 256/256 | 0 | - |
| cp857 | 253/253 | 3 | - |
| cp869 | 247/247 | 9 | - |
| cp1250 | 251/251 | 5 | - |
| cp1251 | 255/255 | 1 | - |
| cp1252 | 251/251 | 5 | - |
| cp1253 | 239/239 | 17 | - |
| cp1254 | 249/249 | 7 | - |
| iso8859-5 | 224/224 | 32 (C1 controls) | - |
| cp1255 | 213/233 | 23 | Hebrew points C0-C9 CB-CD CF-D3 (U+05B0-05B9, 05BB-05BD, 05BF-05C3), FD U+200E and FE U+200F (direction marks) |
| cp864 | 163/250 | 6 | 87 Arabic: digits B0-B9 (U+0660-0669), punctuation (U+060C 061B 061F 0640 0651) and presentation forms (U+FE7D-FEFC) at 99 9A 9D 9E A2 A5 A8-AF BA-BF C1-DA DF E1-FD |
| hp200lx-cp437 -cp850 -cp852 -cp860 -cp863 -cp865 -cm852 -cm862 -cm866 -pcgrk -pctrk | 256/256 | 0 | - |
| keyrus-866 cyrwin-app866 cyrwin-woa866 parawin-eru | 256/256 | 0 | - |
| parawin-866 | 255/256 | 0 | DE U+02CB (modifier letter grave accent) |

Each font's `.json` lists its missing bytes with names; `python3 fonts/openvga.py DIR` prints this table.

## Other fonts

- `rom-*`, `keybez-*` (and their maps `map-rom-*`, `map-keybez-*`, the codepages `hp200lx-*`): the HP 200LX palmtop's own LCD fonts, converted from a palmtop ROM image and the KEYBEZ keyboard kit by `build.py` and `kits.py`. Those two scripts document how the sets were made; to run them you need your own ROM image, the expanded KEYBEZ files and two small helper modules that are not included (see the scripts' headers).
- `keyrus-*` (map `map-keyrus-866`): the KEYRUS 7.3 Cyrillic driver's built-in fonts and a user font file; each `.json` names its source.
- `map-parawin-*`, `map-cyrwin-*`: codepage tables only (byte to character, no glyphs) of the ParaWin 2.0 and CyrWin 4.0 DOS character sets; their glyphs come from the open VGA set (`open-vga-parawin-*`, `open-vga-cyrwin-*`). The fonts the maps list under `"fonts"` are not included.
- `msdos-*`: not included (MS-DOS's fonts are not redistributable). Make them from your own MS-DOS `EGA.CPI` (or `EGA2.CPI`, `EGA3.CPI`): `python3 fonts/cpi.py EGA.CPI` writes `msdos-cp<N>-8x<H>.json` and `.psf` into this folder, and the VGA look then uses them for their codepages (`--list` shows what a file holds).

Sources and licences of all the fonts: see `NOTICE` in the repository root.
