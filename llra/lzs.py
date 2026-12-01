# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""Stac LZS as LLRA4 uses it (docs/protocols/laplink-ra.md §8): bits MSB first; 0 + 8 bits = literal;
11 + 7-bit offset or 10 + 11-bit offset, then a length (2/3/4 = 00/01/10, 11 + 00/01/10 = 5/6/7, 1111 + 4-bit groups from 8,
1111 meaning "add 15 and continue"); a 7-bit offset of 0 ends the block. Window 2048.

Each block is compressed as its own stream with fresh history, ended by the end marker and zero-padded,
as LLRA4's compressor does. The decompressor here also starts fresh per block,
which reads LLRA4's output correctly.
"""


class _Bits:
    def __init__(self):
        self.out = bytearray()
        self.acc = 0
        self.n = 0

    def put(self, value, bits):
        for i in range(bits - 1, -1, -1):
            self.acc = (self.acc << 1) | ((value >> i) & 1)
            self.n += 1
            if self.n == 8:
                self.out.append(self.acc)
                self.acc = self.n = 0

    def flush(self):
        if self.n:
            self.out.append(self.acc << (8 - self.n))
            self.acc = self.n = 0
        return bytes(self.out)


def _put_length(b, n):
    if n <= 4:
        b.put(n - 2, 2)
    elif n <= 7:
        b.put(0b11, 2)
        b.put(n - 5, 2)
    else:
        b.put(0b1111, 4)
        n -= 8
        while n >= 15:
            b.put(0b1111, 4)
            n -= 15
        b.put(n, 4)


def compress(data, window=0x7FF):
    b = _Bits()
    i, n = 0, len(data)
    while i < n:
        best_len, best_off = 0, 0
        start = max(0, i - window)
        # simple greedy longest match; LZS allows overlapping copies
        for j in range(i - 1, start - 1, -1):
            k = 0
            while i + k < n and data[j + k] == data[i + k] and k < 2000:
                k += 1
            if k > best_len:
                best_len, best_off = k, i - j
                if k >= 64:
                    break
        if best_len >= 2:
            if best_off < 128:
                b.put(0b11, 2)
                b.put(best_off, 7)
            else:
                b.put(0b10, 2)
                b.put(best_off, 11)
            _put_length(b, best_len)
            i += best_len
        else:
            b.put(0, 1)
            b.put(data[i], 8)
            i += 1
    b.put(0b11, 2)
    b.put(0, 7)                     # end marker
    return b.flush()


def decompress(blob):
    out = bytearray()
    pos = 0
    total = len(blob) * 8

    def get(bits):
        nonlocal pos
        if pos + bits > total:
            raise ValueError("LZS: data ends inside a token")
        v = 0
        for _ in range(bits):
            v = (v << 1) | ((blob[pos >> 3] >> (7 - (pos & 7))) & 1)
            pos += 1
        return v

    while True:
        if get(1) == 0:
            out.append(get(8))
            continue
        if get(1) == 1:
            off = get(7)
            if off == 0:
                return bytes(out)
        else:
            off = get(11)
        c = get(2)
        if c < 3:
            n = c + 2
        else:
            c = get(2)
            if c < 3:
                n = c + 5
            else:
                n = 8
                while True:
                    g = get(4)
                    n += g
                    if g != 15:
                        break
        if off > len(out):
            raise ValueError("LZS: offset before the start of the block")
        for _ in range(n):
            out.append(out[-off])
