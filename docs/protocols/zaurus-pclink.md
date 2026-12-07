# Sharp Zaurus ZR-5000 / ZR-5800: PC Link over a serial cable

This document describes the protocol a PC uses to copy files to and from a Sharp Zaurus ZR-5000 or ZR-5800 in its PC Link mode, over the serial cable: the line, the packets, one block, streams and commands, how to stop a stream, the session, the file commands, the status reply and the reply strings. The database commands (`ZRDA ...`), program install and backup are only listed at the end.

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

## 11. Not covered here

- `FILE INSTALL 0200 S1:NAME.ZPM`: installs a program (the stream as for `FILE SEND`; results `NG INSTALL xx`), and the flash-card install with its helper program.
- `ZRDA ...`: the databases (PC-FILES, Calendar, Contacts, Notes, ...) as CSV-like IDX streams.
- `ZRSYST RECEIVE WIZARD`, `ZRSYST RECEIVE USER`, `ZRSYST SEND/RECEIVE/DELETE PC_NAME`.
- Backup and restore of the database files.
- The infrared mode (no packets; raw bytes ended by 1Ah).

## 12. Open questions

- The difference between the wake answers F4h and F5h, and the meaning of the 13 wake bytes.
- The meaning of the constant `0200` in the `FILE` commands.
- Status bits 2, 3 and 4 and the status's fourth line.
- What `ZRSYST RESET` does on the Zaurus.
- The Zaurus character table for passwords (and file names) beyond ASCII.
- The reply to `FILE RECEIVE` of a missing file and to `FILE DIR` of a drive without a card.
- The ZR-5000 (only a ZR-5800 has been observed).
