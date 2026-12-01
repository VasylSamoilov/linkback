# Total Commander: "Port connection" over a parallel cable

This document describes the protocol of Total Commander's port connection ("Connect to other PC by cable", a direct parallel-cable connection) as implemented in Total Commander 6.58 (16-bit) and 11.58 (32/64-bit). The feature first appeared in Windows Commander 4.50. Total Commander 11.x also supports USB link cables for this connection; **USB is out of scope** here.

Certainty markers:
- No marker: behaviour of the original software that a compatible implementation must match.
- **Unverified:** a plausible reading that was not confirmed.
- **Unknown:** not established.

Nothing in this document has been observed on a real cable yet.

## 1. Overview

- **Parallel port only.** There is no serial (COM) variant in 6.58 or 11.58.
- **Roles:** one side is the **server**, the other the **client**. On the server Total Commander is blocked; the user works on the client, which shows the server's disks like an FTP site (`port://lpt1/c:/dir/`). A third choice, **Test**, checks the cable.
- **Speed:** every nibble is handshaked, so the speed is set by the two computers (the help text says about 50 kB/s).
- **Configuration:** none in the settings file. The port (LPT1..LPT4) comes from the dialog or from the `port://lptN/` URL. The base address is the BIOS printer port table entry; at start the control register is set to 04h (nINIT high, other control outputs inactive, interrupt off, output direction) and data to 00h.
- The help mentions a separate standalone DOS server; it is not covered here (unknown).

```
 commands / replies (text lines)     e.g. "LIST C:\DOS\*.*", "SIZE 1234", "OK"
 ---------------------------------------------------------------------------
 frame: magic 18 24 42 81 | len32 | seq32 | data[len] | sum32
 ---------------------------------------------------------------------------
 byte:  2 nibbles, D0..D3 -> peer S3..S6, D4 -> peer BUSY as strobe/ack, 4 edges per byte
```

## 2. Cable

The standard LapLink / Interlnk 4-bit parallel cable ("4 bit, not 8 bit" in the help). Control lines are not used.

| pin | | pin | role |
|---|---|---|---|
| 2 D0 | <-> | 15 nERROR (S3) | nibble bit 0 |
| 3 D1 | <-> | 13 SELECT (S4) | nibble bit 1 |
| 4 D2 | <-> | 12 PAPER OUT (S5) | nibble bit 2 |
| 5 D3 | <-> | 10 nACK (S6) | nibble bit 3 |
| 6 D4 | <-> | 11 BUSY (S7, read inverted) | strobe / ack |
| 25 | <-> | 25 | ground |

This is the same cable as LapLink Remote Access's 4-BIT mode ([laplink-ra-parallel.md](laplink-ra-parallel.md)), but the byte layer differs (idle level and D4 sense).

## 3. Byte layer

Notation: "out X" = write X to the data register (base+0); S = the status register (base+1). The peer's D4 shows up inverted in S bit 7: **peer D4 = 1 <=> S7 reads 0**. The peer's D0..D3 show up as S3..S6, so a nibble is `(S >> 3) & 0Fh`, and a peer value v gives `S & 78h = v << 3`.

**Idle:** both sides hold data = 00h, so the peer reads S7 = 1 and S3..S6 = 0.

### 3.1 Send one byte b

1. `out (b & 0Fh) | 10h`: the low nibble with D4 = 1.
2. Wait until S7 = 0 (the receiver has raised its D4).
3. `out b >> 4`: the high nibble with D4 = 0.
4. Wait until S7 = 1 (the receiver has dropped its D4).
5. Read `S & 78h`, the receiver's D0..D3 = its **verdict code**:
   - `00h`: go on.
   - `78h` (receiver wrote 0Fh, bad checksum): **restart the whole frame** from byte 0, with the sums reset.
   - `70h` (receiver wrote 0Eh, sequence error): stop, error.
   - `68h` (receiver wrote 0Dh, abort): stop, aborted.

### 3.2 Receive one byte

1. Wait until S7 = 0 (sender D4 = 1). Read S; `lo = (S >> 3) & 0Fh`.
2. `out 10h`: ack with D4 = 1 and D0..D3 = 0.
3. Wait until S7 = 1 (sender D4 = 0). Read S; `hi = (S << 1) & F0h`; byte = hi \| lo.
4. `out 00h`: ack with D4 = 0 and code 0. After the **last** byte of a frame the receiver writes the verdict code instead (section 4.3). Either way D4 = 0, so the sender sees the drop of D4 and the code in the same write.

### 3.3 Timing

- No fixed delays inside a frame. Each edge is first polled tightly 1000 times, then 10000 more times, then with a clock check (and message processing) up to **3000 ms**. When that runs out, the frame fails.
- Delays outside the frame layer: 50 ms after a failed send, 100 ms in the server's idle poll, 55 ms per test-mode step.
- **Failure signal from a receiver** (after a failed receive): out 1Eh, wait 100 ms, out 0Eh, wait 100 ms, out 00h.
- **"Unknown command" signal from the server:** out 0Eh, 1Eh, 0Eh, 1Eh, 50 ms each, then out 00h. Probably meant to make a waiting client time out (unverified).

## 4. Frame layer

### 4.1 Format

| offset | size | field |
|---|---|---|
| 0 | 4 | magic **18h 24h 42h 81h** |
| 4 | 4 | `len`, little-endian, 0..1000h |
| 8 | 4 | `seq`, little-endian, signed: 0 = command or reply line, 1..n = data blocks, FFFFFFFFh (-1) = abort |
| 12 | len | data |
| 12+len | 4 | checksum: `s1` (little-endian word), then `s2` (little-endian word) |

- **Checksum:** s1 = 1, s2 = 0. For each **data** byte (the header is not covered): `s1 += b; s2 += s1`, both 16-bit and wrapping, **no modulo 65521**. The trailer dword is `s2 << 16 | s1`. This is Adler-32 without the modulo.
- The receiver clamps `len` > 1000h to 1000h only after the frame is in; the frame size is taken from the unclamped header.
- **Command lines** are sent **without** CR/LF and without a NUL; `len` is the string length. Lines are at most 255 bytes. The client turns every `/` into `\` before sending.
- Until CONNECT has been answered, a client sends nothing but `CONNECT`.

### 4.2 Resync

After the four magic bytes have been read:
- if they are the magic, go on;
- if bytes 1..3 are `18 24 42`, shift by one (the byte in hand is taken as 81h without a check);
- if bytes 0..2 are `24 42 81` (the first 18h was consumed), shift the other way;
- otherwise fail.

The last case is used on purpose: **the server's idle poll consumes the first frame byte 18h** as a wake-up (section 5.1), and the frame parser then starts at 24h.

### 4.3 Receiver verdict after the last byte

| condition (checked in this order) | data written | receiver result | the sender sees |
|---|---|---|---|
| received seq = FFFFFFFFh | 0Dh | aborted | 68h -> aborted |
| checksum bad | 0Fh | keeps receiving; after **more than 10** bad frames, error | 78h -> resend the frame |
| checksum OK, seq = expected | 00h | OK | 00h -> OK |
| seq != expected, and the receiver expects FFFFFFFFh (it wants to abort) | 0Dh | aborted | 68h -> aborted |
| seq != expected otherwise | 0Eh | aborted if \|difference\| <= 2, else error | 70h -> error |

- The abort seq is tested **before** the checksum.
- No windowing: one frame in flight, stop-and-wait. Retransmission happens only on a bad checksum, and the sender repeats the frame at once, without a limit of its own (the receiver's limit of 10 ends it). A 1000h block is resent whole, so a line that garbles more than about one byte in 4 KB never gets a block through.
- A bad **header** (magic not recoverable) ends the receive at once with the failure signal; there is no resend.
- After a failure (70h, 68h or timeout) the sender writes 00h and waits 50 ms.
- **Turnaround:** nothing tells the receiver that the sender has seen its last ack. If the receiver raised D4 for its own reply before the sender read the drop, the sender would time out. The original program's gap is its command processing. Likewise the server returns to its idle loop and writes 00h right after a verdict, so a sender that reads late can take a 0Dh for 00h. **Implementation note:** wait about 2 ms after the last verdict before sending, and keep a verdict on the lines for about 2 ms before the idle 00h or a signal.

### 4.4 Data streams (file contents, listings)

- Blocks of up to **1000h** bytes with seq = 1, 2, 3, ... The stream ends when the receiver has the byte count from the preceding `SIZE` line. There is no end frame, and no empty frame when the size is a multiple of 1000h.
- The receiver's count starts at the **resume offset** and runs to SIZE, so **`SIZE` is the whole file size**, not the remainder.
- SIZE 0 (or SIZE equal to a resume offset of 0): no blocks; the receiver creates the file and sets its time and attributes. SIZE equal to a non-zero resume offset: nothing happens.
- If the receiver cannot create or open the file, it expects seq FFFFFFFFh from the start, so the sender's first block gets 0Dh. A write error does the same in the middle of a stream.
- **Abort by the sender:** a frame with len = 0 and seq = FFFFFFFFh.
- **Abort by the receiver:** it sets its expected seq to FFFFFFFFh; the sender's next block then gets 0Dh.
- **Resume check on upload:** when the first block of a resumed upload arrives, the receiver compares its first 200h bytes with the file it already has at the resume position, and aborts on a mismatch.

## 5. Session layer

### 5.1 Server idle loop and wake-up

- The server writes 00h and reads S every 100 ms.
- When S7 = 0 (client D4 = 1) and the nibble is 8, it acks with `out 10h` and waits for S7 = 1. If the next nibble is 1, it writes 00h and starts receiving a command frame. Otherwise it writes 0Eh.
- In other words, the server reads the byte **18h**, the first magic byte, by hand.

### 5.2 Connect

1. The client sets control 04h, data 00h. If S7 = 1 (the server is idle), it sends one byte **18h** by hand (out 18h, wait S7 = 0, out 01h, wait S7 = 1). This wakes the server's idle loop, so the CONNECT frame then arrives with its full magic. If S7 = 0 the attempt fails and is retried.
2. The client sends the line **`CONNECT`**, or **`CONNECT S`** when the client itself has no long file names. An 11.x client may add **` U`** to ask for UTF-8 (it depends on an internal flag of the client; probably set on Unicode Windows versions, unverified).
3. The server: "S" anywhere in the line selects 8.3 names; with an 11.x server, "U" anywhere selects UTF-8. It replies **`OK`**, plus **` S`** when the server has no long names or the client asked for short names, plus **` U`** in UTF-8 mode (11.x).
4. The client: the reply must start with `OK`. "S" anywhere -> 8.3 names; "U" -> UTF-8 lines and names; "A" anywhere -> the server takes text mode (no server ever sends "A", so clients always use `PUT` and `GET`).
5. On failure the client retries ("Retry: Wait n sec").

A 6.58 Windows 3.x peer has no long names, so it always runs in "S" mode (8.3 names).

**Character set:** without "U", names travel in the **Windows ANSI code page** of the machine (not the DOS OEM code page); the server converts to OEM only at its DOS calls. With "U" (11.x on both ends), lines and listing names are UTF-8. Against a 6.58 server an 11.x client falls back to 8.3 names in ANSI.

### 5.3 Requests and replies

Parameters start right after the space. Paths are DOS paths with `\` (for example `C:\DIR\FILE.TXT`). `<n>` is a decimal number. Error numbers are Pascal I/O result codes. The server compares case-sensitive prefixes.

| client sends | server action | server replies |
|---|---|---|
| `CONNECT[ S][ U]` | section 5.2 | `OK[ S][ U]` |
| `PUT <path>` / `APUT <path>` | store the target name; it must have ':' as its second character, otherwise it is cleared. Reset TIME/ATTR | none |
| `TIME <n>` | file time for the upload: DOS packed date/time as a signed decimal longint (11.x: a trailing `+` is a flag) | none |
| `ATTR <n>` | file attributes for the upload | none |
| `REST ?` | open the target and compute the resume offset ((size - 1000h) div 400h) x 400h, at least 0 | `REST=<n>`, or `REST ERROR <n>` |
| `REST <n>` | set the resume offset (for GET; 11.x also for a following PUT) | none |
| `SIZE <n>` | **start of an upload**: receive n bytes as data blocks, then set time and attributes. Only when a target name is stored; otherwise the client's blocks run into the idle loop | none |
| `GET <path>` / `AGET <path>` | open, seek to the resume offset | `FILE ERROR <n>`, or `REST <pos>` (only when pos != 0), `TIME <n>`, `ATTR <n>`, `SIZE <n>` (whole size), then data blocks from pos |
| `LIST <path>` | build the listing (section 5.4); send `WAIT` once a second while building | `WAIT`... then `SIZE <n>` then data blocks; or `FILE ERROR <n>` / `DIR ERROR <n>` |
| `DEL <path>` | clear attributes, erase | `OK` / `FILE ERROR <n>` |
| `MD <path>` | make directory | `OK` / `DIR ERROR <n>` |
| `RD <path>` | remove directory | `OK` / `DIR ERROR <n>` |
| `RNFR <path>` | remember the old name | none |
| `RNTO <path>` | rename | `OK` / `RENAME ERROR <n>` |
| `XMD5 <path>` | 11.x only: start an MD5 of the file | none |
| `GETMD5` | 11.x only: wait for the MD5, sending `WAIT` every second | `MD5=` + 32 upper-case hex digits, or `ERROR: OPEN`, `ERROR: READ`, `ERROR: <n>` |
| anything else | the "unknown command" pulse signal (section 3.3) | none |

- `APUT` and `AGET` take exactly the same path as `PUT` and `GET` on the server; there is no text mode on the server.
- There is no QUIT command. The client just stops; the server user ends the server.
- The client skips any number of `WAIT` lines while it waits for a reply. A single reply wait is limited by the 3 s frame timeout, which is why the server sends `WAIT`.
- A 6.58 server answers `XMD5` with the unknown-command signal and never answers `GETMD5`.
- **Client PUT order:** `PUT path`; optionally `REST ?` -> `REST=n` (the client seeks locally); then `TIME n`, `ATTR n`, `SIZE n`, then the data blocks.
- **Client GET order:** optionally `REST n`; then `GET path`; then the reply lines and the data.

### 5.4 Listing format

- One line per entry: `name TAB size TAB time TAB attr CR LF`. All numbers are decimal: size in bytes (11.x: 64-bit above 2 GB), time = DOS packed date/time as a longint, attr = the DOS attribute byte. "." and ".." are left out.
- **Request parsing:** the argument is cut after its **last** `\`. The head (with that `\`) is the folder, the tail the mask; a mask of "" or `*.*` means everything; another mask selects matching files plus all directories. So `LIST C:\DOS` lists `C:\` filtered by `DOS`: a client must send `C:\DOS\` or `C:\DOS\*.*`.
- **Drive list:** a head of "" or `\` gives the drive list: `A:` TAB `0` TAB `-2` TAB `16` CR LF for every present drive (the name has no backslash).
- In 8.3 mode, entries with an alternate short name are listed by that name.
- Find errors 0, 2 and 12h give an empty listing; any other is `DIR ERROR <n>` (11.x: `DIR ERROR: Access denied!` for a missing drive). `FILE ERROR <n>` means the temporary listing file could not be made.
- The Total Commander client sends its current directory with a trailing separator and no mask (`LIST C:\DIR\`); the root arrives as an empty argument (the drive list).

### 5.5 Test mode

- Each side sends 16 patterns `00 1F 00 1F 00 01 00 02 00 04 00 08 00 10 00 1F`, each held for 4 x 55 ms, and samples `((S >> 3) ^ 10h) & 1Fh` looking for the walking-one sequence.
- It reports "This side of cable OK (Pin 10-15)!" or the bad pins (pins 15, 13, 12, 10, 11).
- On ports other than 3BCh, test mode may switch an ECP port into byte (PS/2) mode first.

## 6. Versions

- The frame layer, the byte layer, the resync rules, the verdict codes, the retry limit and the sequence rules are the same in 6.58 and 11.58; only the timeouts differ.
- 11.x adds: the ` U` (UTF-8) option, `XMD5` / `GETMD5`, `REST n` before a PUT, the `+` flag on `TIME`, 64-bit sizes in listings, and USB cables (out of scope).

## 7. Relation to LapLink

It is Total Commander's own protocol; only the cable is shared.
- **LapLink Remote Access 2.11** ([laplink-ra.md](laplink-ra.md), [laplink-ra-parallel.md](laplink-ra-parallel.md)): T and R bytes, then `h1, len_hi, len_lo, hchk, data, trailer` with negotiated checksums and a hello frame; data in words; 4-BIT and 8-BIT modes. Total Commander has no T/R bytes, a 12-byte header with the magic `18 24 42 81`, little-endian 32-bit fields, a fixed Adler-like sum and verdict codes on D0..D3. They share the cable and the nibble direction (D0..D3 -> S3..S6, D4 -> BUSY as the strobe), but not the idle level or the D4 sense.
- **LapLink for Windows 6** ([laplink6-link.md](laplink6-link.md)): AAh sync, CRC-16, big-endian fields, a sliding window. Not compatible.

## 8. Examples

Synthetic frames, computed from the rules above.

```
CONNECT              18 24 42 81 07 00 00 00 00 00 00 00 43 4F 4E 4E 45 43 54 0B 02 1D 08
OK S                 18 24 42 81 04 00 00 00 00 00 00 00 4F 4B 20 53 0E 01 B4 02
LIST C:\*.*          18 24 42 81 0B 00 00 00 00 00 00 00 4C 49 53 54 20 43 3A 5C 2A 2E 2A B8 02 BC 11
data block 1 "hello" CR LF
                     18 24 42 81 07 00 00 00 01 00 00 00 68 65 6C 6C 6F 0D 0A 2C 02 7A 0A
abort (len 0, seq -1)
                     18 24 42 81 00 00 00 00 FF FF FF FF 01 00 00 00
```

Checksum of `CONNECT`: s1 = 1 + 43h + 4Fh + 4Eh + 4Eh + 45h + 43h + 54h = 020Bh; s2 = the sum of the running s1 values = 081Dh; trailer `0B 02 1D 08`.

A download of a 7-byte file:
```
client: REST 0 (optional)    GET C:\HELLO.TXT
server: TIME <n>      ATTR 32      SIZE 7      [block seq 1: "hello" CR LF]
```

## 9. Open questions

- The standalone DOS server mentioned in the help (not available here).
- The exact purpose of the "unknown command" pulse signal.
- Behaviour against the original program on a real cable (nothing observed yet).
