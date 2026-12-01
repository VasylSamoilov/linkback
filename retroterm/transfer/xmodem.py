# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""XMODEM (checksum), XMODEM-CRC, XMODEM-1K, YMODEM batch and YMODEM-G, after Ward Christensen's XMODEM
description and Chuck Forsberg's "XMODEM/YMODEM Protocol Reference".

Blocks: SOH (128 bytes) or STX (1024 bytes), block number, its complement, data, then an 8-bit sum or
a CRC-16 (high byte first). The receiver starts the transfer: NAK asks for the checksum, 'C' for CRC-16,
'G' for YMODEM-G (CRC-16, no ACKs, any error aborts). YMODEM sends block 0 first with
"name NUL size mtime(octal) mode(octal) serial"; an empty block 0 ends the batch.

XMODEM-1K-G ("xmodem-1k-g": Qmodem's "Xmodem-1K/G", Procomm's "1K-XMODEM-G", DOS Navigator's
"Xmodem-g") is the same streaming without the batch: one file, no block 0, the receiver asks 'G',
1K blocks with CRC-16 go out without waiting for ACKs, only the EOT is ACKed, any error aborts.
Forsberg's reference describes 'G' for YMODEM only ("YMODEM-g"); the single-file use is from the
device programs' menus, its wire detail an assumption: the same as
YMODEM-G without block 0. lrzsz has no XMODEM-1K-G: rx never asks 'G', and sx (seen on a pty) takes
'G' as a start but then waits for an ACK per block. Our receiver copes with both kinds of sender:
it asks 'G' crc_tries times, then 'C' with ACKs; when block 2 does not follow block 1 it ACKs and
goes on with ACKs.
"""
import os
import time

from .common import (BS, CAN, Cancelled, ProtocolError, Result, crc16, describe_header, dest_path, file_info,
                     finish_file, name_codecs, open_dest, open_source, parse_header_fields, should_convert)

SOH, STX, EOT, ACK, NAK, SUB = 0x01, 0x02, 0x04, 0x06, 0x15, 0x1a
CRC_C, G = 0x43, 0x47
START_NAMES = {NAK: "NAK (checksum)", CRC_C: "'C' (CRC-16)", G: "'G' (streaming)"}

CANCEL_SEQ = bytes([CAN] * 8 + [BS] * 8)
G_NAMES = {"ymodem-g": "YMODEM-G", "xmodem-1k-g": "XMODEM-1K-G"}


class _Opts:
    def __init__(self, options):
        o = options
        self.retries = int(o.get("retries", 10))
        self.timeout = float(o.get("timeout", 10.0))          # wait for a block / an ACK
        self.char_timeout = float(o.get("char_timeout", 1.0))  # between bytes of a block
        self.start_timeout = float(o.get("start_timeout", 60.0))  # sender: wait for the receiver's NAK/C/G
        self.start_interval = float(o.get("start_interval", 3.0))  # receiver: repeat C/NAK/G
        self.crc_tries = int(o.get("crc_tries", 4))              # receiver: 'C' before falling back to NAK
        self.exists = o.get("exists", "rename")
        self.strip_padding = bool(o.get("strip_padding", False))
        self.filename = o.get("filename", "xmodem.bin")
        self.size = o.get("size")


def _remote_cancel(port, first, timeout=1.0, prog=None):
    """After one CAN: a second CAN means the remote cancelled (a lone CAN is line noise)."""
    if first != CAN:
        return False
    c = port.getc(timeout)
    if c == CAN:
        # swallow the rest of the remote's cancel sequence (more CANs, then BSs)
        cans, bss = 2, 0
        while port.peekc(0.2, chunk=1) in (CAN, BS):
            if port.getc(0) == CAN:
                cans += 1
            else:
                bss += 1
        if prog is not None:
            prog.quirk(cancel_quirk(cans, bss))
        return True
    if c >= 0:
        port.unread(bytes([c]))
    return False


def cancel_quirk(cans, bss):
    name = "cancel %dxCAN+%dxBS seen" % (cans, bss)
    if cans == 5 and bss == 5:
        name = "Datacomm " + name
    return name


def _cancel(port):
    try:
        port.ch.write(CANCEL_SEQ)
    except Exception:
        pass


def _block(seq, data, size, crc, pad=SUB):
    data = bytes(data) + bytes([pad]) * (size - len(data))
    head = bytes([SOH if size == 128 else STX, seq & 0xff, 0xff - (seq & 0xff)])
    if crc:
        c = crc16(data)
        return head + data + bytes([c >> 8, c & 0xff])
    return head + data + bytes([sum(data) & 0xff])


# ------------------------------------------------------------------------------------------------- send

class Sender:
    def __init__(self, port, protocol, progress, options):
        self.port = port
        self.protocol = protocol
        self.prog = progress
        self.o = _Opts(options)
        self.options = options
        self.batch = protocol in ("ymodem", "ymodem-g")
        self.crc = False
        self.gmode = False
        self.decode, self.encode = name_codecs(options)

    def wait_start(self):
        """The receiver's NAK (checksum), 'C' (CRC-16) or 'G' (YMODEM-G)."""
        end = time.monotonic() + self.o.start_timeout
        while time.monotonic() < end:
            c = self.port.getc(min(1.0, max(0.0, end - time.monotonic())))
            # A receiver that waited long has queued many requests, and may have fallen back from
            # 'C' to NAK meanwhile: the last one queued is what it wants now.
            self.port.poll()
            queued = [c]
            while c in (NAK, CRC_C, G) and self.port.available() and self.port.buf[0] in (NAK, CRC_C, G):
                c = self.port.getc(0)
                queued.append(c)
            if CRC_C in queued and c == NAK:
                self.prog.quirk("receiver fell back from 'C' to NAK while waiting: checksum")
            if c in (NAK, CRC_C) or (c == G and (self.batch or self.protocol == "xmodem-1k-g")):
                self.crc, self.gmode = c != NAK, c == G
                self._started(c)
                return
            if _remote_cancel(self.port, c, prog=self.prog):
                raise Cancelled("cancelled by the receiver")
        raise ProtocolError("receiver did not start")

    def _started(self, c):
        if self.prog.negotiated.get("start") == START_NAMES[c]:
            return
        one_k = self.protocol in ("xmodem-1k", "xmodem-1k-g") and self.crc or self.batch
        self.prog.set_negotiated(start=START_NAMES[c], check="CRC-16" if self.crc else "8-bit checksum",
                                 block_size="1024 (128 for short ends)" if one_k else "128",
                                 streaming=self.gmode,
                                 detection="CRC-16" if self.crc else "8-bit checksum",
                                 recovery="none: any error aborts (%s)" % G_NAMES.get(self.protocol, "YMODEM-G")
                                 if self.gmode else "retransmission of the block on NAK")
        if self.protocol == "xmodem-1k-g" and c != G:
            self.prog.quirk("receiver asked %s instead of 'G': XMODEM%s with ACKs"
                            % (START_NAMES[c].split(" ")[0], "-1K" if self.crc else ""))
        elif self.protocol in ("xmodem-1k", "xmodem-1k-g") and not self.crc:
            self.prog.quirk("receiver asked NAK (checksum) -> 128-byte blocks")
        elif self.protocol == "xmodem-crc" and c == CRC_C:
            self.prog.quirk("receiver asked 'C' -> 128-byte blocks (Windows Terminal compatible)")
        elif self.protocol == "ymodem-g" and c == CRC_C:
            self.prog.quirk("receiver asked 'C' instead of 'G': YMODEM with ACKs")

    def send_block(self, seq, data, size, pad=SUB, wait_ack=True):
        blk = _block(seq, data, size, self.crc, pad)
        for _ in range(self.o.retries):
            self.port.write(blk)
            if not wait_ack:
                c = self._poll_cancel()
                return
            end = time.monotonic() + self.o.timeout
            while True:
                c = self.port.getc(max(0.0, end - time.monotonic()))
                if c == ACK:
                    return
                if c == NAK or c < 0:
                    self.prog.error("NAK" if c == NAK else "timeout", "naks" if c == NAK else "timeouts",
                                    resent=size)
                    break
                if _remote_cancel(self.port, c, prog=self.prog):
                    raise Cancelled("cancelled by the receiver")
                # anything else (a stray 'C', noise) is ignored
        raise ProtocolError("too many retries on block %d" % seq)

    def _poll_cancel(self):
        """YMODEM-G: no ACKs, but the receiver may cancel at any time."""
        if self.port.poll():
            while self.port.available():
                c = self.port.getc(0)
                if _remote_cancel(self.port, c, 0.5, prog=self.prog):
                    raise Cancelled("cancelled by the receiver")
        return None

    def send_eot(self):
        for _ in range(self.o.retries):
            self.port.write(bytes([EOT]))
            end = time.monotonic() + self.o.timeout
            while True:
                c = self.port.getc(max(0.0, end - time.monotonic()))
                if c == ACK:
                    return
                if c == NAK or c < 0:
                    if c == NAK and self.batch:
                        self.prog.quirk("receiver NAKs the first EOT (YMODEM)")
                    break     # YMODEM receivers may NAK the first EOT
                if _remote_cancel(self.port, c, prog=self.prog):
                    raise Cancelled("cancelled by the receiver")
        raise ProtocolError("EOT not acknowledged")

    def block_size(self, remaining):
        if self.protocol in ("xmodem-1k", "xmodem-1k-g") and self.crc or self.batch:
            return 1024 if remaining > 896 else 128
        return 128   # XMODEM / XMODEM-CRC: 128-byte blocks only (and always with a checksum receiver)

    def send_data(self, f, size):
        seq = 1
        sent = 0
        while True:
            want = self.block_size(size - sent if size is not None else 1024)
            data = f.read(want)
            if not data:
                break
            if len(data) <= 128:
                want = 128
            self.send_block(seq, data, want, wait_ack=not self.gmode)
            sent += len(data)
            seq += 1
            self.prog.advance(sent)
        self.send_eot()
        return sent

    def header(self, path, files_left, bytes_left, size=None):
        fsize, mtime, mode = file_info(path)
        size = fsize if size is None else size
        name = self.encode(os.path.basename(path))
        info = b"%d %o %o 0 %d %d" % (size, mtime, 0o100000 | (mode & 0o777), files_left, bytes_left)
        data = name + b"\0" + info + b"\0"
        return data, (128 if len(data) <= 128 else 1024)

    def wait_after_header(self):
        """After block 0: ACK then 'C' (YMODEM); 'G' (YMODEM-G, some receivers ACK first)."""
        self.wait_start()

    def run(self, paths):
        results = []
        if not self.batch:
            path = paths[0]
            name = os.path.basename(path)
            f, size, text = open_source(path, self.options)
            self.prog.batch(1, size)
            self.prog.new_file(name, size)
            self.prog.emit("wait")
            self.wait_start()
            with f:
                n = self.send_data(f, size)
            self.prog.file_done()
            results.append(Result(name, path, n, True, size=size, text=text))
            for p in paths[1:]:
                results.append(Result(os.path.basename(p), p, 0, False, "XMODEM sends one file"))
            return results
        sources = [open_source(p, self.options) for p in paths]
        try:
            return self.run_batch(paths, sources, results)
        finally:
            for f, _, _ in sources:
                f.close()

    def run_batch(self, paths, sources, results):
        total_left = sum(s[1] for s in sources)
        self.prog.batch(len(paths), total_left)
        self.prog.emit("wait")
        self.wait_start()
        for i, path in enumerate(paths):
            name = os.path.basename(path)
            f, size, text = sources[i]
            _, mtime, _ = file_info(path)
            self.prog.new_file(name, size)
            if i:
                self.wait_start()
            data, bsize = self.header(path, len(paths) - i, total_left, size)
            total_left -= size
            if self.gmode:
                self.port.write(_block(0, data, bsize, True, 0))
            else:
                self.send_block(0, data, bsize, pad=0)
            self.wait_after_header()
            with f:
                n = self.send_data(f, size)
            self.prog.file_done()
            results.append(Result(name, path, n, True, size=size, mtime=mtime, text=text))
        # end of batch: an empty block 0
        try:
            self.end_batch()
        except ProtocolError:
            if not self.port.eof:
                raise           # the files are through; a receiver that exited at once is fine
        return results

    def end_batch(self):
        self.wait_start()
        # The files are all through; the receiver may exit without its ACK reaching us (lrzsz rb on a
        # pty), so a few short tries only.
        blk = _block(0, b"", 128, True, 0)
        for _ in range(3):
            self.port.write(blk)
            c = self.port.getc(min(self.o.timeout, 3.0))
            while c == CRC_C or c == G:
                c = self.port.getc(min(self.o.timeout, 3.0))
            if c == ACK or (c < 0 and self.gmode):
                break
            if _remote_cancel(self.port, c, prog=self.prog):
                break


# ---------------------------------------------------------------------------------------------- receive

class Receiver:
    def __init__(self, port, dest_dir, protocol, progress, options):
        self.port = port
        self.dest = dest_dir
        self.protocol = protocol
        self.prog = progress
        self.o = _Opts(options)
        self.batch = protocol in ("ymodem", "ymodem-g")
        self.gmode = protocol in ("ymodem-g", "xmodem-1k-g")
        self.crc = protocol != "xmodem"
        self.decode, _ = name_codecs(options)
        self.options = options
        self.sizes = set()

    def start_char(self):
        return G if self.gmode else (CRC_C if self.crc else NAK)

    def read_block(self, timeout):
        """-> ("data", seq, bytes) | ("eot",) | ("bad", why) | ("timeout",). Cancels raise."""
        end = time.monotonic() + timeout
        while True:
            c = self.port.getc(max(0.0, end - time.monotonic()))
            if c < 0:
                return ("timeout",)
            if c == EOT:
                # A real EOT comes alone, the sender then waits; a block whose SOH was lost starts
                # with its number, which may be 4: more bytes right after it mean noise.
                if self.port.peekc(min(self.o.char_timeout, 0.5), chunk=1) < 0:
                    return ("eot",)
                return ("bad", "sync")
            if c in (SOH, STX):
                break
            if _remote_cancel(self.port, c, prog=self.prog):
                raise Cancelled("cancelled by the sender")
            # noise before a block header: skip it
            if time.monotonic() > end:
                return ("timeout",)
        size = 128 if c == SOH else 1024
        n = 2 + size + (2 if self.crc else 1)
        rest = self.port.read(n, self.o.char_timeout)
        if rest is None:
            return ("bad", "timeouts")
        seq, cseq, data = rest[0], rest[1], rest[2:2 + size]
        if seq != 0xff - cseq:
            return ("bad", "sync")
        if self.crc:
            if crc16(data) != (rest[-2] << 8 | rest[-1]):
                return ("bad", "crc")
        elif sum(data) & 0xff != rest[-1]:
            return ("bad", "crc")
        if size not in self.sizes and seq != 0:
            self.sizes.add(size)
            self.prog.set_negotiated(block_size=" and ".join(str(s) for s in sorted(self.sizes)))
            if size == 1024 and self.protocol == "xmodem-crc":
                self.prog.quirk("sender sends 1K blocks to an XMODEM-CRC receiver (taken)")
        return ("data", seq, data)

    WHY = {"sync": "bad block number", "timeouts": "short block", "crc": "CRC/checksum error",
           "timeout": "timeout"}

    def nak(self, r):
        why = r[1] if len(r) > 1 else ("timeouts" if r[0] == "timeout" else "other")
        what = self.WHY.get(why, why)
        self.prog.error(what, why)
        if self.gmode:
            raise ProtocolError("%s error (%s): transfer aborted" % (G_NAMES.get(self.protocol, "YMODEM-G"), what))
        self.port.purge(self.o.char_timeout)
        self.port.write(bytes([NAK]))
        self.prog.stats["naks"] += 1

    def first_block(self):
        """Send the start character until the first block (XMODEM block 1, YMODEM block 0) comes."""
        tries = 0
        end = time.monotonic() + max(self.o.start_timeout, self.o.timeout)
        while time.monotonic() < end:
            if self.protocol == "xmodem-1k-g" and self.gmode and tries >= self.o.crc_tries:
                self.gmode = False   # the sender does not stream: XMODEM-1K with ACKs (an assumption)
                self.prog.quirk("sender ignored 'G': fell back to 'C' (with ACKs)")
                tries = 0
            if self.protocol in ("xmodem-crc", "xmodem-1k", "xmodem-1k-g") and self.crc and not self.gmode \
                    and tries >= self.o.crc_tries:
                self.crc = False   # the sender does not answer 'C': fall back to the checksum
                self.prog.quirk("sender ignored 'C': fell back to NAK (checksum)")
            self.port.write(bytes([self.start_char()]))
            tries += 1
            r = self.read_block(self.o.start_interval)
            if r[0] != "timeout":
                c = self.start_char()
                self.prog.set_negotiated(start=START_NAMES[c], check="CRC-16" if self.crc else "8-bit checksum",
                                         streaming=self.gmode, detection="CRC-16" if self.crc else "8-bit checksum",
                                         recovery="none: any error aborts (%s)"
                                         % G_NAMES.get(self.protocol, "YMODEM-G") if self.gmode
                                         else "retransmission of the block on NAK")
                return r
        raise ProtocolError("sender did not start")

    def receive_data(self, f, first, size):
        """Blocks 1.. into f until EOT; `first` is the already-read first block (or None)."""
        expect = 1
        got = 0
        errors = 0
        held = None    # the last block is held back so the padding can be stripped
        r = first
        while True:
            if r is None:
                r = self.read_block(self.o.timeout)
            kind = r[0]
            if kind == "data":
                seq, data = r[1], r[2]
                if seq == expect & 0xff:
                    if held is not None:
                        f.write(held)
                    if size is not None:
                        data = data[:max(0, size - got)]
                    held = data
                    got += len(data)
                    expect += 1
                    errors = 0
                    if not self.gmode:
                        self.port.write(bytes([ACK]))
                    self.prog.advance(got)
                elif seq == (expect - 1) & 0xff:
                    if not self.gmode:
                        self.port.write(bytes([ACK]))   # a repeat of the last block: our ACK was lost
                else:
                    raise ProtocolError("block sequence lost (got %d, expected %d)" % (seq, expect & 0xff))
            elif kind == "eot":
                self.port.write(bytes([ACK]))
                break
            elif kind == "timeout" and self.gmode and self.protocol == "xmodem-1k-g" and expect == 2:
                # the sender took 'G' as a start but waits for an ACK per block (lrzsz sx does that,
                # seen on a pty): ACK block 1 and go on as XMODEM-1K
                self.gmode = False
                self.prog.quirk("sender waits for ACKs after 'G': XMODEM-1K with ACKs")
                self.prog.set_negotiated(streaming=False, recovery="retransmission of the block on NAK")
                self.port.write(bytes([ACK]))
            else:
                errors += 1
                if errors > self.o.retries:
                    raise ProtocolError("too many errors")
                self.nak(r)
            r = None
        if held is not None:
            if self.o.strip_padding and size is None:
                stripped = held.rstrip(bytes([SUB]))
                got -= len(held) - len(stripped)
                held = stripped
            f.write(held)
        return got

    def run(self):
        if not self.batch:
            return self.run_xmodem()
        return self.run_ymodem()

    def run_xmodem(self):
        path = dest_path(self.dest, self.o.filename, self.o.exists, "xmodem.bin")
        if path is None:
            return [Result(self.o.filename, "", 0, False, "file exists")]
        name = os.path.basename(path)
        self.prog.new_file(name, self.o.size)
        self.prog.emit("wait")
        r = self.first_block()
        ok = False
        n = 0
        text = should_convert(self.options, False)
        try:
            with open_dest(path, "wb", text, self.options) as f:
                n = self.receive_data(f, r, self.o.size)
            ok = True
            if self.o.strip_padding:
                n = os.path.getsize(path)
            self.prog.bytes = n
            res = Result(name, path, n, True, text=text)
            finish_file(res, self.options)
            self.prog.file_done()
            return [res]
        finally:
            if not ok:
                self.partial = Result(name, path, n, False)

    def run_ymodem(self):
        results = self._results
        self.prog.emit("wait")
        r = self.first_block()
        while True:
            # r is the block 0 (or an EOT repeated because our ACK of it was lost)
            while r[0] != "data" or r[1] != 0:
                if r[0] == "eot":
                    self.port.write(bytes([ACK]))
                elif r[0] == "data":
                    pass   # a repeated last data block of the previous file
                elif r[0] == "bad":
                    self.nak(r)
                r = self.read_block(self.o.timeout)
                if r[0] == "timeout":
                    self.port.write(bytes([self.start_char()]))
                    r = self.read_block(self.o.timeout)
                    if r[0] == "timeout":
                        raise ProtocolError("timeout waiting for the next file")
            data = r[2]
            raw_name, _, info = data.partition(b"\0")
            if not raw_name:
                self.port.write(bytes([ACK]))
                return results
            self.port.eof_ok = False
            hdr = parse_header_fields(info)
            size, mtime, mode = hdr.get("size"), hdr.get("mtime"), hdr.get("mode")
            name = self.decode(raw_name)
            path = dest_path(self.dest, name, self.o.exists)
            if not self.gmode:
                self.port.write(bytes([ACK]))
            self.prog.new_file(name, size)
            self.prog.announce(**hdr)
            self.prog.set_peer(header="YMODEM block 0: " + describe_header(hdr))
            if hdr.get("files_left") is not None:
                self.prog.batch(len(results) + hdr["files_left"],
                                self.prog.batch_done + hdr["bytes_left"] if hdr.get("bytes_left") is not None
                                else None)
            if path is None:
                # YMODEM cannot skip a file: take it and throw it away
                path_out, keep = os.devnull, False
            else:
                path_out, keep = path, True
            self.port.write(bytes([self.start_char()]))
            n = 0
            self.cur = Result(name, path or "", 0, False, size=size, mtime=mtime)
            first = None
            while True:
                first = self.read_block(self.o.timeout)
                if first[0] == "data" and first[1] == 0:
                    if not self.gmode:
                        self.port.write(bytes([ACK]))   # block 0 again: our ACK was lost
                        self.port.write(bytes([self.start_char()]))
                    continue
                if first[0] == "timeout":
                    self.port.write(bytes([self.start_char()]))
                    first = self.read_block(self.o.timeout)
                    if first[0] == "timeout":
                        raise ProtocolError("no data after the header block")
                break
            text = should_convert(self.options, False)
            with open_dest(path_out, "wb", text and keep, self.options) as f:
                n = self.receive_data(f, first, size)
            if keep:
                res = Result(name, path, n, True, size=size, mtime=mtime, text=text, announced=dict(hdr))
                finish_file(res, self.options, mtime, mode)
                results.append(res)
            else:
                results.append(Result(name, "", n, False, "file exists (skipped)", size=size, mtime=mtime,
                                      mode=mode, announced=dict(hdr)))
            self.cur = None
            self.prog.file_done(keep)
            # the files so far are complete: a sender that exits now (lrzsz sb, before or after the
            # end-of-batch block) ends the batch, it is no error
            self.port.eof_ok = True
            self.port.write(bytes([self.start_char()]))
            r = self.read_block(min(self.o.timeout, 3.0) if self.gmode else self.o.timeout)
            if r[0] == "timeout" and self.gmode:
                return results
            if r[0] == "timeout":
                self.port.write(bytes([self.start_char()]))
                r = self.read_block(self.o.timeout)
                if r[0] == "timeout":
                    # the files are complete; only the end-of-batch block is missing (from lrzsz sb in
                    # YMODEM-G mode it may not arrive: sb exits right after it): the batch is over
                    return results


def send(port, paths, protocol, prog, options):
    s = Sender(port, protocol, prog, options)
    done = []
    try:
        done = s.run(paths)
        return done
    except Cancelled as e:
        _cancel(port)
        return _failed(paths, done, str(e))
    except ProtocolError as e:
        _cancel(port)
        return _failed(paths, done, str(e))


def _failed(paths, done, error):
    out = list(done)
    for p in paths[len(done):]:
        out.append(Result(os.path.basename(p), p, 0, False, error))
        error = "not sent"
    return out


def receive(port, dest_dir, protocol, prog, options):
    r = Receiver(port, dest_dir, protocol, prog, options)
    r.cur = None
    r.partial = None
    r._results = []
    results = []
    try:
        results = r.run()
        return results
    except (Cancelled, ProtocolError) as e:
        _cancel(port)
        out = getattr(r, "_results", [])
        cur = r.cur or r.partial
        if cur is not None:
            cur.ok = False
            cur.error = str(e)
            if cur.path and os.path.exists(cur.path):
                cur.bytes = os.path.getsize(cur.path)
            return out + [cur]
        return out + [Result("", "", 0, False, str(e))]
