# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""The PC side of a PC Link session (docs/protocols/zaurus-pclink.md, sections 6 to 9 and 11): open
(optional wake, link-up, the lock probe and the password), the file commands (FILE DIR / RECEIVE / SEND /
DELETE), ZRDA SEND of an IDX stream, ZRSYST RECEIVE STATUS, the reply strings and their meanings, and close
(ZRSYST QUIT).

Drives are "S1:" (the unit) and "S2:" (the memory card). The Zaurus keeps files flat: no folders.
"""
import contextlib
import io
import time

from .link import LAST, Aborted, LinkError

# The reply strings and what they mean.
ERRORS = {
    "NG XPROT 00": "no error",
    "NG XPROT 01": "date and/or time in the data is wrong",
    "NG XPROT A2": "wrong drive name",
    "NG XPROT A3": "communication error",
    "NG XPROT A6": "the Zaurus is locked (password needed)",
    "NG XPROT B0": "required argument(s) not set",
    "NG XPROT B1": "data too long",
    "NG XPROT B4": "PC_NAME too long",
    "NG XPROT B5": "wrong PCID",
    "NG XPROT B6": "command too long",
    "NG XPROT B7": "command format error",
    "NG XPROT B8": "end of file not received (missing 1A)",
    "NG XPROT BC": "working area in the Zaurus is broken",
    "NG XPROT BD": "folder number error",
    "NG XPROT BE": "CARD ID error",
    "NG XPROT C0": "too many items",
    "NG XPROT C1": "CSV column error",
    "NG XPROT C2": "double quotation mark missing",
    "NG XPROT C3": "delimiter missing",
    "NG XPROT C4": "item data too long",
    "NG XPROT C5": "item data too short",
    "NG XPROT C6": "item overlapped (duplicate column)",
    "NG XPROT C7": "required item not found",
    "NG XPROT C8": "data of a required item is empty",
    "NG XPROT C9": "CSV data format error",
    "NG XPROT CA": "OUTLINE topic data error",
    "NG XPROT CB": "OUTLINE attribute error",
    "NG XPROT CC": "TODO data error",
    "NG XPROT 44": "file incomplete: the stream ended short of its size (seen on a ZR-5800)",
    "NG XPROT FF": "no answer to ZRSYST ERROR",
    "NG PASSWORD": "password error",
    "NG FC 02": "file not found",
    "NG FC 03": "file not found",
    "NG FC 0A": "drive not found",
    "NG FC 0C": "memory full",
    "NG DTM 21": "drive not found",
    "NG DTM 40": "file not found",
    "NG DTM 42": "record/file not found in Organizer",
    "NG DTM 44": "memory full",
}
UNKNOWN = {"NG DT": "unknown data error", "NG FC": "unknown file error", "NG XP": "unknown general error"}
NOT_FOUND = {"NG FC 02", "NG FC 03", "NG DTM 40"}
OK_RESULT = "NG XPROT 00"
LOCKED = "NG XPROT A6"
MAX_SIZE = 0xFFFFFF     # the size field has 3 bytes


def explain(reply):
    """What a reply string means; one not in the table by its first 5 characters."""
    return ERRORS.get(reply) or UNKNOWN.get(reply[:5], "unknown error")


def reply_text(r):
    """A reply as the command log shows it: OK, the NG string and its meaning, or what came."""
    if r == b"\x18":
        return "18 (not found)"
    t = text(r)
    if t.startswith("OK"):
        return "OK"
    if t.startswith("NG"):
        return "%s (%s)" % (t, explain(t))
    return t if t.isprintable() and len(t) <= 60 else "%d bytes" % len(r)


class ZaurusError(Exception):
    """The Zaurus refused or answered something unexpected (the link itself is fine)."""

    def __init__(self, text, reply=""):
        super().__init__(text)
        self.reply = reply


class NotFound(FileNotFoundError, ZaurusError):
    """No such file (a one-byte reply 18, or a "file not found" reply string)."""

    def __init__(self, name, reply=""):
        FileNotFoundError.__init__(self, 2, "not found", name)
        self.reply = reply

    def __str__(self):
        return "%s: not found" % self.filename


class Locked(ZaurusError):
    pass


def text(data):
    """A reply as text: up to the end-of-file byte 1A, trailing NULs and line ends removed."""
    return bytes(data).split(b"\x1a", 1)[0].rstrip(b"\x00\r\n").decode("latin-1")


def le24(hexdigits):
    """Six hex digits, three byte pairs, low byte first ("530002" -> 0x020053)."""
    h = hexdigits.decode("latin-1") if isinstance(hexdigits, bytes) else hexdigits
    if len(h) != 6:
        raise ValueError(h)
    return int(h[4:6] + h[2:4] + h[0:2], 16)


def le24_text(n):
    """The other way, upper case: 0x020053 -> "530002"."""
    return "%02X%02X%02X" % (n & 0xFF, n >> 8 & 0xFF, n >> 16 & 0xFF)


class Status:
    """ZRSYST RECEIVE STATUS: flags (bit 0 = password lock on), two numbers (used and limit, as the free space
    is computed from them) and a last hex number whose meaning is not known."""

    def __init__(self, raw):
        self.raw = raw
        tok = raw.split()
        if len(tok) < 3:
            raise ZaurusError("status reply not understood: %r" % raw, raw)
        try:
            self.flags = int(tok[0], 16)
            self.field1, self.field2 = le24(tok[1]), le24(tok[2])
            self.tail = int(tok[3], 16) if len(tok) > 3 else None
        except ValueError:
            raise ZaurusError("status reply not understood: %r" % raw, raw) from None
        self.empty = tok[1] == "000000" and tok[2] == "000000"     # on S2: no card

    @property
    def locked(self):
        return bool(self.flags & 1)

    @property
    def free(self):
        return self.field2 - self.field1

    def __repr__(self):
        return "Status(flags=%02X, %d, %d, free=%d)" % (self.flags, self.field1, self.field2, self.free)


def parse_header(payload, name=""):
    """The first block of FILE RECEIVE: "NAME SSSSSS" then the data. Returns (size, the data bytes of the
    block)."""
    sp = payload.find(b" ")
    if sp < 0 or len(payload) < sp + 7:
        raise ZaurusError("%s: unexpected reply %r" % (name, bytes(payload[:40])))
    try:
        size = le24(payload[sp + 1:sp + 7])
    except ValueError:
        raise ZaurusError("%s: unexpected reply %r" % (name, bytes(payload[:40]))) from None
    return size, payload[sp + 7:]


class Client:
    """One PC Link session over a link.Link. cp: the codepage of the file names (llra.codepage.Codepage or
    anything with encode(text) and decode(bytes)).

    read_rest_below: the size probe reads a file to its end (instead of stopping it) when no more than this
    many bytes are left after the first block. linkup_after_abort: after a stopped reception, ENQ until
    the Zaurus answers before the next command. on_command(command text, result text, seconds): called
    for every command sent, with its result (the command log)."""

    def __init__(self, link, cp=None):
        if cp is None:
            from llra.codepage import Codepage
            cp = Codepage("cp437")
        self.link = link
        self.cp = cp
        self.read_rest_below = 2048
        self.linkup_after_abort = True
        self.locked = False             # it was locked and our password opened it
        self.wake_answer = None
        self.on_command = None

    # ---- plumbing
    def _cmd(self, verb, drive="", name=""):
        return verb.encode("ascii") + drive.encode("ascii") + (self.cp.encode(name) if name else b"")

    @contextlib.contextmanager
    def _logged(self, cmd, shown=None):
        """One command for the command log: the block sets res["text"] (the result; res["stop"] for a
        stopped stream); an exception is logged as the result and goes on."""
        t0 = time.monotonic()
        res = {"text": "OK"}
        try:
            yield res
        except Aborted:
            self._log(cmd, shown, res.get("stop", "stopped by the user"), t0)
            raise
        except ZaurusError as e:
            self._log(cmd, shown, "%s (%s)" % (e.reply, explain(e.reply)) if e.reply.startswith("NG") else str(e),
                      t0)
            raise
        except Exception as e:
            self._log(cmd, shown, "failed: %s" % (str(e) or type(e).__name__), t0)
            raise
        self._log(cmd, shown, res["text"], t0)

    def _log(self, cmd, shown, result, t0):
        if self.on_command is None:
            return
        if shown is None:
            try:
                shown = self.cp.decode(cmd)
            except Exception:           # noqa: BLE001 - a name the codepage cannot show
                shown = cmd.decode("latin-1")
        self.on_command(shown, result, time.monotonic() - t0)

    def query(self, cmd, wait=None, tries=None, show=reply_text, shown=None):
        """A command and its reply stream. show(reply): the result for the command log; shown: the command
        as logged (when it holds a secret)."""
        with self._logged(cmd, shown) as res:
            self.link.command(cmd)
            r = self.link.recv_stream(wait, tries)
            res["text"] = show(r)
        return r

    def ok(self, cmd):
        r = self.query(cmd)
        if not r.startswith(b"OK"):
            t = text(r)
            raise ZaurusError("%s: %s (%s)" % (cmd.decode("latin-1"), t, explain(t)), t)

    def last_error(self):
        """ZRSYST ERROR: the result of the previous transfer ("NG XPROT 00" = no error)."""
        return text(self.query(b"ZRSYST ERROR", self.link.t.error))

    def _check(self, what):
        e = self.last_error()
        if e != OK_RESULT:
            raise ZaurusError("%s: %s (%s)" % (what, e, explain(e)), e)

    def _stop_reception(self):
        self.link.abort_receive()
        if self.linkup_after_abort:
            self.link.link_up()

    def _refused(self, name, first, blk):
        """The first block was not a file header: a one-byte 18 (not found) or a reply string."""
        if blk != LAST:
            self._stop_reception()
        t = text(first)
        if first == b"\x18" or t in NOT_FOUND:
            raise NotFound(name, t)
        raise ZaurusError("%s: %s (%s)" % (name, t, explain(t)), t)

    @staticmethod
    def _is_refusal(first):
        return first == b"\x18" or first.startswith(b"NG ")

    # ---- session
    def open(self, password="", wake=False, timeout=None):
        """The optional wake, the link-up (within timeout seconds; the link's link-up budget if None), the
        lock probe, and the password when the Zaurus is locked."""
        if password and not password.isascii():
            raise ZaurusError("the password must be ASCII (the Zaurus character table for other letters is "
                              "not known)")
        if wake:
            self.wake_answer = self.link.wake()
        self.link.link_up(timeout)
        t = self.link.t
        probe = b"FILE RECEIVE 0200 S1:SYSTEM.INF"
        t0 = time.monotonic()
        try:                            # a locked Zaurus may not send it: ZRSYST ERROR tells
            self.link.command(probe)
            r = self.link.recv_stream(t.short, t.short_tries)
            self._log(probe, None, "%d bytes (the lock probe)" % len(r), t0)
        except LinkError:
            self.link.abort_receive()
            self._log(probe, None, "no file (the lock probe)", t0)
        e = self.last_error()
        if e == LOCKED:
            if not password:
                raise Locked("Zaurus is locked, password needed", e)
            r = self.query(b"ZRSYST SEND PASSWORD " + password.encode("ascii"), shown="ZRSYST SEND PASSWORD ***")
            if not r.startswith(b"OK"):
                t = text(r)
                raise Locked("password refused: %s (%s)" % (t, explain(t)), t)
            self.locked = True
        return e

    def close(self, budget=5.0):
        """ZRSYST QUIT (the Zaurus leaves PC Link mode); a link-up of budget seconds at most."""
        with self._logged(b"ZRSYST QUIT") as res:
            self.link.command(b"ZRSYST QUIT", budget)
            r = self.link.recv_stream()
            res["text"] = reply_text(r)
        if not r.startswith(b"OK"):
            t = text(r)
            raise ZaurusError("ZRSYST QUIT: %s (%s)" % (t, explain(t)), t)

    # ---- commands
    def status(self, drive="S1:"):
        r = self.query(self._cmd("ZRSYST RECEIVE STATUS ", drive))
        t = text(r)
        if r == b"\x18" or t.startswith("NG "):
            raise ZaurusError("%s: %s (%s)" % (drive, t, explain(t)), t)
        return Status(t)

    def card_present(self):
        """S2: answers a status with numbers that are not all zero."""
        try:
            return not self.status("S2:").empty
        except ZaurusError:
            return False

    def dir(self, drive="S1:"):
        """The file names on a drive."""
        r = self.query(self._cmd("FILE DIR 0200 ", drive), show=lambda r: reply_text(r) if self._is_refusal(r) else
                       "%d names" % sum(1 for n in r.split(b"\x1a", 1)[0].split(b"\x00") if n))
        if self._is_refusal(r):
            t = text(r)
            raise ZaurusError("%s: %s (%s)" % (drive, t, explain(t)), t)
        return [self.cp.decode(n) for n in r.split(b"\x1a", 1)[0].split(b"\x00") if n]

    def get(self, name, out, drive="S1:", progress=None):
        """FILE RECEIVE into out (a binary file object). progress(done, size): when it returns False the
        reception is stopped (every further block NAKed until the line is quiet) and Aborted is raised.
        Returns the size."""
        cmd = self._cmd("FILE RECEIVE 0200 ", drive, name)
        with self._logged(cmd) as res:
            self.link.command(cmd)
            blk, p = self.link.recv_block()
            if self._is_refusal(p):
                self._refused(name, p, blk)
            size, p = parse_header(p, name)
            done = 0
            while True:
                take = min(len(p), size - done)
                if take > 0:
                    out.write(p[:take])
                    done += take
                if blk == LAST:
                    break
                if progress is not None and progress(done, size) is False:
                    res["stop"] = "stopped by the user after %d of %d bytes" % (done, size)
                    self._stop_reception()
                    raise Aborted()
                blk, p = self.link.recv_block()
            if done < size:
                raise ZaurusError("%s: %d of %d bytes came" % (name, done, size))
            res["text"] = "OK, %d bytes" % size
        if progress is not None:
            progress(done, size)
        return size

    def size(self, name, drive="S1:"):
        """A file's size without copying it: FILE RECEIVE, the first block's header, then the rest read (when
        short, see read_rest_below) or stopped as a cancelled get is."""
        cmd = self._cmd("FILE RECEIVE 0200 ", drive, name)
        with self._logged(cmd) as res:
            self.link.command(cmd)
            blk, p = self.link.recv_block()
            if self._is_refusal(p):
                self._refused(name, p, blk)
            try:
                size, rest = parse_header(p, name)
            except ZaurusError:
                if blk != LAST:
                    self._stop_reception()
                raise
            res["text"] = "%d bytes" % size
            if blk != LAST:
                if size - len(rest) <= self.read_rest_below:
                    while blk != LAST:
                        blk, _ = self.link.recv_block()
                    res["text"] += ", read to the end"
                else:
                    self._stop_reception()
                    res["text"] += ", stopped after the first block"
        return size

    def put(self, name, data, drive="S1:", progress=None):
        """FILE SEND of data (bytes): the stream "SSSSSS" + data + 1A, then ZRSYST ERROR must say no error.
        progress(done, size): when it returns False the send stops before the next block, the Zaurus is left
        to use up its tries (Link.abort_send) and Aborted is raised."""
        size = len(data)
        if size > MAX_SIZE:
            raise ZaurusError("%s: too big (%d bytes; at most %d)" % (name, size, MAX_SIZE))
        stream = le24_text(size).encode("ascii") + bytes(data) + b"\x1a"
        cmd = self._cmd("FILE SEND 0200 ", drive, name)

        def sent(n):
            if progress is not None:
                done = max(0, min(n - 6, size))
                r = progress(done, size)
                if r is False:
                    res["stop"] = "stopped by the user after %d of %d bytes" % (done, size)
                return r
            return None
        try:
            with self._logged(cmd) as res:
                self.link.command(cmd)
                self.link.send_stream(stream, sent)
                res["text"] = "sent %d bytes" % size
        except Aborted:
            self.link.abort_send()
            if self.last_error() == OK_RESULT:      # not expected: a short file was kept, so it goes
                self.delete(name, drive)
            raise
        self._check(name)
        return size

    def fetch(self, name, drive="S1:", progress=None):
        """A whole file as bytes (FILE RECEIVE), for the database files."""
        out = io.BytesIO()
        self.get(name, out, drive, progress)
        return out.getvalue()

    def send_idx(self, stream, progress=None):
        """ZRDA SEND of an IDX stream (records added to the database its F line names, e.g. one PC-FILES
        record: zdb.pcfiles_idx), then ZRSYST ERROR must say no error. progress(done, size) as for put."""
        size = len(stream)

        def sent(n):
            if progress is not None:
                r = progress(min(n, size), size)
                if r is False:
                    res["stop"] = "stopped by the user after %d of %d bytes" % (min(n, size), size)
                return r
            return None
        try:
            with self._logged(b"ZRDA SEND") as res:
                self.link.command(b"ZRDA SEND")
                self.link.send_stream(stream, sent)
                res["text"] = "sent %d bytes" % size
        except Aborted:
            self.link.abort_send()
            self.last_error()
            raise
        self._check("ZRDA SEND")
        return size

    def delete(self, name, drive="S1:"):
        r = self.query(self._cmd("FILE DELETE 0200 ", drive, name))
        if not r.startswith(b"OK"):
            t = text(r)
            if r == b"\x18" or t in NOT_FOUND:
                raise NotFound(name, t)
            raise ZaurusError("%s: %s (%s)" % (name, t, explain(t)), t)
