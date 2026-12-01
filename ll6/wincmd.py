# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
r"""Commands for a LapLink for Windows peer (python3 -m ll6 ... COMMAND), run in order on one connection:

    peer                      the peer's name, product and services
    vols                      drives: letter, label, total and free bytes
    ls PATH                   one directory (C:\ or C:\DOS)
    get REMOTE [LOCAL]        copy a file (wildcards in the name) to LOCAL (a directory or a file name; default .)
    put LOCAL [REMOTE_DIR]    copy a local file into REMOTE_DIR (default C:\), 8.3 name upper-cased
    mkdir PATH | rm PATH | ren PATH NEWNAME       (rm deletes a directory with its contents)
    chat TEXT                 send one chat line; then print what the peer types for --listen seconds
get and put use LZS-compressed blocks (framing A) unless --no-compress is given.
"""
import os
import sys
import time

from . import chat, ft as ftmod
from .winpeer import SVC_CHAT, SVC_FT, SVC_NAMES, WinPeer

COMMANDS = ("peer", "vols", "ls", "dir", "get", "put", "mkdir", "md", "rm", "del", "ren", "chat")


def human(n):
    for u in ("", "K", "M", "G"):
        if n < 1024 or u == "G":
            return "%d%s" % (n, u) if not u else "%.1f%s" % (n, u)
        n /= 1024.0


def run(a, cmds, out=sys.stdout):
    p = WinPeer(a.port, a.user, a.password, a.name, a.baud)
    p.open(a.timeout)
    ftc = None
    chc = None
    cp = getattr(a, "codepage", "cp437")
    try:
        for cmd in cmds:
            if not cmd:
                continue
            name, args = cmd[0], cmd[1:]
            if name == "peer":
                out.write("peer %s, product %s, services %s\n" % (
                    p.host_name, p.product, {SVC_NAMES.get(k, k): v for k, v in sorted(p.services.items())}))
                continue
            if name == "chat":
                if chc is None:
                    chc = p.connect_service(SVC_CHAT)
                if args:
                    # a 6.0 peer expects its name line in front of the text (ll6/chat.py)
                    name = p.machine if p.product and p.product[1] < 7 else None
                    for m in chat.encode(" ".join(args), getattr(a, "ansi", "cp1252"), name):
                        chc.write(m)
                    chc.flush()
                rx = chat.Receiver(getattr(a, "ansi", "cp1252"))
                end = time.monotonic() + getattr(a, "listen", 0)
                while True:
                    p.sess.poll(0.1)
                    while chc.rx:
                        t = rx.feed(chc.rx.pop(0))
                        if t is not None:
                            out.write("%s: %s\n" % (rx.name or p.host_name, t))
                            out.flush()
                    if time.monotonic() > end:
                        break
                continue
            if ftc is None:
                ftc = ftmod.FileTransfer(p.connect_service(SVC_FT), cp,
                                         compress=not getattr(a, "no_compress", False))
            if name == "vols":
                for v in ftc.volumes():
                    out.write("%s: %-12s %10s total %10s free\n" % (v.letter, v.label, human(v.n1), human(v.n2)))
            elif name in ("ls", "dir"):
                path = args[0] if args else "C:\\"
                ents = ftc.listdir(path)
                out.write(" Directory of %s\n" % fp_norm(path))
                for e in ents:
                    out.write(repr(e) + "\n")
                out.write("%d entries\n" % len(ents))
            elif name == "get":
                local = args[1] if len(args) > 1 else "."
                for n, data in ftc.get(args[0], local):
                    out.write("got %s (%d bytes)\n" % (n, len(data)))
            elif name == "put":
                dst = args[1] if len(args) > 1 else "C:\\"
                ftc.put(args[0], dst)
                out.write("put %s -> %s\\%s (%d bytes)\n" % (args[0], fp_norm(dst).rstrip("\\"),
                                                              os.path.basename(args[0]).upper(),
                                                              os.path.getsize(args[0])))
            elif name in ("mkdir", "md"):
                ftc.mkdir(args[0])
            elif name in ("rm", "del"):
                r = ftc.delete(args[0])
                out.write("deleted %s: %s files, %s directories\n" % (args[0], r[0] if r else "?", r[1] if r else "?"))
            elif name == "ren":
                ftc.rename(args[0], args[1])
            else:
                raise SystemExit("unknown command %r" % name)
    finally:
        for c in (ftc.c if ftc else None, chc):
            if c is not None and c.state == "open":
                try:
                    c.close()
                except Exception:
                    pass
        p.close()
    return 0


def fp_norm(path):
    from .ftpacket import norm_path
    return norm_path(path)
