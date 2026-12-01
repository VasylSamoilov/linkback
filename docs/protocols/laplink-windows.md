# LapLink for Windows 6.0, 6.0b and 7.5: Windows peer protocol

This document describes how to talk to a LapLink for Windows 6.0, 6.0b or 7.5 peer: the serial "Cable" link of the Windows programs, the connection manager and its security check, and the services above it (file transfer, chat, remote control), plus the 7.5 differences (encryption, TCP/IP). The AAh-frame link and the session layer (B0h/91h/D3h/16h/27h/14h/55h) are described in [laplink6-link.md](laplink6-link.md) and are not repeated here. The compressed file block formats are in [laplink-windows-compression-60b.md](laplink-windows-compression-60b.md).

Certainty markers:
- No marker: behaviour of the original software that a compatible implementation must match.
- **Observed:** seen on the wire with an unmodified LapLink for Windows 6.0b host.
- **Unverified:** follows from the known behaviour, but a step was not confirmed.
- **Unknown:** not established; see the open questions at the end.

## 1. Overview

- A Windows LapLink peer is reached like the DOS host: link up, session connect (B0h) to **connection id 0** (the connection manager), request `03` lists the services as (service type, connection id) pairs, then B0h to the service's id with a **security header** in front of any service data.
- Service types: **1 Chat, 2 File Transfer, 3 Remote Access, 4 Remote Control, 5 the connection manager ("Modem")**, 6 "Services" and 7 "All Services" (list pseudo-types), 8 DOS/Windows transition.
- File transfer, Clone, SmartXchange and 7.5's Xchange Agent all run over **service 2**.
- Chat is a trivial service (section 7).
- A Windows host's **Cable** COM port (`Type=Serial`) does not run the AAh-frame link at all but a half-duplex token link (section 2). Ports configured as a modem, TCP/IP and the DOS host use the AAh frames.
- 7.5 keeps the 6.0 link and session layers. The version differences are visible in the connection manager (request `00`, new request `09`), in the security header (40h bytes instead of 3Eh) and in optional fixed-key "encryption" (section 9).
- Remote Install and Remote Node are not session services of this kind (Remote Install drives the port directly; see [laplink6-link.md](laplink6-link.md) section 9).

## 2. Serial cable link (Windows "Cable" port)

**Observed** between two 6.0b peers and with a client against a 6.0b host. The driver does its own UART I/O and receives a frame by polling with interrupts off.

### 2.1 Tokens

Single bytes. Outside frames, every byte other than these five is dropped.

| token | meaning |
|---|---|
| A0h | "I have a frame". Repeated every 100 ms while unanswered, at most retries + 1 times; after three failed link requests, every 5 s |
| F0h | "send it": the receiver is now polling for the frame |
| 50h | ACK, nothing to send |
| 60h | ACK, and "I have a frame too" (the peer answers F0h at once) |
| 90h | data CRC bad: send the frame again |

A bad header CRC or a timeout gets no answer; the sender repeats A0h and the same frame after its answer timer (2054 / (rate / 6400) x 2 ms, i.e. 342 ms at 115200).

**Collision** (both sides send A0h): the requester (the side that sent the link request 01) ignores the peer's A0h; the responder gives way.

### 2.2 Frame

```
[type][b1][b2][b3][len BE16][dcrc BE16][hcrc BE16] + len data bytes
```
- dcrc = the link CRC-16 of [laplink6-link.md](laplink6-link.md) section 4.2 over the data; send 0 when len = 0.
- hcrc = the same CRC over the 8 header bytes **with len and dcrc taken little-endian** (byte-swapped relative to the wire), sent big-endian.
- b1: unused (0).
- b2: the sender's frame number, modulo 256, advanced when the ACK arrives (a resend keeps the number). The receiver accepts the next number and acknowledges; the previous number is acknowledged again and dropped; anything else is out of sequence. There is **no N(R)**: 50h/60h are the acknowledgement.
- Numbering: the requester's 01 = 0, its 02 = 1, its data from 2; the responder's 03 = 0, its data from 1.
- b3: opaque to the link; it carries the session message flags (80h first part, 40h last part of a session message; C2h was seen on D3h and 55h messages).

| type | name | data |
|---|---|---|
| 01h | link request | 18-byte parameter block |
| 03h | link accept | 18-byte parameter block |
| 02h | link confirm (by the requester) | none |
| 08h | data | session message (or part of it) |
| 10h | keepalive | none; sent after 5 s without traffic |

### 2.3 Link set-up

- 01 -> 03 -> 02. With crossing 01s, the side that has already sent its 01 answers with 02.
- The link starts at **19200 baud**. Both sides count the link as up **1 s after the 02** and then switch to the lower of the two advertised maximum rates.
- **A data frame sent before the 1 s settle time is lost** (**observed**: the host then hung until it was restarted).
- There is no disconnect frame. A peer notices a dead link when its A0h tokens stay unanswered.

### 2.4 Parameter block (18 bytes in 01 and 03)

| offset | value | meaning |
|---|---|---|
| 0 | 0Ch | constant |
| 1 | 10h | constant |
| 2 | 01h | constant |
| 3 | 0Ah | retries |
| 4 | w BE | maximum data length (capped at 806h) |
| 6 | 6 bytes | 0 |
| 12 | w BE | UART type (2 = 16550A) |
| 14 | w BE | port flags: bit 0 enabled, bit 5 cable, **bit 3 = no "fast" mode** |
| 16 | w BE | maximum baud rate as a Windows baud code (FF18h = 19200 ... FF23h = 115200; table in [laplink6-link.md](laplink6-link.md) section 3.1) |

**Fast mode** (both sides without flag bit 3, and CTS and DSR high): the data part travels both as UART bytes from the front and as bits over DTR/RTS from the back. A plain serial port cannot do this: **a client must set flag bit 3**.

### 2.5 Idle

**Observed:** while the client sent a 10h keepalive every 5 s, the host answered each with 50h and sent no frame of its own for 95 s. A client must count tokens, not only frames, as signs of life.

## 3. Finding a peer's services (connection manager, connection id 0)

The connection manager answers the first byte of each 27h data message on its connection.

| request | DOS host | Windows 6.0 / 6.0b | Windows 7.5 |
|---|---|---|---|
| `00` | `04 02 06 00` | `04 01 01 00` | `04 01 07 00` |
| `01` | `05` + 21-byte name | `05` + 21-byte name | `05` + 21-byte name (22 bytes) |
| `02` | `06` + 25 zero bytes | no answer; closes the exchange | `08` |
| `03` w max, b filter | `07`, w count, w n, name (21) at +5, pairs from +1Ah | same | same; pairs (type, id) for the registered service types 1..8, at most `max`; length 1Bh + 2n |
| `09` b1..b8 | no answer | `08` | **`0A 08 02 07 00`** + 4 bytes, each = min(request byte 5..8, own option) (section 9.2) |
| other | | `08` | `08` |

- `00` answers `04`, a platform byte (2 = DOS, 1 = Windows; unverified), a version byte (DOS 6.0: 06h, Windows 6.0: 01h, Windows 7.5: 07h), 00. A client can tell a 7.5 peer from a 6.0 peer by `00`.
- The connection id of a service is the id its listener was opened on; the file-transfer listener's id **changes after every connection** (it listens again; **observed**).
- 7.5 also answers the DOS-style login requests `65`, `67`, `68` for modem logins. Over a cable the security check happens per service connect (section 4).
- **Observed** with a 6.0b host: `00` -> `04 01 01 00`; `01` -> `05` + the machine name; `03 0A 00 07` -> services 2 (File Transfer), 1 (Chat), 4 (Remote Control).

## 4. Security header (B0h connect data)

A service connect carries a security header followed by the service's own connect information; at most 200 (C8h) bytes in total.

| offset | size | content |
|---|---|---|
| 00h | 21 | caller's machine name (20 characters + NUL) |
| 15h | 21 | user name |
| 2Ah | 11 | password (10 characters + NUL) |
| 35h | 1 | requested service type (1, 2, 4, ...; 5 for the connection manager) |
| 36h | 2 | unknown (the DOS host reads it as a permission word) |
| 38h | 2 | unknown (the DOS host reads it as a second permission word) |
| 3Ah | 2 | 7.5: four version nibbles: bits 0..3 data encryption, 4..7 compression, 8..11 password encryption, 12..15 user-name encryption (0 = none, plain). 6.0: part of a dword filled by the host |
| 3Ch | 2 (6.0) / 4 (7.5) | 6.0: rest of the host-filled dword; 7.5: zeroed by the host |
| **3Eh (6.0) / 40h (7.5)** | | service connect information |

- **Header size: 3Eh in 6.0, 40h in 7.5.** A 7.5 host accepts a short (6.0) header but refuses a total below 40h with reason 6; pad to 40h. A 6.0 host reading a 7.5 header sees the service information two bytes late.
- File transfer sends **no** service connect information. Chat and remote control: unknown content.
- The 6.0b viewer sends service type **6** ("Services") for the connection-manager connect.

**Host-side check** (6.0 and 7.5 alike):
1. Service types 5 and 6 skip the check.
2. 7.5: +35h must equal the service's type, else reason **6**.
3. Security mode: **private** -> reason **2**; **login list** -> step 4; **public** -> permitted if the global permission bits allow the service.
4. Login list: user name not found -> reason **3**. Password: 6.0 compares case-insensitively in plain text; 7.5 upper-cases both and compares 11 bytes when the password type nibble is 0, else transforms with that type (section 9.3) and compares. Mismatch -> reason **4**.
5. Permission bits per requested type: **Chat 08h, File Transfer 02h, Remote Control 01h**. Any other type or a clear bit -> reason **5**.

| reason | text |
|---|---|
| 2 | Private System |
| 3 | Unknown User |
| 4 | Bad Password |
| 5 | Service Denied |
| 6 | Invalid Service |
| 7 | Service In Use (unverified) |

The reject is D2h; its argument is very probably 0100h + reason (unverified; the DOS host's 0104h fits). The accept is 91h with argument 0100h.

## 5. Client sequence for a Windows host

1. Link up: on a Windows host's Cable port with the token link of section 2 (no modem dialogue, no C0/D0); on a modem port, and with the DOS host, with the AAh frames. Wait 1 s after the 02 frame before the first data.
2. B0h to connection id 0 with a security header (service type 5 or 6); wait for 91h, send D3h, grant credits.
3. `00` (product and version), `01` (name), `03 0A 00 07` (services). **Do not send `09`**: it switches a 7.5 host to the ciphers of section 9.3; a 6.0 host answers `08`, the DOS host does not answer at all.
4. B0h to the service's id with the security header (3Eh bytes for a 6.0 host, 40h for 7.5, chosen from the `00` version byte; a 40h header zero-filled at +3Ah..+3Fh also works for 7.5): +35h = the service type, user and password in plain upper case (or empty on a public host), version nibbles 0, then the service information. 91h arg 0100h = admitted, D2h = refused. A 7.5 host then compares plain text. That no data encryption applies without `09` is unverified.
5. Service traffic in 27h data messages, with credits: file transfer (section 6), remote control (section 8), chat (section 7).

## 6. File transfer service (service type 2)

### 6.1 Packet

One service message = one 27h data message. Little-endian words.

| offset | size | field |
|---|---|---|
| 00h | 2 | offset of the header = 0004h |
| 02h | 2 | offset of the items = 0016h (a receiver uses these two words, not fixed values) |
| 04h | 2 | COMMAND (section 6.2) |
| 06h | 2 | OP (section 6.3) |
| 08h | 2 | TYPE (1 = copy packet, else 0) |
| 0Ah | 2 | format version: **0100h** (6.0), **0101h** (6.0b), 1010h (7.5); not checked by a 6.0 server |
| 0Ch | 2 | error status (initially 1) |
| 0Eh | 2 | extended error |
| 10h | 2 | total length = 16h + length of the item area including its terminating 0 word |
| 12h | 4 | 0 |
| 16h | | items `[u16 n][n bytes]` ..., closed by `u16 0`; capacity 27E8h bytes |

The connection layer adds no wrapper of its own inside the 27h data (apart from 7.5's optional cipher).

### 6.2 COMMAND

| id | name | use |
|---|---|---|
| 1 | NEW | the client's request |
| 2 | CONTINUE | more follows (either side); for requests that did not fit one packet, and for copy steps |
| 3 | CANCEL | abort |
| 4 | DONE | end of an operation (server), then a bare DONE from the client |
| 5, 6, 7 | VIEWUPDATE | view updates (payload unknown) |
| 8 | COMMERROR | communication error |
| 9 | OPERROR | operation error: header error status, items = error path, valid path |
| 0Ah | OPCONFIRM | a confirmation answer item (overwrite dialogs) |
| 0Bh | SLAVE | the copy target's replies |

The server answers each step with 2 (more follows; it then waits for the client's 2), 4 (done) or 9 (error). The client answers an error with 4 (give up) or 2 (retry or skip). How many packets may be in flight is unknown.

### 6.3 OP and request items

| op | name | request items (after the header, command 1) |
|---|---|---|
| 2 | DirUpdate | u32 drive mask |
| 3 | VolumeList | u32 drive mask (0 or FFFFFFFFh = all) |
| 4 | MakeDir | path |
| 5 | ListDir | u32 request id, path, 5 x u16 options, file filter |
| 6 | Delete | u16 delete options, file filter, then the iterator: u16, path (base directory, when it changes), name per entry |
| 7 | Rename | old path, new path |
| 8 | ComputeSize | iterator as Delete |
| 9 | Run ("Execute on Guest") | path, u16 mode (unknown) |
| 0Ah | CopyLocal | both ends on the same server |
| 0Bh | **CopyRemote** | the server is the **source**: a client that *gets* files sends this |
| 0Ch | **CopySlave** | the server is the **target**: a client that *puts* files sends this |

### 6.4 Objects (6.0 format)

This is what 6.0 writes, and what 7.5 writes for a peer at version 0101h or below.

| object | bytes |
|---|---|
| path | u16 drive (1 = A: .. 1Ah = Z:, 0 = none) + path, NUL-terminated |
| name | string, NUL-terminated |
| date | u32: DOS time (low word) + DOS date (high word), **local time** |
| file entry | u16 attr, u16 flags, u32 DOS time/date, u32 size, 8.3 name NUL |
| volume info | 20h bytes: +0 u16 drive, +2 u32 total bytes, +6 u32 free bytes, +0Ah u32 bytes per cluster, +0Eh u16 attr (1 read-only, 2 removable, 4 network, 10h RAM disk, 20h CD-ROM), +10h u32 (unknown, perhaps the volume ID), +14h label 11 characters + NUL |
| file filter | u16 attribute mask, u32 date from, u32 date to (DOS; 0 = no limit), u16 (unknown), pattern NUL |
| copy / delete options, drive list | u32 / u16 / u32 bit sets |

- Attributes: 1 read-only, 2 hidden, 4 system, 10h directory, 20h archive, 80h normal, 100h temporary.
- Copy options: 1 SmartXchange, 2 include subdirectories, 4 newer only, 8 existing only, 10h confirm overwrite, 20h confirm read-only, **40h compression, 80h delta (SpeedSync)**, 100h force, 200h move, **400h clone directory, 800h clone delete**, 1000h log, 2000h list, 4000h delta error, 8000h single file, 10000h show statistics, 20000h change target name (7.0 format and later), **40000h session recovery = resume (7.1 format only)**.
- Delete options: 1 ignore filter, 2/4/8/10h confirm directory/file/read-only/system, 20h no read-only, 40h no system, 80h to the Recycle Bin.
- Copy status codes: 0 none, 1 error, 2 new file, 3 file done, 4 progress, 5 exception, 6 delete directory, 7 delete file, 8 delta preparation, 9 delta error resend.
- Copy exceptions: 1 newer, 2 exists, 3 overwrite, 4 read-only, 5 clone target newer, 6 clone delete system, 7 system, 8 operating-system file, 9 share violation, 0Ah directory name exists, 0Bh file name exists.

### 6.5 Requests and replies

**Observed** with a 6.0b client and host:
- Every request: command 1, header TYPE 0 (1 only for copies). The server ends with **4 DONE** (or 9); the client then sends a **bare 4 DONE** (OP 1, no items). To give up after 9 the client also sends 4. The reply's OP word is not set by the server.
- A path as sent by 6.0b: drive word **0** and the full path *with* the drive letter (`00 00 "C:\"`).
- **VolumeList (3):** `[u32 mask]` (0 = all). Reply DONE: `[u32 existing drives]` + one volume info per item. A floppy drive without a disk shows attribute 2 and sizes 0.
- **ListDir (5):** `[u32 request id][path][5 x u16: recurse, -, mark expandable, path walk, echo id][file filter]`; 6.0b sends the options `0, 0, 1, 0, 1` and a filter with attribute 0, dates 0, u16 1, pattern "". The server lists "*.*" with attributes 37h whatever the filter says. Reply: `[id]` (echo), `[volume info of the drive]`, `[u16 n]` + n more volume infos, then **one file entry per item** (+2 = directory depth; attribute 4000h = has subdirectories), at most 100 per packet. A full packet goes as 2 CONTINUE and the next follows without an answer; the last is 4 DONE. "." is never listed.
- **MakeDir (4):** `[path]` -> DONE `[file entry of the new directory]`.
- **Rename (7):** `[old path][new path]` (full paths) -> DONE `[name]`.
- **Delete (6):** `[u16 options][file filter][u16 1][path dir][name]...`; a directory is deleted recursively without a flag -> DONE `[u16 files, u16 dirs, u16, u16, u32 free bytes]`.
- **Iterator names are literal:** a copy request with the name `*.*` was answered with 9 OPERROR 0006h and the path `...\*.*\*.*`. Several names after one path in one request were all copied, one after the other. A client expands wildcards itself from a ListDir.

### 6.6 Copy record

Copy packets have header TYPE 1; their first item is the copy record:

| offset | size | field |
|---|---|---|
| 00h | 2 | copy TYPE: 1 request/setup, 2 file header and its answer, 3 no-data done, 4 data block, 5 target closed the file, 6 restart file, 7 skip, 8 exists, 9 delta key |
| 02h | 2 | count of directory-level entries at 38h + 2Ah (0) |
| 04h | 2 | 0 = file, else a directory entry |
| 06h | 4 | copy options |
| 0Ah | 4 | source free space (FFFFFFFFh = unknown) |
| 0Eh | 4 | target free space (FFFFFFFFh = unknown) |
| 12h | 2 | unknown (0) |
| 14h | 24h | status: u16 code, u16 exception, u32 bytes copied, u32 file size, u32 bytes on the wire, u32 total copied, u32 files, u32 directories, u16 compressAvailable (+1Ch), u16 compressOn, u16 deltaAvailable, u16 deltaOn |
| 38h | 5Ah | TYPE 1..3 only: u16 buffer size (27E8h), file image (u16 attr, u32 DOS time/date, u32 size, 4 zero bytes, 8.3 name in 16 bytes), u32 + u32 (send 0), u16 link driver type, 8 x {u16 attr, u32 time} directory levels |
| 92h | | TYPE 1..3 only: source path, target path |

**GET (op 0Bh, the peer is the source; observed, files byte-identical):**
1. Client: NEW `[record 1: target dir][file filter][u16 1][path dir][name name]...`.
2. Per file the server sends 2 CONTINUE `[record 2]` (file, sizes, full source and target paths).
3. The client echoes it with status 2 (2 CONTINUE, header TYPE 1); any other status skips the file.
4. The server sends 2 CONTINUE `[record 4][block]` packets **without waiting**, until the block with the end-of-file flag.
5. The client answers 2 CONTINUE `[record 5]`.
6. After the last file the server sends 4 DONE (no items) and the client 4 DONE.

**PUT (op 0Ch, the peer is the target; observed):**
1. Client: NEW `[record 1]`; server: 0Bh `[record 1]` (its free space, compressAvailable).
2. Client: 2 CONTINUE `[record 2]` (file entry, status 2, file size, **target path = full path including the file name**); server: 0Bh `[record 2]` (status 2 = go on; 5 + exception = declined, e.g. 0Ah "directory name exists").
3. Client: 2 CONTINUE `[record 4][block]`... (no answer per block); server: 0Bh `[record 5]` after the end-of-file block.
4. Client: 4 DONE.

The FORCE option (100h) creates missing directories, **including one named like the file** (**observed**); leave it clear and create directories with MakeDir.

### 6.7 File block

- The block item is `u16 compressed, u16 length, u16 end-of-file flag` + data, at most 27A4h data bytes after the record item.
- Compressed data, the stored fallback and the two framings (6.0 per-block streams; 6.0b chunked streams for version 0101h): [laplink-windows-compression-60b.md](laplink-windows-compression-60b.md).
- Compression is used only with copy option 40h. The source compresses only when the client's record 1 has compressAvailable set; the target decodes per block, so plain blocks are always accepted.
- 6.0 uses Stac LZS (ANSI X3.241). 7.5 adds zlib deflate (types 2 and 3 = level 1 and 6) for peers at format 1010h and keeps LZS for 6.0-format peers. How 7.5 chooses type 2 or 3 is unknown.
- **Observed** with packet version 0100h, both ways: GET with compressAvailable = 1 in record 1 (record offset 30h), option 40h and buffer size 27E8h gave compressed blocks; compressAvailable alone turns compression on, option 40h alone does not. PUT with option 40h in records 1, 2 and 4: the host accepted compressed blocks (with and without the RLE pass) and stored blocks in the same file.
- **Delta** (SpeedSync, option 80h): the target sends block keys of its existing file, the source sends a delta; the wire format is unknown. Leave 80h clear.
- **Resume** (40000h): 7.1 format only; none in 6.0.

### 6.8 Format versions, long names, code pages (7.5)

- Version constants 0100h, 0101h, 1000h, 1010h. 7.5 uses min(own 1010h, peer), or 1000h if the peer reported 0. Objects are written in the **6.0 format** for a peer at <= 0101h, 7.0 format at <= 1000h, 7.1 format at <= 1010h.
- 7.0/7.1 formats (7.5 only): dates are 8-byte FILETIMEs; a 7.1 file entry is [u32 attr, u32 size, u8, u8 bits (2 = no separate short name)] [FILETIME] [long name] [short name if needed]; volume info has 64-bit sizes and a file-system byte (1 unknown, 2 FAT, 3 VFAT, 4 HPFS, 5 NTFS); filters have FILETIME bounds. Their exact layouts are unverified.
- **Long file names are only exchanged in the 7.0/7.1 formats.** A client announcing 0100h gets 8.3 names from both 6.0 and 7.5 hosts.
- Code page: 6.0 names are in the **DOS OEM code page**; 7.5 names are in the **Windows ANSI code page**. Nothing converts between them in the copy path, so non-ASCII names may differ between 6.0 and 7.5 peers (unverified).

## 7. Chat (service type 1)

- One chat message (one line, sent with Enter) is the text with a two-byte prefix:

| offset | content |
|---|---|
| 0 | 02h = offset of the text (the receiver starts the text at buf + buf[0]) |
| 1 | kind: `D` (44h) whole message in one packet; `A` (41h) first part, `B` (42h) middle part, `C` (43h) last part |
| 2.. | text, Windows ANSI, no terminator required |

- Receive buffers are 0C00h bytes. A sender splits a longer message into parts of 0BFEh characters (`A`, `B`, ... `C`).
- **Multi-part messages are mishandled by the receivers of both 6.0 and 7.5**: the `B` and `C` texts are not appended. **A client should send only `D` messages with at most 0BFCh text bytes.**
- No colour is sent; there is no character-set conversion; typing is not sent live.
- **Observed** (6.0b): the host sends every line as `02 'D'` + `"---------- NAME ----------"` CR LF + the text + CR LF, where NAME is its machine name, all in one `D` message. A message of bare text lost its **first character** in the 6.0b host's window ("ABC" showed "BC"); a message in the name-line form is shown like the host's own lines. A client should send the name-line form to a 6.0b peer. What 7.5 sends and shows is untested.

Example (synthetic): the line "Hi" from machine "LINUX":
```
02 44 2D 2D 2D 2D 2D 2D 2D 2D 2D 2D 20 4C 49 4E 55 58 20 2D 2D 2D 2D 2D 2D 2D 2D 2D 2D 0D 0A 48 69 0D 0A
```

## 8. Windows remote control (service type 4)

Survey level. The DOS remote-control protocol is in [laplink6-remote-control.md](laplink6-remote-control.md).

### 8.1 What the host sends

- The 6.0 Windows host is a chained display driver that forwards every drawing call to the real display driver and, during a session, encodes it for the viewer. The stream is **GDI drawing commands, not framebuffer pixels**; bitmaps travel only as blit sources.
- Same transport as the DOS host: `[n][n bytes]` units (flushed at 255 bytes or end of message), the same trailing-delta coding and slot caches; protocol version **000Bh**.
- Viewer to host: **exactly the DOS set**: 31h key (5), 32h mouse (6), 40h hello (50), 42h, 43h, 44h, 46h (0), 49h (2), 4Bh (10).
- Keys on a Windows host: byte [1] = **Windows virtual-key code**, [2] scan code, [3] extended, [0] 80h = key up; lock keys are synchronised from [4].
- Mouse: x, y in **host screen pixels**, the Windows message number 0200h..0209h, scaled by the host to absolute coordinates.
- Hello reply 41h (24 bytes): +2 width, +4 height (screen pixels), +6 max(bits per pixel, planes), +7 flags, +8 000Bh, +0Ah Windows version, +0Ch Windows flags, +0Eh colour mode (2 planar 4 bits per pixel, 3 = 8 bits per pixel), +14h session id; +0 is not written.

### 8.2 Host-to-viewer message set (6.0 Windows host)

Sizes are known; layouts only partly.
- Drawing: 01 blit cached bitmap (14), 02 text out (7: x, y, string slot, 04, widths slot), 04 pixel (8), 05 border (12), 07 screen-to-screen copy / save screen bits (10), 08 select cursor (2), 09 cursor position (4), 21 pattern blit (9), 22 opaque rectangle (8), 23 line/polyline (8, points in C6), 24 scanlines (7).
- State: 81 clip rectangle (8; ignored by the 6.0 viewer), 84/85 text/background colour (4; colour encoding unknown), 86 ROP2, 87 background mode, 88 justification, 89 extra character spacing, 8A brush origin, 8B colour attributes, 8D palette entry, 91/92/93 select brush/pen/font.
- Cached objects: C1 bitmap, C2 font header, **C3 glyph bitmap**, C4 string, C5 character widths, C6 polyline points, C7 bitmap/pattern, C8 cursor shape, C9 attributes, E0..E3 stock/solid/hatched/pattern brush, E4 pen.
- **Text arrives as the device font's glyph bitmaps plus character codes and widths**, so a viewer can render it exactly without Windows fonts.
- New in 7.5: 06 DIB to screen, 30 reset device, 33..35 persistent (disk-cached) blit/DIB/save screen bitmap, 45 initiate, 4C video driver, 4D guest font match, 4E cache size, 4F persistent object list, 50 initialize complete, 80 key states, **B0..B4 clipboard** (command, formats, request, data, status), CA new font, CB..CD persistent bitmap cache. Layouts unknown.

### 8.3 Compression of remote-control messages

- 47h announces the decoder per type. The 6.00 host sends `47 01 C3 C8 C4` (RLE for glyphs, cursors, strings) and never LZW. 6.0b can add `47 02 C1` (LZW tiles).
- Decoders: 1 = RLE (as on the DOS host); 2 = **LZW**: MSB-first codes, 9 growing to 12 bits, 100h = clear, 101h = end of block. 7.5 adds 0 plain, 3 copy-through (unverified) and 7/8 another compressor.
- **C1 header on Windows:** the viewer and the Windows host switch to the type's decoder right after `[type][slot]`, so width, height and fmt are inside the RLE stream. The DOS host starts RLE at the pixels. A viewer follows the DOS rule for a DOS host and the Windows rule for a Windows host.

### 8.4 Versions

- A 7.5 viewer accepts host versions 000Bh, 0601h, 0602h (6.0b), 0700h and >= 0705h. A 7.5 host enables its newer compression only for viewers >= 0705h. A viewer announcing **000Bh** should get only the 6.0 message set (unverified).
- A viewer needs: the DOS decoder (units, delta, slots, RLE), LZW, and a small GDI replayer (state 84h..93h, brushes and pens, primitives 01, 02, 04, 05, 07, 21h..24h, glyph fonts from C2/C3) into a framebuffer of the 41h size. Pixel exactness needs Windows raster-operation semantics.

## 9. LapLink 7.5 differences

### 9.1 Link and session layers

- **Same frames and CRC** as 6.0 (AAh, b1..b3, big-endian length and CRCs, 10- or 4-byte header).
- **C0 parameter block:** 6.0 sends `0D 10 08 0A 02 06 ...` (as DOS); 7.5 sends `0D 21 08 0A 02 06 ...`. **Byte 1 is the engine version (10h / 21h)**; 7.5 enables a new option only if the peer's byte 1 is >= 21h (unverified meaning). A variant with window 4 and maximum frame 0806h exists for one link class (unknown which). Bytes 0 and 3 are unknown.
- Link parameters per port class: serial unchanged from 6.0 (modulo 32, 10 retries, 500 ms, CRC header); **parallel and TCP/IP: modulo 16, 3 retries, 2000 ms, CRC header** (TCP/IP maximum frame 1006h); IPX: 4-byte header, modulo 16; infrared: window 4 and an extra buffer (framing unknown). 6.0 used the DOS values for every port.
- Session layer: unchanged. Connection manager: `00` version byte 07h, new request `09` / reply `0A`. Security header 40h instead of 3Eh.

### 9.2 Encryption negotiation

- Options: EncryptData, CompressData, EncryptPassword (**on by default**); own versions: data 2, compression 1, password 3, user id 2.
- On the connection-manager connection, a 7.5 client sends `09 08 02 07 00 d c p u` (2 1 3 2) only if one of the three flags is on; else it goes straight to `03`. The server replies `0A 08 02 07 00` + the per-byte minimum. A reply `08` (6.0 host) makes the client use 0 everywhere.
- In the security header, the version nibbles go to +3Ah; the user name (+15h, 21 bytes) and the password (+2Ah, 11 bytes) are upper-cased and then encrypted with their types.
- Data: each service message is encrypted as a whole with the negotiated data type (default type 2). The 16-bit streaming path (used by remote control) uses a **16-bit word** variant: type 1 word i ^= i ^ len; type 2 word ^= FEEDh.
- Where received data is decrypted, and which services use which path (remote control: streaming; file transfer and chat: buffered, unverified), is partly unknown.
- With all flags off no `09` is sent; the DOS host has no answer to `09` (the 7.5 timeout behaviour is unknown). A 7.5 user talking to a DOS host sets EncryptData=No and EncryptPassword=No.

### 9.3 Ciphers

Fixed keystreams, no key exchange.

```python
import hashlib, struct

def type1(d):   # 32-bit word i ^= len ^ i; tail byte j ^= (len ^ j) & 0xFF
    n = len(d); o = bytearray(d); q = n // 4
    for i in range(q):
        struct.pack_into('<I', o, 4*i, struct.unpack_from('<I', o, 4*i)[0] ^ n ^ i)
    for j in range(n - 4*q):
        o[4*q + j] ^= (n ^ j) & 0xFF
    return bytes(o)

def type2(d):   # XOR ED FE EF FE repeating over whole dwords, tail bytes ^ EDh
    q = len(d) // 4 * 4
    return bytes(b ^ ((0xED, 0xFE, 0xEF, 0xFE)[i & 3] if i < q else 0xED) for i, b in enumerate(d))

def type3(d):   # first min(len, 16) bytes := MD5(d); one-way, passwords only
    h = hashlib.md5(d).digest(); k = min(len(d), 16); return h[:k] + d[k:]
```

Default between two 7.5 peers: password field = the first 11 bytes of MD5 of the 11-byte zero-padded upper-case password; user name type 2.

### 9.4 TCP/IP (port 1547)

- **Discovery:** a UDP broadcast of a 25-byte datagram to port **1547** on the broadcast address 255.255.255.255: `0F 01 ?? ??` + the 21-byte machine name. Replies have type **F0h** and come from source port 1547; a reply is `F0 ?? w name(21)`. The caller collects replies for 3 s; a host answers a 0Fh query after a random delay. Bytes 1..3: unknown.
- **Data:** the listener binds TCP port **1547**; the caller connects. The connection carries the full serial frame stream (AAh, b1..b3, big-endian length, CRCs) over the TCP byte stream, modulo 16, maximum data 1006h, with C0/D0 as on serial. No extra length prefix is known (unverified).

### 9.5 Parallel

- 6.0's "LapLink Standard" parallel mode is a **4-bit nibble cable**: D0..D3 data and D4 strobe out; the peer's BUSY (inverted) as its strobe, and ACK/PAPER OUT/SELECT/ERROR as the nibble in; two nibbles per byte with a handshake each (the same cable as in [laplink-ra-parallel.md](laplink-ra-parallel.md)). The nibble order and turnaround are unknown. Above it runs the normal frame stream (7.5: modulo 16, 3 retries, 2 s).
- The "Enhanced" (probably 8-bit) mode and 7.5's own parallel code: unknown.
- The DirectParallel/ECP mode relies on a third-party driver and is out of scope.

### 9.6 Compatibility between 7.5 and 6.0

- Link: same frames and CRC; C0 byte 1 (21h vs 10h) keeps the new option off with 6.0.
- Connection manager: 6.0 answers `09` with `08` (plain text); the DOS host does not answer.
- Security header 3Eh vs 40h: the service information offset differs by 2 (effect unknown).
- File transfer: version min(1010h, 0100h) gives the 6.0 formats, LZS only, no resume and no long names.
- Remote control: the version gates fall back to the 6.0 message set.

## 10. Examples

Synthetic, computed from the rules above.

**Cable link** (section 2): a link request 01 with the parameter block retries 10, maximum data 800h, UART 16550A, flags 0029h (enabled, no fast mode, cable), maximum rate 115200 (FF23h):
```
01 00 00 00 00 12 1C 02 EE B9                       type, b1, b2, b3, len 0012h, dcrc 1C02h, hcrc EEB9h
0C 10 01 0A 08 00 00 00 00 00 00 00 00 02 00 29 FF 23
```
The requester's first data frame (number 2), a one-part session message "credit 1" from id 0 to id 0:
```
08 00 02 C0 00 06 52 4F ED B2 06 00 00 16 00 01
```
Token exchange for one data frame: sender `A0`, receiver `F0`, sender the frame, receiver `50` (or `60` if it has a frame of its own).

**File transfer packet** (section 6.1): a VolumeList request for all drives, command NEW, version 0100h:
```
04 00 16 00 01 00 03 00 00 00 00 01 01 00 00 00 1E 00 00 00 00 00   header (total length 1Eh)
04 00 00 00 00 00                                                     item: u32 mask 0
00 00                                                                 end of items
```

## 11. Open questions

1. Cable link: the speed switch on a real serial port; which settings map to the port flags; 7.5's cable link.
2. Why the 6.0b host hung after a data frame sent before its 1 s settle time.
3. Framing B of the compressed blocks on the wire; copy TYPEs 6, 7 and 8; record +12h; the purpose of the extra volume infos in the ListDir reply; the iterator's first u16; Run's mode word; the view-update payloads (commands 5..7).
4. Where the 6.0b chat window drops the first character.
5. Remote-control layouts beyond the sizes (05, 07, 21h..24h, C2/C3, C7, C8, E0h..E4h), the colour format of 84h/85h, 8-bit tiles, 41h +0 on Windows; all 7.5 remote-control layouts (clipboard B0h..B4h).
6. 7.5: the receive-side decryption; zlib type selection; the delta (SpeedSync) format; the 7.5 file-transfer packet header (assumed equal to 6.0's); 7.5 client behaviour when the DOS host ignores `09`; C0 bytes 0 and 3 and option bits; discovery bytes 1..3; infrared framing; parallel "Enhanced" mode.
7. Session layer: `D2h arg = 0100h + reason`; the effect of the 3Eh/40h header difference; connect data +36h; the Remote Install bootstrap details.
