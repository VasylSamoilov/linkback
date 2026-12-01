# LapLink Remote Access 2.11: parallel port (4-BIT and 8-BIT modes)

This document describes the parallel-port transport of LapLink Remote Access 2.11 (LLRA): the 4-BIT and 8-BIT transfer modes on LPT1..LPT3. Everything above the byte level (frames, hello, checksums, session, file protocol) is the same as on the serial link and is described in [laplink-ra.md](laplink-ra.md).

Certainty markers as in [laplink-ra.md](laplink-ra.md). Nothing in this document has been observed on a real cable yet; it describes the behaviour of the original software.

Register names: "D0..D7" are data-register bits (base+0), "S3..S7" status-register bits (base+1) as read, "C0..C5" control-register bits (base+2). "bit7" is status bit 7 as read (the inverted BUSY line).

## 1. Overview

**Same as serial:**
- T byte, then R byte from the receiver (same R formula), then the block `h1, len_hi, len_lo, hchk, data[len], trailer[n]` with hchk = (FFh - h1 - len_hi - len_lo) & FFh.
- Same checksums, checksum negotiation, collision and retry rules, hello frame and session layer.
- **Never send len = 0.**

**Different:**
- The byte transport: nibbles over data lines to the peer's status lines (section 3).
- The data part of a block travels in **words**: ceil(len / 2) x 2 bytes are sent. For an odd len the last byte is a pad byte, which the receiver drops. The checksum covers only the len data bytes.
- No baud rate, no speed hunting, no BREAK. A "link pulse" burst takes the place of BREAK (section 5).
- Link timer values (in 55 ms ticks): R wait base 3, slow retry 36, back-off unit 3 (serial: 4, 36, 2).
- Maximum frame payload **1000h** by default (serial palmtop: 800h). `PacketSize=` overrides it.
- **Hellos always travel in 4-BIT**, whatever was negotiated before: a link reset returns both the byte transport and the checksum (8-bit sum) to their initial state.

| mode | index | mode mask bit | lines |
|---|---|---|---|
| 4-BIT | 0 | 01h | 5 data lines to 5 status lines, each direction |
| 8-BIT | 1 | 02h | 4-BIT lines plus 4 control lines, straight through |

## 2. Cable

The receiver takes a nibble as `(status << 1) & F0h`, i.e. status bits S3..S6 are nibble bits 0..3. S7 is the strobe/ack line and relies on its hardware inversion. The sender puts the nibble on D0..D3 and the strobe on D4.

| from (pin, bit) | to the peer (pin, status bit) | role |
|---|---|---|
| 2 D0 | 15 nERROR, S3 | nibble bit 0 |
| 3 D1 | 13 SELECT, S4 | nibble bit 1 |
| 4 D2 | 12 PAPER OUT, S5 | nibble bit 2 |
| 5 D3 | 10 nACK, S6 | nibble bit 3; also the "wake" pulses (nACK is the port's interrupt line) |
| 6 D4 | 11 BUSY, S7 (read inverted) | strobe / ack: **D4 = 0 <=> the peer reads bit7 = 1** |
| 18..25 GND | 18..25 GND | ground |

This is the classic LapLink / Interlnk parallel cable, symmetrical in both directions. D5..D7 carry junk and are not used.

**8-BIT adds four control lines, straight through:** pin 1 to 1 (C0 nSTROBE), 14 to 14 (C1 nAUTOFD), 16 to 16 (C2 nINIT), 17 to 17 (C3 nSELECT IN). The sender writes the byte's low nibble to C0..C3; the receiver releases its own control lines (control = 04h, all pins high) and reads C0..C3 back without remapping. The hardware inversions of bits 0, 1 and 3 cancel out at the two ends. The control outputs must be open collector, so that the receiver's released pins follow the sender's. Which commercial cables wire these lines is unknown.

**Port detection.** The base address is taken from the BIOS printer port table (or `Address=`). A port is used only if its data latch reads back and it does not answer like a printer: with nSELECT IN asserted the status & F0h is D0h (online, not busy), and with nINIT asserted it is 40h. A LapLink peer at idle (data F0h or FFh) shows 00h or 70h, so it passes.

**While LLRA owns the port** it clears the BIOS printer-port entry, so DOS and the BIOS cannot print to it. It restores the entry, the data and the control register on close.

## 3. Byte primitives (4-BIT; also used for T and R in 8-BIT)

Idle: data = F0h or FFh (D4 = 1), so the peer reads bit7 = 0.

### 3.1 Send one byte b (used for T)

1. If bit7 = 1 (the peer's D4 is low) fail at once.
2. Set C1. Send 4 **wake pulses**: data FCh four times, then F4h four times (D3 toggles, D4 stays 1).
3. Data = b \| F0h, then (b \| F0h) & EFh: the low nibble with **D4 = 0**.
4. Wait until bit7 = 1 **and** the peer's nibble = 1111 (S6..S3 all 1), up to 8000h status reads.
5. Data = (b >> 4) & EFh, then \| F0h: the high nibble with **D4 = 1**.
6. Wait until bit7 = 0 **and** the peer's nibble = 1111, up to 8000h reads.
7. Data = FFh, control back to 04h (keeping the upper bits). Result: OK or failed.

The 1111 check tells a real receiver's ack from a peer that started its own T at the same moment: a colliding sender's low nibble is its T channel (0..5).

### 3.2 Receive one byte

1. Data = FFh, set C1.
2. Wait for bit7 = 1 (2000h reads). Read the status again; low nibble = (status << 1) >> 4.
3. **Data = 0Fh** (ack: D4 = 0 with nibble 1111).
4. Wait for bit7 = 0 (2000h reads). Read the status again; high nibble = (status << 1) & F0h.
5. **Data = FFh** (ack: D4 = 1, nibble 1111). Control back to 04h.

**T send failure:** the sender returns to listening and resends T after (R wait base + attempt) ticks, under the serial retry rules. Whether interrupts are disabled during the T send is unknown.

## 4. Block transfer

### 4.1 Pacing

Each block transfer has a pacing value per direction: **FFFFh = handshake every nibble**, 0 = unpaced stream, k = a delay loop of k between nibbles. A type-1 frame always uses FFFFh. With the default settings every block is handshaked per nibble in both directions (section 7).

### 4.2 4-BIT receive (after a T was accepted)

1. Disable the port interrupt; control = 0Bh in the low bits (pins 1, 14, 16, 17 low). Interrupts are off for the whole block.
2. 4 wake pulses.
3. Send R with the byte-send handshake of section 3.1, without the 1111 check (up to 65536 reads per wait).
4. Data = F0h.
5. Each header byte h1, len_hi, len_lo, hchk: wait for bit7 = 1 (8000h reads for h1, **2000h** for the other three); read the low nibble; ack **data = 00h**; wait for bit7 = 0; read the high nibble; ack **data = F0h**.
6. Check hchk. A bad header: wait for one more strobe toggle, then fail.
7. Data: ceil(len / 2) - 1 words in the pacing mode, then the last word always handshaked (65536 reads per wait). In handshake mode every nibble is acked 00h / F0h as in the header. Unpaced mode samples on each bit7 edge.
8. Trailer: n bytes, handshaked, 2000h reads per wait.
9. Data = F0h, control restored, interrupts on.
10. The checksum is checked; a mismatch drops the frame.

### 4.3 4-BIT send (after R was received)

1. Interrupts off, control low bits = 0Bh.
2. h1, len_hi, len_lo, then hchk, each byte as: data = lo \| F0h, data = lo & EFh (D4 = 0); wait bit7 = 1; data = hi & EFh, data = hi \| F0h (D4 = 1); wait bit7 = 0. Up to 8000h reads per wait. Only bit7 is checked.
3. Data words by pacing: in handshake mode each byte goes as data = lo (D4 = 0), wait bit7 = 1, data = hi with D4 = 1 (D5..D7 junk), wait bit7 = 0, with 65536 reads per word. With pacing 0 or k the same writes go out without waiting.
4. Trailer bytes like the header bytes.
5. Data = F0h, control restored, interrupts on.

**Nibble rule for both directions:** the low nibble travels while D4 = 0, the high nibble while D4 = 1. Inside a block the receiver acks with its own D4 mirroring the sender's: **00h after a low nibble, F0h after a high nibble**. Inside the T/R byte exchange the acks are **0Fh / FFh**.

### 4.4 8-BIT

One handshake per byte. The low nibble goes on C0..C3, the high nibble on D0..D3, and **D4 toggles once per byte**; the first byte of each run has D4 = 0.
- **Send:** control = b & 0Fh, data = (b >> 4) with D4 toggled; wait until bit7 = the inverse of our D4 (2000h reads). After the header, if D4 ended at 0, data = F0h and wait for bit7 = 0 to resynchronise. Then the data in the pacing mode, then the trailer.
- **Receive:** wake pulses, then R with the 4-BIT byte handshake (8000h reads); then data = F0h and control = 04h (releasing C0..C3); each byte = ((status << 1) & F0h) \| (control & 0Fh); ack = data with D4 = the sender's D4.

### 4.5 8-BIT cable probe

The hello is always sent with a probe in front of it. The sender releases its control lines (control = 04h) and reads C0..C3 back. At that moment the peer is in its 4-BIT block receive, which holds control = 0Bh (all four pins low), so the readback is **0Bh** only if the four control lines are wired and the port reads the pin levels. Otherwise the hello's +1C is set to 0 (and its type-3 trailer adjusted to stay valid), so the peer sees "no 8-BIT".

## 5. Wake pulses and link pulse burst

- **Wake pulses** (4 x FCh, 4 x F4h before a T or an R) toggle D3, the peer's nACK line. They would interrupt a peer that runs the port interrupt-driven. A polled peer does not see them, because D4 stays 1.
- **Link pulse burst** at open and close, instead of BREAK: control = 04h, then data `FB F3 FB FF F7 FF FB F3 FB F3 FB`, then control restored. D4 stays 1, D3 and D2 toggle. A polled peer can ignore it. Any further purpose is unknown.

## 6. Polling and timing

- LLRA runs the parallel link **polled**: the configuration forces IRQ 0 for LPT ports. An interrupt-driven path exists but is not used with the shipped configuration.
- A timer routine checks status bit 7 on every tick and starts the byte receive on any change. The tick period is 6.9 ms (timer reprogrammed x8) or 55 ms, depending on the machine; other timer paths exist with unknown rates. **A strobe may wait up to 55 ms before the DOS side sees it.**
- The edge back to bit7 = 0 also triggers the routine; that receive times out and is ignored.
- Once inside a byte or block routine the DOS side polls the port in a tight loop with interrupts off.

## 7. Hello fields and negotiation

Parallel hello (the fields +00..+1A as in [laplink-ra.md](laplink-ra.md) section 4.5):

| offset | value | meaning |
|---|---|---|
| 0C | 1000h | maximum frame payload |
| 16 | 1 | mode index; not read by the peer |
| 18 | 2 | number of parallel modes; not read by the peer |
| 1A | 3 | mode mask: bit 0 4-BIT, bit 1 8-BIT. `TransferMode=Standard` gives 1 |
| 1C | 0 / 1 | 1 if the mask has the 8-BIT bit; cleared by the cable probe (section 4.5) |
| 1E | 46h | calibration word count; not read by the peer |
| 20 | 1 / 0 | 1 = "no unpaced transfers" (the default) |
| 22 | time or FFFFh | own 4-BIT receive-loop time; FFFFh when +20 = 1 or after fast-mode errors |
| 24 | time or FFFFh | own 8-BIT receive-loop time; same rule |

**Negotiation** (skipped if the peer's +04 != 0):
- **Mode:** if both +1C != 0, the mode index is the highest set bit of (peer +1A AND own +1A); else **4-BIT**. So 8-BIT is used only when both ends allow it and both cable probes passed. As on serial, both +1C != 0 with a zero AND gives an invalid index: never send +1C != 0 with a mask that lacks bit 0.
- **Receive pacing:** unpaced (0) only if the own +22/+24 is not FFFFh and the peer's +20 = 0; else FFFFh.
- **Send pacing:** FFFFh if the peer's +22/+24 is FFFFh or the own +20 != 0; otherwise a delay count computed from the calibration timings.
- **With the defaults (+20 = 1, +22 = +24 = FFFFh) every block is handshaked per nibble, both ways.**
- **Checksum:** as on serial.
- **Calibration:** at open, LLRA times its own 4-BIT and 8-BIT send and receive loops against its port (46h words each). **D4 is held 0 during the whole calibration**, with changing nibbles, and the 8-BIT tests also drive C0..C3. A peer may read one garbage byte from this; the T-byte checks reject it (type > 3 or channel >= 6; before connect only type 3 passes). The timer units of the calibration are unknown.
- **Speed control bytes:** a T byte 3Fh (type 3, channel F) makes the receiver's send pacing slower by (pacing / 16 + 1); 3Eh makes it faster. They act only when that pacing is not FFFFh; the T is otherwise rejected (no R). LLRA sends 3Fh only after 8-BIT errors in fast mode; no sender of 3Eh is known.

## 8. TSI.INI keys for [LPT1]..[LPT3]

| key | effect on an LPT port |
|---|---|
| `Enabled.Redir=Yes` (with `[Redirector] Enabled=Yes`) | port enabled |
| `Autoconnect.Redir=` | as for COM ports |
| `Type=Parallel` | port class parallel |
| `TransferMode=Standard` | mask 1, **4-BIT only**; any other value keeps mask 3 |
| `Address=hhh` | **hexadecimal** base address, instead of the BIOS table |
| `PacketSize=hhh` | **hexadecimal** maximum frame payload |
| `IRQ=n` | parsed, but forced to 0 for LPT ports |
| `Baud=`, `IRDelay=` | no effect on LPT ports |

The command line switches `/5`..`/7` select LPT1..LPT3.

## 9. Error recovery

- Byte level: timeout, or header/checksum error. The frame is dropped without a NAK; recovery is the session ACK, as on serial.
- 4-BIT: no further error handling.
- 8-BIT in fast mode: up to 10 errors each send a 3Fh "slow down" byte; above 10 the side stops offering fast mode and resets the link.
- 8-BIT in handshake mode: after 3 checksum errors the side drops to 4-BIT, **clears its 8-BIT mask bit for good**, and resets the link (new hello, 100 retries).
- A hello T while connected resets to 4-BIT and receives it; the peer-restart rules of the serial link apply.

## 10. Implementation notes (Linux, ppdev)

Implement **4-BIT only**. Send hello +1A = 1 and +1C = 0, which forces 4-BIT on both ends, and +20 = 1, +22 = +24 = FFFFh, which forces handshake pacing both ways.

- **Setup:** open `/dev/parportN`; PPEXCL, then PPCLAIM; PPSETMODE IEEE1284_MODE_COMPAT; PPDATADIR 0 (outputs on, never reverse); PPWCONTROL 04h; PPWDATA FFh (idle, D4 = 1). Do this **before** the DOS side starts, or its T sends fail at once.
- **Waiting for activity:** busy-poll PPRSTATUS for bit7 = 1, with at most about 1 ms between polls (the DOS sender gives up after 8000h of its own reads). Read the status again after an edge before taking a nibble. Nibble = (status >> 3) & 0Fh.
- **Receive a T:** read lo; PPWDATA 0Fh; wait bit7 = 0; read hi; PPWDATA FFh. Validate T as on serial.
- **Answer with R and receive the block:** send R as PPWDATA R \| F0h, then R & EFh, wait bit7 = 1; PPWDATA (R >> 4) & EFh, then \| F0h, wait bit7 = 0. Then PPWDATA F0h. Then for each byte: wait bit7 = 1, read lo, PPWDATA 00h; wait bit7 = 0, read hi, PPWDATA F0h. Read h1, len_hi, len_lo, hchk (check it), ceil(len / 2) x 2 data bytes (drop the pad), n trailer bytes.
- **Send a frame:** require bit7 = 0. Send T with the byte rule and require the ack nibble 1111 on both halves (else abort and back off). The wake pulses are optional for a polled peer. Receive R: wait bit7 = 1, read lo, PPWDATA 0Fh; wait bit7 = 0, read hi, PPWDATA FFh. Then send h1, len_hi, len_lo, hchk, the data padded to an even length, and the trailer; each byte: PPWDATA lo \| F0h, lo & EFh, wait bit7 = 1; PPWDATA hi & EFh, hi \| F0h, wait bit7 = 0. Then PPWDATA F0h, and back to idle FFh.
- **Waits:** a strobe that the Linux side starts (T; R as the receiver; h1 after R) must be held for **>= 150 ms** before giving up, because the DOS side may see it only at its next timer poll. Inside a byte or block the DOS side answers within microseconds; 100 ms per nibble is ample.
- **Role-switch dwell:** after the final ack of a received byte (data FFh after a T or R, data F0h after the last trailer byte), hold that value for **about 100 us or more** before driving the next strobe. The DOS T sender tests "bit7 = 0 and nibble 1111" in a single sample; a value replaced too fast can be missed and the DOS side fails or loses sync.
- **Never stall in the middle of a DOS block.** The DOS 4-BIT side simply drops the frame and re-arms its poll; stray strobes from a stalled sender are then read as garbage T bytes.
- **DOS-side deadlines** are status-read counts with interrupts off: 2000h for the T/R byte and the len/hchk/trailer nibbles, 8000h for the first header byte and the sender's waits, 65536 per data word. At about 1 us per ISA port read that is roughly 8, 32 and 65 ms (unverified). The Linux side must not be descheduled inside a frame (real-time scheduling, locked memory, a pinned CPU, one tight loop per frame).
- **Maximum payload:** use 1000h if the DOS side keeps its default, else the peer's hello +0C.
- **8-BIT on Linux:** not usable through ppdev, which (unverified) returns a software copy of the control register rather than the pin levels; reading C0..C3 needs direct port access. Many later chipsets also drive the control pins push-pull, so the probe fails anyway.
- **USB parallel adapters:** printer-class adapters expose no parport and no line access, so they cannot be used. Adapters that register a parport do each register access as a USB transfer (about 1 ms), which very probably breaks the DOS deadlines (untested). Use an on-board, PCI/PCIe or ExpressCard port.

## 11. Example

Synthetic, not captured. Sending the byte 30h (a hello T) from the Linux side, as data-register writes and expected peer acks:

```
write F0h|0 = F0h, then F0h & EFh = E0h    low nibble 0, D4 = 0
wait  bit7 = 1 and status nibble 1111      (peer wrote 0Fh)
write (30h >> 4) & EFh = 03h, then 03h|F0h = F3h    high nibble 3, D4 = 1
wait  bit7 = 0 and status nibble 1111      (peer wrote FFh)
write FFh                                  idle
```

The peer reads the low nibble 0 (channel 0) and the high nibble 3 (type 3) and answers R = 83h with the same handshake in the other direction.

## 12. Open questions

- The timer path and tick rate on a given DOS machine, and the real time per status read, i.e. the DOS-side timeouts in milliseconds.
- Whether interrupts are enabled during the DOS T send. If they are, a timer poll could run inside it.
- The calibration timer units, and so the fast-mode delay values (not used with the defaults).
- When the 8-BIT checksum-error counter is reset.
- The wiring of the vendor's own parallel cables, including whether any shipped cable carries the 8-BIT lines.
- Whether the wake pulses and the link pulse burst have any meaning beyond the nACK interrupt.
- The Linux ppdev behaviour of PPRCONTROL (software copy or pin levels).
