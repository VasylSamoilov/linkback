# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""Serve local folders to the palmtop as LLRA drives (docs/protocols/laplink-ra.md §7: the palmtop's LLRA1 sends
these requests; we answer as a stock LLRA3 file server would).

A drive is a letter and a folder: FolderServer({"E": "/home/me/palm"}). Long or non-DOS names in the folder
appear as 8.3 aliases (NAME~1.EXT), stable for as long as the folder does not change. Paths never leave
the folder.
"""
import datetime
import logging
import os
import shutil
import struct

from .files import A_ARCH, A_DIR, A_HIDDEN, A_LABEL, A_RDONLY, A_SYSTEM, datetime_to_dos, dos_to_datetime

log = logging.getLogger("llra.server")

E_BADFN, E_NOFILE, E_NOPATH, E_TOOMANY, E_ACCESS, E_HANDLE = 1, 2, 3, 4, 5, 6
E_NOMORE, E_CURDIR, E_EXISTS = 0x12, 0x10, 0x50
OK_CHARS = set("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789!#$%&'()-@^_`{}~")


def dos_time(ts):
    return datetime_to_dos(datetime.datetime.fromtimestamp(ts))


def from_dos_time(time_w, date_w):
    dt = dos_to_datetime(time_w, date_w)
    return dt.timestamp() if dt else None


def is_83(name, extra=frozenset()):
    """A valid DOS name. `extra` = the characters the palmtop codepage has at 80h..FFh (DOS allows
    them in names, e.g. Cyrillic letters)."""
    if name in (".", ".."):
        return True
    ok = OK_CHARS | extra
    base, dot, ext = name.partition(".")
    return (1 <= len(base) <= 8 and len(ext) <= 3 and "." not in ext and set(base) <= ok
            and set(ext) <= ok)


def short_names(names, extra=frozenset(), fold=None):
    """{DOS name: real name} for one folder. fold: the codepage's substitution for letters it lacks
    (e.g. Ukrainian і -> i on a CP866 palmtop), applied before the 8.3 check."""
    out = {}
    ok = OK_CHARS | extra
    f = fold or (lambda s: s)
    taken = {f(n.upper()) for n in names if is_83(f(n.upper()), extra)}
    for n in sorted(names):
        up = f(n.upper())
        if is_83(up, extra) and up not in out:
            out[up] = n
    for n in sorted(names):
        up = f(n.upper())
        if is_83(up, extra) and out.get(up) == n:
            continue
        base, _, ext = up.rpartition(".") if "." in up.lstrip(".") else (up, "", "")
        clean = lambda s: "".join(c if c in ok else "_" for c in s if c not in " .")
        base, ext = clean(base) or "_", clean(ext)[:3]
        for i in range(1, 100000):
            tag = f"~{i}"
            cand = base[:8 - len(tag)] + tag + ("." + ext if ext else "")
            if cand not in out and cand not in taken:
                out[cand] = n
                break
    return out


def fcb_pattern(pat):
    """DOS wildcard match on 8.3 names, as findfirst does it (* ends a part, ? matches any char)."""
    base, _, ext = pat.upper().partition(".")
    def part(p, n):
        p = p.split("*")[0].ljust(n, "?") if "*" in p else p.ljust(n)
        return p[:n]
    return part(base, 8), part(ext, 3)


def fcb_match(fpat, name):
    base, _, ext = name.upper().partition(".")
    for p, s in ((fpat[0], base.ljust(8)), (fpat[1], ext.ljust(3))):
        for pc, sc in zip(p, s):
            if pc != "?" and pc != sc:
                return False
    return True


class Fail(Exception):
    def __init__(self, status):
        self.status = status


class FolderServer:
    def __init__(self, drives, read_only=False, cp=None, case="lower"):
        from .codepage import Codepage
        self.case = case
        self.roots = {k.upper(): os.path.realpath(v) for k, v in drives.items()}
        self.read_only = read_only
        self.cp = cp or Codepage("cp437")
        self.compress_active = False         # set by the session when both sides agreed (§8.2)
        self.printers = {}                   # LPT index 0..2 -> callable(bytes), see llra/printer.py
        # letters and symbols at 80h..FFh are valid in DOS names; box-drawing and the like are not
        self.extra = frozenset(ch for ch in self.cp.table[0x80:] if ch.isalnum())
        self.handles = {}
        self.next_handle = 5
        self.searches = {}
        self.next_search = 1

    @property
    def drives(self):
        return sorted(self.roots)

    # ---- paths
    def _resolve(self, dos, must_exist=True):
        """DOS path "E:\\DIR\\NAME" -> real path. Each part is matched against the folder's DOS names."""
        dos = dos.replace("/", "\\")
        if len(dos) < 2 or dos[1] != ":" or dos[0].upper() not in self.roots:
            raise Fail(E_NOPATH)
        root = self.roots[dos[0].upper()]
        parts = [p for p in dos[2:].split("\\") if p and p != "."]
        real = root
        for i, p in enumerate(parts):
            if p == "..":
                raise Fail(E_NOPATH)
            last = i == len(parts) - 1
            try:
                names = short_names(os.listdir(real), self.extra, self.cp.fold)
            except OSError:
                raise Fail(E_NOPATH)
            hit = names.get(p.upper())
            if hit is None:
                if last and not must_exist:
                    if not is_83(p.upper(), self.extra):
                        raise Fail(E_ACCESS)
                    if os.path.commonpath([os.path.realpath(real), root]) != root:
                        raise Fail(E_ACCESS)        # the folder is a link out of the drive
                    # a new name made by the palmtop: on Linux in the chosen case (default lower)
                    return os.path.join(real, p.lower() if self.case == "lower" else p.upper())
                raise Fail(E_NOFILE if last else E_NOPATH)
            real = os.path.join(real, hit)
            if not last and not os.path.isdir(real):
                raise Fail(E_NOPATH)
        if os.path.commonpath([os.path.realpath(real), root]) != root:
            raise Fail(E_ACCESS)
        return real

    def _attr(self, path, st=None):
        st = st or os.stat(path)
        a = A_DIR if os.path.isdir(path) else A_ARCH
        if not os.access(path, os.W_OK):
            a |= A_RDONLY
        if os.path.basename(path).startswith("."):
            a |= A_HIDDEN
        return a

    def _writable(self):
        if self.read_only:
            raise Fail(E_ACCESS)

    # ---- requests
    def handle(self, body, data):
        """One request body (+ data block) -> (reply body, reply data)."""
        if len(body) < 2:
            return struct.pack("<H", E_BADFN), b""
        op = (0x1000 if body[1] == 0x10 else 0x1100) | body[0]
        try:
            fn = getattr(self, f"op_{op:04x}", None)
            if fn is None:
                log.info("request %04x not served", op)
                return struct.pack("<H", op), b""     # unknown opcode: status = opcode (§7.5)
            r = fn(body, data)
            return (r if isinstance(r, tuple) else (r, b""))
        except Fail as e:
            return struct.pack("<H", e.status), b""
        except (struct.error, IndexError):
            log.warning("request %04x: body too short (%d bytes)", op, len(body))
            return struct.pack("<H", E_BADFN), b""
        except FileExistsError:
            return struct.pack("<H", E_ACCESS), b""
        except FileNotFoundError:
            return struct.pack("<H", E_NOFILE), b""
        except PermissionError:
            return struct.pack("<H", E_ACCESS), b""
        except OSError as e:
            log.warning("request %04x: %s", op, e)
            return struct.pack("<H", E_ACCESS), b""

    def _path(self, body, off=4):
        return self.cp.decode(body[off:].split(b"\0", 1)[0])

    def op_1101(self, body, data):           # rmdir
        self._writable()
        p = self._resolve(self._path(body))
        if not os.path.isdir(p):
            raise Fail(E_NOPATH)
        if os.listdir(p):
            raise Fail(E_ACCESS)
        os.rmdir(p)
        return struct.pack("<H", 0)

    def op_1103(self, body, data):           # mkdir
        self._writable()
        p = self._resolve(self._path(body), must_exist=False)
        if os.path.exists(p):
            raise Fail(E_ACCESS)
        os.mkdir(p)
        return struct.pack("<H", 0)

    def op_1105(self, body, data):           # chdir check
        dos = self._path(body)
        if dos.rstrip("\\")[2:] == "":
            return struct.pack("<H", 0)
        p = self._resolve(dos)
        return struct.pack("<H", 0 if os.path.isdir(p) else E_NOPATH)

    def _fh(self, h):
        f = self.handles.get(h)
        if f is None:
            raise Fail(E_HANDLE)
        return f

    def op_1106(self, body, data):           # close
        h, dev, t, d = struct.unpack_from("<HHHH", body, 2)
        f = self._fh(h)
        f.close()
        del self.handles[h]
        if dev & 0x4000:
            ts = from_dos_time(t, d)
            if ts:
                os.utime(f.name, (ts, ts))
        return struct.pack("<H", 0)

    def op_1107(self, body, data):           # commit
        self._fh(struct.unpack_from("<H", body, 2)[0]).flush()
        return struct.pack("<H", 0)

    def op_1108(self, body, data):           # read
        h, cnt, lo, hi = struct.unpack_from("<HHHH", body, 2)
        f = self._fh(h)
        f.seek(hi << 16 | lo)
        chunk = f.read(min(cnt, 0x800))
        if self.compress_active and len(chunk) >= 0x64:      # as the stock server compresses
            from .lzs import compress
            c = compress(chunk)
            if len(c) <= 0x7D0:
                return struct.pack("<HH", 0, len(c) | 0x8000), c
        return struct.pack("<HH", 0, len(chunk)), chunk

    def op_1109(self, body, data):           # write; count 0 sets the file size (DOS)
        self._writable()
        h, cnt, lo, hi = struct.unpack_from("<HHHH", body, 2)
        f = self._fh(h)
        pos = hi << 16 | lo
        if cnt & 0x8000 and self.compress_active:            # compressed write data
            from .lzs import decompress
            try:
                data = decompress(data[:cnt & 0x7FFF])
            except ValueError:
                raise Fail(E_ACCESS)
            cnt = len(data)
        if cnt == 0:
            f.truncate(pos)
            return struct.pack("<HH", 0, 0)
        f.seek(pos)
        f.write(data[:cnt])
        return struct.pack("<HH", 0, len(data[:cnt]))

    def op_110a(self, body, data):           # lock
        return struct.pack("<H", 0)

    op_110b = op_110a                        # unlock

    def op_110c(self, body, data):           # disk space: AX sectors/cluster, BX free, CX bytes/sector, DX total
        letter = chr(0x40 + body[2]) if body[2] else None
        root = self.roots.get(letter) or next(iter(self.roots.values()))
        u = shutil.disk_usage(root)
        spc, bps = 64, 512
        cl = spc * bps
        return struct.pack("<HHHHH", 0, spc, min(u.free // cl, 0xFFFE), bps, min(u.total // cl, 0xFFFE))

    def op_110e(self, body, data):           # set attributes
        self._writable()
        attr = struct.unpack_from("<H", body, 2)[0]
        p = self._resolve(self._path(body))
        mode = os.stat(p).st_mode
        os.chmod(p, (mode & ~0o222) if attr & A_RDONLY else (mode | 0o200))
        return struct.pack("<H", 0)

    def op_110f(self, body, data):           # get attributes
        p = self._resolve(self._path(body))
        st = os.stat(p)
        size = 0 if os.path.isdir(p) else st.st_size
        return struct.pack("<HHHH", 0, self._attr(p, st), size >> 16, size & 0xFFFF)

    def op_1111(self, body, data):           # rename
        self._writable()
        old = self._resolve(self._path(body, 4))
        new_dos = self._path(body, 0x54)
        new = self._resolve(new_dos, must_exist=False)
        if os.path.exists(new):
            raise Fail(E_ACCESS)
        os.rename(old, new)
        return struct.pack("<H", 0)

    def op_1113(self, body, data):           # delete, wildcards allowed (FCB delete semantics)
        self._writable()
        dos = self._path(body)
        d, _, pat = dos.rpartition("\\")
        folder = self._resolve(d + "\\" if len(d) == 2 else d)
        names = short_names(os.listdir(folder), self.extra, self.cp.fold)
        fp = fcb_pattern(pat)
        hits = [os.path.join(folder, r) for n, r in names.items() if fcb_match(fp, n)
                and os.path.isfile(os.path.join(folder, r))]
        hits = [h for h in hits if os.access(h, os.W_OK)]          # read-only files are skipped
        if not hits:
            raise Fail(E_NOFILE)
        for h in hits:
            os.remove(h)
        return struct.pack("<H", 0)

    def _open_reply(self, path, handle):
        st = os.stat(path)
        t, d = dos_time(st.st_mtime)
        base = os.path.basename(path)
        alias = next((k for k, v in short_names(os.listdir(os.path.dirname(path)), self.extra,
                                                self.cp.fold).items()
                      if v == base), base.upper())
        name = self.cp.encode(alias)[:12]
        r = bytearray(0x3B)
        struct.pack_into("<HBHHI", r, 0, 0, self._attr(path, st), t, d, st.st_size)
        r[0x0B:0x0B + len(name)] = name
        struct.pack_into("<H", r, 0x39, handle)
        return bytes(r)

    def _new_handle(self, f):
        if len(self.handles) >= 15:
            f.close()
            raise Fail(E_TOOMANY)
        h = self.next_handle
        self.next_handle = self.next_handle + 1 if self.next_handle < 0xFFF0 else 5
        self.handles[h] = f
        return h

    def _open(self, body, action, attr, mode):
        dos = self._path(body)
        if action & 1:                       # open an existing file
            p = self._resolve(dos)
            if os.path.isdir(p):
                raise Fail(E_ACCESS)
            m = mode & 3
            if m == 3:
                m = 2
            if m and self.read_only:
                raise Fail(E_ACCESS)
            f = open(p, {0: "rb", 1: "r+b", 2: "r+b"}[m])
        elif action & 0x12:                  # create or truncate
            self._writable()
            p = self._resolve(dos, must_exist=False)
            if os.path.isdir(p):
                raise Fail(E_ACCESS)
            f = open(p, "w+b")               # a read-only attr is not applied: the file stays writable
        else:
            raise Fail(E_ACCESS)
        return self._open_reply(p, self._new_handle(f))

    def op_1116(self, body, data):           # open
        return self._open(body, *struct.unpack_from("<HHH", body, 0x54))

    def op_1117(self, body, data):           # create
        return self._open(body, *struct.unpack_from("<HHH", body, 0x54))

    def op_112e(self, body, data):           # extended open: action/attr/mode as given
        action, attr, mode = struct.unpack_from("<HHH", body, 0x54)
        dos = self._path(body)
        try:
            exists = os.path.exists(self._resolve(dos))
        except Fail:
            exists = False
        if exists and action & 0x0F == 1:
            return self._open(body, 1, attr, mode)
        if exists and action & 0x0F == 2:
            return self._open(body, 0x12, attr, mode)
        if not exists and action & 0xF0 == 0x10:
            return self._open(body, 0x12, attr, mode)
        raise Fail(E_NOFILE if not exists else E_ACCESS)

    def _find_reply(self, sid, idx, attr, name, path):
        st = os.stat(path)
        t, d = dos_time(st.st_mtime)
        r = bytearray(0x2D)
        r[2] = 0x80 | (sid & 0x7F)          # DTA[0]: our search tag
        struct.pack_into("<HH", r, 3, sid, idx)
        r[0x17] = attr
        struct.pack_into("<HHI", r, 0x18, t, d, 0 if attr & A_DIR else st.st_size)
        n = self.cp.encode(name)[:12]
        r[0x20:0x20 + len(n)] = n
        return bytes(r)

    def _next(self, sid, idx):
        s = self.searches.get(sid)
        if s is None:
            raise Fail(E_NOMORE)
        _, entries = s
        if idx < len(entries):
            dosname, real, attr = entries[idx]
            return self._find_reply(sid, idx + 1, attr, dosname, real)
        self.searches.pop(sid, None)
        raise Fail(E_NOMORE)

    def op_111b(self, body, data):           # findfirst
        want = struct.unpack_from("<H", body, 2)[0]
        dos = self._path(body)
        d, _, pat = dos.rpartition("\\")
        if want & A_LABEL and want != 0x3F and not want & A_DIR:
            raise Fail(E_NOFILE)             # no volume labels
        folder = self._resolve(d + "\\" if len(d) == 2 else d)
        fp = fcb_pattern(pat or "*.*")
        entries = []
        if len(d) > 2 and fcb_match(fp, "."):
            entries.append((".", folder, A_DIR))
            entries.append(("..", os.path.dirname(folder), A_DIR))
        for dosname, real in sorted(short_names(os.listdir(folder), self.extra, self.cp.fold).items()):
            rp = os.path.join(folder, real)
            try:
                attr = self._attr(rp)
            except OSError:
                continue
            if attr & (A_DIR | A_HIDDEN | A_SYSTEM) & ~want:
                continue
            if fcb_match(fp, dosname):
                entries.append((dosname, rp, attr))
        if not entries:
            raise Fail(E_NOFILE)
        sid = self.next_search
        self.next_search = self.next_search % 0x7FFF + 1
        self.searches[sid] = (folder, entries)
        if len(self.searches) > 64:
            self.searches.pop(next(iter(self.searches)))
        return self._next(sid, 0)

    def op_111c(self, body, data):           # findnext: DTA[0..14h] as we gave it
        sid, idx = struct.unpack_from("<HH", body, 3)
        return self._next(sid, idx)

    def op_1121(self, body, data):           # seek from end
        h, cx, dx = struct.unpack_from("<HHH", body, 2)
        f = self._fh(h)
        off = (cx << 16 | dx)
        if off & 0x80000000:
            off -= 1 << 32
        f.seek(0, 2)
        pos = max(0, f.tell() + off)
        return struct.pack("<HHH", 0, pos >> 16, pos & 0xFFFF)

    def op_1184(self, body, data):           # open files count
        return struct.pack("<H", len(self.handles))

    def op_1190(self, body, data):           # suspend / resume: nothing to do here
        return struct.pack("<H", 0)

    op_1191 = op_1190

    def op_1001(self, body, data):           # beep
        log.info("the palmtop asks us to beep")
        return struct.pack("<H", 0)

    def op_1002(self, body, data):           # query a peer flag; its meaning is unknown: 0
        return struct.pack("<H", 0)

    def op_1009(self, body, data):           # data for the Windows UI: accepted
        return struct.pack("<H", 0)

    def op_1182(self, body, data):           # drive info for the UI
        i = struct.unpack_from("<H", body, 2)[0] if len(body) >= 4 else 0
        letter = chr(0x41 + i) if i < 26 else "?"
        if letter not in self.roots:
            return struct.pack("<HBBBB", 0, i, 0, 0, 1) + b"\0\0\0"
        # type 3 = network drive; then X and two ASCIIZ strings (folder, label)
        root = self.cp.encode(os.path.basename(self.roots[letter]) or "/")[:40]
        return struct.pack("<HBBBB", 0, i, 3, 0, 1) + b"\0" + root + b"\0" + b"\0"

    # ---- printers (1180 write, 1183 status): the palmtop prints to a printer we offer
    def op_1180(self, body, data):
        idx, count = struct.unpack_from("<HH", body, 2) if len(body) >= 6 else (0, 0)
        out = self.printers.get(idx) if self.printers else None
        if out is None:
            return struct.pack("<HH", 0x0900, count)        # open failed: 09xxh, nothing written
        chunk = body[6:6 + count]
        try:
            out(chunk)
        except OSError:
            return struct.pack("<HH", 0x0800, count)        # write failed: 08xxh
        return struct.pack("<HH", 0, 0)                     # +2 = bytes NOT written

    def op_1183(self, body, data):
        return struct.pack("<H", 0)                         # as the stock server: always ready

    def request(self, body, data=b""):
        """Session-like interface, so llra.files.Palmtop can drive a local folder directly:
        (status, reply body, reply data)."""
        reply, rdata = self.handle(body, data)
        st = struct.unpack_from("<H", reply, 0)[0] if len(reply) >= 2 else 0xFFFF
        return st, reply, rdata

    def close_all(self):
        for f in self.handles.values():
            f.close()
        self.handles.clear()
