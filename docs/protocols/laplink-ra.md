# LapLink Remote Access 2.11: serial protocol

This document describes the wire protocol of LapLink Remote Access 2.11 (LLRA), as shipped on the HP 200LX palmtop (2.11a), in the HP Connectivity Pack (2.11b) and as the earlier 2.11 release. The parallel-port byte transport is in [laplink-ra-parallel.md](laplink-ra-parallel.md); everything above the byte level is shared.

Certainty markers used below:
- No marker: behaviour of the original software that a compatible implementation must match.
- **Observed:** seen on the wire between two unmodified LLRA peers on PCs.
- **Unknown / unverified:** not established; see the list of open questions at the end.

Nothing here has been verified against a real HP 200LX yet. The link and session layers were observed between two stock peers.

## 1. Overview

| layer | content | section |
|---|---|---|
| physical | RS-232, 8N1, 3 wires; or the parallel port | 3 |
| link | one-byte T/R handshake, framed blocks with a header check and a 1- or 2-byte checksum, hello frame, speed and checksum negotiation | 4 |
| session | slots, service adverts, connect/accept, per-frame ACK, retransmission, keepalive | 5 |
| file protocol | DOS network redirector requests (open, read, write, find, ...) and control requests | 7 |
| compression | Stac LZS (ANSI X3.241) on large data blocks, optional | 8 |

**Roles.** At the link and session layers both ends are symmetric peers. Each side sends a hello and a service advert, each side listens on the service `EP01` and each side connects to the peer's `EP01`. So there are two session connections, one in each direction. Each side can serve its drives to the other; in palmtop-to-PC use the PC usually maps the palmtop's drives (the PC is the client of the palmtop's file server). A compatible client must still play the listener's part of the session handshake, because the palmtop connects back to it.

**Versions.** 2.11, 2.11a and 2.11b are the same protocol. The only difference on the wire is the version word in the 1181h session hello (section 7.4).

## 2. Setup on the palmtop

LLRA consists of four resident DOS modules, loaded by `LLRA.BAT`: the kernel (redirector front end), the communications module (link and session layers), the redirector/file server, and the compression module (Stac LZS). The PC side runs the same DOS modules; its Windows front end is only a user interface.

**Option A: DOS resident programs**, from a DOS prompt:
- Run `D:\BIN\LLRAW` for the wired COM1 or `D:\BIN\LLRAIR` for infrared. These call `SERCTL /W` or `SERCTL /I` (wired or infrared channel of COM1) and then `LLRA`.
- They use `D:\BIN\TSI.INI`, which ships with `ComputerName=HP 200LX`, `Private=B`, `[COM1] Enabled.Redir=Yes`, and no `Type=`, `Baud=` or `Compression=`.
- Add `/1` (`LLRAW /1`) to activate COM1 at load. Whether COM1 is active without `/1` is unknown.
- Without `/c` or `Compression=Yes` the compression module is not loaded and compression never happens (section 8.3).

**Option B: the built-in "LapLink Remote Access Server" application:**
1. Run `D:\BIN\LLRAS.BAT` (loads only the kernel, with its settings directory `C:\_DAT\LLRASERV`).
2. Start the Server application. It loads the other modules itself.
3. Pick Wire, and Baud Auto (0) or a fixed rate (115200, 57600, 38400, 19200).

The Server application writes this `TSI.INI`: `[Redirector] Enabled=No, ConnectionTimeout=5, Private=B`; `[COM1] Type=Wire, Baud=0, TransferMode=Best`; `[HPALT] Type=Infrared, Baud=115200, TransferMode=Standard`. What `Enabled=No` means there, and how `[HPALT]` takes the place of `[COM1]`, are unknown.

**LLRA command line switches:**

| switch | effect |
|---|---|
| `/1` .. `/4` | activate COM1..COM4 |
| `/5` .. `/7` | activate LPT1..LPT3 |
| `/on`, `/off` | communications on or off |
| `/m` | drive and printer map |
| `/c`, `/nc` | compression on or off |
| `/pPATH` | directory of `TSI.INI` and the support files |
| `/u` | uninstall |

**TSI.INI keys that change the wire behaviour:**

| key | effect |
|---|---|
| `[Redirector] Enabled=Yes` with `[COMn] Enabled.Redir=Yes` | port in use; also enables the modem probe (section 4.2) |
| `Type=Wire` / `Serial` | wired serial port |
| `Type=Infrared` | IR transfer mode, fixed 115200 baud (section 9) |
| `Type=Parallel`, `Modem`, `Mouse` | other port classes |
| `Baud=0` or absent | the transfer mode's range: hello at the slowest rate, then the negotiated rate |
| `Baud=n` | fixed rate n: the hello is already sent at n, no change afterwards |
| `TransferMode=Standard` | advertise only the basic mode (3-WIRE serial, 4-BIT parallel); any other value (e.g. `Best`) advertises all modes |
| `Private=X` | drive letters never offered |
| `Compression=Yes` | same as `/c` |
| `CableSecurity=Yes` | check the 1181h password on a cable link (section 7.4) |
| `IRDelay=n` | infrared turnaround delay (section 9; mapping unverified) |

**Start speed.** With `Baud=0` or no `Baud=`, the palmtop sends its hello at **19200** and then switches to the negotiated speed. With a fixed `Baud=n` the hello is already at n. A client therefore has to listen at 19200 and at the usual fixed rates.

Drive B: is never offered with the shipped `Private=B`. Every other drive DOS can select is offered (section 7.6).

## 3. Physical layer

- Port: COM1 (3F8h, IRQ 4) on the palmtop. The wired or infrared channel is selected by `SERCTL` or by LLRA itself (section 9).
- Character format: always 8 data bits, no parity, 1 stop bit.
- Speed: 3-WIRE mode runs at 19200, 38400, 57600 or 115200 baud (divisors 6, 3, 2, 1 of 115200).
- Control lines: DTR and RTS are on while the port is open. The receiver drops RTS when 60 bytes are buffered and raises it again at about 10. The 3-WIRE sender **does not check CTS**.
- A 3-wire null-modem cable (TX, RX, GND) is enough. The peer may leave RTS/CTS flow control off.
- The UART FIFO is not used; bytes are sent one at a time.
- Link reset: the sender transmits a **BREAK** before its hello.

## 4. Link layer

### 4.1 Transfer modes

| index | name | baud range | default | notes |
|---|---|---|---|---|
| 0 | 3-WIRE | 19200..115200 | 115200 | **the mode to implement**; frame format of section 4.3 |
| 1 | LO-SPEED | 1200..19200 | 2400 | interrupt driven both ways, RTS/CTS; framing in section 4.7 |
| 2 | 7-WIRE | 19200..115200 | 115200 | 3-WIRE framing, data also sent bit-serially over the modem control lines; needs a full handshake cable; falls back to 3-WIRE after 5 errors |
| 3 | MODEM | 1200..115200 | 2400 | modem link; not covered here |
| 4 | IR | 19200..115200 | 115200 | 3-WIRE framing plus echo handling and a turnaround delay (section 9) |

Mode capability bits in the hello: bit 0 = 3-WIRE, bit 2 = 7-WIRE, 10h = IR. The default mask is 5 (3-WIRE and 7-WIRE); `TransferMode=Standard` gives 1; `Type=Infrared` gives 10h.

Configuration rules: `Baud=0` means the mode's default; a baud rate outside the mode's range selects a mode that fits; infrared pins the slowest and fastest rate to the configured one.

### 4.2 Speed selection

There is **no byte-level speed negotiation exchange**.

**Modem probe.** When LLRA starts on a serial port it sends `0D 41 54 5A 0D` (CR "ATZ" CR) at **1200 baud** 8N1 with DTR and RTS on, then collects replies for about 3 s. A reply containing "OK" turns the port into a modem port. Otherwise the UART settings are restored. The probe runs only for a port that exists in the BIOS table, is not a serial mouse port and is enabled in `TSI.INI`. At 19200 baud the probe arrives as junk bytes. **A peer must never answer "OK".**

**Open.** Each side programs its **slowest** rate (19200 in 3-WIRE), sends BREAK, then its hello (section 4.5).

**Speed hunting** on the receiver (not on the IR port), while the first byte is bad:
- bytes 31h..3Dh are ignored;
- a framing or parity error steps one rate slower;
- two bytes in the range E0h..FFh in a row step one rate faster.

**Final speed:** set from the hello exchange: divisor = max(peer's hello +22h, own fastest divisor), i.e. the slower of the two fastest rates.

### 4.3 One frame (3-WIRE and IR)

Every frame starts with a one-byte request T from the sender. The receiver answers with one byte R. Only then does the sender send the block, without gaps.

```
 sender                                   receiver
 T = (type << 4) | chan     ------------>
                            <------------   R = 80h | type                          (format A)
                                            R = 80h | ((chan & 0Fh) << 3) | type    (format B)
 h1                         ------------>
 len_hi                     ------------>   (length: HIGH byte first on the wire)
 len_lo                     ------------>
 hchk                       ------------>   hchk = (FFh - h1 - len_hi - len_lo) & FFh
 data[0 .. len-1]           ------------>
 trailer[0 .. n-1]          ------------>   n = 1 or 2 (section 4.6)
```

- There is no ACK or NAK byte at this layer. Reliability comes from the session ACK (section 5.4).
- **R format.** Each side takes its peer's hello byte +05 as its R format flag: with 3 it builds the R it sends in format B and expects format B in the R it receives; with any other value it uses format A both ways. The original software always declares 3, so between two stock peers R is in format B in both directions. Against a stock peer, the value a client declares in its own +05 therefore sets the R format in **both** directions: declare 3 and use format B, or declare 0 and use format A. On channel 0 (the hello) both forms are 83h.
- The sender checks R: high nibble 8, low 3 bits = the frame type, and in format B also the channel.
- **Never send len = 0.** The original sender then sends only h1, while the receiver always expects len and hchk. The session layer never produces len = 0.
- **The sender must not send anything between T and R.** A receiver that finds a byte already waiting when it sends R discards the frame.
- The receiver reads the block with polling-loop timeouts (in the order of tens of thousands of status reads per byte). A sender must send the block back to back.
- A bad hchk ends the frame. A bad checksum silently drops the frame. The length is not checked against the receive buffer.

**T byte validity** (otherwise no R is sent): type <= 3; channel < 6; a channel >= 2 must be an open session slot; types 0 and 2 need a free receive buffer. When no buffer is free the receiver remembers T and may send R late, once a buffer is free.

**Frame types:**

| type | use |
|---|---|
| 0 | descriptor, the first frame of a session message |
| 1 | ACK or session control |
| 2 | data block |
| 3 | link control (hello) |

### 4.4 Retries, collisions and timers

Times are in BIOS ticks of 55 ms (18.2 Hz).

**Retries:**
- No R within (4 + attempt number) ticks: T is sent again.
- At the frame's retry limit the frame fails (100 for a hello, 4 for a hello after a peer restart).
- After 10 attempts, a frame with a higher limit keeps retrying every 36 ticks.

**Collisions.** While a side waits for R it may receive a peer's T instead:
- **A peer's T is never answered with R in this state.** The waiting side backs off and later retries its own T. After the back-off it is ready to receive again, so the peer's retried T is answered normally. An R that the peer sends for a crossing T is ignored by a side in back-off.
- Back-off length: 2 ticks normally. If the crossing T is type 1 and our own frame is not type 1, the back-off is 3 x 2 + 2 ticks, which gives the type-1 frame (ACK) priority.
- A crossing T = 30h (a hello) while our frame is type 0..2 makes our send fail: the peer has restarted.
- **Observed:** a client that answered crossing T bytes with R stalled about 2 s per collision; following the rule above gave no bad frames and twice the throughput.

A frame counts as delivered at this layer once its block is sent.

### 4.5 Hello and negotiation (type 3, channel 0)

The hello is a type-3 frame on channel 0: **T = 30h, h1 = 01h, len = 2Eh (46 bytes)**. It is resent every 36 ticks while undelivered. Type-3 frames always use the type-3 checksum of section 4.6.

| offset | size | value | meaning |
|---|---|---|---|
| 00 | w | 0001h | constant |
| 02 | 2 | 0 | unknown; send 0 |
| 04 | b | 00 | constant |
| 05 | b | 03 | R format flag for the receiver of this hello: 3 = R in format B both ways, and the cc counter and its check apply (section 5.2); 0 = format A |
| 06 | 4 | 00 01 03 01 | constant |
| 0A | w | 8000h | constant |
| 0C | w | 0800h | maximum frame payload (palmtop: 800h) |
| 0E | b | 01 | constant |
| 0F | b | 0 | constant |
| 10 | 2 | 0 | unknown; send 0 |
| 12 | w | 0019h | checksum capability mask: 01h 8-bit, 08h Fletcher-16, 10h CRC-16 |
| 14 | b | 08h | checksum preference |
| 15 | b | 0 | |
| 16 | w | 2 | current mode index; not read by the peer |
| 18 | w | 5 | number of serial modes; not read by the peer |
| 1A | w | 5 | mode capability mask (section 4.1) |
| 1C | w | 0 or 1 | 1 = choose the mode by mask (set when the 7-WIRE bit is in the mask) |
| 1E | w | | configured divisor; not read by the peer |
| 20 | w | 6 | slowest divisor; not read by the peer |
| 22 | w | 1 | fastest divisor |
| 24 | 10 | 0 | unknown; send 0 |

The receiver of a hello reads only +05, +12, +14, +1A, +1C and +22.

**Observed** values: both peers sent +16 = 2, +18 = 5 and divisors 1/6/1. A peer with `TransferMode=Standard` sent +1A = 1 and +1C = 0; a peer with the default configuration sent 5 and 1.

**Handshake** (symmetric):
- A side is **connected** once it has received the peer's hello and its own hello was delivered (R seen and block sent).
- A hello arriving while connected means that the peer restarted: the connection is dropped and the own hello is sent again.
- Only type-3 frames may be sent before "connected".

**Negotiation at connect** (both sides compute the same result):
- **Speed:** divisor = max(peer +22h, own fastest divisor), programmed at once.
- **Mode:** LO-SPEED and IR keep their mode. Otherwise, if both sides sent +1C != 0, the mode index is the highest set bit of (own +1A AND peer +1A); a zero AND gives an invalid index, so never send +1C != 0 with a mask that does not overlap the peer's. Otherwise the mode is **3-WIRE**.
- Two default peers (mask 5, +1C = 1) select index 2, **7-WIRE**, which needs a full handshake cable. **A client must send +1C = 0** (or a mask without bit 2) to stay in 3-WIRE.
- **Observed:** with one peer at +1C = 0 both ends used 3-WIRE with Fletcher-16 for a whole session.
- **Checksum:** let C = own mask AND peer mask. Use the peer's preference if it is >= the own preference and is in C; else the own preference if it is in C; else C. Of that value, use the highest checksum (in the order 8-bit, Fletcher-16, CRC-16) whose bit is set.
  - Two LLRA peers (mask 19h, preference 08h) use **Fletcher-16**.
  - A client that sends mask 19h and preference **10h** gets **CRC-16** on both sides.
- The exact moment of the speed and checksum switch is unknown; both sides switch at "connected". A client should switch once both hellos are through.

### 4.6 Frame checksums

| bit | name | algorithm | trailer |
|---|---|---|---|
| 01h | 8-bit sum | `(FFh - sum of bytes) & FFh` | 1 byte |
| 08h | Fletcher-16 | mod-255 sums with end-around carry, see below | 2 bytes c0, c1 |
| 10h | CRC-16/X.25 | reflected polynomial 8408h, init FFFFh, final complement; sent low byte first | 2 bytes |

- **Coverage:** h1, len_lo, len_hi in that order (little-endian, *unlike* the wire order), then the data. T and hchk are not covered.
- **Fletcher-16:** s1 and s2 start at 0. For every covered byte b: s1 = s1 +' b, s2 = s2 +' s1, where +' is an 8-bit add with end-around carry and a result of FFh is taken as 0. Then x = s1 +' s2, c0 = FFh - x, y = c0 +' s1, c1 = FFh - y. The trailer is c0, c1.
- **CRC-16:** the trailer is the complemented CRC, low byte first. A receiver may check the residue F0B8h over data plus trailer. CRC of "123456789" = 906Eh (the standard X.25 check value).
- **Type-3 frames always** use `(0 - sum of bytes) & FFh` (one more than the 8-bit sum above). When the negotiated checksum has 2 bytes, a type-3 frame still carries this sum: the second trailer byte is its sign extension (00h or FFh), and the receiver checks only the first.
- Before negotiation, and after a link reset, all frames use the 8-bit sum.

**Test vector:** h1 = 00, len = 5, data "HELLO". Covered bytes `00 05 00 48 45 4C 4C 4F`.

| checksum | trailer |
|---|---|
| 8-bit sum | `86` |
| type-3 sum | `87` |
| Fletcher-16 | `17 6E` |
| CRC-16 | `D2 66` |

The 3-WIRE block after T/R with CRC-16 is `00 00 05 FA 48 45 4C 4C 4F D2 66`.

```python
def crc16_x25(bs, crc=0xFFFF):
    for b in bs:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0x8408 if crc & 1 else crc >> 1
    return crc ^ 0xFFFF            # trailer = low byte, high byte
```

### 4.7 LO-SPEED framing

For completeness. Interrupt driven both ways, with RTS/CTS flow control; there is no R byte:

```
T, AAh, h1, len_lo, len_hi, hchk, data[len], crc_lo, crc_hi
```
- hchk = (FFh - AAh - h1 - len_lo - len_hi) & FFh.
- CRC-16/X.25 (as in section 4.6, complemented) over h1, len_lo, len_hi, data. Residue F0B8h.
- len <= the maximum frame payload.

## 5. Session layer

### 5.1 Slots and channels

- Each side has six session slots: slot 0 carries adverts (channel 0 to 0), slot 1 is the connect listener (channel 1 to 1), slots 2..5 are connections (lowest free slot first).
- The channel in the T byte of a session frame is the **receiver's** slot number.

### 5.2 Messages and the descriptor

A session message is a type-0 descriptor frame, optionally followed by one type-2 data frame. The descriptor:

| offset | size | meaning |
|---|---|---|
| +0 | w | length of the data block that follows in a type-2 frame; 0 = no data |
| +2 | b | cc = (counter << 4) \| sender's slot. The counter is a 4-bit value advanced for every frame built, when the peer's hello +05 was 3; it only has to be echoed in the ACK |
| +3 | b | FFh |
| +4 | b | FFh |
| +5 | w | data message: sequence number 1, 2, ... per connection and direction. Control message: 8002h..8005h |
| +7 | w | total data-block length |
| +9 | w | sender's slot |
| +0B | b | body length |
| +0C | | body |

- **Frame length = body length + 0Ch.**
- Header byte h1 of a descriptor = **40h** (ACK requested, frame sequence 0). On slot 0 (adverts) h1 = 00 (no ACK).
- The receiver drops a data message whose +5 is not the next expected sequence number (starting at 1).

### 5.3 Adverts and connect

**8002h service advert:**
- Sent on channel 0 with h1 = 00.
- Body (offsets from the start of the descriptor, like the table below): +0Ch count; +0Dh the 21-byte computer name; then `count` entries of 17 bytes: a 5-byte service name `"EP01\0"`, the listener's slot (word), a 10-byte string. The body length is 15h + 11h x count, one byte short of the entries: the last byte of the last entry is not sent.
- Sent when listening starts, again after 45 ticks, then every 91 ticks. A side that hears a new name sends its own advert at once.

**8003h connect:**
- Sent to **channel 1**, body length 22h (offsets from the start of the descriptor; the file requests of section 7 use offsets from the start of the body instead):

| offset | size | field |
|---|---|---|
| +0Ch | b | unused (0) |
| +0Dh | w | listener's slot (from its advert) |
| +0Fh | w | caller's slot |
| +11h | 21 | caller's computer name |
| +26h | 8 | service name `"EP01"`, NUL-padded |

- The listener accepts only a service name that starts with `EP01`.
- On accept the listener binds a slot to the caller's slot and replies **8004h accept** (body length 0; its descriptor +9 = the listener's new slot). A repeated 8003h is answered the same way.
- **8005h** = reject.
- The caller takes the peer's slot for this connection from the 8004h's descriptor +9.

Each side both listens on `EP01` and connects to the peer's `EP01`, giving two connections. A request goes out on the requester's own connecting slot; the reply comes back on the same connection from the peer's listener slot.

**Observed:** each stock peer sent 8003h to the other's `EP01` right after hearing its advert.

### 5.4 ACK, data frames and retransmission

**ACK.** Every received frame with h1 bit 40h set is acknowledged with a type-1 frame:
- T = 10h \| chan, h1 = 00, len = 5.
- Payload: `00 00 | cc | h1 & BFh | chan`.
- For a received **type 0 or type 1** frame: cc = byte +2 of the received payload, and **chan = cc & 0Fh** (the sender's own slot). No connection lookup is involved, so this also works for the 8003h connect, which arrives before any connection exists.
- For a received **type 2** frame: cc = FFh and chan = the peer's slot of this connection.
- The ACK is queued before the received message is processed, so for an 8003h the ACK goes out before the 8004h.

**Observed:** an 8003h sent from slot 3 was acknowledged on channel 3 (T = 13h) with the received cc echoed and +4 = 3; type-2 data frames were acknowledged with cc FFh and the peer's slot.

**ACK matching at the sender:** the ACK's payload +4 names the slot the acknowledged frame was sent from; +3 must equal that frame's h1 & BFh; when the peer declared hello +05 = 3 and the frame is not type 2, the high nibble of cc must match too.

**Data:**
- After the descriptor's ACK, the data goes in a **type-2** frame: T = 20h \| receiver's slot, **h1 = 41h**, len = descriptor +0, payload = the data.
- File requests and replies carry at most 800h bytes of data, so a message has **at most one data frame**. (Longer messages would continue with further frames; LLRA never produces them.)

**Frame sequence:** the expected h1 & BFh starts at 0 for each message (descriptor 40h, data 41h) and counts modulo 32. A duplicate is acknowledged again and dropped.

**Retransmission:** an unacknowledged frame is resent after at least 36 ticks (about 2 s; longer at slow speeds). Data frames are retried **without limit**; control frames (h1 bit 80h) fail after 2 timeouts.

### 5.5 Session control frames

Type 1, len 5, h1 with bits 80h and 40h. Payload: `w code | b cc | w arg`.

| h1 | code | meaning |
|---|---|---|
| C1h | FFF4h | close connection |
| C2h | FFF5h | receive aborted (arg = sequence number of the posted receive) |
| C3h | FFF6h | send aborted (arg = sequence number being sent) |
| C4h | 000Ah | keepalive probe; only acknowledged |

**Keepalive:**
- Without traffic for 109 ticks (about 6 s) a 000Ah probe is sent. Three failed probe rounds close the connection.
- Exactly what counts as traffic is unknown. A peer should acknowledge probes promptly.
- In a probe only code and cc are meaningful; arg is leftover buffer content (**observed**: it varies) and is ignored by the receiver.
- The ACK of a probe carries +3 = 84h (C4h & BFh) and chan = cc & 0Fh, as for any type-1 frame.

## 6. Limits

- Request or reply body: <= 0B4h bytes (receive descriptors hold 0C0h bytes). The largest request, rename, is 0A4h.
- Data block: <= 800h (2048) bytes per message.
- One outstanding request per connection; there is no request id.
- A requester waits 600 ticks (about 33 s) for a reply, then fails the DOS call with error 5.

## 7. File protocol

### 7.1 Body format

```
request: +0 b  function (low byte of the redirector subfunction 11xxh, or of a control code)
         +1 b  target: remote drive letter 'A'..'Z'; printer '1'..'3'; 10h/11h for control requests
         +2 ..  parameters; path ASCIIZ at +4 (a second path at +54h), with the REMOTE drive letter
reply:   +0 w  status (0 = OK, else a DOS error code), then fields
```

- The request ends at the path's NUL.
- The server dispatches on the opcode 11xxh for a target >= 20h (drive or printer). Opcodes below are given as the full word.
- The server executes requests with ordinary DOS calls in its own process context.

### 7.2 File requests

h = the server's DOS file handle. "Data" = the data block of the message.

| op | function | request body | reply |
|---|---|---|---|
| 1101h | rmdir | +2 w (ignored), +4 path | status ("X:" becomes "X:\") |
| 1103h | mkdir | same | status |
| 1105h | chdir check | same | status: root -> 0; else 0 if the path is a directory, 3 otherwise. Returns 0 for any "X:\" without checking the drive |
| 1106h | close | +2 h, +4 device info word, +6 time, +8 date (body length 0Ah) | status. If +4 has bit 4000h, time and date are set first. A client sends 1107h instead when the file is still open through another handle |
| 1107h | commit | +2 h (length 4) | status; a client treats error 7 as success |
| 1108h | read | +2 h, +4 count <= 800h, +6 position low, +8 position high (length 0Ah) | status, +2 count; data = the bytes. The server seeks, then reads. A client loops in 800h chunks |
| 1109h | write | same; data = the bytes | status, +2 bytes written |
| 110Ah / 110Bh | lock / unlock | +2 5C00h / 5C01h (AX), +4 h (BX), +6 CX, +8 DX, +0Ah SI, +0Ch w (probably DI; unverified) (length 0Eh) | status; the server runs DOS function 5Ch with the registers from the body |
| 110Ch | disk space | +2 b drive (1 = A) (length 3) | status, +2 AX, +4 BX, +6 CX, +8 DX of DOS function 36h; FFFFh after a critical error |
| 110Eh | set attributes | +2 attr, +4 path | status |
| 110Fh | get attributes | +2 w, +4 path | status, +2 attr, +4 size high, +6 size low (length 8) |
| 1111h | rename | +2 w, +4 old path, +54h new path (length 0A4h) | status; FCB rename (wildcards allowed) when the names contain wildcards |
| 1113h | delete | +2 attr, +4 path | status; always an FCB delete, so wildcards work |
| 1116h | open | +2 w, +4 path, +54h action = 1, +56h attr = 0, +58h mode (length 5Ah) | open reply |
| 1117h | create | same, action = 12h, attr, mode = 2 | open reply |
| 112Eh | extended open | action, attr and mode from the caller | open reply |
| 111Bh | findfirst | +2 attr, +4 pattern | status + 43-byte DOS find record (length 2Dh): +2 the record's first byte, +3..+16h search state, +17h attr, +18h time, +1Ah date, +1Ch size (dword), +20h name ASCIIZ |
| 111Ch | findnext | +2 the 21 bytes +2..+16h of the previous reply (length 17h) | as findfirst; DOS error 12h = no more files |
| 1121h | seek from end | +2 h, +4 offset high, +6 offset low (length 8) | status, +2 new position high, +4 low |

**Server open logic:** action bit 0 -> open (mode 3 is changed to 2); else action & 12h -> create with attr; else status 5.

**Open reply** (length 3Bh):

| offset | size | field |
|---|---|---|
| +00 | w | status |
| +02 | b | attr |
| +03 | w | time |
| +05 | w | date |
| +07 | d | size |
| +0B | | 8.3 name ASCIIZ |
| +18h..+36h | | undefined |
| +37h | w | "action taken"; never written by the server (undefined) |
| +39h | w | **handle** |

### 7.3 Control requests

| op | meaning |
|---|---|
| 1181h | session hello, sent by each side on its connection after connect (section 7.4) |
| 1182h | drive information for the user interface (reply layout unknown) |
| 1184h | number of open files (returned as the status) |
| 1180h | printer write: +2 printer index, +4 count, +6 up to 5Ah characters |
| 1183h | printer status (BIOS printer status) |
| 1190h / 1191h | suspend / resume |
| 1192h | compression negotiation (section 8.2) |
| 1001h | beep |
| 1002h | query a peer value (returned as the status) |
| 1009h | data for the Windows user interface |

### 7.4 1181h session hello

Body (length 2Eh):

| offset | size | field |
|---|---|---|
| +0 | w | 1181h |
| +2 | 26 | offered-drive table A..Z; 1 = offered |
| +1Ch | 16 | password ASCIIZ |
| +2Ch | w | version: **0B02h** for 2.11a and 2.11b, **0A02h** for 2.11. Bit 15 = compression module present. The receiver stores it and does not otherwise act on it |

- Data block: `"X:\cwd\0"` for each offered drive, then a final `"\0"`.
- Reply: status 0, or FF48h / FF49h on a password mismatch.
- The password is checked only with `CableSecurity=Yes` (or on a modem link) **and** when the server has a non-empty password. By default there is no check.
- The server processes the 1181h only after its own last send has completed.
- **Observed:** a peer offering drives A, C, D and Z sent the data `A:\` `C:\` `D:\` `Z:\` (each NUL-terminated) and a final NUL.

### 7.5 Status codes

- The DOS error code of the failing DOS call.
- Critical error: (DOS critical-error code & 0Fh) + 13h, e.g. 13h write-protected, 15h drive not ready.
- Unknown opcode: status = the opcode word.
- 1181h password failure: FF48h / FF49h.
- A suspended server (1190h) does not reply, except to 1001h, 1002h, 1009h, 1190h and 1191h.
- Requester side: a timeout or a link that is not up gives error 5.

### 7.6 What the server offers and enforces

- Offered: every drive DOS can select, except the `Private=` letters and drives that are themselves mapped from the peer. A: and B: depend on floppy presence.
- Not enforced: no check of each request against the offered set is known. Whether a request for a private drive is refused anywhere is unverified.
- Open files: limited by the server's own DOS handle table, about 15.
- No read-only mode beyond the DOS attributes.

## 8. Compression

### 8.1 Format

Standard **Stac LZS** (ANSI X3.241), as also described in [laplink-windows-compression-60b.md](laplink-windows-compression-60b.md) section 4:
- Bits are read MSB first.
- Literal: `0` + 8 bits.
- Copy: `11` + 7-bit offset (offset 0 = end marker), or `10` + 11-bit offset.
- Length: `00`/`01`/`10` = 2/3/4; `11` + `00`/`01`/`10` = 5/6/7; `1111` + 4-bit groups for 8 and more.
- Window: 2048 bytes.
- Whether the history runs on across the blocks of a session is unverified (very likely yes).

### 8.2 What is compressed and when

- Only read-reply and write-request **data blocks of >= 100 bytes**. Their length word becomes `compressed_length | 8000h`.
- Only when both sides agreed.
- Negotiation: request 1192h with +2 = 2 (wants compression) or 0. The server replies status = (own compression present) x 2. Bit 15 of the 1181h version word also marks the peer as compression-capable.

### 8.3 Declining compression

A client declines by never setting bit 15 in its 1181h version word and never sending 1192h with 2. The palmtop then never sets 8000h. With the shipped palmtop configuration the compression module is not even loaded.

## 9. Infrared

- **Channel selection:** on an HP palmtop, `SERCTL /W` or `/I` selects the wired or infrared channel of COM1; LLRA does the same itself when `[COM1] Type=Wire` or `Type=Infrared` is set.
- `Type=Infrared` selects the IR transfer mode at a fixed 115200 baud, without speed hunting.
- **Echo:** the IR port receives its own transmission. The sender reads back and discards its echo after every byte, after R and after a block.
- **Turnaround delay:** a delay of n units before receiving a block and before sending one, about 1 or 2 ms per unit (unknown which). The `IRDelay=` key very probably sets n (unverified).
- Framing is the same as 3-WIRE. A compatible IR peer needs a raw IrDA SIR adapter (not IrLAP) and must cope with the half-duplex echo. Whether the palmtop's IR side needs anything else is unknown.

## 10. Implementation notes for a client

1. **Open the port:** 8N1, 19200 (or the palmtop's fixed rate), no flow control, DTR and RTS on.
   - Expect the modem probe (junk at 19200) when LLRA starts; never answer "OK".
   - Then expect BREAK and the hello. Ignore 31h..3Dh and junk.
2. **Hello exchange at 19200:**
   - Answer the palmtop's T = 30h with R = 83h. Read h1, len_hi, len_lo, hchk, 46 bytes and a 1-byte type-3 trailer (2 bytes after a switch to a 2-byte checksum).
   - Send the own hello: T = 30h, wait for R, send the block with the type-3 trailer.
   - Recommended values: +05 = 03; +0C = 0800h; +12 = 0019h; +14 = 10h (CRC-16); +16 = 0; +1A = 1; +1C = 0 (3-WIRE); +1E = +20 = 6; +22 = 1 (115200 if the palmtop allows it).
   - Then switch to the negotiated divisor and to the 2-byte CRC-16 trailer.
3. **Every frame:** send T, wait for R (retry T after about 0.2 to 0.7 s), then send the block without gaps. When receiving a T, answer R at once and read the block without delay. Use the R format that matches the client's **own** hello +05 (format B for 3, format A for 0), in both directions. Never send len = 0. Never answer a crossing T while waiting for R.
4. **Adverts:** expect the palmtop's 8002h advert on channel 0 and take its computer name and `EP01` listener slot. Send an own advert with `EP01` at an own listener slot. Be ready to answer the palmtop's 8003h on channel 1 with 8004h.
5. **Connect:** send 8003h to channel 1 with the palmtop's listener slot and the own slot. Expect an ACK and the 8004h; take the palmtop's slot from its descriptor +9.
6. **ACK every frame with h1 bit 40h** as in section 5.4. Expect ACKs for the own frames and resend after about 2 s.
7. **Session hello:** send 1181h (no drives offered, empty password, version 0B02h, data `"\0"`). The palmtop connects back and sends its own 1181h; answer it with status 0. Its drive table lists the offered drives. Whether the palmtop serves requests from a client that has not sent 1181h is unknown: send it first. If no 1181h arrives, probe drives with 110Ch or 111Bh (not 1105h, which returns 0 for any root).
8. **File requests:** one outstanding at a time, sequence numbers 1, 2, ... in descriptor +5, at most 800h data bytes per message.
9. **Keepalive:** acknowledge 000Ah probes.
10. **Close:** send FFF4h.

## 11. Examples

These frames are **synthetic**: computed from the rules above, not captured. All are 3-WIRE. After the hellos they use CRC-16. The client is slot 3 with the name "LINUX"; the palmtop's listener is slot 2. Counter values in cc are arbitrary. Each "block" line is h1, len_hi, len_lo, hchk, payload, trailer.

Client hello (mask 19h, preference 10h, +1C = 0, fastest divisor 1), type-3 trailer:
```
PC> T     30
LX> R     83
PC> block 01 00 2E D0 01 00 00 00 00 03 00 01 03 01 00 80 00 08 01 00 00 00 19 00
          10 00 00 00 05 00 01 00 00 00 06 00 06 00 01 00 00 00 00 00 00 00 00 00
          00 00 03
```

A palmtop hello with the default values (preference 08h, mask 5, +1C = 1) would be:
```
LX> block 01 00 2E D0 01 00 00 00 00 03 00 01 03 01 00 80 00 08 01 00 00 00 19 00
          08 00 02 00 05 00 05 00 01 00 01 00 06 00 01 00 00 00 00 00 00 00 00 00
          00 00 09
```
Negotiated: divisor max(1, 1) = 1 (115200); mode 3-WIRE (the client's +1C = 0); checksum CRC-16 (client preference 10h). R now carries the channel (format B).

Connect 8003h from client slot 3 to channel 1, listener slot 2, cc 13h:
```
PC> T     01
LX> R     88
PC> block 40 00 2E 91 00 00 13 FF FF 03 80 00 00 03 00 22 00 02 00 03 00 4C 49 4E
          55 58 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 45 50 30 31 00 00
          00 00 C7 48
```

Palmtop ACK (chan = cc & 0Fh = 3, so T = 13h):
```
LX> T     13
PC> R     99
LX> block 00 00 05 FA 00 00 13 00 03 BA 2B
```

Accept 8004h from palmtop slot 2 to client slot 3 (body length 0), and the client's ACK:
```
LX> T     03
PC> R     98
LX> block 40 00 0C B3 00 00 22 FF FF 04 80 00 00 02 00 00 6A DE
PC> T     12
LX> R     91
PC> block 00 00 05 FA 00 00 22 00 02 41 E6
```

Findfirst `C:\*.*`, attributes 16h, message sequence 2:
```
PC> T     02
LX> R     90
PC> block 40 00 17 A8 00 00 33 FF FF 02 00 00 00 03 00 0B 1B 43 16 00 43 3A 5C 2A
          2E 2A 00 A2 40
```

Read 512 bytes at position 0 from handle 5, message sequence 3:
```
PC> block 40 00 16 A9 00 00 43 FF FF 03 00 00 00 03 00 0A 08 43 05 00 00 02 00 00
          00 00 E9 5D
```

Read reply with 10 bytes of data (descriptor, then a type-2 data frame), and the client's ACK of the data frame (cc FFh, chan = the palmtop's slot 2):
```
LX> T     03
PC> R     98
LX> block 40 00 10 AF 0A 00 52 FF FF 03 00 0A 00 02 00 04 00 00 0A 00 5D 96
          (ACK of the descriptor by the client: payload 00 00 52 00 02)
LX> T     23
PC> R     9A
LX> block 41 00 0A B4 30 31 32 33 34 35 36 37 38 39 2E FE
PC> T     12
LX> R     91
PC> block 00 00 05 FA 00 00 FF 01 02 E9 8F
```

## 12. Open questions

Program behaviour:
1. The palmtop BIOS calls behind `SERCTL` (wired/infrared selection).
2. The Server application's `Enabled=No`, and how `[HPALT]` replaces `[COM1]`.
3. Whether COM1 is active without `/1` on the palmtop.

Link layer:
4. Hello bytes +02..+03 and +24h..+2Dh.
5. **Observed:** a BREAK before the modem probe on one peer; its origin is unknown.
6. The exact moment of the speed and checksum switch after the hellos.
7. The infrared delay unit, and whether `IRDelay=` sets it.

Session layer:
8. The keepalive "traffic seen" rule.
9. Accept conditions beyond the `EP01` service name.
10. What exactly triggers the connect-back (observed: right after the peer's advert).
11. Whether the server requires the client's 1181h before serving file requests.
12. Whether the palmtop survives a received data length beyond its posted buffer (the 3-WIRE receiver does not check the length).

File layer:
13. Open reply +37h (never written by the server); the 1182h reply layout.
14. Whether a request naming an unoffered or private drive is refused anywhere.
15. LZS history across blocks.
16. The password file format.
