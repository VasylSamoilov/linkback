# Sharp Zaurus ZR-5000 / ZR-5800: PC Link over a serial cable

This document describes the protocol a PC uses to copy files to and from a Sharp Zaurus ZR-5000 or ZR-5800 in its PC Link mode, over the serial cable: the line, the packets, one block, streams and commands, how to stop a stream, the session, the file commands, the status reply, the reply strings and the database files. The other database commands (`ZRDA ...`), program install and backup are only listed at the end.

Certainty markers:
- No marker: behaviour of the original PC software and the Zaurus that a compatible implementation must match.
- **Observed:** seen on a real serial cable with an unmodified ZR-5800.
- **Unknown:** not established. The open questions are listed at the end.

## 1. Line

| item | value |
|---|---|
| speed | 9600 baud |
| framing | 8 data bits, odd parity, 1 stop bit (**Observed**) |
| flow control | none: no RTS/CTS, no DSR/DTR, no XON/XOFF |
| modem lines | DTR and RTS on (**Observed** to work) |

### 1.1 Wake (optional)

A PC may send a wake sequence before the session. **Observed:** it is not needed when the Zaurus is in PC Link mode already.

1. Switch the port to no parity (8N1).
2. DTR and RTS on, wait 100 ms; RTS off, wait 50 ms; RTS on, wait 50 ms; DTR off.
3. Send `F0` and read one byte. F4h or F5h means the Zaurus answered (**Unknown:** the difference between the two).
4. Only if it answered: send `0B 21 37 45 50 64 70 D1 56 D0 87 91 11`, wait 30 ms, drop the input.
5. DTR on, back to 8O1.

**Unknown:** the meaning of the 13 bytes. One older PC program sends 41h instead of 45h as the fourth byte.

## 2. Packets

All numbers of more than one byte are little-endian (low byte first).

| packet | bytes |
|---|---|
| control | `00 00 00 00 00 96 82 cc` |
| data | `00 00 00 00 00 96 81 10 bb bb 01 40 FE ll ll` + payload + `ss ss` |

- `cc`: the control code (below). `bb bb`: the block number. `ll ll`: the payload length. `ss ss`: the 16-bit sum of the payload bytes only (the header is not summed).
- `10` and `01 40 FE` are constants. Both sides send them; receivers do not need to check them.
- A sender sends at least two 00h bytes before 96h; five is usual. **Observed:** the Zaurus sends `00 02 00 00 00` before its ENQ and SYN and five zeros before everything else.
- A receiver scans for 96h, then for the next 82h or 81h (bytes in between are skipped), then reads the rest.
- A PC sends payloads of at most 512 bytes. A length over 2048 can be taken as a broken packet.

### 2.1 Control codes

| code | name | meaning |
|---|---|---|
| 05h | ENQ | The sender asks "ready?" before each data packet. |
| 16h | SYN | "Ready": the receiver's answer to ENQ. |
| 06h | ACK | The packet came with a good sum. |
| 15h | NAK | A bad packet, or no packet in time; also used to stop a stream (section 5). |
| 18h | CAN | **Observed:** the Zaurus answers an ENQ with CAN while it is still busy with the previous block; the next ENQ, about a second later, gets SYN. |
| 10h | - | Accepted by receivers, never seen in use. |

## 3. One block

### 3.1 Sending

For each try (4 tries):
1. **Link-up:** send ENQ and wait for SYN; repeat until SYN comes. Any other code meanwhile (such as CAN) is not an answer: keep waiting, then ask again. The PC software allows 90 s.
   - The PC software repeats the ENQ once a second. **Observed:** a ZR-5800 answers an ENQ in 20 to 60 ms, but an ENQ that comes less than about 20 ms after a finished exchange (the PC's ACK of the Zaurus's last block, or the Zaurus's ACK of the PC's) is lost every time. Repeating the ENQ sooner (every 0.2 s works) saves most of a second per command.
   - Once SYN has come, send the packet. **Observed:** an ENQ sent after a SYN is lost too.
2. Send the data packet.
3. Wait up to 5 s for ACK. ACK: done. A NAK can end the wait early (try again at once). Anything else is not an answer to the block.

After a try without ACK the PC drops its input. After 4 tries the block has failed.

### 3.2 Receiving

For each try (4 tries, 20 s each):
1. Wait for the sender's ENQ.
2. Answer SYN and read the data packet; the 20 s start again after the SYN.
3. Good sum: answer ACK. Otherwise, and also when no ENQ came in time, answer NAK and go to the next try.

Do not drop the input right after sending SYN, ACK or NAK: on a USB serial adapter that can happen after the Zaurus has started its next packet and lose its start.

## 4. Streams and commands

- A stream is sent in blocks of 512 bytes numbered 1, 2, 3, ...; the last block is numbered FFFFh, whatever its size. If the stream is an exact multiple of 512 bytes the last full block is FFFFh; an empty stream is one empty FFFFh block.
- A **command** is one block FFFFh holding ASCII text and a NUL. Before a command the PC drops its input and output. The Zaurus ACKs the command block and then (for most commands) sends a reply stream.
- Replies end with 1Ah. **Observed:** short replies look like `OK` NUL 1Ah and `NG XPROT 00` NUL 1Ah. A reply counts as "OK" when its first two bytes are `OK`.
- **Observed:** a one-byte reply 18h means "not found / not available".

## 5. Stopping a stream

- **Stopping a reception** (the Zaurus sends): answer every further block with NAK, good or not, until the Zaurus stops offering blocks: answer each ENQ with SYN, read the packet and send NAK. **Observed:** a ZR-5800 offers the same block again about 0.8 s after each NAK and gives up after the 4th; waiting for 1.5 s of silence after the 4th NAK (6 s before it) is enough, and the next command works at once.
- **Stopping a send** (the PC sends): silence does not stop it. **Observed:** a ZR-5800 still waited for the next block after 90 s, sent nothing meanwhile, and took the next command as the file's last block; its `ZRSYST ERROR` then said `NG XPROT 44`, and it kept no file. A stopped send can therefore be ended at once with an empty last block (FFFFh, length 0), which leaves the stream short of its size in the same way, followed by `ZRSYST ERROR`. Should a file be kept all the same, the PC can delete it.

## 6. Session

**Start:**
1. Open the port (section 1); optionally the wake.
2. Link-up: ENQ until SYN (the PC software allows 3 s here).
3. **Lock probe:** send `FILE RECEIVE 0200 S1:SYSTEM.INF` and receive the file with a short receive (2 tries of 5 s). A locked Zaurus may not send it; that is not an error here.
4. Send `ZRSYST ERROR` and read its reply (10 s per try).
   - `NG XPROT A6`: the Zaurus is locked. Send `ZRSYST SEND PASSWORD <password>`; the reply must start with `OK` (`NG PASSWORD` otherwise). **Unknown:** letters beyond ASCII in the password go through a Zaurus character table that is not described here.
   - Anything else: go on.

**End:** `ZRSYST QUIT`; the reply starts with `OK`, and the Zaurus leaves PC Link mode. `ZRSYST RESET` also answers `OK`; the PC software sends it after a restore and after a program install (**Unknown:** what it does on the Zaurus beyond that).

## 7. File commands

Drives: `S1:` (the unit) and `S2:` (the memory card). Files are flat: no folders. `0200` is a constant in every `FILE` command (**Unknown:** its meaning).

| command | reply |
|---|---|
| `FILE DIR 0200 S1:` | A stream of names, each ended by NUL. |
| `FILE RECEIVE 0200 S1:NAME` | A stream: `NAME SSSSSS` + the file's bytes + 1Ah. |
| `FILE SEND 0200 S1:NAME` | The Zaurus ACKs the command, then the PC sends the stream `SSSSSS` + the file's bytes + 1Ah. Then the PC sends `ZRSYST ERROR`, whose reply must be `NG XPROT 00`. |
| `FILE DELETE 0200 S1:NAME` | A reply stream that must start with `OK`. |
| `ZRSYST RECEIVE STATUS S1:` | The status (section 8). |
| `ZRSYST ERROR` | The result of the last transfer, such as `NG XPROT 00` (no error). |

- `SSSSSS` is the file size as three hex byte pairs, low byte first: 36 bytes = `240000`, 020053h = `530002`. The PC writes upper-case hex.
- The header of `FILE RECEIVE` is all in the first block, so the size is known from it before the data.
- **Unknown:** the stream from `FILE RECEIVE` of a missing file, and the reply to `FILE DIR` of a drive without a card. A PC can take 18h and the "not found" strings of section 9 as "not found".

### 7.1 Size of a file without copying it

`FILE DIR` gives names only. To learn a size, a PC can send `FILE RECEIVE`, read the first block's header, ACK it, and stop the rest of the stream as in section 5 (or read the rest when little is left). A file of one block needs no stop. Then it does a link-up before the next command. **Observed:** on a ZR-5800 with 167 files this took 335 s with one ENQ a second.

## 8. Status

`ZRSYST RECEIVE STATUS S1:` answers with four lines (CR LF) and 1Ah, for example:

```
08
530002
DB961A
00
```

| line | meaning |
|---|---|
| 1 | Flags in hex. Bit 0: the password lock is on. Bits 2, 3 and 4 are used by the PC software (**Unknown:** their meaning). |
| 2 | A 24-bit number, three hex byte pairs low byte first (`530002` = 020053h); most likely the memory in use. |
| 3 | The same encoding (`DB961A` = 1A96DBh); most likely the limit. Free memory = line 3 - line 2, as the PC software computes it; a program installer keeps a further 32 KB in reserve. |
| 4 | A hex number (**Unknown:** its meaning). |

On `S2:`, lines 2 and 3 both `000000` mean there is no memory card.

## 9. Reply strings

| reply | meaning |
|---|---|
| NG XPROT 00 | No error |
| NG XPROT 01 | Date and/or time in the data is wrong |
| NG XPROT A2 | Wrong drive name |
| NG XPROT A3 | Communication error |
| NG XPROT A6 | The Zaurus is locked (password needed) |
| NG XPROT B0 | Required argument(s) not set |
| NG XPROT B1 | Data too long |
| NG XPROT B4 | PC_NAME too long |
| NG XPROT B5 | Wrong PCID |
| NG XPROT B6 | Command too long |
| NG XPROT B7 | Command format error |
| NG XPROT 44 | **Observed:** a ZR-5800 gave it after a `FILE SEND` stream that ended short of its size, and kept no file; read as "file incomplete". |
| NG XPROT B8 | End of file not received (missing 1Ah) |
| NG XPROT BC | Working area in the Zaurus is broken |
| NG XPROT BD | Folder number error |
| NG XPROT BE | CARD ID error |
| NG XPROT C0 | Too many items |
| NG XPROT C1 | CSV column error |
| NG XPROT C2 | Double quotation mark missing |
| NG XPROT C3 | Delimiter missing |
| NG XPROT C4 | Item data too long |
| NG XPROT C5 | Item data too short |
| NG XPROT C6 | Item overlapped (duplicate column) |
| NG XPROT C7 | Required item not found |
| NG XPROT C8 | Data of a required item is empty |
| NG XPROT C9 | CSV data format error |
| NG XPROT CA | OUTLINE topic data error |
| NG XPROT CB | OUTLINE attribute error |
| NG XPROT CC | TODO data error |
| NG XPROT FF | No answer to `ZRSYST ERROR` (set by the PC side itself) |
| NG PASSWORD | Password error |
| NG FC 02, NG FC 03 | File not found |
| NG FC 0A | Drive not found |
| NG FC 0C | Memory full |
| NG DTM 21 | Drive not found |
| NG DTM 40 | File not found |
| NG DTM 42 | Record/file not found in Organizer |
| NG DTM 44 | Memory full |

A reply not in the table is read by its first five characters: `NG DT` an unknown data error, `NG FC` an unknown file error, `NG XP` an unknown general error; anything else an unknown error.

## 10. Examples

Synthetic packets, computed from the rules above.

```
ENQ                        00 00 00 00 00 96 82 05
command "ZRSYST ERROR"     00 00 00 00 00 96 81 10 FF FF 01 40 FE 0D 00
                           5A 52 53 59 53 54 20 45 52 52 4F 52 00  A9 03
reply "NG XPROT 00" NUL 1A 00 00 00 00 00 96 81 10 FF FF 01 40 FE 0D 00
                           4E 47 20 58 50 52 4F 54 20 30 30 00 1A  EC 02
```

Sum of `NG XPROT 00` NUL 1Ah: 4Eh + 47h + 20h + 58h + 50h + 52h + 4Fh + 54h + 20h + 30h + 30h + 00h + 1Ah = 02ECh; trailer `EC 02`.

A file of 36 bytes copied from the Zaurus:
```
PC:     ENQ ... [block FFFF: "FILE RECEIVE 0200 S1:SYSTEM.INF" NUL]
Zaurus: SYN ... ACK
Zaurus: ENQ ... [block FFFF: "SYSTEM.INF 240000" + 36 bytes + 1A]
PC:     SYN ... ACK
```

## 11. Database files

The Zaurus keeps its databases in files that `FILE DIR` lists and `FILE RECEIVE` copies like any other: `.BOX` (the records), `.IDX`, `.FDX` and `.TDX` (indexes), `SYSTEM.INF` and `CLIP.SYS`. This section describes the `.BOX` layout as PC software of the time reads and writes it. **Observed:** the `.BOX` files of a ZR-5800 follow it. Offsets count from the file's first byte (FFh), the first byte after the `NAME SSSSSS` header of `FILE RECEIVE`. Numbers are little endian unless said otherwise.

### 11.1 Header and field table

| offset | size | value |
|---|---|---|
| 0 | 4 | `FF 00 10 03`. A reader needs only byte 3 = 03h. |
| 4 | 3 | (end of the field table) − 4 |
| 7 | 3 | (offset of the field count) − 4 = 11h |
| 0Ah | 3 | (offset of the record index, just after the `00 00` that ends the records) − 4. Equal to offset 4: no records. **Observed:** a ZR-5800 leaves it 0 in some files, so a reader cannot rely on it. |
| 0Dh | 6 | 0 |
| 13h | 2 | Application id: SCHEDULE 01h, ANN1/ANN2 02h, BIRTHDAY 03h, TODO 04h, TEL1-3 06h, USER1-3 07h, NOTE 08h, INK 09h, OUTLINE 0Ah, FILER 0Bh, SPST 0Ch, SCRAP 20h. **Unknown:** the ids of the other files. |
| 15h | 1 | Number of fields: the application's own plus ATTR and PCID |
| 16h | | Field table: per field `u16 len`, `u8 type`, `code[4]`, then the title (`len − 5` bytes, no NUL) |

Field types: 01h text, 02h image, 03h ink, 04h date, 06h flag, 07h annual rule (ANN2), 08h PCID, 09h binary, 0Ah number, 0Ch link. A reader identifies a field by its code, not by its type. **Observed:** a ZR-5800's files carry the types above for all codes but FOLD, OATR, USNO, UFI1-3 and UFT1-3.

### 11.2 Records

From the end of the field table, until a record id 0:
- `u16 id`, `u16 len` (the bytes after this word), 01h, `u8 n` (at most 20h), then n values in field-table order.
- Each value has a length prefix: a byte below 80h is the length; otherwise the length is `((b & 7Fh) << 8) | next` (15 bits, big endian). Then the data.
- `len` = 2 + the prefixes and the data. Values missing at the end are empty.
- Records with an id of FF00h or more are not records.
- After the `00 00` comes the record index: `u16 (3n+6)`, `u16 k`, `01 00 00`, n 3-byte offsets (one per block of 2^k ids), `FF FF 0F`, then zeros up to 768 bytes. A file without records ends with `06 00 01 00 01 00 00 FF FF 0F` and 768 zero bytes, and its offset 0Ah equals offset 4. **Observed:** some files end right after the field table, with no records and no index.

### 11.3 Dates (5 bytes)

As a 40-bit number v: year = bits 28..35 + 1900 (FFh = none), month = bits 24..27 (13 or more = none), day = bits 19..23 (0 = none), hour = bits 14..18 (1Fh = no time), minute = bits 8..13; bits 0..7 are not used. This holds for TIM1, TIM2, ALRM, DATE, HIST and TIMN. **Observed:** for FLTM (PC-FILES) it gives the day the file was sent. ANN1 uses the month and the day only. ANN2 (type 07h) is a rule: month = `b1 & 0Fh`, week = `(b0 >> 4) & 7`, weekday = `b0 & 7`. **Unknown:** the other date fields (MNTH, the mail and cc:Mail times); linkback shows them as hex.

### 11.4 PC-FILES (MAILFILE.BOX)

**Observed** fields: ATTR, PCID, FLAT, LDST, LDNX, FLTM, FLTP (`BINARY` or `TEXT`), FLDT (the title, e.g. the file name), FLDD (a description), LDOF, LDSZ (4 bytes, the size) and LDDB (the file's bytes, raw). **Observed:** two files sent with `ZRDA SEND` (252 and 1446 bytes) each became one record with LDNX empty and LDST = 1 in both. A file can also be a chain of records linked by LDNX (a record id, 0 = end), as another Zaurus program writes them; then its data is the LDDB of each record along the chain. **Unknown:** what LDST means; how a ZR-5800 keeps a file larger than one value can hold (the length prefix has 15 bits; PC software of the time allows 16 KB) and what LDSZ holds then. linkback lists every entry and copies one only when its data has the size LDSZ gives and its chain ends.

### 11.5 FILER.BOX and the .FDX names

FILER.BOX's records are the folders, in file order (row 0, 1, ...): FOLD (the title), FNAM (a 6-character stem; `FILER1` when empty), then one flag per application: FSCH, FBIR, FAN1, FAN2, FTOD, FTL1-3, FUS1-3, FINK, FNOT, FOUT. A folder's index for one application is the file `<FNAM>` + the byte `80h + row` + the application's letter + `.FDX`, with the letters A..N in the flag order (A = Schedule ... N = Outline). **Observed:** a ZR-5800 has `INBOX1` (row 18), `SERCH1` (row 24) and `GERBG1` (row 25), e.g. `SERCH1` 98h `A.FDX`. **Unknown:** what the flag bytes hold on file.

### 11.6 One PC-FILES record: ZRDA SEND

`ZRDA SEND`, the ACK, then this stream, then `ZRSYST ERROR`, whose reply must be `NG XPROT 00` (**Observed**):

```
"I","SCRT","HIST","PCID","FLAT","FLTM","FLTP","FLDT","FLDD","LDSZ","LDDB"
"F","S1:MAILFILE.BOX"
"T","ATTRIBUTE","","PCID","DATA-ATTR","ATTACH-DATE","ATTACH-TYPE","ATTACH-TITLE","DESCRIPTION","ATTACH-SIZE","ATTACH-DATA"
"D"," ","0","","01","20261207      ","BINARY","HELLO.BIN","HELLO.BIN","fc000000","<data>"
```

- Lines end with CR LF and the stream with 1Ah; a `"` inside a value is doubled.
- FLTM is `YYYYMMDD` and six spaces. LDSZ is the size as 8 hex digits with the byte pairs reversed (`fc000000` = 252).
- `<data>` is the file as text, 3 bytes a, b, c to 4 characters `a&63, b&63, c&63, (a>>6)<<4 | (b>>6)<<2 | c>>6` from `012345ABCDEFGHIJKLMNOPQRSTUVWXYZ6789:;abcdefghijklmnopqrstuvwxyz`; a tail of 1 or 2 bytes becomes 2 or 3 characters.
- The title is in the Zaurus character set (section 11.7).
- **Observed:** with SCRT and HIST both `" "` a ZR-5800 answered `NG XPROT C9` (most likely for HIST, which PC software keeps to 0..3); with SCRT, HIST and PCID all empty `C8`; without those three columns `C7`.

**Observed:** `ZRDA SEND` always adds a record, so the same title twice gives two entries. Deleting or replacing one record takes `ZRDA DELETE PCID ENTRY` or `ZRDA SEND MODIFY` (**Unknown:** their arguments); linkback does neither.

### 11.7 Character set

Text in the databases and file names uses the Zaurus's own character set. Sharp's PC software converts Windows text to it with a table of 128 entries (Windows byte 80h+i to a Zaurus byte), and CR LF to 1Fh, the Zaurus line break. `fonts/map-device-zaurus.json` (codepage `zaurus`) is that table turned around, with the Windows side read as cp1252:
- Zaurus FEh has two Windows sources (BEh and FEh); it reads as ¾.
- No Windows byte maps to Zaurus FFh; it reads as U+F0FF so that names keep their bytes.
- Zaurus C1h, C3h, D0h, D8h and DDh come from Windows bytes that cp1252 leaves undefined; they read as C1 control characters.
- **Unknown:** whether the Zaurus screen shows the same characters.

## 12. Not covered here

- `FILE INSTALL 0200 S1:NAME.ZPM`: installs a program (the stream as for `FILE SEND`; results `NG INSTALL xx`), and the flash-card install with its helper program.
- `ZRDA ...`: the databases (PC-FILES, Calendar, Contacts, Notes, ...) as CSV-like IDX streams, except `ZRDA SEND` of one PC-FILES record (section 11.6).
- `ZRSYST RECEIVE WIZARD`, `ZRSYST RECEIVE USER`, `ZRSYST SEND/RECEIVE/DELETE PC_NAME`.
- Backup and restore of the database files.
- The infrared mode (no packets; raw bytes ended by 1Ah).

## 13. Open questions

- The difference between the wake answers F4h and F5h, and the meaning of the 13 wake bytes.
- The meaning of the constant `0200` in the `FILE` commands.
- Status bits 2, 3 and 4 and the status's fourth line.
- What `ZRSYST RESET` does on the Zaurus.
- The Zaurus character table for passwords beyond ASCII, and whether the screen shows the characters of section 11.7.
- The reply to `FILE RECEIVE` of a missing file and to `FILE DIR` of a drive without a card.
- The PC-FILES fields LDST and LDOF; how a large file is kept (chained records?) and what LDSZ holds then.
- The arguments of `ZRDA DELETE PCID ENTRY` and `ZRDA SEND MODIFY`.
- The FILER.BOX flag bytes, the application ids of the non-application files, and the date fields not in section 11.3.
- The ZR-5000 (only a ZR-5800 has been observed).
