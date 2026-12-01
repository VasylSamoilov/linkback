# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""Shared pieces of the file-transfer protocols: the buffered port over the caller's Channel, results,
progress reporting, cancellation, CRCs and safe file names on receive.

Only portable calls are used here (no select/termios/fcntl): the protocols run on Linux, Windows and macOS.
"""
import binascii
import collections
import io
import os
import re
import time
import zlib
from dataclasses import dataclass, field
from typing import Optional

CAN = 0x18
BS = 0x08
SUB = 0x1a


class Cancelled(Exception):
    """The user cancelled (options["cancel"]) or the remote sent its cancel sequence."""


class ProtocolError(Exception):
    """The transfer cannot go on (retries exhausted, remote error, bad framing)."""


@dataclass
class Result:
    name: str              # the name as sent / received (decoded)
    path: str              # local path ("" when nothing was written)
    bytes: int             # bytes of the file transferred in this session
    ok: bool
    error: str = ""
    size: Optional[int] = None    # announced size (YMODEM/ZMODEM/Kermit), when known
    mtime: Optional[float] = None  # announced modification time, when known
    offset: int = 0        # resumed from this offset (ZMODEM crash recovery)
    mode: Optional[int] = None    # announced Unix mode bits (YMODEM block 0, ZFILE, Kermit ',' attribute)
    text: bool = False     # converted as text (line endings, codepage) on our side
    local_size: Optional[int] = None   # the local file's size after conversion (text), else None
    announced: dict = field(default_factory=dict)   # everything the sender said about the file
    applied: dict = field(default_factory=dict)     # what we applied: mtime, mode, text conversion


def crc16(data, crc=0):
    """CRC-16/XMODEM (CCITT polynomial 0x1021, initial 0), as XMODEM-CRC, YMODEM and ZMODEM use it."""
    return binascii.crc_hqx(data, crc)


def crc32(data, crc=0):
    """The ZMODEM CRC-32 (the IEEE 802.3 one, as zlib computes it)."""
    return zlib.crc32(data, crc) & 0xffffffff


_REV8 = bytes(int('{:08b}'.format(i)[::-1], 2) for i in range(256))


def crc16_kermit(data):
    """Kermit block check type 3: CRC-CCITT with the bit order reversed (polynomial 0x8408, initial 0).
    A reflected CRC with initial 0 equals the plain one over bit-reversed bytes, bit-reversed itself."""
    c = binascii.crc_hqx(bytes(data).translate(_REV8), 0)
    return (_REV8[c & 0xff] << 8) | _REV8[c >> 8]


def get_cancel_check(options):
    """options["cancel"]: a threading.Event (or anything with is_set()) or a callable returning true."""
    c = options.get("cancel")
    if c is None:
        return lambda: False
    if hasattr(c, "is_set"):
        return c.is_set
    if callable(c):
        return c
    raise TypeError("options['cancel'] must be a threading.Event or a callable")


class Port:
    """Buffered reads over the caller's Channel: byte and block reads with timeouts, cancel checks.

    The Channel gives read(n, timeout) -> bytes (b"" on timeout, may be short), write(data), flush_input().
    Reads ask the channel for no more than needed when `exact` reads are used, so that bytes after the
    end of a session stay in the channel for the terminal.
    """
    SLICE = 0.2   # longest single channel wait, so a cancel is seen quickly

    def __init__(self, channel, first_bytes=b"", cancelled=None):
        self.ch = channel
        self.buf = bytearray(first_bytes or b"")
        self.cancelled = cancelled or (lambda: False)
        self.rx_total = 0
        self.tx_total = 0
        self.strip = False        # a 7-bit line: bit 7 of received bytes is parity, dropped
        self.eof = False          # the channel said the line is gone
        self.eof_ok = False       # ... which is fine once the session is over

    def set_strip(self, on=True):
        """Drop bit 7 of everything received from now on (and of what is buffered)."""
        self.strip = on
        if on:
            self.buf[:] = bytes(self.buf).translate(STRIP7)

    def _got(self, d):
        if self.strip:
            d = d.translate(STRIP7)
        self.buf += d
        self.rx_total += len(d)

    def check_cancel(self):
        if self.cancelled():
            raise Cancelled("cancelled")

    def write(self, data):
        self.check_cancel()
        if data:
            try:
                self.ch.write(bytes(data))
            except (OSError, ConnectionError) as e:
                if self.eof_ok:
                    self.eof = True
                    return
                raise ProtocolError("the line closed (%s)" % e)
            self.tx_total += len(data)

    def _pull(self, n, timeout):
        """Read once from the channel (up to n bytes) waiting at most `timeout`. Returns True if data came."""
        end = time.monotonic() + max(0.0, timeout)
        while True:
            self.check_cancel()
            left = end - time.monotonic()
            if self.eof:
                return self._closed()
            try:
                d = self.ch.read(max(1, n), max(0.0, min(self.SLICE, left)))
            except (ConnectionError, EOFError):
                self.eof = True
                return self._closed()
            if d:
                self._got(d)
                return True
            if left <= 0:
                return False

    def _closed(self):
        """The line is gone. After the session's end (eof_ok: sz exits right after ZFIN, before its
        "OO") that is the end of the input; anywhere else the transfer cannot go on."""
        if self.eof_ok:
            return False
        raise ProtocolError("the line closed")

    def available(self):
        return len(self.buf)

    def poll(self, n=4096):
        """Take what the channel has right now without waiting; returns the buffered byte count."""
        if not self.buf and not self.eof:
            self.check_cancel()
            try:
                d = self.ch.read(n, 0)
            except (ConnectionError, EOFError):
                self.eof, d = True, b""
                self._closed()
            if d:
                self._got(d)
        return len(self.buf)

    def getc(self, timeout, chunk=4096):
        """One byte as int, or -1 on timeout."""
        if not self.buf and not self._pull(chunk, timeout):
            return -1
        c = self.buf[0]
        del self.buf[0]
        return c

    def peekc(self, timeout, chunk=4096):
        if not self.buf and not self._pull(chunk, timeout):
            return -1
        return self.buf[0]

    def read(self, n, timeout, chunk=4096):
        """Exactly n bytes, or None if a gap between bytes exceeds `timeout`."""
        while len(self.buf) < n:
            if not self._pull(max(chunk, n - len(self.buf)), timeout):
                return None
        d = bytes(self.buf[:n])
        del self.buf[:n]
        return d

    def take(self, n):
        d = bytes(self.buf[:n])
        del self.buf[:n]
        return d

    def unread(self, data):
        self.buf[0:0] = data

    def purge(self, quiet=0.5, limit=10.0):
        """Discard input until the line is quiet for `quiet` seconds (at most `limit` seconds)."""
        self.buf.clear()
        end = time.monotonic() + limit
        while time.monotonic() < end:
            if not self._pull(4096, quiet):
                break
            self.buf.clear()
        self.buf.clear()
        try:
            self.ch.flush_input()
        except Exception:
            pass


STAT_KEYS = ("naks", "crc", "timeouts", "retries", "zrpos", "znak", "resends", "sync", "other")


def bits_per_char(line):
    """Start bit + data bits + parity bit + stop bits of the line (dict as Connection.line_info())."""
    if not line:
        return None
    data = line.get("data_bits") or 8
    par = 0 if (line.get("parity") or "none") == "none" else 1
    return 1 + data + par + float(line.get("stop_bits") or 1)


class Progress:
    """Calls progress(event): a dict. Every event has the keys

        protocol, direction, file, bytes, total, cps, errors, state, kind

    and the session so far: avg_cps (this file's average since its start), eta (this file), elapsed (the
    whole session), file_elapsed, offset, blocks, batch_bytes, batch_total, batch_cps (the batch's average
    over the whole elapsed time, negotiation included), batch_eta (when batch_total is known), files_done,
    files_total, efficiency (the file's avg_cps against the nominal line rate, when the line has a baud rate), stats
    (error counters: naks crc timeouts retries zrpos znak resends sync other, bytes_resent), negotiated
    (the variant in use), peer (what the other side announced), quirks (names of the quirks applied or
    seen), info (what the sender announced about the current file) and line (options["line"]).

    kind: "progress" (counters moved), "file" (a new file), "done", "negotiated", "peer", "quirk",
    "info", "error" (stats changed; message says what), "refused". state: start wait file transfer
    done skipped (unchanged by negotiated/peer/quirk/info events)."""

    def __init__(self, callback, protocol, direction, interval=0.1, line=None):
        self.cb = callback
        self.base = {"protocol": protocol, "direction": direction}
        self.interval = interval
        self.line = dict(line or {})
        self.file = None
        self.total = None
        self.bytes = 0
        self.errors = 0
        self.t0 = time.monotonic()
        self.start = self.t0
        self.start_bytes = 0
        self.last = 0.0
        self.state = "start"
        self.stats = dict.fromkeys(STAT_KEYS, 0)
        self.stats["bytes_resent"] = 0
        self.blocks = 0
        self.negotiated = {}
        self.peer = {}
        self.quirks = []
        self.info = {}
        self.files_done = 0
        self.files_total = None
        self.batch_total = None
        self.batch_done = 0        # bytes of the earlier files
        self.samples = collections.deque()

    def batch(self, files=None, total=None):
        """The batch size, when the sender knows it (ours) or announced it (YMODEM/ZMODEM header)."""
        if files is not None:
            self.files_total = files
        if total is not None:
            self.batch_total = total

    def new_file(self, name, total=None, offset=0):
        if self.file is not None and name != self.file:
            self.batch_done += max(0, self.bytes - self.start_bytes)
            self.info = {}
        self.file = name
        self.total = total
        self.bytes = offset
        self.start_bytes = offset
        self.start = time.monotonic()
        self.samples.clear()
        self.emit("file", force=True, kind="file")

    def file_done(self, ok=True):
        self.files_done += 1
        self.emit("done" if ok else "skipped", force=True, kind="done")

    def snapshot(self):
        now = time.monotonic()
        dt = now - self.start
        moved = self.bytes - self.start_bytes
        avg = int(moved / dt) if dt > 0 else 0
        self.samples.append((now, self.bytes))
        while len(self.samples) > 2 and now - self.samples[0][0] > 3.0:
            self.samples.popleft()
        t, b = self.samples[0]
        cur = int((self.bytes - b) / (now - t)) if now - t > 0.3 else avg
        eta = None
        if self.total is not None and avg > 0:
            eta = max(0.0, (self.total - self.bytes) / avg)
        # the batch: every file's bytes over the whole time since the start (negotiation included)
        elapsed = now - self.t0
        bbytes = self.batch_done + max(0, moved)
        bcps = int(bbytes / elapsed) if elapsed > 0 else 0
        beta = None
        if self.batch_total and bcps > 0:
            beta = max(0.0, (self.batch_total - bbytes) / bcps)
        eff = None
        bpc = bits_per_char(self.line)
        if self.line.get("baud") and bpc:
            eff = avg * bpc / float(self.line["baud"])
        return dict(self.base, file=self.file, bytes=self.bytes, total=self.total, cps=cur, avg_cps=avg,
                    errors=self.errors, state=self.state, eta=eta, elapsed=elapsed,
                    file_elapsed=dt, offset=self.start_bytes, blocks=self.blocks, batch_cps=bcps, batch_eta=beta,
                    batch_bytes=bbytes, batch_total=self.batch_total,
                    files_done=self.files_done, files_total=self.files_total, efficiency=eff,
                    stats=dict(self.stats), negotiated=dict(self.negotiated), peer=dict(self.peer),
                    quirks=list(self.quirks), info=dict(self.info), line=dict(self.line))

    def emit(self, state=None, force=False, kind="progress", **extra):
        if state:
            changed = state != self.state
            self.state = state
            force = force or changed
        if self.cb is None:
            return
        now = time.monotonic()
        if not force and now - self.last < self.interval:
            return
        self.last = now
        ev = self.snapshot()
        ev["kind"] = kind
        ev.update(extra)
        try:
            self.cb(ev)
        except Exception:
            pass

    def advance(self, nbytes, blocks=1):
        self.bytes = nbytes
        self.blocks += blocks
        self.emit("transfer")

    def error(self, what, kind="other", resent=0):
        """A line error: what = the message, kind = one of STAT_KEYS, resent = bytes sent again."""
        self.errors += 1
        self.stats[kind if kind in self.stats else "other"] += 1
        if resent:
            self.stats["resends"] += 1
            self.stats["bytes_resent"] += resent
        self.emit(self.state, force=True, kind="error", message=what)

    def set_negotiated(self, **kv):
        """The variant in use: block size, check, window, streaming ... (merged)."""
        self.negotiated.update(kv)
        self.emit(None, force=True, kind="negotiated")

    def set_peer(self, **kv):
        """What the other side announced (ZRINIT flags, Kermit Send-Init ...; merged)."""
        self.peer.update(kv)
        self.emit(None, force=True, kind="peer")

    def quirk(self, name):
        """A named quirk applied or detected (each name reported once)."""
        if name not in self.quirks:
            self.quirks.append(name)
            self.emit(None, force=True, kind="quirk", quirk=name)

    def announce(self, **kv):
        """What the sender said about the current file (size, mtime, mode, type, system ...)."""
        self.info.update({k: v for k, v in kv.items() if v is not None})
        self.emit(None, force=True, kind="info")


# --- parity -------------------------------------------------------------------------------------------

PARITIES = ("none", "even", "odd", "mark", "space")
STRIP7 = bytes(i & 0x7f for i in range(256))


def parity_table(parity):
    """bytes.translate table: a byte's low 7 bits with the parity bit in bit 7."""
    if parity in (None, "none"):
        return None
    out = bytearray(256)
    for i in range(256):
        c = i & 0x7f
        ones = bin(c).count("1")
        bit = {"even": ones & 1, "odd": 1 - (ones & 1), "mark": 1, "space": 0}[parity]
        out[i] = c | (bit << 7)
    return bytes(out)


def add_parity(data, parity):
    t = parity_table(parity)
    return bytes(data) if t is None else bytes(data).translate(t)


class ParityChannel:
    """Parity done in software over an 8-bit link (a pty, a socket, Telnet, DOSBox): every byte written
    gets the parity bit in bit 7, bit 7 of every byte read is dropped (bytes whose parity is wrong are
    counted in parity_errors). Other attributes come from the wrapped channel."""

    def __init__(self, ch, parity):
        if parity not in PARITIES or parity == "none":
            raise ValueError("parity: even, odd, mark or space")
        self.ch, self.parity = ch, parity
        self.table = parity_table(parity)
        self.parity_errors = 0

    def read(self, n, timeout):
        d = self.ch.read(n, timeout)
        if d:
            good = d.translate(STRIP7).translate(self.table)
            if good != d:
                self.parity_errors += sum(1 for a, b in zip(d, good) if a != b)
            d = d.translate(STRIP7)
        return d

    def write(self, data):
        self.ch.write(bytes(data).translate(self.table))

    def flush_input(self):
        self.ch.flush_input()

    def __getattr__(self, name):
        return getattr(self.ch, name)


def seven_bit(options):
    """True when the line drops bit 7 (7 data bits, or parity done in software on an 8-bit link)."""
    if options.get("seven_bit") is not None:
        return bool(options["seven_bit"])
    line = options.get("line") or {}
    if line.get("data_bits") is not None:
        return line["data_bits"] < 8 or bool(line.get("soft_parity"))
    return options.get("parity", "none") not in (None, "none")


def line_parity(options):
    p = options.get("parity")
    if p is None:
        p = (options.get("line") or {}).get("parity", "none")
    return p or "none"


# --- text conversion ----------------------------------------------------------------------------------

def text_mode(options):
    """options["text"]: "binary" (default: byte-exact), "text" (convert), "auto" (receive: convert when
    the sender marks the file as text; send: binary). True / False are "text" / "binary"."""
    t = options.get("text", "binary")
    if t is True:
        return "text"
    if t in (False, None):
        return "binary"
    if t not in ("binary", "text", "auto"):
        raise ValueError("text: binary, text or auto")
    return t


def text_codecs(options):
    """(decode bytes->str, encode str->bytes) of the remote's codepage for file contents:
    options["text_codepage"] is an object with decode() and encode_lossy() (llra.codepage.Codepage), a
    codec name or a (decode, encode) pair; default options["codepage"] as for names; default latin-1."""
    cp = options.get("text_codepage", options.get("codepage"))
    if cp is not None and hasattr(cp, "decode") and hasattr(cp, "encode_lossy"):
        return cp.decode, cp.encode_lossy
    if isinstance(cp, str):
        return (lambda b, cp=cp: bytes(b).decode(cp, "replace")), (lambda s, cp=cp: s.encode(cp, "replace"))
    if isinstance(cp, (tuple, list)) and len(cp) == 2:
        return cp[0], cp[1]
    return latin1_decode, default_encode


def text_to_remote(data, encode):
    """A local text file (UTF-8, any line ending) as the remote keeps it: CR LF lines in its codepage."""
    s = bytes(data).decode("utf-8", "replace")
    s = s.replace("\r\n", "\n").replace("\n", "\r\n")
    return encode(s)


def text_to_local(data, decode):
    """Remote text (its codepage, CR LF lines, maybe ^Z at the end) as UTF-8 with LF lines."""
    d = bytes(data)
    i = d.find(bytes([SUB]))
    if i >= 0 and not d[i:].strip(b"\x1a\r\n"):
        d = d[:i]               # ^Z ends a DOS text file (and pads XMODEM blocks)
    return decode(d).replace("\r\n", "\n").encode("utf-8")


class TextWriter:
    """A file-like writer that converts remote text to local text as it streams (CR LF -> LF, the remote
    codepage -> UTF-8, trailing ^Z dropped). Single-byte codepages only, so chunk boundaries are safe
    except for a CR at the end of a chunk and a run of ^Z, which are held back."""

    def __init__(self, f, decode):
        self.f, self.decode = f, decode
        self.held = b""
        self.wrote = 0

    def write(self, data):
        d = self.held + bytes(data)
        k = j = len(d)
        while j and d[j - 1] in (SUB, 0x0d, 0x0a):
            j -= 1
        if SUB in d[j:]:
            k = j                 # a ^Z run (maybe the end of the file) with the line ends in it
        elif k and d[k - 1] == 0x0d:
            k -= 1                # a CR whose LF may come in the next chunk
        out, self.held = d[:k], d[k:]
        self._out(out)
        return len(data)

    def _out(self, d):
        if d:
            b = self.decode(d).replace("\r\n", "\n").encode("utf-8")
            self.f.write(b)
            self.wrote += len(b)

    def close(self):
        d = self.held
        i = d.find(bytes([SUB]))
        if i >= 0 and not d[i:].strip(b"\x1a\r\n"):
            d = d[:i]
        self._out(d)
        self.held = b""
        self.f.close()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def open_source(path, options, protocol_text=True):
    """The bytes to send for a local file: (file object, size, as_text). In text mode the whole file is
    converted first (CR LF lines in the remote's codepage), so offsets and sizes are the wire's."""
    if protocol_text and text_mode(options) == "text":
        with open(path, "rb") as f:
            data = text_to_remote(f.read(), text_codecs(options)[1])
        return io.BytesIO(data), len(data), True
    return open(path, "rb"), os.path.getsize(path), False


def open_dest(path, mode, convert, options):
    """A received file: the local file, or a TextWriter over it when converting."""
    f = open(path, mode)
    if convert:
        return TextWriter(f, text_codecs(options)[0])
    return f


def should_convert(options, sender_says_text):
    m = text_mode(options)
    return m == "text" or (m == "auto" and bool(sender_says_text))


def parse_header_fields(info):
    """The YMODEM block 0 / ZMODEM ZFILE fields after the name: "size mtime mode serial files_left
    bytes_left" (size, files and bytes left decimal; mtime, mode and serial octal). -> dict of the ones
    present (mtime 0 and mode 0 mean none)."""
    fields = bytes(info).split(b"\0")[0].split()
    out = {}
    spec = (("size", 10), ("mtime", 8), ("mode", 8), ("serial", 8), ("files_left", 10), ("bytes_left", 10))
    for (key, base), val in zip(spec, fields):
        try:
            v = int(val, base)
        except ValueError:
            break
        if key in ("mtime", "mode") and v == 0:
            continue
        out[key] = v
    return out


def describe_header(h):
    parts = []
    if "size" in h:
        parts.append("size %d" % h["size"])
    if "mtime" in h:
        parts.append("mtime %s" % time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(h["mtime"])))
    if "mode" in h:
        parts.append("mode %o" % h["mode"])
    if "serial" in h:
        parts.append("serial %o" % h["serial"])
    if "files_left" in h:
        parts.append("files left %d" % h["files_left"])
    if "bytes_left" in h:
        parts.append("bytes left %d" % h["bytes_left"])
    return ", ".join(parts) or "name only"


def finish_file(res, options, mtime=None, mode=None):
    """After a received file is complete: the announced date (option apply_mtime, default on) and Unix
    mode bits (apply_mode, default off: only the permission bits & 0o777 are ever set). res.applied
    records what was done; the announced values are kept in res.announced either way."""
    path = res.path
    if not path or not os.path.isfile(path):
        return
    if mtime is not None:
        res.announced.setdefault("mtime", mtime)
        if options.get("apply_mtime", True):
            set_mtime(path, mtime)
            res.applied["mtime"] = mtime
    if mode is not None:
        res.mode = mode
        res.announced.setdefault("mode", mode)
        if options.get("apply_mode", False) and mode & 0o777:
            try:
                os.chmod(path, mode & 0o777)
                res.applied["mode"] = mode & 0o777
            except OSError:
                pass
    if res.text:
        res.applied["text"] = True
        try:
            res.local_size = os.path.getsize(path)
        except OSError:
            pass


# --- file names --------------------------------------------------------------------------------------

_WIN_RESERVED = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$", "CLOCK$"} | \
    {"COM%d" % i for i in range(1, 10)} | {"LPT%d" % i for i in range(1, 10)}
_BAD_CHARS = re.compile(r'[\x00-\x1f\x7f<>:"/\\|?*]')


def latin1_decode(b):
    return bytes(b).decode("latin-1")


def default_encode(s):
    return s.encode("latin-1", "replace")


def name_codecs(options):
    """(decode, encode) for file names: options["codepage"] is a codec name, a callable bytes->str, or a
    (decode, encode) pair; options["name_decode"] / ["name_encode"] override. Default latin-1 (never fails)."""
    dec, enc = latin1_decode, default_encode
    cp = options.get("codepage")
    if isinstance(cp, str):
        dec = lambda b, cp=cp: bytes(b).decode(cp, "replace")
        enc = lambda s, cp=cp: s.encode(cp, "replace")
    elif isinstance(cp, (tuple, list)) and len(cp) == 2:
        dec, enc = cp
    elif callable(cp):
        dec = cp
    dec = options.get("name_decode", dec)
    enc = options.get("name_encode", enc)
    return dec, enc


def safe_name(name, fallback="download.bin"):
    """A plain file name, safe on Linux, Windows and macOS: the last path component of whatever the
    sender gave (either separator, drive prefixes dropped), no control or reserved characters, no
    "."/".." and no Windows device names. Case is kept."""
    name = name.replace("\\", "/")
    name = name.split("/")[-1]
    if len(name) >= 2 and name[1] == ":":
        name = name[2:]
    name = _BAD_CHARS.sub("_", name)
    name = name.strip().rstrip(". ")
    if not name or set(name) <= {"."}:
        return fallback
    stem = name.split(".")[0].upper()
    if stem in _WIN_RESERVED:
        name = "_" + name
    return name[:200]


def dest_path(dest_dir, name, policy="rename", fallback="download.bin"):
    """The local path for a received file under dest_dir, by the policy for existing files:
    "rename" (name.1, name.2 ... before the extension), "overwrite", "skip" (returns None).
    The result always lies inside dest_dir."""
    name = safe_name(name, fallback)
    base = os.path.realpath(dest_dir)
    path = os.path.join(base, name)
    if os.path.dirname(os.path.realpath(path)) != base:
        path = os.path.join(base, fallback)
    if os.path.lexists(path):
        if policy == "overwrite":
            return path
        if policy == "skip":
            return None
        stem, ext = os.path.splitext(name)
        for i in range(1, 10000):
            p = os.path.join(base, "%s.%d%s" % (stem, i, ext))
            if not os.path.lexists(p):
                return p
        raise ProtocolError("no free name for " + name)
    return path


def set_mtime(path, mtime):
    if mtime is None:
        return
    try:
        os.utime(path, (time.time(), mtime))
    except (OSError, ValueError, OverflowError):
        pass


def file_info(path):
    st = os.stat(path)
    return st.st_size, int(st.st_mtime), st.st_mode & 0o7777
