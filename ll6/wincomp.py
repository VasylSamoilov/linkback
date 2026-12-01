# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""Compressed file blocks of LapLink for Windows 6.0/6.0b file transfer, framing A ("classic": one
independent LZS stream per block; docs/protocols/laplink-windows-compression-60b.md).

Block data (inside the block item [u16 compressed=1][u16 length = 6 + LZS bytes][u16 eof]):

    [u16 1][u16 original length][u16 RLE length or 0] + LZS stream

Sending runs RLE (only when it shortens the data), then LZS; receiving runs LZS (its output count is the RLE
length when there is one, else the original length), then un-RLE.
- RLE (as 6.0b writes it): c < 80h: c literal bytes follow; c >= 80h: the next byte c & 7Fh
  times. The encoder writes runs of 3..127 as runs, keeps runs of 2 inside literal groups of at most 127
  bytes, and gives up (None) when its output is not shorter.
- LZS (Stac LZS221, ANSI X3.241), MSB first: 0 + 8 bits literal; 11 + 7-bit offset or 10 + 11-bit offset,
  then the length (00 2, 01 3, 10 4, 1100 5, 1101 6, 1110 7, 1111 + nibbles: 8 + their sum, 15 = another
  follows); end marker 11 0000000, zero-padded to a byte. Empty input -> C0 00, "A" -> 20 E0 00.
The encoder and the decoder here were checked against the original 6.0b program in an emulator (our
streams decode there, its streams decode here, RLE output byte for byte the same).
"""
import struct

MAX_OFFSET = 2047
_CHAIN = 48                         # match candidates tried per position
_MAX_LEN = 1024


class _Bits:
    def __init__(self):
        self.out = bytearray()
        self.acc = 0
        self.n = 0

    def put(self, value, bits):
        self.acc = (self.acc << bits) | value
        self.n += bits
        while self.n >= 8:
            self.n -= 8
            self.out.append((self.acc >> self.n) & 0xFF)
        self.acc &= (1 << self.n) - 1

    def flush(self):
        if self.n:
            self.out.append((self.acc << (8 - self.n)) & 0xFF)
            self.acc = self.n = 0
        return bytes(self.out)


def _put_length(b, n):
    if n <= 4:
        b.put(n - 2, 2)
    elif n <= 7:
        b.put(0b1100 | (n - 5), 4)
    else:
        b.put(0b1111, 4)
        n -= 8
        while n >= 15:
            b.put(15, 4)
            n -= 15
        b.put(n, 4)


def lzs_encode(data):
    """One complete LZS stream (fresh history, end marker), greedy with hash chains on 2-byte prefixes."""
    data = bytes(data)
    b = _Bits()
    n = len(data)
    heads = {}
    prev = [0] * n
    i = 0

    def insert(k):
        if k + 1 < n:
            key = data[k] | (data[k + 1] << 8)
            prev[k] = heads.get(key, -1)
            heads[key] = k

    while i < n:
        best_len = best_off = 0
        if i + 1 < n:
            j = heads.get(data[i] | (data[i + 1] << 8), -1)
            tries = _CHAIN
            limit = min(_MAX_LEN, n - i)
            while j >= 0 and i - j <= MAX_OFFSET and tries:
                k = 2
                while k < limit and data[j + k] == data[i + k]:
                    k += 1
                if k > best_len:
                    best_len, best_off = k, i - j
                    if k == limit:
                        break
                j = prev[j]
                tries -= 1
        if best_len >= 2:
            if best_off < 128:
                b.put(0x180 | best_off, 9)
            else:
                b.put(0x1000 | best_off, 13)
            _put_length(b, best_len)
            for k in range(i, i + best_len):
                insert(k)
            i += best_len
        else:
            b.put(data[i], 9)
            insert(i)
            i += 1
    b.put(0x180, 9)                 # end marker: 11 + offset 0
    return b.flush()


def lzs_decode(src, outlen, hist=b""):
    """Decode up to outlen bytes (stops at the end marker or the end of src). hist: earlier output the
    stream may refer to (framing B carries it across chunks; framing A starts empty)."""
    out = bytearray(hist)
    base = len(out)
    pos = bits = nb = 0
    src = bytes(src)

    def get(k):
        nonlocal pos, bits, nb
        while nb < k:
            if pos >= len(src):
                raise EOFError
            bits = ((bits << 8) | src[pos]) & 0xFFFFFFFF
            pos += 1
            nb += 8
        nb -= k
        return (bits >> nb) & ((1 << k) - 1)
    try:
        while len(out) - base < outlen:
            if get(1) == 0:
                out.append(get(8))
                continue
            off = get(7) if get(1) else get(11)
            if off == 0:
                break
            k = get(2)
            if k < 3:
                k += 2
            else:
                k = get(2)
                if k < 3:
                    k += 5
                else:
                    k = 8
                    while True:
                        g = get(4)
                        k += g
                        if g != 15:
                            break
            if off > len(out):
                raise ValueError("LZS: offset %d before the start of the history" % off)
            for _ in range(k):
                out.append(out[-off])
    except EOFError:
        pass
    return bytes(out[base:base + outlen])


def rle_encode(data):
    """TdmLZS's RLE; None when the output would not be shorter (the engine returns 0: send the raw data)."""
    data = bytes(data)
    out = bytearray()
    lit = bytearray()
    n = len(data)
    i = 0

    def flush():
        if lit:
            out.append(len(lit))
            out.extend(lit)
            lit.clear()
    while i < n:
        c = data[i]
        if len(lit) == 126:         # the 127th literal byte is taken whatever follows
            lit.append(c)
            i += 1
            flush()
            continue
        j = i + 1
        while j < n and data[j] == c and j - i < 127:
            j += 1
        if j - i >= 3:
            flush()
            out += bytes([0x80 | (j - i), c])
            i = j
        elif j - i == 2:            # a pair stays literal, but starts a new group from 125 bytes on
            if len(lit) >= 125:
                flush()
            lit += bytes([c, c])
            i = j
        else:
            lit.append(c)
            i += 1
    flush()
    return bytes(out) if len(out) < n else None


def rle_decode(b):
    out, i = bytearray(), 0
    while i < len(b):
        c = b[i]
        if c < 0x80:
            out += b[i + 1:i + 1 + c]
            i += 1 + c
        else:
            out += b[i + 1:i + 2] * (c & 0x7F)
            i += 2
    return bytes(out)


def compress_block(raw, rle=True):
    """Framing A block data for raw, or None when it does not shrink (the block then goes stored and,
    as the host does, the rest of the file too)."""
    src, rlen = raw, 0
    if rle:
        r = rle_encode(raw)
        if r is not None:
            src, rlen = r, len(r)
    z = lzs_encode(src)
    if 6 + len(z) >= len(raw):
        return None
    return struct.pack("<HHH", 1, len(raw), rlen) + z


def decompress_block(data):
    """Framing A block data -> the original bytes."""
    if len(data) >= 2 and data[:2] == b"\xff\xff":
        raise ValueError("a framing B block (chunks with FFFFh headers): announce packet version 0100h")
    _, orig, rlen = struct.unpack_from("<HHH", data)
    if rlen:
        out = rle_decode(lzs_decode(data[6:], rlen))
    else:
        out = lzs_decode(data[6:], orig)
    if len(out) != orig:
        raise ValueError("compressed block: %d bytes decoded, %d expected" % (len(out), orig))
    return out
