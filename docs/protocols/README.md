# Protocol documents

These documents describe the wire protocols of several old PC, palmtop and organizer file-transfer and remote-control programs, as interoperability documentation: frames, fields, byte layouts, checksums, timing, handshakes, state machines and the quirks a compatible implementation must match.

**Notice.** This is independent compatibility documentation. It is not affiliated with, authorised or endorsed by Laplink Software, Ghisler Software or Sharp. LapLink, Total Commander, Zaurus and other product names are trademarks of their respective owners and are used here only to say what the documents are compatible with. The documents are meant for personal use, data recovery and the preservation of old hardware.

## Documents

| document | compatible with | content |
|---|---|---|
| [laplink-ra.md](laplink-ra.md) | LapLink Remote Access 2.11 (HP 200LX, HP Connectivity Pack) | serial link (T/R handshake, frames, checksums, hello), session layer, DOS redirector file protocol, LZS compression |
| [laplink-ra-parallel.md](laplink-ra-parallel.md) | LapLink Remote Access 2.11 | parallel port byte transport: cable, 4-BIT and 8-BIT modes, pacing |
| [laplink6-link.md](laplink6-link.md) | LapLink for Windows 6.0 (DOS host; also the Windows programs on modem and TCP/IP links) | modem dialogue, AAh-frame link with CRC-16 and sliding window, session layer, connection manager, connect data and security, Remote Install receiver |
| [laplink6-remote-control.md](laplink6-remote-control.md) | LapLink for Windows 6.0 DOS remote-control host | screen update messages, slot caches, RLE, keyboard and mouse messages |
| [laplink-windows.md](laplink-windows.md) | LapLink for Windows 6.0, 6.0b, 7.5 | Windows "Cable" serial link, service discovery, security header, file transfer service, chat, Windows remote control, 7.5 encryption and TCP/IP |
| [laplink-windows-compression-60b.md](laplink-windows-compression-60b.md) | LapLink for Windows 6.0, 6.0b | compressed file blocks: RLE, LZS, framings A and B |
| [totalcmd-portconnect.md](totalcmd-portconnect.md) | Total Commander 6.58 and 11.58 "Port connection" | parallel cable byte layer, frames with an Adler-like sum, text command set (USB cables out of scope) |
| [zaurus-pclink.md](zaurus-pclink.md) | Sharp Zaurus ZR-5000 / ZR-5800 PC Link | serial line, packets with a 16-bit sum, ENQ/SYN block handshake, streams, stopping a stream, session and password, file commands, status, reply strings, the database files (.BOX layout, PC-FILES, one record by ZRDA SEND, the character set) |

## How to read them

- Numbers ending in `h` are hexadecimal; byte sequences in examples are hexadecimal without a suffix.
- "w" is a 16-bit word and "d" a 32-bit dword. The byte order is given per protocol; most fields are little-endian, the LapLink 6 link and session headers are big-endian.
- Offsets are given from the start of the structure named in the table.
- Certainty markers:
  - No marker: behaviour of the original software that a compatible implementation must match.
  - **Observed:** seen on the wire with the unmodified original programs.
  - **Unverified:** a plausible reading that was not confirmed.
  - **Unknown:** not established. Each document ends with its open questions.
- All examples are **synthetic**: computed from the rules in the documents, not copied from captures.

## Relations

- LapLink Remote Access 2.11 and LapLink for Windows 6 are different protocols and cannot talk to each other.
- LapLink for Windows 6.0, 6.0b and 7.5 share the link and session layers; the Windows "Cable" serial port uses a different, token-based link with the same session layer above it.
- Total Commander's port connection uses the same 4-bit parallel cable as LapLink Remote Access's 4-BIT mode, with its own protocol.
