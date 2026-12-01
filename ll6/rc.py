# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""LapLink 6 DOS remote control (RCDOS) viewer side: docs/protocols/laplink6-remote-control.md.

Transport: each data message on the RC connection is one "unit" [n][n bytes]; n = FFh means the RC message
continues in the next unit. An RC message is [type][payload]:
- fixed-size types are trailing-delta coded: the sender drops trailing bytes equal to its previous message of
  that type, the receiver fills them from its copy;
- C1 (tile), C4 (row chars), C9 (row attributes) fill numbered slots, RLE coded after the slot byte (C4/C9)
  or after the tile header (C1);
- 15 places a row from a char slot and an attribute slot, 01 blits a tile slot.

The decoded screen goes to a ScreenSink (dosscreen.model.Screen implements it; TextScreen below is a minimal
one for tests and the dump command).
"""
import logging
import struct

log = logging.getLogger("ll6.rc")

VERSION = 0x000B
RLE_TYPES = (0xC1, 0xC4, 0xC9)
# host -> viewer fixed sizes (payload bytes after the type)
FIXED = {0x01: 14, 0x08: 2, 0x10: 6, 0x11: 2, 0x12: 2, 0x13: 2, 0x14: 6, 0x15: 4, 0x8D: 5,
         0x41: 0x18, 0x42: 2, 0x43: 2, 0x44: 2, 0x47: 4, 0x48: 2, 0x4A: 10}
# tile formats (C1 header byte) -> bits per pixel
TILE_BPP = {1: 1, 2: 2, 4: 4, 8: 8}
GRAPHIC_MODES = {4, 5, 6, 0x0D, 0x0E, 0x0F, 0x10, 0x11, 0x12, 0x13}


class ScreenSink:
    """Implemented by the renderer; the client calls it."""

    def set_mode(self, mode, cols, rows, graphics: bool, width_px=None, height_px=None): ...

    def put_text(self, row, col, chars: bytes, attrs: bytes): ...

    def put_pixels(self, x, y, w, h, data: bytes, bpp: int): ...

    def set_cursor(self, row, col, visible=True): ...

    def set_cursor_shape(self, start_line, end_line): ...

    def set_palette(self, entries: list): ...

    def scroll(self, top, bottom, lines): ...


class TextScreen(ScreenSink):
    """A cell array: chars and attrs per row; pixels kept as a dict of tiles (enough for tests)."""

    def __init__(self):
        self.mode, self.cols, self.rows, self.graphics = 3, 80, 25, False
        self.width_px = self.height_px = None
        self.chars = [bytearray(b" " * 80) for _ in range(25)]
        self.attrs = [bytearray([7] * 80) for _ in range(25)]
        self.cursor = (0, 0, True)
        self.shape = (6, 7)
        self.palette = None
        self.tiles = {}
        self.events = 0

    def set_mode(self, mode, cols, rows, graphics, width_px=None, height_px=None):
        self.mode, self.cols, self.rows, self.graphics = mode, cols, rows, graphics
        self.width_px, self.height_px = width_px, height_px
        self.chars = [bytearray(b" " * cols) for _ in range(rows)]
        self.attrs = [bytearray([7] * cols) for _ in range(rows)]
        self.tiles = {}
        self.events += 1

    def put_text(self, row, col, chars, attrs):
        if 0 <= row < self.rows:
            n = min(len(chars), len(attrs), self.cols - col)
            self.chars[row][col:col + n] = chars[:n]
            self.attrs[row][col:col + n] = attrs[:n]
        self.events += 1

    def put_pixels(self, x, y, w, h, data, bpp):
        self.tiles[(x, y)] = (w, h, bytes(data), bpp)
        self.events += 1

    def set_cursor(self, row, col, visible=True):
        self.cursor = (row, col, visible)

    def set_cursor_shape(self, start_line, end_line):
        self.shape = (start_line, end_line)

    def set_palette(self, entries):
        self.palette = list(entries)

    def scroll(self, top, bottom, lines):
        rows = list(range(top, bottom + 1))
        if lines > 0:
            for r in rows:
                s = r + lines
                self.chars[r] = bytearray(self.chars[s]) if s <= bottom else bytearray(b" " * self.cols)
                self.attrs[r] = bytearray(self.attrs[s]) if s <= bottom else bytearray([7] * self.cols)
        elif lines < 0:
            for r in reversed(rows):
                s = r + lines
                self.chars[r] = bytearray(self.chars[s]) if s >= top else bytearray(b" " * self.cols)
                self.attrs[r] = bytearray(self.attrs[s]) if s >= top else bytearray([7] * self.cols)
        self.events += 1

    def text(self, codepage="cp437"):
        return "\n".join(bytes(r).decode(codepage, "replace").rstrip() for r in self.chars).rstrip("\n")


def rle_decode(data, want=None):
    """Two equal literal bytes are followed by a count of extra repeats; a count byte FFh is followed by a
    16-bit little-endian count (the host's threshold is 1). Returns (bytes, bytes consumed)."""
    out = bytearray()
    i = 0
    run = False
    while i < len(data) and (want is None or len(out) < want):
        b = data[i]
        i += 1
        out.append(b)
        if not run and len(out) >= 2 and out[-1] == out[-2]:
            if i >= len(data):
                break
            c = data[i]
            i += 1
            if c == 0xFF:
                c = data[i] | (data[i + 1] << 8)
                i += 2
            out += bytes([b]) * c
            run = True          # the run is closed: the next byte starts afresh
        else:
            run = False
    return bytes(out), i


def rle_encode(data):
    """Inverse of rle_decode (for tests)."""
    out = bytearray()
    i = 0
    while i < len(data):
        b = data[i]
        j = i
        while j < len(data) and data[j] == b:
            j += 1
        n = j - i
        if n == 1:
            out.append(b)
        else:
            out += bytes([b, b])
            extra = n - 2
            out += bytes([extra]) if extra < 0xFF else bytes([0xFF, extra & 0xFF, extra >> 8])
        i = j
    return bytes(out)


def hello(session_id=1, cache=0xA0, attr_cache=0x20, tile_w=80, tile_h=32, interval=0, state=0):
    """0x40 hello, 50 bytes (docs/protocols/laplink6-remote-control.md §5)."""
    h = bytearray(50)
    struct.pack_into("<H", h, 0x08, VERSION)
    struct.pack_into("<H", h, 0x14, session_id)
    h[0x18] = state
    h[0x23] = cache
    h[0x24] = attr_cache
    struct.pack_into("<HHH", h, 0x2C, tile_w, tile_h, interval)
    return bytes([0x40]) + bytes(h)


def key_msg(char, scan, down=True, extended=False, shift_state=0):
    """0x31 key: flags (00 down, 80 up), char, scan, extended, shift state (BIOS 40:17 bits)."""
    return bytes([0x31, 0x00 if down else 0x80, char & 0xFF, scan & 0xFF, 1 if extended else 0,
                  shift_state & 0xFF])


def units(msg):
    """Cut one RC message into [n][bytes] units of at most 254 bytes, FFh = continues."""
    out = []
    while len(msg) >= 0xFF:
        out.append(bytes([0xFF]) + msg[:0xFF])
        msg = msg[0xFF:]
    out.append(bytes([len(msg)]) + msg)
    return out


class Decoder:
    """RC message stream -> ScreenSink calls. feed_unit() takes one data message of the RC connection."""

    def __init__(self, sink, tile_rle_after_header=True):
        self.sink = sink
        self.prev = {t: bytearray(n) for t, n in FIXED.items()}
        self.slots = {}
        self.partial = bytearray()
        self.stream = bytearray()
        self.tile_rle_after_header = tile_rle_after_header
        self.hello_reply = None
        self.mode = None
        self.kind = None
        self.cols, self.rows = 80, 25
        self.width_px = self.height_px = None
        self.cursor = (0, 0)
        self.palette = None
        self.closed = None
        self.paused = False
        self.counts = {}
        self.log = []               # (type, payload) of every message, for the capture tool
        self.problems = []

    # ---- framing
    def feed_data(self, data):
        """One data message of the RC connection: a run of units [n][n bytes] (a unit may continue into the
        next data message)."""
        self.stream += data
        while self.stream:
            n = self.stream[0]
            if len(self.stream) < n + 1:
                return
            self.partial += self.stream[1:n + 1]
            del self.stream[:n + 1]
            if n != 0xFF:
                m, self.partial = bytes(self.partial), bytearray()
                if m:
                    self.feed(m)

    feed_unit = feed_data

    # ---- messages
    def feed(self, m):
        t = m[0]
        self.counts[t] = self.counts.get(t, 0) + 1
        try:
            if t in RLE_TYPES:
                self._slot(t, m)
                return
            if t in FIXED:
                p = self.prev[t]
                body = m[1:]
                if len(body) > len(p):
                    self.problems.append("type %02X: %d bytes, expected at most %d" % (t, len(body), len(p)))
                p[:len(body)] = body[:len(p)]
                body = bytes(p)
            else:
                body = m[1:]
            self.log.append((t, body))
            self._handle(t, body)
        except (IndexError, KeyError, struct.error) as e:
            self.problems.append("type %02X %s: %r" % (t, m[:16].hex(" "), e))

    def _slot(self, t, m):
        slot = m[1]
        if t == 0xC1:
            if self.tile_rle_after_header:
                w, h, fmt = struct.unpack_from("<HHB", m, 2)
                bpp = TILE_BPP.get(fmt, fmt)
                stride = (w * bpp + 7) // 8
                pix, used = rle_decode(m[7:], stride * h)
            else:
                raw, used = rle_decode(m[2:])
                w, h, fmt = struct.unpack_from("<HHB", raw, 0)
                bpp = TILE_BPP.get(fmt, fmt)
                stride = (w * bpp + 7) // 8
                pix = raw[5:]
            if len(pix) != stride * h:
                self.problems.append("tile %d: %d pixel bytes for %dx%d fmt %d" % (slot, len(pix), w, h, fmt))
            self.slots[slot] = ("tile", w, h, bpp, pix)
            self.log.append((t, bytes([slot]) + struct.pack("<HHB", w, h, fmt) + b"(%d bytes)" % len(pix)))
            return
        data, used = rle_decode(m[2:])
        if used != len(m) - 2:
            self.problems.append("slot %02X: %d bytes left after RLE" % (slot, len(m) - 2 - used))
        self.slots[slot] = data
        self.log.append((t, bytes([slot]) + data))

    def _set_mode(self, kind, mode, cols, rows):
        self.kind, self.mode, self.cols, self.rows = kind, mode, cols, rows
        graphics = kind == 2
        if graphics:
            # 10h/41h give the pixel size in graphics modes (40:4A x 8, (40:84 + 1) x 40:85)
            self.width_px, self.height_px = cols, rows
            cell_h = 8 if rows <= 200 else 14 if rows <= 350 else 16
            self.sink.set_mode(mode, cols // 8, max(rows // cell_h, 1), True, cols, rows)
        else:
            self.width_px = self.height_px = None
            self.sink.set_mode(mode, cols, rows, False)

    def _handle(self, t, b):
        if t == 0x15:
            row, col, cs, as_ = b
            ch, at = self.slots[cs], self.slots[as_]
            self.sink.put_text(row, col, ch, at)
        elif t == 0x01:
            x, y, slot, _z1, _z2, w, h, rop = struct.unpack("<HHBHHHHB", b)
            tile = self.slots[slot]
            _, tw, th, bpp, pix = tile
            if w == tw and h <= th:
                data = pix[:((tw * bpp + 7) // 8) * h]
            else:
                data = crop(pix, tw, bpp, w, h)
            self.sink.put_pixels(x, y, w, h, data, bpp)
        elif t == 0x10:
            kind, mode, cols, rows = struct.unpack("<BBHH", b)
            self._set_mode(kind, mode, cols, rows)
        elif t == 0x41:
            self.hello_reply = b
            kind, mode, cols, rows = struct.unpack_from("<BBHH", b)
            self._set_mode(kind, mode, cols, rows)
        elif t == 0x11:
            col, row = b
            self.cursor = (row, col)
            self.sink.set_cursor(row, col, True)
        elif t == 0x12:
            self.sink.set_cursor_shape(b[0], b[1])
        elif t == 0x13:
            self._tty(b[0], b[1])
        elif t == 0x14:
            lines, top, left, height, width, _fill = struct.unpack("<bBBBBB", b)
            if left == 0 and width >= self.cols and height:
                self.sink.scroll(top, top + height - 1, lines)
        elif t == 0x8D:
            idx, r, g, bl, _ = b
            if self.palette is None:
                self.palette = [None] * 16
            if idx < 16:
                # the host sends the 6-bit DAC values << 2 (A8h, FCh ...): scale to 0..255
                self.palette[idx] = tuple((v >> 2) * 255 // 63 for v in (r, g, bl))
                self.sink.set_palette([p if p else (0, 0, 0) for p in self.palette])
        elif t == 0x44:
            self.closed = struct.unpack("<H", b)[0]
        elif t == 0x42:
            self.paused = True
        elif t == 0x43:
            self.paused = False

    def _tty(self, ch, attr):
        row, col = self.cursor
        if ch == 13:
            col = 0
        elif ch == 10:
            row = min(row + 1, self.rows - 1)
        elif ch == 8:
            col = max(col - 1, 0)
        elif ch == 7:
            return
        else:
            self.sink.put_text(row, col, bytes([ch]), bytes([attr]))
            col += 1
            if col >= self.cols:
                col, row = 0, min(row + 1, self.rows - 1)
        self.cursor = (row, col)
        self.sink.set_cursor(row, col, True)


def crop(pix, tw, bpp, w, h):
    """Rows of a tile cut to w pixels (whole bytes; w is a multiple of 8 / bpp in practice)."""
    src = (tw * bpp + 7) // 8
    dst = (w * bpp + 7) // 8
    return b"".join(pix[r * src:r * src + dst] for r in range(h))
