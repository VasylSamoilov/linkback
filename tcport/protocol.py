# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""Command lines and data streams of Total Commander's port connection (docs/protocols/totalcmd-portconnect.md §5),
and the client role: we browse and copy files on a PC whose Total Commander has the port connection
open as Server.

Every command and reply is one frame with seq 0: plain text, no CR/LF, no NUL, at most 255 bytes (TC's
Pascal strings). Data (file contents, listings) follow a `SIZE n` line as frames of up to 1000h bytes with
seq 1, 2, ...; the stream ends when n bytes are in. Names are in the codepage the user chooses: TC 6.58
(16-bit) keeps names in the Windows ANSI codepage and converts them for DOS itself (AnsiToOem /
OemToAnsi around its file calls), so the wire carries ANSI (cp1252, cp1251, ...).
"""
import datetime
import logging
import os
import time

from llra.files import DOS_ERRORS
from . import frame as fr

log = logging.getLogger("tcport")

A_RDONLY, A_HIDDEN, A_SYSTEM, A_LABEL, A_DIR, A_ARCH = 1, 2, 4, 8, 0x10, 0x20
MAX_LINE = 255
BLOCK = fr.MAX_DATA


class Utf8Names:
    """Names and lines in UTF-8, as TC 11.x uses them after "CONNECT ... U" / "OK ... U" (code page 65001
    in the connection object, TOTALCMD.EXE 11.58 0x5523ee and 0x54BF27..3F). Folding and the 8.3 alias
    characters come from the user's codepage."""

    def __init__(self, base):
        self.base = base
        self.name = "utf-8"
        self.table = base.table
        self.fold = base.fold

    def decode(self, data):
        return bytes(data).decode("utf-8", "replace")

    def encode(self, text, errors="replace"):
        return text.encode("utf-8", "surrogateescape" if errors != "strict" else "strict")

    def can_encode(self, text):
        try:
            text.encode("utf-8")
            return True
        except UnicodeEncodeError:
            return False


class TcError(Exception):
    """A failed command: `reply` is the peer's error line (e.g. "FILE ERROR 2"), or None for a link
    failure."""

    def __init__(self, what, reply=None, code=None):
        self.reply, self.code = reply, code
        if code is not None:
            what = f"{what}: {reply} ({DOS_ERRORS.get(code, 'error')})"
        elif reply:
            what = f"{what}: {reply}"
        super().__init__(what)


class LinkError(TcError):
    """The cable failed (timeout, bad frames, sequence error): the other side may need a restart."""


def dos_stamp(ts):
    """A Unix time as TC's TIME value: the DOS packed date and time, date << 16 | time, as a signed
    longint (TC prints it with Str)."""
    t = datetime.datetime.fromtimestamp(ts)
    y = min(max(t.year, 1980), 2107)
    v = (((y - 1980) << 9 | t.month << 5 | t.day) << 16) | (t.hour << 11 | t.minute << 5 | t.second // 2)
    return fr.to_signed(v)


def from_dos_stamp(v):
    """TC's TIME value to a Unix time, None when it is not a date (-1: unset, -2: a drive)."""
    v &= 0xFFFFFFFF
    d, t = v >> 16, v & 0xFFFF
    try:
        return datetime.datetime(1980 + (d >> 9), (d >> 5) & 15, d & 31, t >> 11, (t >> 5) & 63,
                                 (t & 31) * 2).timestamp()
    except ValueError:
        return None


def error_code(reply):
    """The IOResult number at the end of an error line, or None."""
    tail = reply.rsplit(" ", 1)[-1]
    return int(tail) if tail.lstrip("-").isdigit() else None


class Entry:
    def __init__(self, name, size, stamp, attr):
        self.name, self.size, self.stamp, self.attr = name, size, stamp, attr

    @property
    def is_dir(self):
        return bool(self.attr & A_DIR)

    @property
    def mtime(self):
        t = from_dos_stamp(self.stamp)
        return datetime.datetime.fromtimestamp(t) if t is not None else None

    def __repr__(self):
        return f"Entry({self.name!r}, {self.size}, {self.stamp}, {self.attr:#x})"


def parse_listing(data, cp):
    """`name TAB size TAB time TAB attr CR LF` per entry."""
    out = []
    for line in data.split(b"\r\n"):
        if not line:
            continue
        parts = line.split(b"\t")
        if len(parts) != 4:
            log.warning("listing line not understood: %r", line)
            continue
        try:
            out.append(Entry(cp.decode(parts[0]), int(parts[1]), int(parts[2]), int(parts[3])))
        except ValueError:
            log.warning("listing line not understood: %r", line)
    return out


def format_listing(entries, cp):
    return b"".join(cp.encode(e.name) + b"\t%d\t%d\t%d\r\n" % (e.size, e.stamp, e.attr) for e in entries)


class Channel:
    """Lines and streams on a CableLink. reply: how long we wait for the first edge of a reply or
    block (TC itself waits 3 s; its server sends WAIT while it builds a listing)."""

    def __init__(self, link, cp, reply=10.0):
        self.link, self.cp, self.reply = link, cp, reply
        self.abort_requested = False

    def send_line(self, text):
        raw = self.cp.encode(text)
        if len(raw) > MAX_LINE:
            raise TcError(f"command too long for TC ({len(raw)} bytes, at most {MAX_LINE}): {text!r}")
        log.debug("> %s", text)
        r = self.link.send(fr.SEQ_LINE, raw)
        if r != fr.R_OK:
            raise LinkError(f"sending {text.split(' ', 1)[0]} failed (result {r})")

    def recv_line(self, timeout=None, skip_wait=True):
        while True:
            r, seq, data = self.link.receive(fr.SEQ_LINE, self.reply if timeout is None else timeout)
            if r != fr.R_OK:
                raise LinkError(f"no reply (result {r})")
            text = self.cp.decode(data)
            log.debug("< %s", text)
            if skip_wait and text == "WAIT":
                continue
            return text

    def send_stream(self, f, start, size, progress=None):
        """Blocks of the file from `start` to `size` (seq 1, 2, ...). False if the receiver aborted (or
        we did, on abort_requested: the abort frame, len 0 and seq -1). abort_requested is cleared at
        the end."""
        try:
            return self._send_stream(f, start, size, progress)
        finally:
            self.abort_requested = False

    def recv_stream(self, sink, start, size, progress=None, check_first=None):
        """Blocks until `size` bytes (counted from `start`) are in. sink(data) takes each block;
        check_first(data) -> bool may refuse the first one (the resume check). False if aborted: by
        the sender (its abort frame) or by us (abort_requested, check_first): then the sender's next
        block got 0Dh. abort_requested is cleared at the end."""
        try:
            return self._recv_stream(sink, start, size, progress, check_first)
        finally:
            self.abort_requested = False

    def _send_stream(self, f, start, size, progress):
        pos, seq = start, 1
        if f is not None:
            f.seek(start)
        while pos < size:
            if self.abort_requested:
                self.link.send(fr.SEQ_ABORT, b"")
                return False
            chunk = f.read(min(BLOCK, size - pos)) if f is not None else b""
            if not chunk:
                # the file shrank under us: abort as TC does on a read error
                self.link.send(fr.SEQ_ABORT, b"")
                raise TcError("the file got shorter while it was being sent")
            r = self.link.send(seq, chunk)
            if r == fr.R_ABORTED:
                return False
            if r != fr.R_OK:
                raise LinkError(f"block {seq} failed (result {r})")
            pos += len(chunk)
            seq += 1
            if progress and progress(pos, size) is False:
                self.abort_requested = True
        return True

    def _recv_stream(self, sink, start, size, progress, check_first):
        pos, seq = start, 1
        expect = fr.SEQ_ABORT if self.abort_requested else 1
        while pos < size:
            r, got_seq, data = self.link.receive(expect, self.reply)
            if r == fr.R_SEQ:
                return False
            if r != fr.R_OK:
                raise LinkError(f"block {seq} failed (result {r})")
            if seq == 1 and check_first is not None and not check_first(data):
                self._refuse_next(pos + len(data) < size)
                return False
            sink(data)
            pos += len(data)
            seq += 1
            expect = seq
            if progress and progress(pos, size) is False:
                self.abort_requested = True
            if self.abort_requested:
                self._refuse_next(pos < size)
                return False
        return True

    def _refuse_next(self, more):
        """We abort a stream after acking a block: the sender's next block (if it has one) gets 0Dh
        (expected seq -1)."""
        if more:
            self.link.receive(fr.SEQ_ABORT, self.reply)


def resume_offset(size):
    """Where a resumed transfer starts: ((size - 1000h) div 400h) * 400h, at least 0 (as TC computes it),
    so the first 1000h bytes or more are sent again and can be compared."""
    return max(0, (size - 0x1000) // 0x400 * 0x400)


def resume_check(f, pos):
    """The receiver's resume check: read 200h bytes of our copy at the resume
    position; only when all 200h are there, the first block must start with them. Returns a check for
    recv_stream's check_first, or None. Leaves f at pos."""
    f.seek(pos)
    old = f.read(0x200)
    f.seek(pos)
    if len(old) != 0x200:
        return None
    return lambda data: data[:0x200] == old[:len(data)]


class Client:
    """We are the client; the PC runs Total Commander's port connection as Server."""

    def __init__(self, link, cp, reply=10.0):
        self.ch = Channel(link, cp, reply)
        self.link = link
        self.short = False
        self.ascii = False
        self.utf8 = False
        self.base_cp = cp

    @property
    def cp(self):
        return self.ch.cp

    def _line(self, text):
        self.ch.send_line(text.replace("/", "\\"))      # TC's client does the same

    def connect(self, timeout=60.0, short=False, utf8=True):
        """CONNECT until OK or timeout; " S" asks for 8.3 names, " U" for UTF-8 names (as TC 11.x on NT
        sends them: TOTALCMD.EXE 11.58 0x54BDB4..0x54BF4E). A 6.58 server looks only for "S" and never
        answers "U", so the codepage stays the chosen one there. Returns the reply."""
        end = time.monotonic() + timeout
        last = None
        cmd = "CONNECT" + (" S" if short else "") + (" U" if utf8 else "")
        self.ch.cp = self.base_cp
        while True:
            if self.link.wake():
                try:
                    self._line(cmd)
                    reply = self.ch.recv_line(timeout=min(self.ch.reply, 5.0))
                    if reply.startswith("OK"):
                        flags = reply[2:]
                        self.short = short or "S" in flags
                        self.ascii = "A" in flags
                        self.utf8 = utf8 and "U" in flags
                        if self.utf8:
                            self.ch.cp = Utf8Names(self.ch.cp)
                        return reply
                    last = reply
                except LinkError as e:
                    last = str(e)
            if time.monotonic() >= end:
                raise LinkError(f"no Total Commander server answered ({last or 'line not idle'})")
            time.sleep(0.5)

    def _status(self, what):
        reply = self.ch.recv_line()
        if reply != "OK":
            raise TcError(what, reply, error_code(reply))

    # ---- listings
    def listdir(self, path):
        """Entries of a directory. path: "C:\\DIR" (all entries) or "C:\\DIR\\*.TXT" (matching files and
        all directories). "" or "\\" gives the drive list."""
        p = path.replace("/", "\\")
        if p not in ("", "\\") and not any(c in p.rsplit("\\", 1)[-1] for c in "*?"):
            p = p.rstrip("\\") + "\\*.*"
        return self.list_raw(p, path)

    def list_raw(self, p, what=None):
        """LIST with the argument as given: the server cuts it at the last backslash into the folder
        and the mask, so "C:\\DOS" lists C:\\ filtered by "DOS"."""
        path = what or p
        self._line("LIST " + p)
        reply = self.ch.recv_line()
        if not reply.startswith("SIZE "):
            raise TcError(f"list {path}", reply, error_code(reply))
        size = int(reply[5:])
        buf = bytearray()
        if not self.ch.recv_stream(buf.extend, 0, size):
            raise TcError(f"list {path}: aborted")
        return parse_listing(bytes(buf), self.cp)

    def drives(self):
        return [e.name for e in self.listdir("\\")]

    def stat(self, path):
        """The entry for one path from its parent's listing, or None."""
        p = path.replace("/", "\\").rstrip("\\")
        if len(p) == 2 and p[1] == ":":
            return Entry(p.upper(), 0, -2, A_DIR) if p.upper() in self.drives() else None
        parent, _, name = p.rpartition("\\")
        if not parent:
            return None
        if any(c in name for c in "*?"):
            return None
        try:
            entries = self.list_raw(parent + "\\" + name)
        except LinkError:
            raise
        except TcError:
            return None                 # the parent does not exist
        for e in entries:
            if e.name.upper() == name.upper():
                return e
        return None

    def isdir(self, path):
        e = self.stat(path)
        return e is not None and e.is_dir

    # ---- copies
    def get(self, remote, local, progress=None, resume=False):
        """Copy a file from the server. resume: continue a partial local copy (REST)."""
        self.ch.abort_requested = False
        start = 0
        if resume and os.path.exists(local):
            start = resume_offset(os.path.getsize(local))
            if start:
                self._line(f"REST {start}")
        self._line("GET " + remote)
        pos, stamp, attr, size = 0, None, None, None
        while size is None:
            reply = self.ch.recv_line()
            key, _, val = reply.partition(" ")
            if key == "REST":
                pos = int(val)
            elif key == "TIME":
                stamp = int(val)
            elif key == "ATTR":
                attr = int(val)
            elif key == "SIZE":
                size = int(val)
            else:
                raise TcError(f"get {remote}", reply, error_code(reply))
        if pos > size:
            pos = size
        mode = "r+b" if pos and os.path.exists(local) else "wb"
        with open(local, mode) as f:
            check = resume_check(f, pos) if pos else None
            ok = self.ch.recv_stream(f.write, pos, size, progress, check_first=check)
            if ok:
                f.truncate()
        if not ok:
            raise TcError(f"get {remote}: aborted" + (" (our partial copy does not match the file at the "
                                                     "resume position)" if check else ""))
        if stamp is not None:
            t = from_dos_stamp(stamp)
            if t is not None:
                os.utime(local, (t, t))
        return size - pos

    def put(self, local, remote, progress=None, resume=False):
        """Copy a file to the server. The name must be a full path with a drive (the server ignores the
        upload otherwise)."""
        self.ch.abort_requested = False
        remote = remote.replace("/", "\\")
        if len(remote) < 3 or remote[1] != ":":
            raise TcError(f"{remote!r}: give the full path with the drive, e.g. C:\\{remote}")
        st = os.stat(local)
        self._line("PUT " + remote)
        start = 0
        if resume:
            self._line("REST ?")
            reply = self.ch.recv_line()
            if reply.startswith("REST="):
                start = min(int(reply[5:]), st.st_size)
            elif not reply.startswith("REST ERROR"):
                raise TcError(f"put {remote}", reply)
        attr = A_ARCH | (0 if os.access(local, os.W_OK) else A_RDONLY)
        self._line(f"TIME {dos_stamp(st.st_mtime)}")
        self._line(f"ATTR {attr}")
        self._line(f"SIZE {st.st_size}")
        with open(local, "rb") as f:
            ok = self.ch.send_stream(f, start, st.st_size, progress)
        if not ok:
            raise TcError(f"put {remote}: aborted (by us, or by the server: it could not write the file, "
                          "or the resumed part did not match)")
        return st.st_size - start

    # ---- file commands
    def mkdir(self, path):
        self._line("MD " + path)
        self._status(f"mkdir {path}")

    def rmdir(self, path):
        self._line("RD " + path)
        self._status(f"rmdir {path}")

    def delete(self, path):
        self._line("DEL " + path)
        self._status(f"rm {path}")

    def rename(self, old, new):
        self._line("RNFR " + old)
        self._line("RNTO " + new)
        self._status(f"ren {old}")

    def md5(self, path):
        """The server's MD5 of a file, upper-case hex: XMD5 path (no reply; the server starts hashing),
        then GETMD5 -> WAIT* MD5=<hex> or ERROR: ... (TC 11.x server, TOTALCMD.EXE 11.58 0x55126C and
        0x551318). A 6.58 server does not know them: it answers XMD5 with its "unknown" pulses and never
        answers GETMD5, so this times out there."""
        self._line("XMD5 " + path)
        self._line("GETMD5")
        reply = self.ch.recv_line()
        if not reply.startswith("MD5="):
            raise TcError(f"md5 {path}", reply)
        return reply[4:]
