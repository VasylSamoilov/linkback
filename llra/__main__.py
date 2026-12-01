# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""Browse and copy files on an HP 200LX running LapLink Remote Access (LLRA), over the serial cable.

    python3 -m llra -p /dev/ttyUSB0 drives
    python3 -m llra -p /dev/ttyUSB0 ls C:\\_DAT
    python3 -m llra -p /dev/ttyUSB0 get C:\\_DAT\\APPT.ADB .
    python3 -m llra -p /dev/ttyUSB0 put notes.txt C:\\NOTES.TXT
    python3 -m llra -p /dev/ttyUSB0 --serve E=~/palm serve
    python3 -m llra -p dosbox:127.0.0.1:7101 ls C:\\      (a DOSBox-X nullmodem port)
    python3 -m llra -p parport:/dev/parport0 drives       (the LapLink parallel cable, 4-BIT; untested)

On the palmtop: from the DOS prompt run D:\\BIN\\LLRAW (wired COM1), or start the Server application
(after D:\\BIN\\LLRAS.BAT) set to Wire. Several commands can be given in one call, separated by ";".
"""
import argparse
import logging
import os
import sys
import time

from .files import A_ARCH, A_DIR, A_HIDDEN, A_RDONLY, A_SYSTEM, DosError, Palmtop, dos_path, local_name_check
from .link import CK_CRC, CK_FLETCHER, Link, LinkReset
from .codepage import Codepage
from .parport import PortError
from .server import FolderServer
from .session import Session, SessionError
from .transport import open_transport

ATTRS = {"r": A_RDONLY, "h": A_HIDDEN, "s": A_SYSTEM, "a": A_ARCH}


def fmt_attr(a):
    return "".join(c.upper() if a & bit else "-" for c, bit in (("d", A_DIR), ("r", A_RDONLY), ("h", A_HIDDEN),
                                                                  ("s", A_SYSTEM), ("a", A_ARCH)))


def join(dirpath, name):
    return dirpath.rstrip("\\") + "\\" + name


def progress_printer(name):
    """progress(done, total) for a copy: one updating line on stderr (also tcport's)."""
    start = time.monotonic()

    def show(done, total):
        rate = done / max(time.monotonic() - start, 1e-3)
        tot = f"/{total}" if total else ""
        print(f"\r{name}: {done}{tot} bytes, {rate:.0f} B/s", end="", file=sys.stderr, flush=True)
    return show


class Shell:
    def __init__(self, pt: Palmtop, out=sys.stdout, case="lower"):
        self.pt = pt
        self.out = out
        self.cwd = None
        self.case = case

    def local_name(self, dosname):
        """A palmtop (DOS, upper-case) name as a Linux file name: Unicode, in the chosen case."""
        local_name_check(dosname)
        return dosname.lower() if self.case == "lower" else dosname

    def p(self, *a):
        print(*a, file=self.out)

    def path(self, arg):
        arg = arg.replace("/", "\\")
        if len(arg) >= 2 and arg[1] == ":":
            return dos_path(arg)
        if self.cwd is None:
            raise ValueError(f"{arg!r}: give the palmtop drive, e.g. C:\\{arg}, or cd first")
        if arg.startswith("\\"):
            return self.cwd[:2] + arg
        return join(self.cwd, arg)

    # ---- commands
    def do_drives(self):
        for d, cwd in sorted(self.pt.drives.items()):
            self.p(f"{d}:  current directory {cwd}")

    def do_ls(self, path=None):
        path = self.path(path) if path else self.cwd
        if path is None:
            raise ValueError("ls needs a path")
        entries = self.pt.listdir(path)
        for e in sorted(entries, key=lambda e: (not e.is_dir, e.name)):
            when = e.mtime.strftime("%Y-%m-%d %H:%M") if e.mtime else "?"
            size = "<DIR>" if e.is_dir else str(e.size)
            self.p(f"{fmt_attr(e.attr)} {size:>10} {when} {e.name}")
        self.p(f"{len(entries)} entries")

    def do_cd(self, path):
        p = self.path(path)
        if not self.pt.isdir(p):
            raise ValueError(f"{p}: not a directory")
        self.cwd = p.rstrip("\\") if len(p.rstrip("\\")) > 2 else p[:2] + "\\"

    def do_pwd(self):
        self.p(self.cwd or "(none)")

    def _progress(self, name):
        return progress_printer(name)

    def _get_one(self, remote, local):
        n = self.pt.get(remote, local, self._progress(remote))
        print(file=sys.stderr)
        self.p(f"{remote} -> {local} ({n} bytes)")

    def do_get(self, *args):
        rec = "-r" in args
        args = [a for a in args if a != "-r"]
        if not args:
            raise ValueError("get [-r] REMOTE [LOCAL]")
        remote = self.path(args[0])
        local = args[1] if len(args) > 1 else "."
        if rec and self.pt.isdir(remote):
            top = remote.rstrip("\\").rsplit("\\", 1)[-1]
            base = os.path.join(local, self.local_name(top if ":" not in top else remote[0])) \
                if os.path.isdir(local) else local
            self._get_tree(remote, base)
            return
        if any(c in remote for c in "*?"):
            d = remote.rsplit("\\", 1)[0]
            for e in self.pt.listdir(remote):
                if not e.is_dir:
                    self._get_one(join(d, e.name), os.path.join(local, self.local_name(e.name)))
            return
        if os.path.isdir(local):
            local = os.path.join(local, self.local_name(remote.rsplit("\\", 1)[-1].upper()))
        self._get_one(remote, local)

    def _get_tree(self, remote, local):
        os.makedirs(local, exist_ok=True)
        for e in self.pt.listdir(remote):
            if e.name in (".", ".."):
                continue
            r = join(remote, e.name)
            if e.is_dir:
                self._get_tree(r, os.path.join(local, self.local_name(e.name)))
            elif not e.attr & 8:
                self._get_one(r, os.path.join(local, self.local_name(e.name)))

    def _put_one(self, local, remote):
        n = self.pt.put(local, remote, self._progress(local))
        print(file=sys.stderr)
        self.p(f"{local} -> {remote} ({n} bytes)")

    def do_put(self, *args):
        rec = "-r" in args
        args = [a for a in args if a != "-r"]
        if len(args) < 1:
            raise ValueError("put [-r] LOCAL [REMOTE]")
        local = args[0]
        remote = self.path(args[1]) if len(args) > 1 else self.cwd
        if remote is None:
            raise ValueError("put needs a palmtop path")
        if os.path.isdir(local):
            if not rec:
                raise ValueError(f"{local} is a directory: use put -r")
            if self.pt.isdir(remote):
                remote = join(remote, dos_name(os.path.basename(os.path.abspath(local)), self.pt.cp))
            self._put_tree(local, remote)
            return
        if self.pt.isdir(remote):
            remote = join(remote, dos_name(os.path.basename(local), self.pt.cp))
        self._put_one(local, remote)

    def _put_tree(self, local, remote):
        if not self.pt.isdir(remote):
            self.pt.mkdir(remote)
        aliases = {v: k for k, v in dos_names(os.listdir(local), self.pt.cp).items()}
        for name in sorted(os.listdir(local)):
            lp = os.path.join(local, name)
            rp = join(remote, aliases[name])
            if os.path.isdir(lp):
                self._put_tree(lp, rp)
            else:
                self._put_one(lp, rp)

    def do_rm(self, *paths):
        for a in paths:
            self.pt.delete(self.path(a))

    def do_mkdir(self, *paths):
        for a in paths:
            self.pt.mkdir(self.path(a))

    def do_rmdir(self, *paths):
        for a in paths:
            self.pt.rmdir(self.path(a))

    def do_mv(self, old, new):
        o, n = self.path(old), self.path(new)
        if self.pt.isdir(n):
            n = join(n, o.rsplit("\\", 1)[-1])
        self.pt.rename(o, n)

    def do_attrib(self, path, *changes):
        p = self.path(path)
        a, size = self.pt.getattr(p)
        if changes:
            for ch in changes:
                if len(ch) != 2 or ch[0] not in "+-" or ch[1].lower() not in ATTRS:
                    raise ValueError(f"{ch!r}: use +r -r +h -h +s -s +a -a")
                bit = ATTRS[ch[1].lower()]
                a = a | bit if ch[0] == "+" else a & ~bit
            self.pt.setattr(p, a & 0x27)
            a, size = self.pt.getattr(p)
        self.p(f"{fmt_attr(a)} {size:>10} {p}")

    def do_df(self, drive=None):
        drives = [drive] if drive else sorted(self.pt.drives)
        for d in drives:
            try:
                free, total = self.pt.diskfree(d)
                self.p(f"{d[0].upper()}:  {free:>12} free of {total:>12} bytes")
            except DosError as e:
                self.p(f"{d[0].upper()}:  {e}")

    def do_cat(self, path):
        self.pt.read_file(self.path(path), _Bytes(self.out, self.pt.cp))
        self.out.flush()

    def do_help(self):
        self.p("drives | ls [PATH] | cd PATH | pwd | cat FILE | get [-r] REMOTE [LOCAL] | put [-r] LOCAL [REMOTE]\n"
               "rm FILE... (wildcards) | mkdir DIR... | rmdir DIR... | mv OLD NEW | attrib FILE [+r -h ...]\n"
               "df [DRIVE] | quit")

    def run(self, words):
        cmd, args = words[0].lower(), words[1:]
        fn = getattr(self, "do_" + cmd, None)
        if fn is None:
            raise ValueError(f"unknown command {cmd!r} (try help)")
        fn(*args)


class _Bytes:
    """cat: palmtop text through its codepage (the file itself is not changed)."""

    def __init__(self, out, cp):
        self.out, self.cp = out, cp

    def write(self, b):
        self.out.write(self.cp.glyphs(b).replace("\r\n", "\n"))


def dos_names(names, cp):
    """{8.3 name: Linux name} for a set of Linux names, by the same rules as the folders we serve:
    upper case, letters the codepage lacks folded (і -> i), the rest as NAME~1.EXT aliases."""
    from .server import short_names
    extra = frozenset(ch for ch in cp.table[0x80:] if ch.isalnum())
    return short_names(names, extra, cp.fold)


def dos_name(name, cp):
    return next(k for k, v in dos_names([name], cp).items() if v == name)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="llra", description=__doc__.split("\n\n")[0])
    ap.add_argument("-p", "--port", help="serial device, pyserial URL, dosbox:HOST:PORT, or a parallel port "
                                         "for the LapLink cable: parport:/dev/parport0 (Linux), lpt:0x378 "
                                         "(Windows, InpOut32)")
    ap.add_argument("--realtime", action="store_true",
                    help="parallel cable: ask for SCHED_FIFO and locked memory (Linux) or high priority "
                         "(Windows), if permitted, so a frame is not interrupted")
    ap.add_argument("--name", default="LINUX", help="our computer name as the palmtop shows it")
    ap.add_argument("--max-baud", type=int, default=115200, choices=[19200, 38400, 57600, 115200],
                    help="top speed we offer (the link starts at 19200)")
    ap.add_argument("--fletcher", action="store_true", help="ask for Fletcher-16 instead of CRC-16")
    ap.add_argument("--timeout", type=float, default=60, help="seconds to wait for the palmtop")
    ap.add_argument("--password", default="", help="the palmtop's cable password, if CableSecurity is on")
    ap.add_argument("--serve", action="append", default=[], metavar="LETTER=FOLDER",
                    help="offer a local folder to the palmtop as a drive (repeatable), e.g. E=~/palm")
    ap.add_argument("--read-only", action="store_true", help="the palmtop may not change served folders")
    ap.add_argument("--printer", action="append", default=[], metavar="LPTn=TARGET",
                    help="a printer for the palmtop: LPT1=FILE, LPT1='|lp -o raw' or LPT1=- (repeatable)")
    ap.add_argument("--compress", action="store_true",
                    help="offer LZS compression (used only if the palmtop runs LLRA4 too)")
    ap.add_argument("--require-password", default="",
                    help="cable password the palmtop must send us (as CableSecurity=Yes)")
    ap.add_argument("--codepage", default="cp437",
                    help="the palmtop's character set for names, cat and served folders: cp437, cp866, "
                         "hp200lx-cm866, ..., a JSON table, or list (chosen, not detected)")
    ap.add_argument("--case", default="lower", choices=["lower", "upper"],
                    help="case of names created on the Linux side (downloads, files the palmtop writes in our "
                         "folders); the palmtop side is always DOS upper case")
    ap.add_argument("-v", "--verbose", action="count", default=0)
    ap.add_argument("command", nargs=argparse.REMAINDER, help="command and arguments (help for a list)")
    a = ap.parse_args(argv)
    logging.basicConfig(level=[logging.WARNING, logging.INFO, logging.DEBUG][min(a.verbose, 2)],
                        format="%(asctime)s %(name)s: %(message)s")
    if a.codepage == "list":
        from .codepage import list_codepages
        for group, names in list_codepages().items():
            print(f"{group}: {' '.join(names) or '-'}")
        return 0
    words = a.command or ["help"]
    if words == ["help"]:
        Shell(None).do_help()
        return 0
    if not a.port:
        ap.error("-p/--port is required")
    trace = (lambda d, t: print(f"{time.monotonic():.3f} {d} {t}", file=sys.stderr)) if a.verbose > 2 else None
    try:
        cp = Codepage(a.codepage)
    except ValueError as e:
        ap.error(str(e))
    server = None
    if a.serve:
        drives = {}
        for spec in a.serve:
            letter, _, folder = spec.partition("=")
            folder = os.path.expanduser(folder)
            if len(letter) != 1 or not letter.isalpha() or not os.path.isdir(folder):
                ap.error(f"--serve {spec!r}: give LETTER=FOLDER with an existing folder")
            drives[letter.upper()] = folder
        server = FolderServer(drives, read_only=a.read_only, cp=cp, case=a.case)
    if a.printer:
        from .printer import parse as parse_printers
        try:
            printers = parse_printers(a.printer, cp)
        except ValueError as e:
            ap.error(str(e))
        if server is None:
            server = FolderServer({}, read_only=True, cp=cp)
        server.printers = printers
    if a.realtime:
        # before Session starts its background thread: the policy is per thread, inherited by new ones
        from .parport import realtime_hints
        got = realtime_hints()
        logging.getLogger("llra").info("real-time hints: %s", ", ".join(got) or "none permitted")
    try:
        tp = open_transport(a.port)
    except PortError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    link = Link(tp, prefer=CK_FLETCHER if a.fletcher else CK_CRC, max_baud=a.max_baud, trace=trace)
    s = Session(link, a.name, password=a.password, server=server, compress=a.compress,
                require_password=a.require_password)
    rc = 0
    try:
        s.connect(a.timeout)
        print(f"connected to {s.peer_name!r} at {link.line}", file=sys.stderr)
        pt = Palmtop(s, cp)
        sh = Shell(pt, case=a.case)
        if words[0] == "serve":
            s.start_background()
            print("serving " + ", ".join(f"{k}: = {v}" for k, v in (server.roots.items() if server else []))
                  + "; Ctrl-C to stop", file=sys.stderr)
            while not s.closed:
                time.sleep(0.5)
        else:
            groups, cur = [], []
            for w in words:
                while ";" in w:
                    head, w = w.split(";", 1)
                    if head:
                        cur.append(head)
                    groups.append(cur)
                    cur = []
                if w:
                    cur.append(w)
            groups.append(cur)
            for parts in groups:
                if parts:
                    try:
                        sh.run(parts)
                    except (DosError, ValueError, OSError) as e:
                        print(f"error: {e}", file=sys.stderr)
                        rc = 1
    except KeyboardInterrupt:
        print(file=sys.stderr)
    except LinkReset:
        print("error: the palmtop restarted LLRA", file=sys.stderr)
        rc = 2
    except (SessionError, TimeoutError, ConnectionError) as e:
        print(f"error: {e}", file=sys.stderr)
        rc = 2
    finally:
        try:
            if s.out_peer is not None:
                s.close()       # also stops the background thread
        except Exception:
            pass
        s.closed = True
        bg = getattr(s, "_bg", None)
        if bg:
            bg.join(2)
        if server is not None:
            server.close_all()      # files the palmtop left open
            for sink in server.printers.values():
                sink.close()        # a print job still waiting for its idle close: ended now
        tp.close()
    return rc


if __name__ == "__main__":
    sys.exit(main())
