# LapLink for Windows 6.0 / 6.0b: compressed file blocks

This document describes the compressed file blocks of the LapLink for Windows file-transfer service (service type 2): the RLE pre-pass, the Stac LZS bitstream, and the two block framings. Framing A is used by 6.0 and 6.0b; framing B is new in 6.0b. The file-transfer packets, copy records and copy flows are in [laplink-windows.md](laplink-windows.md) section 6.

Certainty markers:
- No marker: behaviour of the original software that a compatible implementation must match.
- **Observed:** seen on the wire with an unmodified 6.0b host.
- Framing B's chunk header and flag bits are **unverified**: not yet seen on the wire.

## 1. Overview

- **Framing A, classic:** one LZS stream per block; every block decodes on its own.
- **Framing B, "fill buffer":** several chunks in one block; the LZS history runs on across all the chunks and blocks of a file.

The framing follows the file-transfer packet version:
- A client announcing **0100h** always gets framing A.
- With **0101h**, a host acting as the source uses framing B, unless delta transfer is on or the setting "Max Compression Fill" is 0.
- A client that puts files can always send framing A: a target that expects framing B switches to framing A for the rest of a file when a block does not start with FFFFh.

## 2. Block layout

The file block item (after the copy record) is `u16 compressed, u16 length, u16 end-of-file flag`, followed by the data. Little-endian words.

### 2.1 Framing A

The block data is `[u16 1][u16 original length][u16 RLE length or 0]` followed by the LZS stream.
- The outer length is 6 plus the number of LZS bytes.
- The first word, 1, is a decoder flag ("restart the bit reader"), not a method id.
- The RLE length is the length of the RLE output, which is also the LZS input. Sending runs RLE, then LZS; receiving runs LZS (its output count is the RLE length), then RLE decoding. With RLE length 0 the LZS output is the file data.
- RLE is used only when the "RLE Compression" setting is on and its output is shorter than its input.
- **Each block is an independent LZS stream**, ending with the end marker.

### 2.2 Framing B (unverified)

The outer `compressed` word is always 1. The block holds chunks:

```
[u16 FFFFh][u16 chunk length, including this 5-byte header][u8 flags] chunk data
```

| flag bit | meaning |
|---|---|
| 0 | the last chunk in this block |
| 1 | the file ends in this chunk |
| 2 | the chunk continues in the first chunk of the next block |
| 3 | the chunk is LZS-compressed |

The upper 4 flag bits are undefined; ignore them.

- A compressed chunk carries the 6-byte `[1][original length][RLE length]` subheader before its LZS data.
- A continuation chunk repeats that subheader; the receiver drops it.
- Each fill is one file read of (block capacity - 11) bytes, compressed with the history carried on (into a temporary buffer of 27E8h bytes).
- No new chunk is started when fewer than 111 bytes are left in the block.
- In framing B, RLE stays on while compression keeps succeeding, regardless of the "RLE Compression" setting.

## 3. RLE

| byte c | meaning |
|---|---|
| below 80h | c literal bytes follow; c = 0 is allowed |
| 80h or above | the next byte, repeated (c & 7Fh) times |

The encoder:
- writes a run of 3 or more equal bytes as `80h|n, byte`, n = 3..127, splitting longer runs at 127;
- sends what is left after a split as literals; for example 128 x 'x' becomes `FF 78 01 78`;
- keeps runs of 2 inside a literal group, which holds at most 127 bytes;
- reports failure (send the raw data) when its output is not shorter than its input.

Where a literal group ends (any cut decodes the same; this matters only for byte-identical output):
- a group that holds 126 bytes takes the next byte whatever it is (even the start of a run) and is closed at 127; the rest of a run then continues as a run if 3 or more bytes are left, else as literals;
- a pair (a run of 2) that arrives when the group holds 125 bytes closes the group at 125 and starts the next one;
- a run of 3 or more at 125 bytes or fewer closes the group.

## 4. LZS (ANSI X3.241)

**Tokens** (the bitstream is MSB-first):
- `0` followed by 8 bits: a literal byte.
- `11` followed by a 7-bit offset, or `10` followed by an 11-bit offset: a copy.

**Copy lengths:**

| code | length |
|---|---|
| 00 | 2 |
| 01 | 3 |
| 10 | 4 |
| 1100 | 5 |
| 1101 | 6 |
| 1110 | 7 |
| 1111 + nibbles | 8 + the sum of the nibbles; a nibble of 15 means another one follows |

**End of a stream:** the end marker `110000000` (a 7-bit offset of 0), padded with zero bits to the next byte. An empty input encodes as `C0 00`, and "A" as `20 E0 00`. A decoder also treats an 11-bit offset of 0 as the end.

**Offsets:** the decoder accepts up to 2047. The encoder uses distances up to about 1941.

**History:**
- Framing A: the encoder flushes and writes the end marker every block, and each block starts with an empty history.
- Framing B: the history carries across the chunks and blocks of one file. The window holds the LZS output, which is the RLE stream.
- The history is reset when a file is opened and after a failed compression. The decoder flag 1 resets only the bit reader, not the window.

## 5. The host as source (GET, op 0Bh)

- The client's copy record 1 must have **compressAvailable** (status +1Ch, record offset 30h) non-zero and a non-zero buffer size (record offset 38h). Send the buffer size 27E8h: the host does not check it against its block size, and a smaller value under-allocates.
- The source checks neither copy option 40h nor the client's compressOn.
- The host reports compressAvailable = 1 when it can compress, and compressOn in every record 4 (refreshed before each block).

## 6. The host as target (PUT, op 0Ch)

- **The decompressor exists only when copy option 40h is set.** Without 40h the reply echoes the client's compressAvailable value, and a compressed block would reach a missing decompressor and crash the host (unverified). Always set 40h before sending compressed blocks.
- Blocks with `compressed` = 0 are always accepted.
- With version >= 0101h and delta off, the target expects framing B and falls back to framing A for the rest of a file when a block does not start with FFFFh.

## 7. Stored fallback

**Framing A:**
- A block fails when LZS does not finish, or when 6 plus the LZS length is at least the raw length.
- The block then goes out as `[0][raw length][eof]` plus the raw data, and the history is reset.
- With "Attempt To Compress After Failure" at its default 0, compression stays off for the rest of the file: later blocks have `compressed` = 0, and the records report compressOn = 0.

**Framing B:**
- A fill that fails is stored raw, in a chunk with flag bit 3 clear; with the default setting the rest of the file goes as raw chunks. The outer word stays 1.

## 8. Settings (6.0b)

Section "File Transfer Options" (the settings file is unknown):

| setting | default |
|---|---|
| Max Compression Fill | 1 |
| Attempt To Compress After Failure | 0 |
| RLE Compression | 1 |
| Stac Compression Speed | 6 (search depth; unverified) |

## 9. Observed

With packet version 0100h (framing A) against a 6.0b host:
- **GET:** record 1 with compressAvailable = 1, buffer size 27E8h and option 40h: the host sent framing A blocks (`compressed` = 1, data starting `01 00` + original length + RLE length) and its records 4 had compressAvailable 1 and compressOn 1. With compressAvailable 1 and options 0 the blocks also came compressed; with option 40h and compressAvailable 0 they came stored. Text files came with an RLE length; random data came stored. All files were byte-identical after decoding.
- **PUT:** option 40h in records 1, 2 and 4. The host's record 1 answered compressAvailable 1; it accepted compressed blocks (with and without RLE) and stored blocks after them in the same file; its record 5 reported compressOn 1.
- Not seen yet: framing B (version 0101h), the host's reaction to a corrupt compressed block, PUT without 40h.

## 10. Examples

Synthetic, computed from the rules above.

LZS streams:

| input | LZS bytes | tokens |
|---|---|---|
| (empty) | `C0 00` | end marker |
| `A` | `20 E0 00` | literal 41h, end marker |
| `AAAAAAAA` (8 bytes) | `20 E0 7B 00` | literal 41h, copy offset 1 length 7 (`11 0000001 1110`), end marker |
| `ABCABCABCABC` (12 bytes) | `20 90 88 78 3F 1C 00` | literals A, B, C, copy offset 3 length 9 (`11 0000011 1111 0001`), end marker |

RLE: `02 41 42 85 20 01 43` decodes to `AB` + 5 spaces + `C`; `FF 78 01 78` decodes to 128 x `x`.

A framing A data block for a 64-byte file of `A` (41h) bytes, with RLE: the RLE output is `C0 41` (a run of 64), and the LZS stream of those 2 bytes is `60 10 70 00` (two literals, end marker):
```
01 00 40 00 02 00 60 10 70 00        flag 1, original length 40h, RLE length 2, LZS stream
```
Its block item: `compressed` = 1, length = 0Ah, end-of-file flag non-zero, then these 10 bytes.

## 11. Decoder sketch

```python
def lzs_decode(src, outlen, hist=b''):          # framing A: hist=b'' per block; B: carry hist per file
    out = bytearray(hist); base = len(out); pos = bits = nb = 0
    def get(n):
        nonlocal pos, bits, nb
        while nb < n: bits = (bits << 8) | src[pos]; pos += 1; nb += 8
        nb -= n; return (bits >> nb) & ((1 << n) - 1)
    while len(out) - base < outlen:
        if get(1) == 0: out.append(get(8)); continue
        off = get(7) if get(1) else get(11)
        if off == 0: break
        n = get(2)
        if n < 3: n += 2
        else:
            n = get(2)
            if n < 3: n += 5
            else:
                n = 8
                while True:
                    k = get(4); n += k
                    if k != 15: break
        for _ in range(n): out.append(out[-off])
    return bytes(out[base:base + outlen])

def rle_decode(s):
    o = bytearray(); i = 0
    while i < len(s):
        c = s[i]; i += 1
        if c & 0x80: o += bytes([s[i]]) * (c & 0x7F); i += 1
        else: o += s[i:i + c]; i += c
    return bytes(o)
```

## 12. Open questions

- Framing B on the wire.
- The settings file that holds "File Transfer Options".
- The host's reaction to a corrupt compressed block.
- Other changes between 6.00 and 6.0b in the copy path.
