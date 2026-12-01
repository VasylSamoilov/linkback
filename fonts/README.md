# fonts/

Glyph data for the screen renderers (`dosscreen/lcd.py`, `dosscreen/vga.py`, the web canvas through `llcore/screens.py`) and the codepage maps (`map-*.json`, read by `llra/codepage.py`). Each font is `<name>.psf` (PSF2, 256 glyphs) and `<name>.json` (the same glyphs as hex rows, MSB = leftmost pixel, plus where they came from).

## Open VGA set: `open-vga-<codepage>-8x<h>` and `open-vga-<codepage>-9x<h>`

The IBM PC VGA/EGA text-mode fonts, one font per codepage and cell (8-dot: 8x8, 8x14, 8x16; 9-dot: 9x8, 9x14, 9x16), for every codepage `--codepage list` gives. The VGA look (the bare VGA) always uses the 9-dot ones. The VGA + DOS codepage and EGA looks use the 8-dot ones where this copy has no MS-DOS font (`msdos-*`, converted from MS-DOS EGA.CPI, which cannot be redistributed); when `msdos-<codepage>-8x<h>` is present it wins there (`dosscreen.vga.FontSet`: msdos, a map's own font, then open-vga).

- Source: [The Ultimate Oldschool PC Font Pack](https://int10h.org/oldschool-pc-fonts/) v2.2 (2020-11-21) by VileR, `oldschool_pc_font_pack_v2.2_FULL.zip` (SHA-256 21b3c0a3770ef0afc46564760613d7b078f4fcc9ed93db4b829a440b68822e08), its bitmap fonts in `otb - Bm (linux bitmap)/`:
  - 8x16: `BmPlus_IBM_VGA_8x16.otb` and `Bm437_IBM_VGA_8x16.otb` (IBM VGA ROM 8x16)
  - 8x14: `BmPlus_IBM_VGA_8x14.otb` and `Bm437_IBM_VGA_8x14.otb` (IBM VGA ROM 8x14; the pack's EGA 8x14 is identical)
  - 8x8: `BmPlus_IBM_EGA_8x8.otb` and `Bm437_IBM_EGA_8x8.otb` (IBM EGA/VGA 8x8; IBM BIOS 8x8 has the same glyphs)
  - 9x16, 9x14, 9x8: `BmPlus_IBM_VGA_9x16.otb`, `BmPlus_IBM_VGA_9x14.otb`, `BmPlus_IBM_VGA_9x8.otb` and the `Bm437_` files of the same three (the IBM VGA in its 9-dot text modes)
- Licence: Creative Commons Attribution-ShareAlike 4.0 International, full text in `LICENSE-oldschool-pc-font-pack.txt` (the pack's `LICENSE.TXT`, unchanged). Attribution: The Ultimate Oldschool PC Font Pack, (c) 2016-2020 VileR, https://int10h.org/oldschool-pc-fonts/. The pack's author claims no rights in the original IBM raster charsets it reproduces. The `open-vga-*` files are adapted material (the same glyphs, re-encoded per codepage as described below) and are under the same licence, CC BY-SA 4.0. They are data shipped next to the program, not part of it: the program's GPL-2.0-or-later does not cover them, and CC BY-SA 4.0 does not cover the program.
- Built by `python3 fonts/openvga.py DIR` (DIR: the pack's `otb - Bm (linux bitmap)` folder; needs fontTools at build time only). For each codepage and byte: the character is `Codepage(name).screen[byte]` (what the screen shows for that byte, 00-1F and 7F as the PC symbols), and the glyph is the font's glyph for that Unicode code point:
  - where the codepage has the same character as CP437 at that byte, the `Bm437` glyph (IBM's original form; the Plus fonts give the Greek letters at E0-EF of CP437 a redrawn Greek shape and keep IBM's forms at other code points); else the `BmPlus` glyph;
  - a byte with no character (undefined, U+FFFD, a C1 control) is blank and listed in the font's `"undefined"`;
  - a character the font has no glyph for is blank and listed in the font's `"missing"` (byte, code point, name). Nothing is substituted in the font. The renderer draws listed bytes by the usual by-Unicode lookup (another font of the same height that has the character, else `?`), and `FontSet.missing` lists them.
  - Each `.json` also has `"chars"`, the 256 characters, so the font carries its own encoding; no `map-open-*.json` is written (it would become a selectable codepage).
- Checked: `open-vga-cp437-8x{8,14,16}` and `open-vga-cp437-9x{8,14,16}` (all 9 columns) equal the pack's `Bm437_IBM_*.FON` (decoded separately, by byte) at all 256 bytes. `tests/test_open_fonts.py` checks every codepage and size: chars equal the codepage's screen characters, the missing lists below, blank only where listed or a space.
- 9-dot forms: in its 9-dot text modes the IBM VGA draws some characters differently from its 8-dot font (measured in CP437, columns 0-7: at 16 lines `0 M T V W X Y Z m v w x ¢ ¥ ¼ ½ æ ₧ ↔`, at 14 lines `" + - M T V W X Y Z m v w ¢ ¥ ± æ ÷ ₧ ↔`, at 8 lines none); the pack's Plus fonts do the same for other scripts (Cyrillic Ж М Т Ф Х Ш Щ Ю Я д ж м т ф х ш щ ю я and others, Greek, Latin extensions). The `9x<h>` fonts carry these forms, 9 columns wide (PSF2 width 9; `.json` `row_bytes` 2).
- The 9th column: in the pack it is the VGA's line-drawing repeat (column 8 = column 7) given to each character that has it, the CP437 line drawing and blocks at C0h-DFh (and in the Plus fonts U+2581 and U+FFFD), blank for every other character. A real VGA applies the repeat by byte (C0h-DFh). On the CP437-layout codepages (cp437, cp850, cp866, cp1125, ...) the two agree at every byte (at 8 lines cp850, cp857 and cp858 excepted: Î at D7h). Elsewhere they differ: in KOI8-U the line drawing at 80h-BFh joins with the pack's column and has gaps with the byte rule, and the letters at C0h-DFh (ж м ш ...), which the 9-dot forms draw up to column 7, stay apart with the pack's column and run into the next letter with the byte rule. The `9x<h>` fonts keep the pack's column; each lists the bytes where it is not the byte rule in `"ninth_not_byte_rule"` (table below). The renderer draws a 9-dot font's own 9th column and gives an 8-dot font (MS-DOS's, a map's own) the byte rule, once (`dosscreen.vga.FontSet` with 9 dots; the web canvas gets the same 9-wide table from `/api/font`).
- The MS-DOS EGA.CPI fonts have only 8-dot forms (measured: where the 9-dot form differs they match the 8-dot form or neither, never the 9-dot one); MS-DOS loads them into the VGA as they are, which is what the VGA + DOS codepage look shows (8-dot forms in 9-dot cells); the VGA look shows the bare VGA's 9-dot forms instead.
- Compared with the MS-DOS EGA.CPI fonts (measured, glyphs that differ): 8x16 27-34 for cp437/850/852/860/863/865, 59 in cp866, 94 in cp855, 120 in cp1251; 8x14: MS-DOS's cp437/850/860/863/865 sit one row lower (about 150 glyphs differ by that shift alone); 8x8: 91-138 per codepage. Of the Plus glyphs beyond CP437 the pack's documentation says they come partly from other code pages of the original fonts and mostly from the author's additions in the original style; it does not say which applies to Cyrillic.
- CGA: the pack's `IBM CGA` font differs from the EGA/VGA 8x8 in 4 of the 256 CP437 glyphs (♣ ♠ ☼ S) and `IBM BIOS` (the graphics-mode font) in none; no renderer here draws a CGA text ROM (graphics modes arrive as pixels, 40-column text uses the 16-line font), so no CGA set is built.

Coverage (glyphs present / bytes with a character, the same at all six cells: 8x8, 8x14, 8x16, 9x8, 9x14, 9x16):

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

9-dot fonts, bytes whose 9th column is not the VGA's byte rule (`ninth_not_byte_rule`; at C0h-DFh a character that touches column 7 but has no repeat, elsewhere line drawing that has it):

| codepage | 9x16 | 9x14 | 9x8 |
|---|---|---|---|
| cp437 cp737 cp860 cp861 cp862 cp863 cp865 cp866 cp1125 cp1255, hp200lx-cp437 -cp860 -cp863 -cp865 -cm862 -cm866 -pcgrk -pctrk, keyrus-866, cyrwin-app866, cyrwin-woa866 | - | - | - |
| cp850, hp200lx-cp850 | - | - | D7 |
| cp852, hp200lx-cp852, hp200lx-cm852 | D4 DD | D4 DD | D4 D7 |
| cp775 | CF | - | CF D0 |
| cp855 | D2 D3 DE | D2 D3 DE | - |
| cp857 | - | - | D7 |
| cp858 | D5 | D5 | D7 |
| cp864 | 85 87 89 8A 8B 8D 8E (line drawing), C0 | the same and DD | 85 87 89 8A 8B 8D 8E |
| cp869 | D0-D4 | D0-D4 | - |
| cp1250 | DD DE | DD DE | C5 C8 CE D6 |
| cp1251 | C4 C6 CC D2 D4 D5 D8-DB DE DF | the same | C4 D9 |
| cp1252 | DD | DD | CE D6 |
| cp1253 | C6 CC D4-D8 DB | the same | C0 |
| cp1254 | - | - | CE D6 |
| koi8-r | line drawing 80 82 84 86 88-8D 8F A0 A2 A4 A5 A9-AB AF B0 B1 B6-BE; C0 C4 C6 C8 CD D1 D4 D6 D9 DB DD | the same without C8 | the line drawing and DD |
| koi8-u | as koi8-r without A4 B6 B7 BD (Ukrainian letters there) | the same without C8 | the line drawing and DD |
| iso8859-5 | C2 C4 C5 C8-CB CE CF D4 D6 DC | the same | C9 |
| mac-cyrillic | C3 C4 C9 D1 DA-DC DF | the same and D6 | C3 C4 C7 C8 C9 D1 DC |
| parawin-866 | D0 DB DF | D0 DB DF | D0-D3 D8 D9 DB DF |
| parawin-eru | C7 CF D2-D5 D8 DB | the same | D3 |

Each font's `.json` lists its missing bytes with names (and a 9-dot font its `ninth_not_byte_rule` bytes); `python3 fonts/openvga.py DIR` prints the coverage table with the 9x16 column of the 9th-column table.

## Other fonts

- `rom-*`, `keybez-*` (and their maps `map-rom-*`, `map-keybez-*`, the codepages `hp200lx-*`): the HP 200LX palmtop's own LCD fonts, converted from a palmtop ROM image and the KEYBEZ keyboard kits by `build.py` and `kits.py` (with their helpers `fnt.py` and `render.py`); see "Rebuilding the palmtop fonts" below.
- `keyrus-*` (map `map-keyrus-866`): the KEYRUS 7.3 Cyrillic driver's built-in fonts and a user font file; each `.json` names its source.
- `map-parawin-*`, `map-cyrwin-*`: codepage tables only (byte to character, no glyphs) of the ParaWin 2.0 and CyrWin 4.0 DOS character sets; their glyphs come from the open VGA set (`open-vga-parawin-*`, `open-vga-cyrwin-*`). The fonts the maps list under `"fonts"` are not included.
- `msdos-*`: not included (MS-DOS's fonts are not redistributable). Make them from your own MS-DOS `EGA.CPI` (or `EGA2.CPI`, `EGA3.CPI`): `python3 fonts/cpi.py EGA.CPI` writes `msdos-cp<N>-8x<H>.json` and `.psf` into this folder, and the VGA + DOS codepage and EGA looks then use them for their codepages (`--list` shows what a file holds).

Sources and licences of all the fonts: see `NOTICE` in the repository root.

## Rebuilding the palmtop fonts (`build.py`, `kits.py`)

The `rom-*` and `keybez-*` fonts and maps here were made by these two scripts. To make them yourself you need files from your own HP 200LX:

- **The ROM image** (`ROM.BIN`): an image of the palmtop's whole system ROM (4 MB). `build.py` reads the LCD font block at offset 0x118260 (6 codepage tables, 4 fonts of 357 glyphs: 6x8, 8x8, 10x11, 16x12) and the BIOS's mode-20h 8x8 font at 0xC2E4; the fonts' `.json` `"source"` names these offsets.
- **The KEYBEZ kit files** from the palmtop's `D:\BIN`: `KEYBEZ.FON` (the extra Cyrillic, Greek and Hebrew glyphs, a Windows 2.0 bitmap font) and the keyboard kits `*.KIT` (`KEYBEZ.KIT`, `COUNTRY.KIT`, `LATIN.KIT`, `NORDIC.KIT`, `BELGIUM.KIT`, `ACOUNTRY.KIT`, `ALATIN.KIT`, `ANORDIC.KIT`, as many as your palmtop has). linkback itself can fetch them, e.g. `python3 -m llra -p /dev/ttyUSB0 get 'D:\BIN\KEYBEZ.FON' keybez/`.
- **Expanding them**: these files are stored compressed (they start with the letters `Xine`); the palmtop expands them with its own `XINE.COM` (also in `D:\BIN`; KEYBEZ calls it the first time it is used, the kit's own notes say). Run it in DOS, on the palmtop or in DOSBox-X, with the compressed file and a new file name; it prints `decompressing ... into ...`:

      XINE KEYBEZ.FON FON.OUT
      XINE KEYBEZ.KIT KEYBEZ.KTX
      XINE COUNTRY.KIT COUNTRY.KTX          (and so on for every kit: NAME.KIT -> NAME.KTX)

  Put `FON.OUT` and the `*.KTX` files into one folder (KEYBEZ_DIR below). An expanded kit is plain text (`International support of the HP100LX ...`).
- Python 3; Pillow (`python3-pil`) only for the optional PNG preview sheets (without it the scripts write no `.png`).

Then, `build.py` first (the ROM fonts, the ROM maps, `keybez-cm866-*`), `kits.py` second (every kit's character set at all four sizes, and the ROM maps again with the same rule):

    python3 fonts/build.py ROM.BIN KEYBEZ_DIR OUT_DIR
    python3 fonts/kits.py ROM.BIN KEYBEZ_DIR OUT_DIR

(or set `HP200LX_ROM`, `HP200LX_KEYBEZ` and `HP200LX_FONT_WORK` instead of the arguments; KEYBEZ_DIR defaults to `OUT_DIR/keybez`, OUT_DIR to the current folder). What comes out in OUT_DIR:

- `rom-<w>x<h>-<codepage>.psf/.json`: the ROM's four LCD fonts with each of its six codepage tables (cp437, cp850, cp852, cp860, cp863, cp865), and `map-rom-<codepage>.json`, the byte-to-character map of each table (where it differs from the standard codepage is listed);
- `keybez-<charmap>-<w>x<h>.psf/.json` and `map-keybez-<charmap>.json`: each kit's character set (cp437, cp850, cp860, cp865, cm852, cm862, cm866, pcgrk, pctrk) at the four sizes, glyphs from the ROM font block and `KEYBEZ.FON`;
- `bios-mode20-8x8.psf/.json` (the BIOS's lower-half 8x8 font; not shipped here) and `rom-fontblock-index.json` (the font block's glyph numbers and their characters);
- with Pillow, a `.png` sheet of every font; on stdout, each map's differences from its standard codepage.

Copy the `.psf`, `.json` and `map-*.json` files you want into this folder. From the same ROM and kit files, the outputs equal the `rom-*`, `keybez-*`, `map-rom-*` and `map-keybez-*` files shipped here byte for byte.
