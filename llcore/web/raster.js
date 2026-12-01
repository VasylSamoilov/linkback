// SPDX-License-Identifier: GPL-2.0-or-later
// Copyright 2026 Vasyl Samoilov
// A screen's pixels as dosscreen draws them (no DOM here, so tests run it under node and compare it with
// dosscreen's own frames): the PC looks (dosscreen/vga.py: "vga" 9-dot cells with the 9-dot fonts, "vga-cp"
// 8-dot glyphs in 9-dot cells, "ega" 8-dot cells 14 lines high; doubled width at 40 columns, MDA rules in
// mode 7, videotex mosaics and double height, graphics through the core's effective palette) and the
// palmtop's LCD (dosscreen/lcd.py: its own fonts and geometry as the core serves them with /api/font, 640
// wide, monochrome). Pixels are drawn at scale 1; factors() gives the integer scale per axis for the display,
// fitScale() the whole factors that fit the screen's box (never below 1x1; the box scrolls when even that is
// too big).

// ---- geometry
export const PC_LOOKS = ["vga", "vga-cp", "ega"];

// The text cell's height in a PC look (vga.text_cell_height)
export function cellHeight(look, mode, rows) {
  if (mode === 7) return 14;
  if (look === "ega") return rows === 43 || rows === 50 ? 8 : 14;
  return { 25: 16, 28: 14, 43: 8, 50: 8 }[rows] || 16;
}
export function vgaCellHeight(mode, rows) { return cellHeight("vga", mode, rows); }

// The text cell's width in dots at 80 columns (vga.cell_dots): 8 on the EGA except mode 7, else 9
export function cellDots(look, mode) { return look === "ega" && mode !== 7 ? 8 : 9; }

// The cursor's lines in the look's cell (vga.cursor_lines): a shorter cell keeps the distance from the bottom
export function cursorLines(shape, mode, rows, look) {
  let a = shape[0] & 0x1f, b = shape[1] & 0x1f;
  const d = cellHeight("vga", mode, rows) - cellHeight(look, mode, rows);
  if (d > 0) { a = Math.max(0, a - d); b = Math.max(0, b - d); }
  return [a, b];
}

// The picture at scale 1: {w, h} and for text {rows, cols, cw, ch} (vga.Raster.size / lcd.Rasterizer.size)
export function geometry(look, m, f) {
  if (m.graphics && m.px) return { w: m.w, h: m.h };
  if (look === "lcd") {
    return { w: f.width, h: f.height, rows: Math.min(f.rows, m.rows), cols: Math.min(f.cols, m.cols), cw: f.cw, ch: f.h };
  }
  const dots = cellDots(look, m.mode), cw = m.cols <= 40 ? 2 * dots : dots, ch = cellHeight(look, m.mode, m.rows);
  return { w: m.cols * cw, h: m.rows * ch, rows: m.rows, cols: m.cols, cw, ch, dots };
}

// Integer factors (sx, sy) for a picture w x h at horizontal scale sx: the VGA look 4:3 as on a PC monitor
// (vga.Raster.factors), the LCD (and anything else) with the pixel aspect the core serves ([1, 1]: square)
export function factors(look, w, h, sx, graphics) {
  if (look === "lcd" && !graphics) return [sx, sx];
  return [sx, Math.max(1, Math.round(sx * (w / h) * 3 / 4))];
}

// The display factors [sx, sy] for a picture w x h in a box availW x availH (device pixels), whole numbers,
// never below 1x1 (pixel to pixel): the look's own pair (factors) at the largest horizontal scale when it fits
// both ways; else the fitting whole pair closest to the look's shape (VGA 4:3, the LCD square pixels), the
// larger of equals (VGA 720x400 in a box 1280 wide: 1x1, not a taller 1x2). An axis where even 1x does not
// fit (a phone) counts as 1 and the box scrolls; nothing is scaled down
export function fitScale(look, w, h, availW, availH, graphics) {
  const maxX = Math.max(1, Math.floor(Math.floor(availW) / w)), maxY = Math.max(1, Math.floor(Math.floor(availH) / h));
  const own = factors(look, w, h, maxX, graphics);
  if (own[1] <= maxY) return own;
  const square = look === "lcd" && !graphics;
  const want = square ? w / h : 4 / 3;
  let best = [1, 1], bestD = Infinity, bestA = 0;
  for (let sx = 1; sx <= maxX; sx++) {
    for (let sy = 1; sy <= maxY; sy++) {
      if (square && sx !== sy) continue;
      const d = Math.abs(Math.log((w * sx) / (h * sy) / want)), a = sx * sy;
      if (d < bestD - 1e-9 || (Math.abs(d - bestD) <= 1e-9 && a > bestA)) { best = [sx, sy]; bestD = d; bestA = a; }
    }
  }
  return best;
}

// ---- the LCD's window in its zoom modes: it follows the cursor (lcd.Rasterizer.window)
export function lcdWindow(prev, m, vc, vr) {
  if (vc >= m.cols && vr >= m.rows) return [0, 0];
  let [vy, vx] = prev || [0, 0];
  const [y, x] = m.cursor || [0, 0];
  if (x < vx) vx = x; else if (x >= vx + vc) vx = x - vc + 1;
  if (y < vy) vy = y; else if (y >= vy + vr) vy = y - vr + 1;
  return [Math.max(0, Math.min(vy, m.rows - vr)), Math.max(0, Math.min(vx, m.cols - vc))];
}

// ---- colours
const rgba = p => (0xff000000 | (p[2] << 16) | (p[1] << 8) | p[0]) >>> 0;
const MONO = { normal: [0xaa, 0xaa, 0xaa], bright: [0xff, 0xff, 0xff], black: [0, 0, 0] };
function light(p) { return p[0] * 299 + p[1] * 587 + p[2] * 114 > 90 * 1000; }

function vgaColours(m, attr, blinkOn) {
  if (m.mode === 7) {
    const low = attr & 0x77;
    if ((low === 0 && !(attr & 0x08)) || [0x00, 0x08, 0x80, 0x88].includes(attr)) return [MONO.black, MONO.black, false];
    if (low === 0x70) return [MONO.black, MONO.normal, false];
    let fg = attr & 0x08 ? MONO.bright : MONO.normal;
    if (attr & 0x80 && m.blink && !blinkOn) fg = MONO.black;
    return [fg, MONO.black, (attr & 0x07) === 0x01];
  }
  let fg = attr & 0x0f, bg;
  if (m.blink) {
    bg = (attr >> 4) & 0x07;
    if (attr & 0x80 && !blinkOn) fg = bg;
  } else bg = (attr >> 4) & 0x0f;
  return [m.palette[fg] || MONO.black, m.palette[bg] || MONO.black, false];
}

// One pixel row (w dots) of a videotex mosaic cell (vga.mosaic_row)
export function mosaicRow(code, r, h, w = 9) {
  const b0 = Math.floor(h * 5 / 16), bands = [b0, h - 2 * b0];
  const edges = [bands[0], bands[0] + bands[1], h];
  const band = r < edges[0] ? 0 : r < edges[1] ? 1 : 2;
  const sep = !!(code & 0x40), half = Math.floor((w + 1) / 2);
  const out = new Array(w).fill(0);
  if (sep && r >= edges[band] - (h < 12 ? 1 : 2)) return out;
  for (let x = 0; x < w; x++) {
    let on = !!(code & (1 << (band * 2 + (x < half ? 0 : 1))));
    if (sep && (x === half - 1 || x === w - 1)) on = false;
    out[x] = on ? 1 : 0;
  }
  return out;
}

// ---- drawing: u32 (w x h, from geometry) gets the picture; returns {blinks: any cell blinking}
// opts: {blinkOn, cursorOn, origin: [top, left] (the LCD's window)}
export function render(u32, look, m, f, opts = {}) {
  const blinkOn = opts.blinkOn !== false, cursorOn = opts.cursorOn !== false;
  const g = geometry(look, m, f);
  if (m.graphics && m.px) {
    const pal = (m.gpal || m.palette || []).map(rgba);
    const n = m.w * m.h;
    for (let i = 0; i < n; i++) u32[i] = pal[m.px[i]] ?? 0xff000000;
    return { blinks: false };
  }
  const ext = m.ext && !m.view ? m.ext : null, dhs = m.dh && !m.view ? m.dh : null;
  let blinks = false;
  if (look === "lcd") {
    const [bgC, fgC] = (f.colours || [[0xb4, 0xbe, 0xa4], [0x22, 0x2a, 0x26]]).map(rgba);
    u32.fill(bgC, 0, g.w * g.h);
    const [oy, ox] = opts.origin || [0, 0];
    const [a, b] = f.cursor || [g.ch - 2, g.ch - 1];
    const space = f.bits[32];
    for (let r = 0; r < g.rows; r++) {
      for (let c = 0; c < g.cols; c++) {
        const i = (r + oy) * m.cols + c + ox;
        const ch = m.chars[i], attr = m.attrs[i];
        const fg = attr & 0x0f, bg = (attr >> 4) & (m.blink ? 0x07 : 0x0f);
        if (attr & 0x80 && m.blink) blinks = true;
        const inverse = light(m.palette[bg] || MONO.black) && !light(m.palette[fg] || MONO.black);
        const hidden = fg === bg || (attr & 0x80 && m.blink && !blinkOn);
        const cur = m.cv && cursorOn && !m.view && m.cursor[0] === r + oy && m.cursor[1] === c + ox;
        const bits = hidden ? space : f.bits[ch];
        for (let y = 0; y < g.ch; y++) {
          const row = (r * g.ch + y) * g.w + c * g.cw;
          const curRow = cur && y >= a && y <= b;
          for (let x = 0; x < g.cw; x++) {
            const on = curRow ? 1 : bits[y * f.w + Math.floor(x / f.xrep)];
            u32[row + x] = (on ^ (inverse ? 1 : 0)) ? fgC : bgC;
          }
        }
      }
    }
    return { blinks };
  }
  const h = g.ch, w = g.dots, wide = m.cols <= 40;
  const [a, b] = cursorLines(m.shape || [14, 15], m.mode, m.rows, look);
  const line = new Array(w);
  for (let r = 0; r < m.rows; r++) {
    for (let c = 0; c < m.cols; c++) {
      const i = r * m.cols + c;
      const ch = m.chars[i], attr = m.attrs[i];
      if (attr & 0x80 && m.blink) blinks = true;
      const [fgP, bgP, underline] = vgaColours(m, attr, blinkOn);
      const fg = rgba(fgP), bg = rgba(bgP);
      const bits = f.bits[ch];
      const cur = cursorOn && m.cv && !m.view && m.cursor[0] === r && m.cursor[1] === c;
      const mosaic = ext ? ext[i] : 0, dh = dhs ? dhs[i] : 0;
      for (let y = 0; y < h; y++) {
        const gy = dh ? Math.floor(y / 2) + (dh === 2 ? Math.floor(h / 2) : 0) : y;
        let px;
        if (mosaic & 0x80) px = mosaicRow(mosaic, gy, h, w);
        else {
          px = line;
          // the served table is as wide as the look's cells (the VGA looks' 9th column already as vga.FontSet
          // gives it); an 8-wide one in a 9-dot cell (EGA mode 7) gets the VGA's 9th column here (C0h-DFh
          // repeat the 8th)
          for (let x = 0; x < w; x++) px[x] = gy < f.h && x < f.w ? bits[gy * f.w + x] : 0;
          if (f.w === 8 && w === 9) px[8] = ch >= 0xc0 && ch <= 0xdf ? px[7] : 0;
        }
        const ul = underline && y === h - 1, curRow = cur && y >= a && y <= b;
        const row = (r * h + y) * g.w + c * g.cw;
        for (let x = 0; x < w; x++) {
          const p = curRow ? fg : (px[x] || ul) ? fg : bg;
          if (wide) { u32[row + 2 * x] = p; u32[row + 2 * x + 1] = p; } else u32[row + x] = p;
        }
      }
    }
  }
  return { blinks };
}

// The served glyph table (hex rows) as 0/1 per pixel: f.bits[byte][y * f.w + x]
export function unpack(f) {
  f.bits = f.glyphs.map(hex => {
    const g = new Uint8Array(f.w * f.h);
    for (let y = 0; y < f.h; y++) {
      let v = 0;
      for (let k = 0; k < f.rb; k++) v = v * 256 + parseInt(hex.substr((y * f.rb + k) * 2, 2), 16);
      for (let x = 0; x < f.w; x++) g[y * f.w + x] = Math.floor(v / 2 ** (f.rb * 8 - 1 - x)) & 1;
    }
    return g;
  });
  return f;
}
