# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""Files over Total Commander's "Port connection" (direct parallel cable, LapLink 4-bit cable).

    python3 -m tcport -p parport:/dev/parport0 drives
    python3 -m tcport -p parport:/dev/parport0 ls 'C:\\'
    python3 -m tcport -p parport:/dev/parport0 get 'C:\\AUTOEXEC.BAT' .
    python3 -m tcport -p parport:/dev/parport0 put notes.txt 'C:\\TEMP\\NOTES.TXT'
    python3 -m tcport -p parport:/dev/parport0 mkdir 'C:\\NEW' \\; ren 'C:\\NEW' 'C:\\OLD' \\; rmdir 'C:\\OLD'
    python3 -m tcport -p parport:/dev/parport0 serve ~/share D=~/more     (TC connects to us)
    python3 -m tcport -p lpt:0x378 ...                                    (Windows, InpOut32)

Client: on the PC, Total Commander's "Connect to other PC by cable" (cm_DirectCableConnect), the LPT port,
Server. For `serve` choose Client there; it sees our folders as drives.
Several commands can be given in one call, separated by ";".
"""
import argparse
import logging
import os
import signal
import sys
import time

from llra.__main__ import dos_name, fmt_attr, join, progress_printer
from llra.codepage import Codepage
from llra.files import local_name_check
from llra.parport import PortError, open_port
from .cable import CableLink
from .protocol import Client, LinkError, TcError
from .server import FolderServer


class Shell:
    def __init__(self, client, out=None, case="lower", resume=False):
        self.c = client
        self.out = out
        self.case = case
        self.resume = resume
        self.cwd = None

    def p(self, *a):
        print(*a, file=self.out or sys.stdout)

    def local_name(self, name):
        """A name from the PC as a Linux file name: in 8.3 mode in the chosen case."""
        local_name_check(name)
        return name.lower() if self.c.short and self.case == "lower" else name

    def path(self, arg):
        arg = arg.replace("/", "\\")
        if len(arg) >= 2 and arg[1] == ":":
            return arg[0].upper() + arg[1:]
        if self.cwd is None:
            raise ValueError(f"{arg!r}: give the drive, e.g. C:\\{arg}, or cd first")
        if arg.startswith("\\"):
            return self.cwd[:2] + arg
        return join(self.cwd, arg)

    def _progress(self, name):
        return progress_printer(name)

    # ---- commands
    def do_drives(self):
        for d in self.c.drives():
            self.p(d)

    def do_ls(self, path=None):
        path = self.path(path) if path else self.cwd
        if path is None:
            return self.do_drives()
        entries = self.c.listdir(path)
        for e in sorted(entries, key=lambda e: (not e.is_dir, e.name.upper())):
            when = e.mtime.strftime("%Y-%m-%d %H:%M") if e.mtime else "?"
            size = "<DIR>" if e.is_dir else str(e.size)
            self.p(f"{fmt_attr(e.attr)} {size:>10} {when} {e.name}")
        self.p(f"{len(entries)} entries")

    def do_cd(self, path):
        p = self.path(path)
        if not self.c.isdir(p):
            raise ValueError(f"{p}: not a directory")
        p = p.rstrip("\\")
        self.cwd = p if len(p) > 2 else p + "\\"

    def do_pwd(self):
        self.p(self.cwd or "(none)")

    def _get_one(self, remote, local):
        n = self.c.get(remote, local, self._progress(remote), resume=self.resume)
        print(file=sys.stderr)
        self.p(f"{remote} -> {local} ({n} bytes)")

    def do_get(self, *args):
        rec = "-r" in args
        args = [a for a in args if a != "-r"]
        if not args:
            raise ValueError("get [-r] REMOTE [LOCAL]")
        remote = self.path(args[0])
        local = args[1] if len(args) > 1 else "."
        name = remote.rstrip("\\").rsplit("\\", 1)[-1]
        if any(c in name for c in "*?"):
            d = remote.rsplit("\\", 1)[0]
            for e in self.c.listdir(remote):
                if not e.is_dir:
                    self._get_one(join(d, e.name), os.path.join(local, self.local_name(e.name)))
            return
        if rec and self.c.isdir(remote):
            base = os.path.join(local, self.local_name(name if ":" not in name else remote[0])) \
                if os.path.isdir(local) else local
            self._get_tree(remote, base)
            return
        if os.path.isdir(local):
            local = os.path.join(local, self.local_name(name))
        self._get_one(remote, local)

    def _get_tree(self, remote, local):
        os.makedirs(local, exist_ok=True)
        for e in self.c.listdir(remote):
            if e.name in (".", ".."):
                continue
            r = join(remote, e.name)
            if e.is_dir:
                self._get_tree(r, os.path.join(local, self.local_name(e.name)))
            else:
                self._get_one(r, os.path.join(local, self.local_name(e.name)))

    def _remote_name(self, name):
        if self.c.short:
            return dos_name(name, self.c.cp)
        return name

    def _put_one(self, local, remote):
        n = self.c.put(local, remote, self._progress(local), resume=self.resume)
        print(file=sys.stderr)
        self.p(f"{local} -> {remote} ({n} bytes)")

    def do_put(self, *args):
        rec = "-r" in args
        args = [a for a in args if a != "-r"]
        if not args:
            raise ValueError("put [-r] LOCAL [REMOTE]")
        local = args[0]
        remote = self.path(args[1]) if len(args) > 1 else self.cwd
        if remote is None:
            raise ValueError("put needs a path on the PC")
        if os.path.isdir(local):
            if not rec:
                raise ValueError(f"{local} is a directory: use put -r")
            if self.c.isdir(remote):
                remote = join(remote, self._remote_name(os.path.basename(os.path.abspath(local))))
            self._put_tree(local, remote)
            return
        if len(remote.rstrip("\\")) == 2 or self.c.isdir(remote):
            remote = join(remote, self._remote_name(os.path.basename(local)))
        self._put_one(local, remote)

    def _put_tree(self, local, remote):
        if not self.c.isdir(remote):
            self.c.mkdir(remote)
        for name in sorted(os.listdir(local)):
            lp = os.path.join(local, name)
            rp = join(remote, self._remote_name(name))
            if os.path.isdir(lp):
                self._put_tree(lp, rp)
            else:
                self._put_one(lp, rp)

    def do_mkdir(self, *paths):
        for a in paths:
            self.c.mkdir(self.path(a))

    def do_rmdir(self, *paths):
        for a in paths:
            self.c.rmdir(self.path(a))

    def do_rm(self, *paths):
        for a in paths:
            p = self.path(a)
            name = p.rsplit("\\", 1)[-1]
            if any(c in name for c in "*?"):
                d = p.rsplit("\\", 1)[0]
                for e in self.c.listdir(p):
                    if not e.is_dir:
                        self.c.delete(join(d, e.name))
            else:
                self.c.delete(p)

    def do_ren(self, old, new):
        o, n = self.path(old), self.path(new)
        if "\\" not in new.replace("/", "\\") and ":" not in new:
            n = join(o.rsplit("\\", 1)[0], new)            # a bare name: same folder
        self.c.rename(o, n)

    do_mv = do_ren

    def do_md5(self, *paths):
        """The server's MD5 (TC 11.x servers only)."""
        for a in paths:
            p = self.path(a)
            self.p(f"{self.c.md5(p)}  {p}")

    def do_help(self):
        self.p("drives | ls [PATH] | cd PATH | pwd | get [-r] REMOTE [LOCAL] | put [-r] LOCAL [REMOTE]\n"
               "mkdir DIR... | rmdir DIR... | rm FILE... (wildcards) | ren OLD NEW | md5 FILE... (TC 11.x)\n"
               "serve [LETTER=]DIR...  (we are the server; the first folder is C: unless named)")

    def run(self, words):
        fn = getattr(self, "do_" + words[0].lower(), None)
        if fn is None:
            raise ValueError(f"unknown command {words[0]!r} (try help)")
        fn(*words[1:])


def split_commands(words):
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
    return [g for g in groups if g]


def parse_drives(args):
    drives, letter = {}, ord("C")
    for spec in args:
        if len(spec) > 2 and spec[1] == "=" and spec[0].isalpha():
            d, folder = spec[0].upper(), spec[2:]
        else:
            while chr(letter) in drives:
                letter += 1
            d, folder = chr(letter), spec
        folder = os.path.expanduser(folder)
        if not os.path.isdir(folder):
            raise ValueError(f"{spec!r}: not a folder")
        if d in drives:
            raise ValueError(f"drive {d}: given twice")
        drives[d] = folder
    if not drives:
        raise ValueError("serve needs a folder")
    return drives


def main(argv=None, port=None):
    ap = argparse.ArgumentParser(prog="tcport", description=__doc__.split("\n\n")[0])
    ap.add_argument("-p", "--port", help="the parallel port with the LapLink cable: parport:/dev/parport0 "
                                         "(Linux ppdev) or lpt:0x378 (Windows, InpOut32)")
    ap.add_argument("--codepage", default="cp1252",
                    help="character set of names on the cable (chosen, not detected): the PC's Windows "
                         "ANSI codepage for TC 6.58, e.g. cp1252, cp1251; list for all")
    ap.add_argument("--short", action="store_true",
                    help="client: ask for 8.3 names (CONNECT S); a TC on Windows 3.x answers with 8.3 names anyway")
    ap.add_argument("--no-utf8", action="store_true",
                    help="do not offer or accept UTF-8 names (CONNECT/OK ... U, TC 11.x on NT); then "
                         "--codepage is used always")
    ap.add_argument("--resume", action="store_true",
                    help="client: continue partial copies (REST), get and put")
    ap.add_argument("--timeout", type=float, default=60, help="client: seconds to wait for the server")
    ap.add_argument("--reply", type=float, default=10,
                    help="seconds to wait for a reply or a data block (TC itself waits 3)")
    ap.add_argument("--read-only", action="store_true", help="serve: refuse changes")
    ap.add_argument("--case", default="lower", choices=["lower", "upper"],
                    help="case of 8.3 names created on the Linux side (downloads, uploads to our folders)")
    ap.add_argument("--realtime", action="store_true",
                    help="ask for SCHED_FIFO and locked memory (Linux) or high priority (Windows)")
    ap.add_argument("-v", "--verbose", action="count", default=0)
    ap.add_argument("command", nargs=argparse.REMAINDER, help="command and arguments (help for a list)")
    a = ap.parse_args(argv)
    logging.basicConfig(level=[logging.WARNING, logging.INFO, logging.DEBUG][min(a.verbose, 2)],
                        format="%(asctime)s %(name)s: %(message)s")
    if a.codepage == "list":
        from llra.codepage import list_codepages
        for group, names in list_codepages().items():
            print(f"{group}: {' '.join(names) or '-'}")
        return 0
    words = a.command or ["help"]
    if words == ["help"]:
        Shell(None).do_help()
        return 0
    if not a.port and port is None:
        ap.error("-p/--port is required")
    try:
        cp = Codepage(a.codepage)
    except ValueError as e:
        ap.error(str(e))
    drives = None
    if words[0] == "serve":
        try:
            drives = parse_drives(words[1:])
        except ValueError as e:
            ap.error(str(e))
    if a.realtime:
        from llra.parport import realtime_hints
        logging.getLogger("tcport").info("real-time hints: %s", ", ".join(realtime_hints()) or "none permitted")
    trace = None
    if a.verbose > 2:
        def trace(d, seq, data, r):
            print(f"{time.monotonic():.3f} {d} seq={seq} r={r} {data[:80]!r}", file=sys.stderr)
    try:
        link = CableLink(port if port is not None else open_port(a.port), trace=trace)
    except PortError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    rc = 0
    try:
        if drives is not None:
            srv = FolderServer(link, drives, cp, read_only=a.read_only, case=a.case, reply=a.reply,
                               utf8=not a.no_utf8)
            srv.on_event = lambda text: print(text, file=sys.stderr)
            print("serving " + ", ".join(f"{k}: = {v}" for k, v in drives.items())
                  + "; on the PC: Port connection, Client; Ctrl-C to stop", file=sys.stderr)
            srv.serve()
            return 0
        client = Client(link, cp, reply=a.reply)
        reply = client.connect(a.timeout, short=a.short, utf8=not a.no_utf8)
        print(f"connected ({reply})" + (", 8.3 names" if client.short else "")
              + (", UTF-8 names" if client.utf8 else ""), file=sys.stderr)

        def interrupt(signum, frame):
            if client.ch.abort_requested:
                raise KeyboardInterrupt
            client.ch.abort_requested = True       # the transfer stops at the next block
        old = signal.signal(signal.SIGINT, interrupt)
        sh = Shell(client, case=a.case, resume=a.resume)
        try:
            for parts in split_commands(words):
                try:
                    sh.run(parts)
                except LinkError:
                    raise
                except (TcError, ValueError, OSError) as e:
                    print(f"\nerror: {e}", file=sys.stderr)
                    rc = 1
        finally:
            signal.signal(signal.SIGINT, old)
    except KeyboardInterrupt:
        print(file=sys.stderr)
        rc = 1
    except LinkError as e:
        print(f"\nerror: {e}", file=sys.stderr)
        rc = 2
    finally:
        link.close()
    return rc


if __name__ == "__main__":
    sys.exit(main())
