# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""The server role: Total Commander's port connection client (Net > Port connection, Client) browses
our folders as drives. It behaves as TC 6.58's own server does (idle loop, request dispatcher;
docs/protocols/totalcmd-portconnect.md §5).

Paths arrive as DOS paths, "C:\\DIR\\FILE.TXT". A served folder is a drive letter. In short-name mode
(the client sent "CONNECT S", as TC on Windows 3.x does) names are 8.3: long or non-DOS names show as
NAME~1.EXT aliases, by the same rules as llra's served drives. Otherwise names go as they are, in the
chosen codepage; a name the codepage cannot carry shows as its alias.
"""
import errno
import fnmatch
import logging
import os
import time

from llra.server import fcb_match, fcb_pattern, is_83, short_names
from . import frame as fr
from .protocol import (A_ARCH, A_DIR, A_RDONLY, Channel, Entry, LinkError, TcError, Utf8Names, dos_stamp,
                       format_listing, from_dos_stamp, resume_check, resume_offset)

log = logging.getLogger("tcport.server")

E_NOFILE, E_NOPATH, E_ACCESS, E_NOTSAME, E_WRITE = 2, 3, 5, 17, 101


class Fail(Exception):
    def __init__(self, code):
        self.code = code


def os_code(e):
    """An OSError as the IOResult TC would report."""
    if isinstance(e, Fail):
        return e.code
    n = getattr(e, "errno", None)
    if n == errno.ENOENT:
        return E_NOFILE
    if n in (errno.ENOTDIR,):
        return E_NOPATH
    if n == errno.EXDEV:
        return E_NOTSAME
    if n in (errno.ENOSPC, errno.EIO, errno.EDQUOT):
        return E_WRITE
    return E_ACCESS


class FolderServer:
    """drives: {letter: folder}. case: how names created here are written on the Linux side in
    short-name mode ("lower" or "upper"; long names are kept as sent)."""

    def __init__(self, link, drives, cp, read_only=False, case="lower", reply=10.0, wait_every=1.0,
                 utf8=True):
        self.ch = Channel(link, cp, reply)
        self.base_cp = cp
        self.allow_utf8 = utf8
        self.utf8 = False
        self.md5_path = None
        self.link = link
        self.roots = {k.upper(): os.path.realpath(v) for k, v in drives.items()}
        self.read_only = read_only
        self.case = case
        self.wait_every = wait_every
        self.short = False
        self.connected = False
        self.stopped = False
        self.on_event = None            # callable(text) for the CLI's status lines
        self._reset_upload()
        self.resume = 0
        self.rnfr = None

    @property
    def cp(self):
        return self.ch.cp

    def _event(self, text):
        log.info("%s", text)
        if self.on_event:
            self.on_event(text)

    def _reset_upload(self):
        self.put_name = None
        self.put_time = -1
        self.put_attr = -1

    # ---- names
    def _extra(self):
        cp = self.cp
        return frozenset(ch for ch in cp.table[0x80:] if ch.isalnum())

    def _aliases(self, folder):
        """{name as the client sees it: real name} for one folder."""
        try:
            names = os.listdir(folder)
        except OSError as e:
            raise Fail(E_NOPATH) from e
        alias = short_names(names, self._extra(), self.cp.fold)
        if self.short:
            return alias
        out = {}
        back = {v: k for k, v in alias.items()}
        for n in sorted(names):
            out[n if self.cp.can_encode(n) else back[n]] = n
        return out

    def _find(self, folder, name):
        """The real name in folder for a name from the client, or None."""
        try:
            names = os.listdir(folder)
        except OSError as e:
            raise Fail(E_NOPATH) from e
        if name in names:
            return name
        up = name.upper()
        for n in names:
            if n.upper() == up:
                return n
        alias = short_names(names, self._extra(), self.cp.fold)
        return alias.get(up)

    def _split(self, path):
        p = path.replace("/", "\\")
        if len(p) < 2 or p[1] != ":" or p[0].upper() not in self.roots:
            raise Fail(E_NOPATH)
        parts = [x for x in p[2:].split("\\") if x]
        if any(x in (".", "..") or "\0" in x or ":" in x for x in parts):
            raise Fail(E_NOPATH)
        return self.roots[p[0].upper()], parts

    def resolve(self, path, new=False, folder_only=False):
        """The Linux path for a DOS path. new: the last part may not exist yet (it is then named as the
        client gave it, in our case for short names). folder_only: a missing last part is "path not
        found" (3), as for a directory search."""
        folder, parts = self._split(path)
        root = folder
        for i, part in enumerate(parts):
            real = self._find(folder, part)
            last = i == len(parts) - 1
            if real is None:
                if new and last:
                    real = part.lower() if self.short and self.case == "lower" else part
                else:
                    raise Fail(E_NOFILE if last and not folder_only else E_NOPATH)
            folder = os.path.join(folder, real)
            if not last and not os.path.isdir(folder):
                raise Fail(E_NOPATH)
        if os.path.commonpath([os.path.realpath(folder), root]) != root:
            raise Fail(E_ACCESS)            # a link out of the served folder (as llra's served drives)
        return folder

    def _writable(self):
        if self.read_only:
            raise Fail(E_ACCESS)

    @staticmethod
    def _attr(st, path):
        import stat as S
        a = A_DIR if S.S_ISDIR(st.st_mode) else A_ARCH
        if not os.access(path, os.W_OK):
            a |= A_RDONLY
        return a

    # ---- listing
    def listing(self, arg, tick):
        """The LIST reply data for "dir\\mask": cut at the last backslash; an empty
        dir part or "\\" gives the drive list; mask "" or "*.*" = everything, else matching files plus
        all directories. tick() is called now and then (it sends WAIT)."""
        arg = arg.replace("/", "\\")
        head, sep, mask = arg.rpartition("\\")
        dirpart = head + sep
        if dirpart in ("", "\\"):
            return [Entry(f"{d}:", 0, -2, A_DIR) for d in sorted(self.roots)]
        folder = self.resolve(dirpart, folder_only=True)
        if not os.path.isdir(folder):
            raise Fail(E_NOPATH)
        every = mask in ("", "*.*", "*")
        fpat = fcb_pattern(mask) if not every else None
        out = []
        for shown, real in sorted(self._aliases(folder).items()):
            tick()
            full = os.path.join(folder, real)
            try:
                st = os.stat(full)
            except OSError:
                continue
            attr = self._attr(st, full)
            if not every and not attr & A_DIR:
                if is_83(shown.upper(), self._extra()):
                    if not fcb_match(fpat, shown):
                        continue
                elif not fnmatch.fnmatchcase(shown.upper(), mask.upper()):
                    continue
            size = 0 if attr & A_DIR else st.st_size
            out.append(Entry(shown, size, dos_stamp(st.st_mtime), attr))
        return out

    # ---- the loop
    def serve(self, until=None):
        """Serve commands until stop() or `until` seconds without a command (None: forever)."""
        while not self.stopped:
            if not self.link.idle_poll(until if until is not None else 1.0):
                if until is not None:
                    return
                continue
            r, seq, data = self.link.receive(fr.SEQ_LINE)
            if r != fr.R_OK:
                log.debug("command frame failed (result %d)", r)
                continue
            line = self.cp.decode(data)
            log.debug("< %s", line)
            try:
                self.dispatch(line)
            except LinkError as e:
                self._event(f"link: {e}")
            except (TcError, OSError) as e:
                self._event(f"{line.split(' ', 1)[0]}: {e}")
            except Exception as e:      # one bad command must not end the server
                log.exception("command %r", line)
                self._event(f"{line.split(' ', 1)[0]}: {e}")

    def stop(self):
        self.stopped = True

    def reply(self, text):
        self.ch.send_line(text)

    def dispatch(self, line):
        """Commands as TC's dispatcher compares them: case-sensitive prefixes. APUT and
        AGET are handled exactly as PUT and GET there."""
        cmd, _, arg = line.partition(" ")
        if line == "REST ?":
            return self.do_REST_query()
        cmd = {"APUT": "PUT", "AGET": "GET"}.get(cmd, cmd)
        h = getattr(self, "do_" + cmd, None) if cmd.isalnum() and cmd.isupper() else None
        if h is None:
            log.info("unknown command %r", line)
            self.link.unknown_signal()
            return
        return h(arg)

    def do_CONNECT(self, arg):
        """CONNECT: " S" asks for 8.3 names; we answer "OK S" then. We have long names, so
        a plain CONNECT gets "OK". " U" (TC 11.x on NT) asks for UTF-8 names: TC 11.58's server
        (TOTALCMD.EXE 0x5523CD..0x55242F, reply 0x55167C) switches the connection to code page 65001 and
        adds " U" to its OK; we do the same unless utf8 is off. The reply itself is already in UTF-8
        (ASCII anyway)."""
        self.short = "S" in arg
        self.utf8 = self.allow_utf8 and "U" in arg
        self.ch.cp = Utf8Names(self.base_cp) if self.utf8 else self.base_cp
        self.connected = True
        self.resume = 0
        self.md5_path = None
        self._reset_upload()
        self.reply("OK" + (" S" if self.short else "") + (" U" if self.utf8 else ""))
        self._event("client connected" + (" (8.3 names)" if self.short else "")
                    + (" (UTF-8 names)" if self.utf8 else ""))

    def do_XMD5(self, arg):
        """XMD5 path: TC 11.58 starts hashing the file in a thread, no reply (0x55126C). We only remember
        the path; GETMD5 does the work."""
        p = arg.strip()
        if len(p) >= 2 and p[0] == p[-1] == '"':
            p = p[1:-1]
        self.md5_path = p

    def do_GETMD5(self, arg):
        """GETMD5: WAIT once a second while hashing, then MD5=<32 upper-case hex digits>, or ERROR: OPEN
        / ERROR: READ (0x551318; hex digits from the table at 0x84CEB0, "0123456789ABCDEF")."""
        import hashlib
        path, self.md5_path = self.md5_path, None
        try:
            if path is None:
                raise Fail(E_NOFILE)
            f = open(self.resolve(path), "rb")
        except (Fail, OSError):
            self.reply("ERROR: OPEN")
            return
        h = hashlib.md5()
        last = time.monotonic()
        try:
            with f:
                while True:
                    chunk = f.read(0x10000)
                    if not chunk:
                        break
                    h.update(chunk)
                    if time.monotonic() - last >= self.wait_every:
                        self.reply("WAIT")
                        last = time.monotonic()
        except OSError:
            self.reply("ERROR: READ")
            return
        self.reply("MD5=" + h.hexdigest().upper())

    def do_PUT(self, arg):
        """Remember the target; it must have ':' at position 2."""
        self._reset_upload()
        self.put_name = arg if len(arg) >= 2 and arg[1] == ":" else None

    def do_TIME(self, arg):
        # TC 11.58's server takes a trailing "+" as a flag to its time conversion (0x551B88..0x551C07);
        # only its USB DETAILS line sends one. We ignore the flag.
        try:
            self.put_time = int(arg.rstrip("+"))
        except ValueError:
            self.put_time = -1

    def do_ATTR(self, arg):
        try:
            self.put_attr = int(arg)
        except ValueError:
            self.put_attr = -1

    def do_REST_query(self):
        """REST ? -> REST=n (where a resumed upload starts) or REST ERROR n."""
        try:
            if self.put_name is None:
                raise Fail(E_NOFILE)
            path = self.resolve(self.put_name)
            if not os.path.isfile(path):
                raise Fail(E_NOFILE)
            self.resume = resume_offset(os.path.getsize(path))
            self.reply(f"REST={self.resume}")
        except (Fail, OSError) as e:
            self.resume = 0
            self.reply(f"REST ERROR {os_code(e)}")

    def do_REST(self, arg):
        try:
            self.resume = max(0, int(arg))
        except ValueError:
            self.resume = 0

    def do_SIZE(self, arg):
        """The upload itself: n bytes in blocks, then time and attributes.
        No reply on the wire. We abort the stream (expected seq -1) when we cannot write."""
        name, start = self.put_name, self.resume
        stamp, attr = self.put_time, self.put_attr
        self._reset_upload()
        self.resume = 0
        try:
            size = int(arg)
        except ValueError:
            return
        f = None
        path = None
        try:
            if name is None:
                raise Fail(E_NOFILE)
            self._writable()
            path = self.resolve(name, new=True)
            if os.path.isdir(path):
                raise Fail(E_ACCESS)
            if start and os.path.isfile(path):
                f = open(path, "r+b")
                f.seek(start)
            else:
                start = 0
                f = open(path, "wb")
        except (Fail, OSError) as e:
            self._event(f"upload {name}: refused ({os_code(e)})")
            if size > start:
                self.ch.abort_requested = True
                self.ch.recv_stream(lambda d: None, start, size)
                self.ch.abort_requested = False
            return
        check = resume_check(f, start) if start else None
        try:
            ok = self.ch.recv_stream(f.write, start, size, check_first=check)
        finally:
            f.close()
        if ok:
            self._apply(path, stamp, attr)
        self._event(f"upload {name}: {'OK' if ok else 'FAILED'} ({size} bytes)")

    def _apply(self, path, stamp, attr):
        if stamp != -1:
            t = from_dos_stamp(stamp)
            if t is not None:
                os.utime(path, (t, t))
        if attr != -1 and attr & A_RDONLY:
            os.chmod(path, os.stat(path).st_mode & ~0o222)

    def do_GET(self, arg):
        """GET: FILE ERROR n, or [REST pos] TIME n ATTR n SIZE n, then the blocks from pos."""
        start = self.resume
        self.resume = 0
        try:
            path = self.resolve(arg)
            if os.path.isdir(path):
                raise Fail(E_ACCESS)
            f = open(path, "rb")
        except (Fail, OSError) as e:
            self.reply(f"FILE ERROR {os_code(e)}")
            return
        with f:
            st = os.fstat(f.fileno())
            size = st.st_size
            start = min(start, size)
            if start:
                self.reply(f"REST {start}")
            self.reply(f"TIME {dos_stamp(st.st_mtime)}")
            self.reply(f"ATTR {self._attr(st, path)}")
            self.reply(f"SIZE {size}")
            ok = self.ch.send_stream(f, start, size)
        self._event(f"download {arg}: {'OK' if ok else 'FAILED'}")

    def do_LIST(self, arg):
        last = [time.monotonic()]

        def tick():
            now = time.monotonic()
            if now - last[0] >= self.wait_every:
                self.reply("WAIT")
                last[0] = now
        try:
            entries = self.listing(arg, tick)
        except (Fail, OSError) as e:
            self.reply(f"DIR ERROR {os_code(e)}")
            return
        data = format_listing(entries, self.cp)
        self.reply(f"SIZE {len(data)}")
        self.ch.send_stream(_Bytes(data), 0, len(data))

    def _simple(self, what, fn, err="FILE ERROR"):
        try:
            self._writable()
            fn()
        except (Fail, OSError) as e:
            self.reply(f"{err} {os_code(e)}")
            return
        self.reply("OK")
        self._event(what)

    def do_DEL(self, arg):
        def rm():
            path = self.resolve(arg)
            if os.path.isdir(path):
                raise Fail(E_ACCESS)
            os.remove(path)
        self._simple(f"deleted {arg}", rm)

    def do_MD(self, arg):
        self._simple(f"made {arg}", lambda: os.mkdir(self.resolve(arg, new=True)), "DIR ERROR")

    def do_RD(self, arg):
        def rd():
            path = self.resolve(arg)
            if not os.path.isdir(path):
                raise Fail(E_NOPATH)
            os.rmdir(path)
        self._simple(f"removed {arg}", rd, "DIR ERROR")

    def do_RNFR(self, arg):
        self.rnfr = arg

    def do_RNTO(self, arg):
        old, self.rnfr = self.rnfr, None

        def ren():
            if old is None:
                raise Fail(E_NOFILE)
            src = self.resolve(old)
            dst = self.resolve(arg, new=True)
            if os.path.exists(dst) and os.path.normcase(dst) != os.path.normcase(src):
                raise Fail(E_ACCESS)
            if os.path.dirname(src) != os.path.dirname(dst) and old[:2].upper() != arg[:2].upper():
                raise Fail(E_NOTSAME)
            os.rename(src, dst)
        self._simple(f"renamed {old} to {arg}", ren, "RENAME ERROR")


class _Bytes:
    def __init__(self, data):
        self.data, self.pos = data, 0

    def seek(self, pos):
        self.pos = pos

    def read(self, n):
        out = self.data[self.pos:self.pos + n]
        self.pos += len(out)
        return out
