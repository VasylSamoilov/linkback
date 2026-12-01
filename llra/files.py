# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""File requests to the palmtop (docs/protocols/laplink-ra.md §7): the DOS redirector calls, one at a time.

Paths are DOS paths with the palmtop's own drive letter, e.g. "C:\\_DAT\\APPT.ADB" ("/" is accepted).
"""
import datetime
import os
import struct

BLOCK = 0x800

DOS_ERRORS = {
    1: "invalid function", 2: "file not found", 3: "path not found", 4: "too many open files",
    5: "access denied", 6: "invalid handle", 8: "out of memory", 0x0F: "invalid drive",
    0x10: "cannot remove the current directory", 0x11: "not the same device", 0x12: "no more files",
    0x13: "write-protected", 0x15: "drive not ready", 0x17: "data error", 0x1F: "general failure",
    0x20: "sharing violation", 0x50: "file exists", 0x52: "cannot make directory",
}

A_RDONLY, A_HIDDEN, A_SYSTEM, A_LABEL, A_DIR, A_ARCH = 1, 2, 4, 8, 0x10, 0x20


class DosError(Exception):
    def __init__(self, status, what):
        self.status = status
        super().__init__(f"{what}: {DOS_ERRORS.get(status, 'DOS error')} ({status:#x})")


def dos_path(p):
    p = p.replace("/", "\\")
    if len(p) < 2 or p[1] != ":":
        raise ValueError(f"{p!r}: give the palmtop drive, e.g. C:\\path")
    return p[0].upper() + p[1:]


def local_name_check(name):
    """A name the peer gave (a listing entry, a copied file's name) before it becomes a local file name:
    one plain path component, or ValueError. Nothing is rewritten."""
    if (not name or name in (".", "..") or any(c in name for c in "/\\\0")
            or (len(name) >= 2 and name[1] == ":")):
        raise ValueError(f"{name!r}: not a plain file name, not stored")
    return name


def dos_to_datetime(time_w, date_w):
    try:
        return datetime.datetime(1980 + (date_w >> 9), (date_w >> 5) & 15 or 1, date_w & 31 or 1,
                                 time_w >> 11, (time_w >> 5) & 63, (time_w & 31) * 2)
    except ValueError:
        return None


def datetime_to_dos(dt):
    y = min(max(dt.year, 1980), 2107)
    return ((dt.hour << 11) | (dt.minute << 5) | (dt.second // 2),
            ((y - 1980) << 9) | (dt.month << 5) | dt.day)


class Entry:
    def __init__(self, name, attr, size, time_w, date_w):
        self.name, self.attr, self.size = name, attr, size
        self.time_w, self.date_w = time_w, date_w
        self.mtime = dos_to_datetime(time_w, date_w)

    @property
    def is_dir(self):
        return bool(self.attr & A_DIR)

    def __repr__(self):
        return f"Entry({self.name!r}, attr={self.attr:#x}, size={self.size})"


class Palmtop:
    """DOS file calls as LLRA request bodies. `session` is an LLRA Session (the palmtop's drives), or
    anything with request(body, data) -> (status, body, data), e.g. LocalRequester over a FolderServer.
    Names travel in the palmtop codepage `cp` (llra.codepage.Codepage; default cp437)."""

    def __init__(self, session, cp=None):
        from .codepage import Codepage
        self.s = session
        self.cp = cp or Codepage("cp437")

    @property
    def drives(self):
        return getattr(self.s, "peer_drives", None) or {}

    def _enc(self, path):
        return self.cp.encode(path)

    def _pad(self, path, n=0x50):
        b = self._enc(path) + b"\0"
        if len(b) > n:
            raise ValueError(f"{path!r}: path too long")
        return b.ljust(n, b"\0")

    def _req(self, op, path_or_drive, rest=b"", data=b"", what=None):
        drive = path_or_drive[0].upper().encode()
        st, body, rdata = self.s.request(bytes([op & 0xFF]) + drive + rest, data)
        if st:
            raise DosError(st, what or path_or_drive)
        return body, rdata

    # ---- directories
    def listdir(self, path, attr=A_HIDDEN | A_SYSTEM | A_DIR, dots=False):
        """Entries matching path (a directory, or a pattern with * and ?). dots: keep . and .. as
        DOS's DIR shows them."""
        p = dos_path(path)
        if not any(c in p for c in "*?") and self.isdir(p):
            p = p.rstrip("\\") + "\\*.*"
        out = []
        first = True
        st, body, _ = self.s.request(bytes([0x1B]) + p[0].encode() + struct.pack("<H", attr)
                                     + self._enc(p) + b"\0")
        while True:
            if st in (2, 0x12) and first and not any(c in p for c in "*?"):
                raise DosError(2, path)     # a plain name that is not there
            first = False
            if st in (2, 0x12):
                break                       # no (more) matches
            if st:
                raise DosError(st, path)
            if len(body) < 0x2D:
                break
            a = body[0x17]
            t, d, size = struct.unpack_from("<HHI", body, 0x18)
            name = self.cp.decode(body[0x20:].split(b"\0", 1)[0])
            if dots or name not in (".", ".."):
                out.append(Entry(name, a, size, t, d))
            st, body, _ = self.s.request(bytes([0x1C]) + p[0].encode() + body[2:0x17])
        return out

    def mkdir(self, path):
        p = dos_path(path)
        self._req(0x03, p, b"\0\0" + self._enc(p) + b"\0")

    def rmdir(self, path):
        p = dos_path(path)
        self._req(0x01, p, b"\0\0" + self._enc(p) + b"\0")

    def delete(self, path):
        """Wildcards work: the server uses an FCB delete (§7.2)."""
        p = dos_path(path)
        self._req(0x13, p, struct.pack("<H", 0) + self._enc(p) + b"\0")

    def rename(self, old, new):
        o, n = dos_path(old), dos_path(new)
        self._req(0x11, o, b"\0\0" + self._pad(o) + self._pad(n), what=f"{old} -> {new}")

    def getattr(self, path):
        """(attr, size)."""
        p = dos_path(path)
        body, _ = self._req(0x0F, p, b"\0\0" + self._enc(p) + b"\0")
        a, hi, lo = struct.unpack_from("<HHH", body, 2)
        return a, hi << 16 | lo

    def setattr(self, path, attr):
        p = dos_path(path)
        self._req(0x0E, p, struct.pack("<H", attr) + self._enc(p) + b"\0")

    def isdir(self, path):
        p = dos_path(path).rstrip("\\")
        if len(p) == 2:
            return True
        try:
            return bool(self.getattr(p)[0] & A_DIR)
        except DosError:
            return False

    def diskfree(self, drive):
        """(free bytes, total bytes)."""
        d = drive[0].upper()
        body, _ = self._req(0x0C, d, bytes([ord(d) - 0x40]), what=f"{d}:")
        spc, free, bps, total = struct.unpack_from("<HHHH", body, 2)
        if spc == 0xFFFF:
            raise DosError(0x15, f"{d}:")
        return spc * bps * free, spc * bps * total

    # ---- files
    def _open(self, p, action, attr, mode):
        body, _ = self._req(0x16 if action == 1 else 0x17, p,
                            b"\0\0" + self._pad(p) + struct.pack("<HHH", action, attr, mode))
        attr_r = body[2]
        t, d, size = struct.unpack_from("<HHI", body, 3)
        handle = struct.unpack_from("<H", body, 0x39)[0]
        return handle, attr_r, size, t, d

    def _close(self, p, h, time_date=None):
        dev, t, d = (0x4000, *time_date) if time_date else (0, 0, 0)
        self._req(0x06, p, struct.pack("<HHHH", h, dev, t, d))

    def read_file(self, path, out, progress=None):
        """Copy a palmtop file into the binary stream out. Returns (size, mtime)."""
        p = dos_path(path)
        h, _, size, t, d = self._open(p, 1, 0, 0)
        pos = 0
        try:
            while True:
                body, data = self._req(0x08, p, struct.pack("<HHHH", h, BLOCK, pos & 0xFFFF, pos >> 16))
                n = struct.unpack_from("<H", body, 2)[0]
                if n & 0x8000:              # LZS-compressed reply (§8.2)
                    if not getattr(self.s, "compress_active", False):
                        raise DosError(0x1F, f"{path} (compressed data without agreement)")
                    from .lzs import decompress
                    data = decompress(data[:n & 0x7FFF])
                    n = len(data)
                    self.lzs_blocks = getattr(self, "lzs_blocks", 0) + 1
                out.write(data[:n])
                pos += n
                if progress:
                    progress(pos, size)
                if n < BLOCK:
                    break
        finally:
            self._close(p, h)
        return pos, dos_to_datetime(t, d)

    def write_file(self, path, src, mtime=None, attr=A_ARCH, progress=None, size=None):
        """Create (or truncate) a palmtop file from the binary stream src."""
        p = dos_path(path)
        h, _, _, _, _ = self._open(p, 0x12, attr, 2)
        pos = 0
        try:
            while True:
                chunk = src.read(BLOCK)
                if not chunk:
                    break
                count, block = len(chunk), chunk
                if getattr(self.s, "compress_active", False) and len(chunk) >= 0x64:
                    from .lzs import compress     # as the palmtop: >= 64h bytes, count | 8000h
                    c = compress(chunk)
                    if len(c) <= 0x7D0:
                        count, block = len(c) | 0x8000, c
                        self.lzs_blocks = getattr(self, "lzs_blocks", 0) + 1
                body, _ = self._req(0x09, p, struct.pack("<HHHH", h, count, pos & 0xFFFF, pos >> 16),
                                    data=block)
                n = struct.unpack_from("<H", body, 2)[0]
                if n != len(chunk):
                    raise DosError(0x27 if n < len(chunk) else 0x1F, f"{path} (disk full?)")
                pos += n
                if progress:
                    progress(pos, size)
        finally:
            self._close(p, h, datetime_to_dos(mtime) if mtime else None)
        return pos

    # ---- the palmtop's printers (1180h write, 1183h status)
    def printer_status(self, lpt=0):
        st, body, _ = self.s.request(bytes([0x83, 0x31 + lpt]) + struct.pack("<H", lpt))
        return st

    def print_data(self, data, lpt=0):
        """Send raw bytes to the palmtop's LPTn (0..2) as its LLRA1 does: 5Ah bytes per 1180h request,
        body always 6Ah bytes; reply +2 = bytes not written (resent). High status byte as INT 17h AH:
        29h bits = error (time-out 01h, I/O error 08h, paper out 20h)."""
        i = 0
        tries = 0
        while i < len(data):
            chunk = data[i:i + 0x5A]
            body = (bytes([0x80, 0x31 + lpt]) + struct.pack("<HH", lpt, len(chunk)) + chunk).ljust(0x6A, b"\0")
            st, reply, _ = self.s.request(body)
            left = struct.unpack_from("<H", reply, 2)[0] if len(reply) >= 4 else len(chunk)
            if (st & 0xFF00) in (0x0800, 0x0900) or (st >> 8) & 0x29:
                raise DosError(st, f"LPT{lpt + 1}: printer error (status {st:04x})")
            i += len(chunk) - min(left, len(chunk))
            tries = tries + 1 if left else 0
            if tries > 20:
                raise DosError(0x1F, f"LPT{lpt + 1}: the printer takes no data")
        return len(data)

    def get(self, remote, local, progress=None):
        """Copy to local via a temporary name; nothing is left behind if the copy fails."""
        part = local + ".part"
        try:
            with open(part, "wb") as f:
                n, mtime = self.read_file(remote, f, progress)
            os.replace(part, local)
        except BaseException:
            try:
                os.remove(part)
            except OSError:
                pass
            raise
        if mtime:
            ts = mtime.timestamp()
            os.utime(local, (ts, ts))
        return n

    def put(self, local, remote, progress=None):
        st = os.stat(local)
        with open(local, "rb") as f:
            return self.write_file(remote, f, datetime.datetime.fromtimestamp(st.st_mtime), progress=progress,
                                   size=st.st_size)
