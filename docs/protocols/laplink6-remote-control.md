# LapLink for Windows 6.0: DOS remote-control protocol

This document describes the remote-control messages of the LapLink for Windows 6.0 DOS host: the screen updates the host sends and the keyboard and mouse messages a viewer sends. They travel as session data (27h messages) on a connection to the remote-control service, over the link and session layers of [laplink6-link.md](laplink6-link.md). The Windows remote-control host uses the same framing with a different message set ([laplink-windows.md](laplink-windows.md) section 8).

Certainty markers as in [laplink6-link.md](laplink6-link.md). **Observed** = seen with the unmodified DOS host programs. Text screens, CGA and VGA graphics, typed keys and scrolling were observed; the lock and reboot events and the alternative key injection methods were not exercised.

## 1. Overview

- The viewer connects (B0h) to the remote-control service's connection id (service type 04h in the connection manager's `03` list; [laplink6-link.md](laplink6-link.md) section 6.4). The host must have a `TSI.PWD` or it refuses the connect.
- The viewer sends a hello (40h); the host answers 41h and sends a full screen.
- The host scans the screen periodically and sends changed text rows or graphics tiles; it also reports BIOS video calls (scroll, teletype output, cursor) as they happen.
- Text rows and tiles are sent once into numbered cache **slots** and then referenced by slot number.
- The viewer sends key and mouse events.

## 2. Transport: units

- Messages are carried in **units** `[n][n bytes]` of at most 256 bytes.
- **n = FFh means the message continues in the next unit**; n < FFh ends the message. n may be 0.
- One session data message (27h) carries **several units back to back**, and a unit may continue into the next data message (**observed**: up to 511 bytes per data message; units of 255 bytes with continuation for long tiles). A viewer parses each data message as a stream of units.
- Viewer to host: one unit per data message is accepted (**observed**). The host reassembles at most 42h (66) bytes per message and drops the rest, so **viewer messages must be at most 66 bytes**.
- The host processes one received message per timer tick.
- Flow control: the host skips the text scan while more than 2 sends are in flight, and graphics tiles while 1 or more are.

## 3. Message layer

### 3.1 Message format

A message is `[type][payload]`. Words are little-endian. In the tables, "w" = word, "b" = byte.

**Trailing-delta coding:**
- Every fixed-size message type has its own "previous message" store on both ends, zeroed at session start.
- The sender drops trailing payload bytes that equal the previous message of that type; the receiver fills the missing tail from its stored copy.
- If nothing changed, a type with bit 80h (8Dh) is not sent at all; other types are sent as the bare type byte.
- **Observed:** palette entry 0 (black) is never sent at session start, because it equals the zeroed store; row references (15h) arrive without the attribute slot when it is unchanged.

**RLE** (only for types C1h, C4h and C9h):
- RLE starts after the `[type][slot]` header (for C1h see section 3.2: the tile header is not RLE-coded on the DOS host).
- After two equal literal bytes, a count byte **always** follows: the number of extra repeats (0 if none).
- An extra count of 255 or more is sent as `FF lo hi`.
- The RLE state is reset at the end of the message.

**Slot caches:**
- Text-row characters, text-row attributes and graphics tiles are sent once into numbered slots and then referenced by slot. The host keys them by a 32-bit checksum of the content; on a miss it replaces the least recently used entry and sends `[C4|C9|C1][slot][RLE data]`; on a hit it sends only the reference.
- Character and tile slots are 01h..C0h (192 entries); attribute slots are D0h..EFh (32 entries).
- The numbers of slots used are capped by the viewer's hello (+23h and +24h).
- A viewer only needs a dictionary `slot -> bytes` per type.
- **Keep the slots for the whole session.** A forced repaint mostly yields references to slots already sent and never resends their data; a viewer that has lost its slots cannot recover without a new session.
- **The cache sizes in the hello (+23h, +24h) must be non-zero.** With 0 the host sends wrong slot numbers in its row references.

### 3.2 Host to viewer

| type | bytes | fields |
|---|---|---|
| 01 | 14 | blit a graphics tile: x w, y w, slot b, 0 w, 0 w, width w, height w, CCh (copy) |
| 08 | 2 | word; mouse cursor state (unverified); 0 without a mouse driver |
| 10 | 6 | video mode: kind b (1 = text, 2 = graphics), BIOS mode b, then for text cols w, rows w; **for graphics width w, height w in pixels** |
| 11 | 2 | cursor position: col, row |
| 12 | 2 | cursor shape: start, end scan line |
| 13 | 2 | teletype echo: char, attribute at the cursor |
| 14 | 6 | scroll: lines (signed; negative = down), top, left, height (rows), width (columns), fill attribute |
| 15 | 4 | text row: row, col (always 0), char slot, attr slot. A full row of `cols` cells |
| 8D | 5 | palette: index, R, G, B (6-bit DAC value << 2), 0 |
| C4 | var | `[slot][RLE cols chars]` |
| C9 | var | `[slot][RLE cols attrs]` |
| C1 | var | `[slot]`, width w, height w, fmt b, then RLE pixels. fmt 1 = 1 bit per pixel, bytes per row; fmt 4 = two pixels per byte, high nibble first |
| 41 | 24 | hello reply (section 5) |
| 42, 43 | 2 | word session id |
| 44 | 2 | word reason; the session closes. FFFCh = viewer version too old |
| 47 | 4 | `01 C1 C4 C9`: decoder 1 (RLE) for these types |
| 48 | 2 | word: application events enabled (0/1) |
| 4A | 10 | application event reply (section 3.4) |

**C1 tile header:** the DOS host sends `[slot]`, width, height and fmt **raw** and starts RLE at the first pixel byte. (The Windows host and viewer start RLE right after `[type][slot]`; see [laplink-windows.md](laplink-windows.md).) **Observed:** decoding the header raw and the pixels with RLE rebuilt every tile of CGA mode 4, CGA mode 6 and VGA mode 12h screens, consuming exactly width x height x bits per pixel / 8 pixel bytes per tile.

**Observed details:**
- 10h in graphics modes carries the pixel size (for example mode 4 is announced as kind 2, mode 4, 320, 200), and text modes carry cols and rows. Every mode switch sends 10h.
- Tiles are 80x32 pixels (the hello's size). Mode 6 uses fmt 1; **mode 4 (CGA, 2 bits per pixel) and mode 12h use fmt 4**, two pixels per byte, high nibble first (values 0..3 in mode 4).
- 8Dh values are the 6-bit DAC value << 2 (A8h, 54h, FCh for 2Ah, 15h, 3Fh); scale to 0..255 as (v >> 2) x 255 / 63. The index is the attribute-controller entry, i.e. the pixel value or text colour. On entering mode 4 the host sends the CGA palette entries 1..3 (and changed entries), so **mode 4 pixel values index the delivered palette directly**.
- 11h is sent for every cursor move by DOS output.

### 3.3 Viewer to host

| type | bytes | fields |
|---|---|---|
| 40 | 50 | hello (section 5) |
| 31 | 5 | key: [0] flags (00 down, 80h up), [1] character code, [2] scan code, [3] extended (non-zero = E0 prefix), [4] shift state (BIOS keyboard flags) |
| 32 | 6 | mouse: x w, y w, event w. Text coordinates are cells x 8. The event is a Windows mouse message number 0200h..0209h |
| 42 | 0 | pause (state active -> paused; the host answers 42h) |
| 43 | 0 | resume (paused -> active) |
| 44 | 0 | close |
| 46 | 0 | full repaint request (mode, palette, cursor, all rows) |
| 49 | 2 | peer id for application events |
| 4B | 10 | application event (section 3.4) |

Mouse event mapping on the host (Windows message to mouse-driver event bits): move -> 1; left down/double -> 2; left up -> 4; right down/double -> 8; right up -> 10h; middle down/double -> 20h; middle up -> 40h.

### 3.4 Application events (4Bh)

- Code **0464h** is a lock request; its bits: 1 = blank the host screen, 2 = disable the local mouse, 4 = disable the local keyboard. The bits are masked by the session's permissions. Reply code 0465h.
- Code **046Bh** asks for a reboot. It is allowed only with the reboot permission; the reply is 046Ch, then the host hangs up and cold-boots.
- A permission bit (100h) also asks for a reboot after disconnect.
- The mapping of the permission bits to the host's settings is unverified.

## 4. Keyboard

**Byte [1]:** what the host puts into the BIOS keyboard buffer is the word `scan << 8 | byte[1]`, so byte [1] must be the character code the DOS program should see. For "scan-form" keys (function keys, Alt+letter, keypad) byte [1] is 00 or E0h and byte [2] the BIOS scan code. Byte [3] is ignored in this mode, so the viewer must put E0h or 00 into byte [1] itself.

**Byte [4]:** the Num Lock, Caps Lock and Scroll Lock toggles and Alt (08h), as in the BIOS keyboard flags. The host compares the lock bits with its own and injects the lock keys to synchronise them; real lock-key messages are then ignored.

**Injection methods on the host** (reported in the 41h flags):
1. **BIOS buffer** (default; the 41h scan-code injection flag clear): only key-down events insert a word into the BIOS keyboard buffer; key-up events are ignored. A full buffer drops the key. Shift keys only change the BIOS shift flags: Ctrl (scan 1Dh) 04h, left Shift (2Ah) 02h, right Shift (36h) 01h, Alt (38h) 08h; Caps (3Ah), Num (45h) and Scroll (46h) toggle 40h, 20h and 10h on key-down. Keys that need the keyboard interrupt handler (Ctrl-Break, Pause, PrtSc, Ctrl-Alt-Del) do not work; reboot is the 046Bh event.
2. **Scan codes through the keyboard controller** (`Advanced Keyboard Method=Yes`): raw make and break codes reach the BIOS keyboard interrupt. Ctrl-Alt-Del would then reboot.
3. Under Windows (a DOS box), keys go to a Windows driver as scan codes.

If `Advanced Keyboard Method=` is absent, the host probes the keyboard controller at load. On a machine without a standard keyboard controller this can hang at load; set `Advanced Keyboard Method=No`.

**Observed** with `Advanced Keyboard Method=No`: key messages `31 00 char scan 00 00` (down) and `31 80 char scan 00 00` (up) for typed text and Enter (`0D 1C`) ran commands at the DOS prompt; shifted letters were sent as the shifted ASCII with byte [4] = 0.

**Examples** (BIOS buffer method):
- `31 00 61 1E 00 00` buffers 1E61h ("a"); `31 80 61 1E 00 00` (up) buffers nothing.
- `31 00 00 2A 00 02` only sets the left-Shift flag; `31 00 41 1E 00 02` buffers 1E41h ("A").
- `31 00 E0 48 01 00` buffers 48E0h (grey cursor up).
- With Ctrl and Alt down (flags 0Ch), Del `31 00 00 53 00 0C` buffers 5300h and does not reboot.

**Echo shortcut:** after a key-down, BIOS teletype output on the active page is sent at once as 13h [char, attr]; the authoritative 15h row follows later.

## 5. Session

States: off, connected, active, paused.

**Hello (40h, 50 bytes), viewer to host.** Known offsets:

| offset | content |
|---|---|
| +08h | word, viewer protocol version; must be >= 000Bh, or the host sends `44 FC FF` and closes |
| +14h | word, session id, echoed in 41h/42h/43h |
| +16h | lock/Alt byte sent by the Windows viewer; not read by the host |
| +18h | byte, initial state (0 = active with a full repaint) |
| +23h | byte, character/tile cache size (Windows viewer: min(A0h, budget / tile size)) |
| +24h | byte, attribute cache size (Windows viewer: 20h) |
| +2Ch | word, graphics tile width; 0 = keep 80 |
| +2Eh | word, graphics tile height; 0 = keep 32 |
| +30h | word, scan interval in timer ticks; 0 = keep |

Other bytes are unknown; zero works (**observed**). The Windows viewer sends the hello trailing-trimmed.

**Hello reply (41h, 24 bytes), host to viewer:**

| offset | content |
|---|---|
| +0 | kind (1 text, 2 graphics) |
| +1 | BIOS mode |
| +2 | cols w |
| +4 | rows w |
| +6 | 0004h |
| +8 | version 000Bh |
| +0Ah | DOS version w |
| +0Ch | 0 |
| +0Eh | flags: 01h mouse driver present, 02h VGA, scan-code injection (04h; unverified, possibly 10h) |
| +14h | session id |
| +17h | state |

The scan-code injection flag set means the host injects scan codes (keyboard controller or Windows driver); clear means keys go to the BIOS buffer. Whether it is 04h or 10h is unverified; with the BIOS buffer method both are clear (**observed**).

Example reply (synthetic, built from the table; viewer hello with session id 5 and initial state 0; host in text mode 3, 80x25, DOS 6.22, mouse driver, no VGA, BIOS-buffer keys):
```
41 01 03 50 00 19 00 04 00 0B 00 06 16 00 00 01 00 00 00 00 00 05 00 00 03
```

**Start of a session.** **Observed** order after the hello: `48 01 00` (already before 41h), 41h, `47 01 C1 C4 C9`, the palette (8Dh, VGA only), all rows (C4/C9 fills and 15h), 11h, 08h, 12h, `48 01 00`.
- **10h is not part of the repaint.** It is sent only when the mode, cols or rows change. The viewer must take the initial geometry from 41h +0..+5.

**Updates.** Every scan interval (default 9 timer ticks, about 0.5 s; set by the hello +30h or `DOS Video Scan Interval=`) the host checks the video mode, the palette (VGA only), the screen content and the cursor.

**End.** Either side sends 44h, or the link drops. The host then unblanks the screen and re-enables the local mouse and keyboard.

## 6. Screen capture on the host

**Mode table:**

| BIOS modes | kind | video memory | scan |
|---|---|---|---|
| 0, 1, 2, 3 | text | B800h | text |
| 7 | text | B000h | text |
| 4, 5 | graphics | B800h | 2 bits per pixel |
| 6 | graphics | B800h | 1 bit per pixel |
| 0Dh, 0Eh, 10h, 12h | graphics | A000h | 4 planes |
| 0Fh, 11h | graphics | A000h | 1 bit per pixel |
| 13h | graphics | A000h | low nibble of each pixel only |

- A mode that is not in the table keeps the previous mode's settings.
- Text: rows = BIOS rows + 1 (25 if the BIOS value is 0). Graphics: width = BIOS columns x 8, height = (BIOS rows + 1) x character height.
- VGA (palette messages, planar modes) is used only when the BIOS reports a VGA.
- **Text scan:** video memory is read directly. For each row a 32-bit checksum is compared with the previous one; changed rows are split into a character array and an attribute array and sent as C4/C9 (on a cache miss) plus 15h.
- BIOS calls are reported as they happen: scroll (functions 6/7) sends 14h and invalidates the rows; teletype output may send 13h; set cursor position sends 11h; set cursor shape sends 12h; palette changes send 8Dh. **Observed:** a program that scrolled windows up and down with BIOS functions 6 and 7 produced one 14h message per call with the fields of section 3.2 (a negative line count for a scroll down; height and width as row and column counts), and the affected rows came again as 15h. Output written directly to video memory produces only 15h rows.
- **Cursor:** the position is read from the CRT controller's cursor address registers, not only from the BIOS.
- **Graphics:** tiles of 80x32 pixels by default, checksummed; changed tiles are sent as C1 (miss) plus 01.
- **Attributes:** raw CGA attribute bytes are sent; colours and blink are left to the viewer.

## 7. Rendering in a viewer

- Text: the screen is CP437; all 256 attribute values arrive raw. The Windows viewer uses the CP437 "Terminal" raster fonts (the Windows DOS-box font set) with a default cell of 6x8.
- Colours (as the Windows viewer draws them): foreground = attr & 0Fh, background = attr >> 4; no blink, bit 7 gives a bright background. RGB for colours 0..15: `000000 000080 008000 008080 800000 800080 808000 C0C0C0 808080 0000FF 00FF00 00FFFF FF0000 FF00FF FFFF00 FFFFFF`.
- Mode 7: 0 -> black, 1..7 -> C0C0C0, 8 -> 808080, 9..15 -> FFFFFF; (attr & 77h) = 01h also draws an underline.
- CGA modes 4/5 without a palette: pixel values 0..3 -> black, cyan, magenta, white.
- 8Dh palette entries can be taken as 8-bit RGB (the host sends DAC x 4).
- Cursor 12h: a start line above 1Fh hides it; otherwise an underline, half block or full block caret.
- 13h: BEL beeps, BS moves back, LF moves down or scrolls, CR returns to column 0.
- 14h: a line count of 0, or >= the window height, clears the window.

## 8. Examples

Synthetic units, computed from the rules above.

A blank 80-column text row 0 (cache miss for both slots), three units:
```
05 C4 01 20 20 4E      C4 slot 01: two spaces, then 4Eh (78) extra repeats = 80 spaces
05 C9 D0 07 07 4E      C9 slot D0: attribute 07h x 80
05 15 00 00 01 D0      15: row 0, col 0, char slot 01, attr slot D0
```

The same row content later on row 7 (cache hit, attribute slot unchanged and dropped by the trailing-delta coding):
```
04 15 07 00 01
```

A graphics tile blit: tile in slot 31h, placed at (160, 64), 80x32:
```
0F 01 A0 00 40 00 31 00 00 00 00 50 00 20 00 CC
```

Mode change to CGA mode 4 (graphics, 320x200), and a scroll of rows 5..9, columns 0..39 up by 2 lines with fill attribute 17h:
```
07 10 02 04 40 01 C8 00
07 14 02 05 00 05 28 17
```

## 9. Notes for the HP 200LX as host

Unverified until tested on the palmtop:
1. **Mode number.** If the palmtop BIOS reports mode 7 while its text memory is at B800h, the host reads B000h. A mode not in the table reuses the previous settings.
2. **Cursor.** The cursor position is read back from the CRT controller; if the palmtop does not support this, the reported cursor is wrong (the screen is still right).
3. **Keyboard controller probe.** Set `Advanced Keyboard Method=No` to avoid it (section 4).
4. **BIOS buffer.** Works if the palmtop BIOS uses the standard keyboard buffer (likely). Keys handled in the keyboard interrupt (possibly the palmtop's application keys) will not work through the buffer.
5. **Timing.** All scanning runs in the timer interrupt. The default interval is 9 ticks.
6. The host also needs the AT real-time clock ([laplink6-link.md](laplink6-link.md) section 2.2).

## 10. Open questions

- The Windows viewer's own handling of the C1 header (the Windows rule differs from the DOS host).
- The viewer's default cache sizes.
- The full key translation table of the Windows viewer.
- Permission bits and the settings behind them; the 4Bh lock and reboot events are unverified.
- Message 08h meaning; 41h bytes +6, +0Ch, +10h, +12h, +16h; the value of the scan-code injection flag (04h or 10h).
- The effect of `DOS Video Scan Busy=`; the source of the "force every scan" option.
- Behaviour on the HP 200LX itself (section 9).
