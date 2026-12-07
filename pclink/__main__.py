# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""Files to and from a Sharp Zaurus ZR-5000/5800 in PC Link mode (serial cable, 9600 8O1).

    python3 -m pclink -p /dev/ttyUSB0 status
    python3 -m pclink -p /dev/ttyUSB0 dir
    python3 -m pclink -p /dev/ttyUSB0 dir --names-only
    python3 -m pclink -p /dev/ttyUSB0 get NOTES.TXT .
    python3 -m pclink -p /dev/ttyUSB0 put notes.txt NOTES.TXT
    python3 -m pclink -p /dev/ttyUSB0 del NOTES.TXT
    python3 -m pclink -p /dev/ttyUSB0 --drive S2: dir \\; size BIG.DAT

    python3 -m pclink -p /dev/ttyUSB0 pcfiles                 the PC-FILES entries (MAILFILE.BOX read)
    python3 -m pclink -p /dev/ttyUSB0 pcget HELLO.BIN .
    python3 -m pclink -p /dev/ttyUSB0 pcput hello.bin HELLO.BIN
    python3 -m pclink -p /dev/ttyUSB0 db                      the application databases, record counts
    python3 -m pclink -p /dev/ttyUSB0 dbcsv TEL1.BOX tel1.csv

    python3 -m pclink -p /dev/ttyUSB0 quit

On the Zaurus: PC Link mode. It stays on after each call; quit ends it (ZRSYST QUIT).
Several commands can be given in one call, separated by ";".
-v writes every byte on the line to stderr (time, direction, length, hex, text).
"""
import argparse
import os
import signal
import sys
import time

from llra.codepage import Codepage
from llra.files import local_name_check
from . import zdb
from .client import Client, NotFound, ZaurusError, explain
from .link import Aborted, Link, LinkError, SerialPort, tracer


class Shell:
    def __init__(self, client, drive="S1:", out=None):
        self.c = client
        self.drive = drive
        self.out = out
        self.cancel = False

    def p(self, *a):
        print(*a, file=self.out or sys.stdout)

    def _progress(self, name):
        def show(done, total):
            print("\r%s: %d/%d bytes" % (name, done, total), end="", file=sys.stderr, flush=True)
            return not self.cancel
        return show

    def do_status(self):
        for d in (self.drive,) if self.drive != "S1:" else ("S1:", "S2:"):
            try:
                st = self.c.status(d)
            except ZaurusError as e:
                self.p("%s %s" % (d, e))
                continue
            if d == "S2:" and st.empty:
                self.p("S2: no card")
                continue
            self.p("%s flags %02X%s, %d / %d, free %d bytes (raw %s)" % (
                d, st.flags, " (password lock on)" if st.locked else "", st.field1, st.field2, st.free,
                " ".join(st.raw.split())))

    def do_dir(self, *args):
        names_only = any(a in ("-n", "--names-only") for a in args)
        names = self.c.dir(self.drive)
        for n in names:
            if names_only:
                self.p(n)
                continue
            try:
                self.p("%10d %s" % (self.c.size(n, self.drive), n))
            except ZaurusError as e:
                self.p("%10s %s (%s)" % ("?", n, e))
        self.p("%d files" % len(names))

    def do_size(self, *names):
        for n in names:
            self.p("%d %s" % (self.c.size(n, self.drive), n))

    def do_get(self, name, local="."):
        if os.path.isdir(local):
            local = os.path.join(local, local_name_check(name).lower())
        tmp = local + ".part"
        try:
            with open(tmp, "wb") as f:
                n = self.c.get(name, f, self.drive, self._progress(name))
            os.replace(tmp, local)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
        print(file=sys.stderr)
        self.p("%s%s -> %s (%d bytes)" % (self.drive, name, local, n))

    def do_put(self, local, name=None):
        name = name or os.path.basename(local).upper()
        with open(local, "rb") as f:
            data = f.read()
        n = self.c.put(name, data, self.drive, self._progress(local))
        print(file=sys.stderr)
        self.p("%s -> %s%s (%d bytes)" % (local, self.drive, name, n))

    def do_del(self, *names):
        for n in names:
            self.c.delete(n, self.drive)
            self.p("deleted %s%s" % (self.drive, n))

    # the databases (zdb): PC-FILES (MAILFILE.BOX records) and the application .BOX files
    def _pcfiles(self):
        try:
            data = self.c.fetch(zdb.PCFILES, self.drive, self._progress(zdb.PCFILES))
        except NotFound:
            return []
        finally:
            print(file=sys.stderr)
        return zdb.pc_files(zdb.parse_box(data))

    def do_pcfiles(self):
        files = self._pcfiles()
        for f in files:
            self.p("%10d %-10s %s%s" % (f.size, zdb.iso_date(f.date) or "", self.c.cp.decode(f.title),
                                        " (%s)" % f.error if f.error else ""))
        self.p("%d PC files" % len(files))

    def do_pcget(self, name, local=None):
        found = [f for f in self._pcfiles() if self.c.cp.decode(f.title).upper() == name.upper()]
        if not found:
            raise ValueError("no PC file titled %s" % name)
        if found[-1].error:
            raise ValueError("%s: %s; not copied" % (name, found[-1].error))
        local = local or local_name_check(name).lower()
        if os.path.isdir(local):
            local = os.path.join(local, local_name_check(name).lower())
        with open(local, "wb") as f:
            f.write(found[-1].data)         # the newest of that title, as ZRDA SEND always adds
        self.p("%s -> %s (%d bytes%s)" % (name, local, len(found[-1].data),
                                          ", %d entries have that title" % len(found) if len(found) > 1 else ""))

    def do_pcput(self, local, name=None):
        name = name or os.path.basename(local).upper()
        with open(local, "rb") as f:
            data = f.read()
        idx = zdb.pcfiles_idx(self.c.cp.encode(name, "strict"), data, time.strftime("%Y%m%d"), self.drive)
        self.c.send_idx(idx, self._progress(local))
        print(file=sys.stderr)
        self.p("%s -> PC Files %s (%d bytes)" % (local, name, len(data)))

    def do_db(self):
        names = [n for n in self.c.dir(self.drive) if n.upper() in zdb.APPS]
        for n in names:
            data = self.c.fetch(n, self.drive, self._progress(n))
            print(file=sys.stderr)
            box = zdb.parse_box(data)
            self.p("%-14s %-14s %5d records, %d fields" % (zdb.app_name(n), n, len(box.records), len(box.fields)))
        self.p("%d databases" % len(names))

    def do_dbcsv(self, name, out=None):
        data = self.c.fetch(name, self.drive, self._progress(name))
        print(file=sys.stderr)
        box = zdb.parse_box(data)
        out = out or (local_name_check(name).lower().rpartition(".")[0] or name.lower()) + ".csv"
        with open(out, "w", encoding="utf-8", newline="") as f:
            f.write(zdb.to_csv(box, self.c.cp.decode))
        self.p("%s%s -> %s (%d records)" % (self.drive, name, out, len(box.records)))

    def do_quit(self):
        self.c.close()
        self.p("PC Link mode ended on the Zaurus")

    def do_help(self):
        self.p("status | dir [--names-only] | size NAME... | get NAME [LOCAL] | put LOCAL [NAME] | del NAME... | "
               "pcfiles | pcget NAME [LOCAL] | pcput LOCAL [NAME] | db | dbcsv NAME.BOX [OUT.csv] | "
               "quit (ends PC Link mode on the Zaurus)")

    def run(self, words):
        fn = getattr(self, "do_" + words[0].lower(), None)
        if fn is None:
            raise ValueError("unknown command %r (try help)" % words[0])
        try:
            fn(*words[1:])
        except TypeError as e:
            if "positional argument" in str(e):
                raise ValueError("%s: wrong arguments (try help)" % words[0]) from None
            raise


def split_commands(words):
    groups, cur = [], []
    for w in words:
        if w == ";":
            groups.append(cur)
            cur = []
        elif w.endswith(";"):
            cur.append(w[:-1])
            groups.append(cur)
            cur = []
        else:
            cur.append(w)
    groups.append(cur)
    return [g for g in groups if g]


def main(argv=None, port=None, timing=None):
    ap = argparse.ArgumentParser(prog="pclink", description=__doc__.split("\n\n")[0])
    ap.add_argument("-p", "--port", help="the serial port with the Zaurus cable (or a pyserial URL)")
    ap.add_argument("--password", default="", help="the Zaurus password, if it is locked (ASCII)")
    ap.add_argument("--wake", action="store_true",
                    help="send the wake sequence first (8N1, RTS/DTR toggles, F0); not needed when the Zaurus "
                         "is in PC Link mode already")
    ap.add_argument("--drive", default="S1:", choices=["S1:", "S2:"], help="S1: the unit, S2: the memory card")
    ap.add_argument("--codepage", default="zaurus",
                    help="character set of the file names and database text (chosen, not detected; zaurus: "
                         "the Zaurus's own, from Sharp's PC link table)")
    ap.add_argument("--timeout", type=float, default=30, help="seconds to wait for the Zaurus to answer at first")
    ap.add_argument("-v", "--verbose", action="store_true", help="every byte on the line to stderr")
    ap.add_argument("command", nargs=argparse.REMAINDER, help="command and arguments (help for a list)")
    a = ap.parse_args(argv)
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
    trace = tracer(sys.stderr) if a.verbose else None
    try:
        port = port if port is not None else SerialPort(a.port)
    except Exception as e:              # noqa: BLE001 - pyserial's own errors
        print("error: %s" % e, file=sys.stderr)
        return 2
    link = Link(port, timing, trace)
    client = Client(link, cp)
    sh = Shell(client, a.drive)

    def interrupt(signum, frame):
        if sh.cancel:
            raise KeyboardInterrupt
        sh.cancel = True                # a copy stops at the next block

    rc = 0
    try:
        old = signal.signal(signal.SIGINT, interrupt)
    except ValueError:                  # not the main thread
        old = None
    try:
        e = client.open(a.password, a.wake, a.timeout)
        print("connected%s%s" % (", unlocked with the password" if client.locked else "",
                                 "" if e in ("NG XPROT 00", "NG XPROT A6") else
                                 " (the Zaurus reports on the previous transfer: %s, %s)" % (e, explain(e))),
              file=sys.stderr)
        for parts in split_commands(words):
            try:
                sh.run(parts)
            except (ZaurusError, ValueError, OSError, Aborted) as e:
                print("\nerror: %s" % (str(e) or "cancelled"), file=sys.stderr)
                rc = 1
                sh.cancel = False
    except KeyboardInterrupt:
        print(file=sys.stderr)
        rc = 1
    except ZaurusError as e:
        print("\nerror: %s%s" % (e, "" if not e.reply or str(e).endswith(")") else " (%s)" % explain(e.reply)),
              file=sys.stderr)
        rc = 2
    except LinkError as e:
        print("\nerror: %s" % e, file=sys.stderr)
        rc = 2
    finally:
        if old is not None:
            signal.signal(signal.SIGINT, old)
        port.close()
    return rc


if __name__ == "__main__":
    sys.exit(main())
