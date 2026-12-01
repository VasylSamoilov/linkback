# LapLink for Windows 6.0: link and session protocol (DOS host)

This document describes the serial link and session protocol of LapLink for Windows 6.0, as spoken by its DOS remote-control host (the three resident programs loaded by `LOADRC.BAT`). The same link and session layers are used by the Windows programs of LapLink for Windows 6.0, 6.0b and 7.5 on modem ports, and over TCP/IP ([laplink-windows.md](laplink-windows.md)). The remote-control messages carried above it are in [laplink6-remote-control.md](laplink6-remote-control.md).

Certainty markers:
- No marker: behaviour of the original software that a compatible implementation must match.
- **Observed:** seen on the wire with the unmodified DOS host programs.
- **Unknown / unverified:** not established; see the open questions at the end.

## 1. Overview

- LapLink 6 uses a **new protocol**, not an evolution of LapLink Remote Access 2.11: a sliding-window link with AAh-sync frames and CRC-16 (similar to HDLC/LAPB), and a small connection layer above it. A LapLink Remote Access 2.11 peer and a LapLink 6 peer **cannot talk to each other** (section 10).
- The DOS host offers **remote control only** (screen, keyboard, mouse). There is **no DOS file server** in LapLink 6; file transfer is a service of the Windows program. A peer talking to a DOS-only LapLink 6 machine gets remote control, not drive access.
- The DOS host has **no direct-cable mode**: its COM port must be configured as a modem (`Type=Modem`). A peer on a null-modem cable has to play the modem: answer the AT commands with `OK` and hold the host's DCD high (section 3).
- A separate small "Remote Install" receiver, `LLRIBOOT.COM`, uses its own simple serial protocol (section 9).

| layer | content | section |
|---|---|---|
| physical | RS-232 8N1, fixed baud rate, RTS/CTS, DCD; modem dialogue | 3 |
| link | AAh frames with header and data CRC; C0/D0 link setup; I/RR/SREJ sliding window | 4, 5 |
| session | connection ids, connect/accept/confirm, credits, data, disconnect | 6 |
| connection manager | requests on connection 0: product, name, services, login | 7 |
| services | remote control ([laplink6-remote-control.md](laplink6-remote-control.md)); on Windows also file transfer and chat | |

## 2. The DOS host

### 2.1 Programs and load order

`LOADRC.BAT` loads, in this order, each with `/L /P<dir>`:
1. The communications engine. Three variants exist: `TBCOM02` (serial only), `TBCOM01` (serial and IPX; refuses to load without IPX, **observed**) and `TBCOM03` (IPX only). On a COM-only machine use `TBCOM02`. None of them supports the parallel port.
2. `CMDOS`, the connection manager (ports, modem, listening, security).
3. `RCDOS`, the remote-control host.

The DOS host needs a `TSI.PWD` file in the settings directory, or every remote-control connection is refused (section 8.3).

### 2.2 Hardware requirements

- **Timer: the AT real-time clock only.** The engine programs the RTC periodic interrupt to 1024 Hz on IRQ 8 and runs its timers every 10th interrupt (about 102.4 Hz, 9.77 ms). It fails to load if the periodic interrupt is already in use. There is no fallback to the PC timer. Whether the HP 200LX has a compatible RTC on IRQ 8 is unknown; this decides whether LapLink 6 runs on the palmtop at all.
- Timer periods are configured in milliseconds and counted in ticks of 10 RTC interrupts, so "ms" below means about 0.977 ms.
- CPU: 8086 instructions only.
- UART: interrupt driven. A 16550 is detected and its FIFO enabled (trigger level 8 at 4800 baud and above, else 1).

### 2.3 Settings (LLW.INI)

The DOS programs read `LLW.INI`. Keys are case-insensitive. Booleans: "No"/"Off" = 0; "Yes"/"On"/"1" = 1 (and "0" is also read as 1).

- `[Communications]` (engine): `INT2FHandle=`, `MaximumConnections=8`, `MaximumPorts=8`, `MaximumTimers=8`, `MinimumBlockSize=0`, `MemoryAllocation=0`, `HighMemory=`.
- `[Communications Manager]`: `INT2FHandle=`, `HighMemory=`, `DOSModem=` (1-based COM number of the DOS modem, 0 = none).
- `[Local Machine]`: `Name=` (the machine name sent to peers).
- Per port `[COM1]`..`[COM4]`, `[LPT1]`..`[LPT3]`, `[IPX]`: `Type=`, `Enabled=`, `Polled=`, `AutoAnswer=`, `NumberAutoAnswerRings=`, `TransferMode=`, `GlobalBroadcast=` (IPX), `Baud=`, `IRQ=`, `Address=`, `ToneDial=`, `DropDTRToHangup=`.
  - `Type=`: Parallel 1, Serial 2, Modem 3, Infrared 4, Wireless 5, Mouse 6, IPX 7.
  - **The COM driver accepts only `Type=Modem`.** With `Type=Serial` the port is never opened and nothing happens on the line (**observed**).
  - `TransferMode=`: Best or Standard; its effect on the link is unknown.
  - `Baud=`: see section 3.1.
- `[Remote Control]`: `INT2FHandle=`, `HighMemory=`, `DOS Video Scan Interval=` (default 9 ticks), `DOS Video Scan Busy=` (1), `Advanced Keyboard Method=`, `BackgroundTime=`, `ForegroundTime=`, `DOS to WIN Delay=` (10); `[Connection Alarms]`: `Enabled=`, `Remote Control=`.
- Not used by the DOS programs: `IRDelay=`, `[General] ComputerName=`, and the remote-control host permission keys.
- `DOSModem=` must name the port (1 = COM1); the modem port is worked only when it matches.

A minimal `LLW.INI` for a DOS-only host on COM1 (**observed** to work):
```
[Communications]
MaximumPorts=8
MaximumConnections=8
[Communications Manager]
DOSModem=1
[Local Machine]
Name=HOST
[COM1]
Type=Modem
Enabled=Yes
AutoAnswer=Yes
NumberAutoAnswerRings=1
Baud=115200
TransferMode=Best
[Remote Control]
DOS Video Scan Interval=9
Advanced Keyboard Method=No
```
`IRQ=` and `Address=` are not needed for COM1 (defaults IRQ 4, 3F8h). Always set `Baud=`: the shipped file has none, and the rate used without it is unknown.

## 3. Physical layer

### 3.1 Character format and speed

- 8N1 always.
- **The speed is fixed by configuration**; there is no autobaud and no speed negotiation. Both ends must use the same rate.
- `Baud=` is stored as a Windows-style baud code and mapped to a UART divisor:

| code | FF13 | FF14 | FF15 | FF16 | FF17 | FF18 | FF19 | FF1A | FF1B | FF1F | FF23 |
|---|---|---|---|---|---|---|---|---|---|---|---|
| baud | 1200 | 2400 | 4800 | 9600 | 14400 | 19200 | 23040 | 28800 | 38400 | 57600 | 115200 |
| divisor | 60h | 30h | 18h | 0Ch | 8 | 6 | 5 | 4 | 3 | 2 | 1 |

  Codes FF10..FF12 are 110, 300 and 600 baud; 256000 (FF27) has no divisor. The INI parser maps `Baud=14400` to FF18 (19200) and `Baud=23000`, `28800` to FF1B (38400), so in practice the usable rates are 1200 to 9600, 19200, 38400, 57600 and 115200.

### 3.2 Control lines

- **Hardware flow control is mandatory.** The host sends nothing while CTS is low, and re-checks on every CTS change. It drops RTS when 60h bytes are buffered in its 128-byte receive ring and raises it again at 0Ch or fewer.
- The cable must carry RTS/CTS crossed (a full null-modem cable), or the host's CTS must be held high. A peer must assert RTS and DTR and should honour CTS.
- DTR and RTS are raised at port open.
- **DCD:** with a null-modem cable the peer's DTR is the host's DCD (and DSR). **Link start-up requires DCD high** (a level is enough; **observed**). A DCD high-to-low change closes a running link or aborts the start-up.
- The UART FIFO sends bursts of up to 16 bytes on a 16550.

### 3.3 Modem dialogue

The connection manager initialises the "modem" on the COM port. **Observed** sequence (with `AutoAnswer=Yes`, `NumberAutoAnswerRings=1`; times from load):

| t (s) | host sends | expects |
|---|---|---|
| 2.6 | `+++` (1 s guard time each side), `ATS0=0H` CR | `OK` |
| 3.2 | `ATZ` CR | `OK` |
| 4.8 | `ATE0Q0V1&C1&D2` CR | `OK` |
| 4.9 | `ATS0=1` CR | `OK` |
| 5.9 | C0 link requests, if DCD is high | |

- Without an answer the host repeats `+++ATS0=0H` every 8 s.
- Answering every line that contains `AT` with CR LF `OK` CR LF is enough. No `RING` or `CONNECT` text is needed; DCD is what counts.
- With DCD low the host finishes the dialogue and then sends nothing. With DCD already high during the dialogue it sends its first C0 about 1 s after the last `OK`. (Behaviour when DCD rises only after the dialogue is unverified.)
- So a peer on a null-modem cable plays a modem that has just answered a call: DTR on, `OK` to every AT line, then the link. Dropping DTR at the end makes the host close the link.

Infrared and Wireless port types exist in the settings, but no IR-specific framing or timing is known in the DOS programs; an IR port would very probably run the same frames (unverified).

## 4. Link layer: frames

### 4.1 Frame format

A frame is sent as a contiguous byte stream, without a per-frame handshake. The receiver hunts for **AAh** (any other byte is dropped), collects the header, checks the CRCs and goes back to hunting on any error.

```
 off  size  field
  0    1    AAh  sync
  1    1    b1 = A | addr     A: 80h = first frame of a message (BOM), 40h = last frame (EOM)
                              addr (bits 0..5) = the RECEIVER's port number (from its C0, section 4.4)
  2    1    b2 = N(S) for an I-frame (bit 7 clear), or a control code (bit 7 set, section 4.3)
  3    1    b3 = P | N(R)     N(R) = last in-sequence frame received; P (80h) = poll
  4    2    len, big-endian   data length (0 for control frames)
  6    2    hcrc, big-endian  CRC-16 over bytes 0..5
  8    2    dcrc, big-endian  CRC-16 over data[0 .. len-1]   (only when len > 0)
 10   len   data
```

- Header length: 8 bytes for frames without data, 10 when data follows.
- **Maximum data per frame: 518 bytes (206h).** The host keeps 10 buffers for control frames and 8 data buffers of 206h bytes per port.
- A receiver checks CRC(bytes 0..5) against the big-endian word at 6..7, and CRC(data) against the big-endian word at 8..9. (A residue check over the raw wire bytes does not give 0, because the CRC is sent high byte first.)
- On IPX the header is only 4 bytes (AAh, b1, b2, b3), without length or CRC (unverified on the wire).

### 4.2 CRC

Reflected CRC-16, polynomial 8408h (x^16 + x^12 + x^5 + 1), init **FFFFh**, **no final complement**; sent **high byte first**. Check value: CRC("123456789") = **6F91h**.

```python
def tb_crc(bs, crc=0xFFFF):
    for b in bs:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0x8408 if crc & 1 else crc >> 1
    return crc                      # sent as crc >> 8, crc & 0xFF
```

LapLink Remote Access's CRC-16 option uses the same polynomial but complements the result and sends it low byte first; the two are not interchangeable.

### 4.3 Frame types

| b2 | name | data | meaning |
|---|---|---|---|
| 00h..1Fh | I | yes | information frame, b2 = N(S) (modulo 32 on serial) |
| 80h | RR | no | receive ready: acknowledges N(R) = b3 & 7Fh and all frames before it. b3 bit 7 = poll; the answer to a poll has it clear |
| 90h | SREJ | no | selective reject: all frames before N(R) are acknowledged, frame N(R) = b3 & 7Fh must be resent |
| C0h | LREQ | 13 bytes | link request with parameters (section 4.4); b1 = 0; b3 = 0, or 80h on repeats |
| D0h | LACK | no | link request accepted (reply to C0) |

No other b2 values are used on the serial link. Session-level codes are inside the I-frame data (section 6).

### 4.4 Link establishment (C0 / D0)

Both sides follow the same rules (symmetric peers):

```
 waiting:    rx C0 -> send D0, save the peer's parameters  -> got C0
             rx D0 -> (own C0 acknowledged)                 -> got D0
 got C0:     rx D0 -> start link timers                     -> up
 got D0:     rx C0 -> send D0, start link timers            -> up
 up:         I / RR / SREJ; a C0 is answered with D0 again
```

- On open each side **sends C0 at once**. The link is up when a side has received the peer's C0 and has received a D0 for its own C0.
- **C0 repeats** about **every 2 s, without limit**, with **b3 = 80h**, until D0 arrives. A receiver must accept C0 with b3 = 80h. (**Observed:** repeats every 2.0 s.)
- The host starts sending C0 only after its modem dialogue is complete and with DCD high, not right at load (**observed**).

**C0 data** (13 bytes, words big-endian):

| offset | value (serial) | meaning |
|---|---|---|
| 0 | 0Dh | unknown (constant) |
| 1 | 10h | probably the engine version (LapLink 7.5 sends 21h; unverified; see [laplink-windows.md](laplink-windows.md)) |
| 2 | 08h | window size |
| 3 | 0Ah | unknown (constant; perhaps the retry count) |
| 4 | 02 06 | maximum frame data, 0206h (518) |
| 6 | tt tt | acknowledgement timer in ms, from the baud rate (below) |
| 8 | 00 00 00 00 | zero |
| 12 | n | the sender's port number (COM1 = 0) |

Acknowledgement timer by baud rate: 600 baud 4372h, 1200 21B8h, 2400 10DCh, 4800 086Eh, 9600 0436h, 14400 02CEh, 19200 012Ch, 23040 01C2h, 28800 0166h, 38400 and above 00C8h (200 ms).

- The receiver of a C0 takes byte 12 as the address for b1 of every later frame it sends. C0 itself is sent with b1 = 0.
- On link up the acknowledgement timer is max(own, peer word 6), and the idle poll timer is 5000 ms.
- The host uses its own window and frame size and reads only word 6 of the peer's block. Whether the peer's window and maximum frame are honoured is unknown; send 8 and 518.

**Rejoining a running link** (**observed**, with DCD kept high): when a peer goes away without dropping DCD and a new peer sends C0, the host answers D0 and sends no C0 of its own, keeping its sequence numbers. The new peer can rejoin: an RR with the poll bit is answered at once with RR N(R) = the last in-sequence N(S) the host received; continuing from there, and taking the host's next I-frame N(S) as in sequence, works. On a real cable the peer drops DTR when it closes, and the host closes the link instead.

**Keepalive drop with DCD high** (**observed**): when the peer goes silent, the host's RR polls stop after about 20 s; it then sends nothing at all (no modem reset, no C0) and does not answer a new C0 either (for at least 50 s). A peer must not let the link time out while DCD stays high. What follows on a real line (DCD drop, modem re-initialisation) is unverified.

## 5. Link layer: sequencing, acknowledgement, retransmission

- **Sequence numbers** start at 0, so the first I-frame carries N(S) = 1. An RR with N(R) = n acknowledges frames up to and including n ("last received", not "next expected"). Modulo 32 on serial (16 on IPX).
- **Sending:** N(S) = (last N(S) + 1) mod 32; b3 = N(R) (piggybacked acknowledgement); BOM/EOM bits from splitting the message (section 6.1); at most 8 (the window) frames outstanding.
- **Receiving I-frames:**
  - Any I-frame's N(R) acknowledges the peer's frames.
  - The in-sequence frame is delivered, then any buffered successors.
  - An out-of-order frame inside the window is buffered, and an **SREJ for the next expected frame** is sent if none is pending.
  - A frame outside the window or a duplicate is dropped (and acknowledged again).
  - After delivery: if at least half the window is unacknowledged, an RR is sent at once; otherwise the acknowledgement timer (e.g. 200 ms at 115200) sends the RR later.
  - An I-frame with b3 bit 7 (poll) is answered with an RR at once (poll bit clear).
- **RR received:** frees the acknowledged frames. An RR with the poll bit is answered with RR.
- **SREJ received:** frees the frames before N(R) and resends frame N(R) with the poll bit, and no other frames.
- **Idle / keepalive:** every 5000 ms, if nothing was received since the last tick, a silent-tick count goes up; on the 4th silent tick the link is dropped; otherwise an **RR with the poll bit** is sent. So a peer must answer RR polls within about 5 s; at most about 20 s of silence is tolerated.
- **Retransmission:** on every second acknowledgement-timer tick the oldest unacknowledged I-frame is checked. If it is the same frame as at the previous check, it is **resent with the poll bit** and its retry count goes up; at **10 retries the link fails**. On serial only that oldest frame is resent (selective repeat). So an unacknowledged frame is resent after about 2 to 4 acknowledgement periods (0.4 to 0.8 s at 115200).
- **Close:** there is no disconnect frame at the link layer. The peer learns of a close through the session layer or the keepalive timeout.
- **Observed:** N(S) from 1, modulo 32 with wrap; RR N(R) = last frame received; piggybacked N(R); RR polls answered at once; no retransmissions and no SREJ in a clean session. The host sets the poll bit on the first transmission of its 55h (disconnect confirm) I-frames, not only on retransmissions; a receiver should simply answer every polled frame with RR.

## 6. Session layer

### 6.1 Splitting messages into frames

A message is cut into I-frames of at most 518 data bytes. The first frame has b1 bit 7 (BOM), the last bit 6 (EOM); a one-frame message has both (C0h). The first frame starts with a **session header** whose first byte is its own length; the receiver strips it and delivers the message on EOM.

### 6.2 Session header

| offset | size | field |
|---|---|---|
| 0 | 1 | header length: 6 (18 on IPX for B0h and 91h, which then carry the 12 link parameters) |
| 1 | 1 | sender's connection id |
| 2 | 1 | receiver's connection id; the receiver looks the connection up by this byte |
| 3 | 1 | code |
| 4 | 2 | argument, **big-endian** |
| 6 | | message data (codes B0h and 27h) |

### 6.3 Codes

| code | name | argument | data | meaning |
|---|---|---|---|---|
| B0h | CONNECT | length of the connect data | caller's connect data | connect request; the caller waits about 30 s for the answer |
| 91h | ACCEPT | 0100h | | listener accepts |
| D2h | REJECT | reason | | listener refuses (e.g. 0104h, section 8.3) |
| D3h | CONFIRM | | | caller confirms an accept; the listener is then connected |
| 14h | DISC | | | disconnect request |
| 55h | DISC-ACK | | | disconnect confirm |
| 16h | CREDIT | n | | the receiver has posted n more reads (at most 3 outstanding) |
| 27h | DATA | length | user data | one user write; sent only while the peer's credit is > 0 |

No other codes are valid.

```
 caller                         listener
 B0h  (connect data)  ------->  (the listener's user decides)
                      <-------  91h arg 0100h   (or D2h arg = reason)
 D3h                  ------->
                      <-------  16h arg n  (credits)       and the same the other way
 27h data ...         ------->  (one per credit)
 14h                  ------->
                      <-------  55h
```

### 6.4 Connection ids

- Every first frame of a message is routed by session header byte 2, so a B0h must carry the **listener's connection id** in byte 2.
- A listen or connect asks for a specific id or for "any". "Any" allocates from id 2 upward; ids 0 and 1 are taken only when asked for.
- The **well-known entry point is connection id 0 = the connection manager's listener**. The remote-control host listens on a dynamic id and registers with the connection manager as service 04h; the connection manager's `03` request returns the (service, id) pairs (section 7), which gives the caller the remote-control id.

**Observed** flow (the peer allocating its own ids from 2):
1. The peer sends CONNECT from its id 2 to id 0 with 3Eh bytes of connect data (argument 003Eh); the host accepts from id 0 (91h, argument 0100h); the peer confirms.
2. The peer grants credits; the host grants one credit.
3. The peer sends the connection-manager request `03`; the host answers with the service list (section 7), which names the remote-control host's id (2), and grants the next credit.
4. The peer disconnects (14h) and the host confirms (55h).
5. The peer connects from its id 3 to id 2 (the remote-control host), which accepts from id 2.
- The host grants **one credit at a time** (16h arg 1 after the accept and after each 27h it reads).
- The connection-manager connection is not a prerequisite: a B0h straight to the remote-control id is answered too.
- **Stale sessions:** a peer that dies without 14h leaves the remote-control host connected; it is then not listed by `03` and a B0h to it is not answered. A new peer on the same link can close it with **14h addressed to the host's id** (observed: `disc 3->2` answered `disc-ack 2->3`; the host listened again and the next connect worked). Whether the host checks the source id is unknown. A 14h to id 0 while the connection manager was only listening got no answer and did no harm.
- After a remote-control session ends, the remote-control host is unregistered for a few seconds and a B0h to its id is not answered until it listens again. A peer should retry for a few seconds.
- **Observed once:** a B0h to the remote-control host while the peer's connection-manager connection was still open got no answer; close the connection-manager connection first.

## 7. Connection-manager requests (inside 27h data on connection 0)

The connection manager answers the first byte of each message it reads:

| request | reply |
|---|---|
| `00` | `04 02 06 00` (probably platform 02 = DOS and version byte 06; unverified) |
| `01` | `05` + local machine name in a 21-byte zero-padded field (22 bytes in all) |
| `02` | `06` + 25 zero bytes |
| `03` w max, b filter (07 = any) | `07`, w count, w n, machine name (21 bytes from +5), then from +1Ah n pairs (service type, connection id) of the registered services |
| `65` | login result: `66 01 00 00 00`, result word, 41h bytes |
| `67` | status word 1..0Ah, 41h bytes for 2 and 4 |
| `68` | disconnect |

- **Observed:** `03 0A 00 07` (max 10, filter 07) gave `07`, count 2, n 2, the name, then the pairs `05 00` (the connection manager itself on id 0) and `04 02` (remote control on id 2). With max 0, or with filter 04h or FFh, n = 0 and no pairs (the filter is not a service number).
- `67` got no answer within 5 s (**observed**). A client does not need `65` and `67`.
- Service types: 1 Chat, 2 File Transfer, 3 Remote Access, 4 Remote Control, 5 the connection manager ("Modem"), 6 and 7 list pseudo-types, 8 DOS/Windows transition.

## 8. Connect data and security

### 8.1 Connect data (B0h data, 3Eh bytes)

| offset | size | content |
|---|---|---|
| 00h | 21 | caller's machine name |
| 15h | 21 | user name |
| 2Ah | 11 | **password, plain text** |
| 35h | 1 | access type / requested service type |
| 36h | 2 | permission word (used when no login list applies) |
| 38h | 2 | permission word (used when no login list applies) |
| 3Ah | 4 | not known to be used by the DOS host; send 0 |

Nothing scrambles the connect data on the wire.

### 8.2 Login check

The connection manager compares user and password case-insensitively, in plain text, against its login list. Results: 1 OK; 7 access type not permitted; 8 no such user while the login list applies; 9 wrong password.

### 8.3 TSI.PWD is required

The remote-control host asks the connection manager for permission on every connect. If `TSI.PWD` is missing or its header check fails, the remote-control host refuses with **D2h reason 0104h**. The connection manager's four failure results map to the reasons 0104h, 0105h, 0106h and 0107h; a missing or invalid `TSI.PWD` gives 0104h. **Observed:** without the file every B0h to the remote-control host got `D2 arg 0104` with any access type, while the connection-manager connection (id 0) was accepted either way.

`TSI.PWD` is obfuscated locally and never sent. Layout:
- The first 86h bytes are read as the header. Bytes 00h..59h are plain; the word at 54h seeds the keystream.
- From file offset 5Ah on, the byte at file offset p is XORed with key number p+1 of the stream `s = (s * DEADh + BEEFh) & FFFFh; key = ((s >> 8) * 255) >> 8` (keys 1..5Ah are generated and skipped, so the stream follows the file position).
- Decrypted header at 5Ah (2Ch bytes): +0 directory offset (relative to 5Ah), +2 check bytes `5E 2A 24 25` (`^*$%`), +0Eh number of directory entries (at most 8), +10h entry size.
- Directory entries (12h bytes): +0 type (1 = login list, 4 = settings block), +6 count, +0Ah dword offset relative to 5Ah.
- With neither a type 1 nor a type 4 entry, everybody is admitted, and the permission words come from the caller's connect data (+36h, +38h).

**A minimal TSI.PWD** (98h bytes; **observed** to admit any user, with an empty password): 5Ah plain bytes (all zero except the seed word at 54h), then the encrypted 2Ch-byte header (directory offset 2Ch, check bytes, 1 entry of 12h bytes), then one encrypted 12h-byte directory entry of type 0. With the seed 1234h, the first keystream bytes at offset 5Ah are `26 5E C8 4A C0 95 81 9F`, and the file continues at 5Ah with `0A 5E 96 60 E4 B0 81 9F`.

The login list record and the settings block are only partly known.

## 9. LLRIBOOT.COM: Remote Install receiver

A tiny polled receiver for installing files on a DOS machine over a serial line. 8N1, DTR and RTS on, no interrupts, no flow control.
- Command line `LLRIBOOT P B` (exactly: space, P, space, B). P = `0`..`3` for COM1..COM4. B = `1`..`:` for 115200, 57600, 38400, 19200, 9600, 4800, 2400, 1200, 600, 300.
- Receive timeout per byte: about 4.9 s.
- **Main loop:** wait for `>` (3Eh); reply `=` (3Dh); the sender sends `type, len_hi, len_lo, data[len], ck` with ck = (FFh - type - len_hi - len_lo - sum of data) & FFh.
- Idle limit: 12 BIOS ticks, or 120 ticks after replying `:` or `9`; then the program exits.
- **Reply byte:** `@` OK; `?` bad record or unknown type; `:` file exists; `9` exists on the PATH; `<` DOS error; `;` short write.
- **Record types** (each a group of 8 values):

| types | function | data |
|---|---|---|
| 41h..48h | END | data[0] `2` -> exit code 0, `5` -> 1, `4` -> 7 |
| 51h..58h | CREATE-IF-ABSENT | file name; checks the name and each PATH directory first |
| 61h..68h | CREATE | file name (attributes 0) |
| 71h..78h | WRITE | file data |
| 81h..88h | SET-TIME + CLOSE | DOS date word, DOS time word (little-endian) |
| 91h..98h | SHOW TEXT | text |

**Example** (synthetic): create "A.TXT": the sum of the data bytes `41 2E 54 58 54 00` is 16Fh, ck = (FFh - 61h - 00h - 06h - 16Fh) & FFh = 29h:
```
sender   -> 3E                                   ">"
receiver -> 3D                                   "="
sender   -> 61 00 06 41 2E 54 58 54 00 29        CREATE "A.TXT"
receiver -> 40                                   "@"
```

How the Windows program first places `LLRIBOOT` on the target: the Windows side puts the DOS machine on `CTTY COM1` and sends the receiver as a file with `COPY COM1`; details are unknown.

## 10. Comparison with LapLink Remote Access 2.11

| layer | LapLink Remote Access 2.11 | LapLink 6 | same? |
|---|---|---|---|
| line | 8N1, 3 wires, no CTS check, BREAK reset, ATZ probe at 1200 | 8N1, RTS/CTS required, DCD, modem dialogue | no |
| speed | hello at the slowest rate, then max(peer, own) | fixed configured rate on both ends | no |
| framing | T byte, R reply, h1, len high/low, hchk, data, 1- or 2-byte checksum | AAh sync, 8/10-byte header with CRC, no per-frame handshake | no |
| checksum | 8-bit / Fletcher-16 / CRC-16 X.25 (complemented, low byte first) | CRC-16 8408h, not complemented, high byte first | no |
| link setup | type-3 hello (30h, 46 bytes) | C0h (13 bytes) / D0h | no |
| reliability | per-message ACK frames | sliding window 8, modulo 32, RR/SREJ, poll keepalive | no |
| session | slots, adverts 8002h, connect 8003h/8004h on `EP01` | connection ids, B0h/91h/D3h, credits 16h, data 27h | no |
| file service | DOS redirector requests 11xxh | none on DOS | |

The closest relative is LapLink Remote Access's LO-SPEED framing, which also has an AAh byte and the 8408h CRC, but its layout, byte order and CRC final step differ.

## 11. Examples

Synthetic frames, computed from the rules above. Serial, COM1 at both ends (port number 0), 115200 baud. The C0 and D0 frames match those sent by the DOS host (**observed**).

```
C0 link request          : AA 00 C0 00 00 0D 41 80 36 10 0D 10 08 0A 02 06 00 C8 00 00 00 00 00
C0 repeat (b3 = 80h)     : AA 00 C0 80 00 0D 4D 6C 36 10 0D 10 08 0A 02 06 00 C8 00 00 00 00 00
D0 link accept           : AA 00 D0 00 00 00 59 C4
RR N(R)=1                : AA 00 80 01 00 00 D6 0E
RR poll N(R)=0           : AA 00 80 80 00 00 80 3E
I N(S)=1, BOM+EOM, session header "credit 3" (06 00 00 16 00 03):
                           AA C0 01 00 00 06 93 46 71 5D 06 00 00 16 00 03
I N(S)=3 N(R)=2, DATA 2->0 with the connection-manager request 03 0A 00 07:
                           AA C0 03 02 00 0A D5 E4 44 2C 06 02 00 27 00 04 03 0A 00 07
```

B0h connect from id 2 to id 0, machine "LINUX", user "GUEST", empty password, access type 4 (I-frame N(S) = 1):
```
AA C0 01 00 00 44 F2 50 06 E9                      header, hcrc, dcrc
06 02 00 B0 00 3E                                  session header: B0h, arg 003Eh
4C 49 4E 55 58 00 .. (21 bytes)                    machine name
47 55 45 53 54 00 .. (21 bytes)                    user name
00 .. (11 bytes)                                   password
04                                                 access type
00 00 00 00 00 00 00 00                            +36h..+3Dh
```

## 12. Implementation notes for a client

1. Open the serial port at the host's configured `Baud=`, 8N1, RTS/CTS flow control, DTR and RTS on (DTR = the host's DCD on a null-modem cable).
2. Play the modem: answer every line containing `AT` with CR LF `OK` CR LF.
3. Send C0 (own port number in byte 12) every 2 s (b3 = 80h on repeats) until D0 arrives; answer the host's C0 with D0 (b1 = its byte 12). The link is up when both are done. If D0 comes but no C0 for about 1.5 s, the host's link is still running: send an RR poll and continue from its N(R); if the remote-control host then stays unlisted, close the dead session with 14h to its id.
4. Run the window: N(S) from 1, modulo 32, at most 8 outstanding; acknowledge with RR; answer RR polls and polled I-frames at once; SREJ for gaps (keep out-of-order frames); resend the oldest unacknowledged frame with the poll bit.
5. Connect: B0h to connection id 0 with the connect data, wait for 91h, send D3h, grant credits. `01` gives the host's name, `03 0A 00 07` the services; service 04h's id is the remote-control host. Close (14h, wait 55h), then B0h to that id the same way.
6. Remote-control messages: [laplink6-remote-control.md](laplink6-remote-control.md).

## 13. Open questions

- HP 200LX suitability (AT RTC on IRQ 8 needed, section 2.2).
- C0 bytes 0 and 3; whether the peer's window and maximum frame are honoured.
- Exact retransmission behaviour beyond poll-RR and SREJ (no frame was ever lost in the observed sessions).
- The host's behaviour on a real modem line and on a real DTR drop.
- Infrared and Wireless specifics; whether IPX really carries the 4-byte header.
- How `LLRIBOOT` is first placed on the target.
- The meaning of connect data +36h and +38h beyond "permission words"; what the Windows remote-control viewer itself sends.
- The login list record and the settings block of `TSI.PWD`.
- The baud rate used without `Baud=`.
- The effect of `TransferMode=Standard`; whether a non-zero `INT2FHandle=` overrides the automatic choice.
