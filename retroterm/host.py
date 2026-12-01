# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""Host mode, in the manner of Qmodem's and Procomm's host modes (the menu below is our own, not a
copy of either program's host menu): retroterm answers a call and
offers a small menu to the terminal program on the other end, so that the devices' Datacomm, Windows
Terminal, HyperTerminal, Term95 ... can pull files from us and push files to us.

    line = ModemLine(conn, answer="ring")      # RING -> ATA, wait for CONNECT; hang up after a call
    line = DirectLine(conn)                    # a null-modem cable: a call starts with the caller's Enter
    line = Listener("127.0.0.1", 2323)         # a TCP port: Telnet (telnet=True) or raw bytes
    run_host(line, directory, cp, emulation="ansi", password=None, transfer=fn, cancel=event)

A call: the password (when one is set; 3 tries), then the menu: F the files (paged), D download (the
caller names files, wildcards allowed, only this folder's; then the protocol), U upload (the protocol;
XMODEM and ASCII ask for the name to store), K our Kermit server until the caller's FINISH or BYE, T
binary or text transfers, G goodbye. ZMODEM downloads start the caller's receiver by themselves ("rz"
and ZRQINIT, the auto-start the device programs have); every other protocol asks the caller to start
its own side first, and ours waits for it. The menu uses only what the devices' emulations survive:
ANSI clears with ESC [ 2 J ESC [ H, VT100 the same, TTY none;
lines end in CR LF; the text is in the caller's codepage (close substitutes for what it lacks). No ESC
H, no OSC/DCS, nothing above 11 CSI parameters.

transfer(job) does one transfer; the Terminal passes its own (status panel, transfer log); the default
calls retroterm.transfer directly. job: {"direction": "send"/"receive", "protocol", "paths" or "dest",
"name", "text", "kind": "serve" for the Kermit server, "conn": the call's line}.
"""
import os
import select
import socket
import time

from .transfer import kermit as _kermit

PROTOCOL_KEYS = (("z", "zmodem", "Zmodem"), ("y", "ymodem", "Ymodem"), ("g", "ymodem-g", "Ymodem-G"),
                 ("1", "xmodem-1k", "Xmodem-1K"), ("x", "xmodem-crc", "Xmodem-CRC (128)"),
                 ("c", "xmodem", "Xmodem checksum"), ("k", "kermit", "Kermit"), ("s", "sealink", "SEAlink"),
                 ("a", "ascii", "ASCII"))
BATCH = {"zmodem", "ymodem", "ymodem-g", "kermit", "ascii", "sealink"}
NAMED_BY_SENDER = {"zmodem", "ymodem", "ymodem-g", "kermit", "sealink"}
CANCEL = b"\x18"
# A caller's upload never replaces or extends what is in the folder: our own policy for names that
# exist (a new name), and a ZMODEM sender's ZF1 management (replace, append ...) is not honoured. (A
# ZMODEM or Kermit recovery still continues a shorter file whose part checks out as the sender's.)
UPLOAD_OPTIONS = {"exists": "rename", "manage_rx": "ignore"}


class Hangup(Exception):
    """The caller went away (line closed, carrier lost) or the session timed out."""


class Line:
    """Where calls come from: wait_call(cancel) -> a Channel or None (cancelled); end_call(ch)."""
    def wait_call(self, cancel):
        raise NotImplementedError

    def end_call(self, ch):
        pass

    def describe(self):
        return "?"


class DirectLine(Line):
    """A direct cable: the call starts when the caller presses Enter (any byte); it ends with G and the
    line stays open for the next one."""

    def __init__(self, conn, wake=True):
        self.conn, self.wake = conn, wake

    def describe(self):
        return self.conn.describe()

    def wait_call(self, cancel):
        if not self.wake:
            return self.conn
        while not cancel():
            if self.conn.read(256, 0.2):
                return self.conn
        return None


class ModemLine(Line):
    """A Hayes modem on a serial port. answer "ring": on RING we send ATA (the modem's S0=0, as for
    Qmodem's and Procomm's host modes, which answer themselves); "auto": the modem answers itself (S0
    > 0), we only wait for CONNECT. After the call: DTR dropped (the modem needs &D2), then `init` is
    sent again."""

    def __init__(self, conn, answer="ring", init="", connect_timeout=60):
        self.conn, self.answer, self.init = conn, answer, init
        self.connect_timeout = connect_timeout
        self.connect = None

    def describe(self):
        return "%s (modem, %s answer)" % (self.conn.describe(), self.answer)

    def wait_call(self, cancel):
        buf = b""
        if self.init:
            self.conn.write(self.init.encode("ascii") + b"\r")
        deadline = None
        while not cancel():
            d = self.conn.read(256, 0.2)
            if d:
                buf = (buf + d)[-200:]
            if b"RING" in buf and self.answer == "ring" and deadline is None:
                self.conn.write(b"ATA\r")
                deadline = time.monotonic() + self.connect_timeout
                buf = b""
            i = buf.find(b"CONNECT")
            if i >= 0:
                j = buf.find(b"\r", i)
                if j < 0:
                    continue
                self.connect = buf[i:j].decode("latin-1").strip()
                return self.conn
            if b"NO CARRIER" in buf or (deadline is not None and time.monotonic() > deadline):
                deadline, buf = None, b""
        return None

    def end_call(self, ch):
        try:
            self.conn.hangup()
        except OSError:
            pass
        self.connect = None


class _Raw:
    """A raw TCP connection as a Channel (rawlisten: no Telnet; DOSBox-X's nullmodem, a socket://)."""
    kind = "socket"
    is_modem_line = False
    seven_bit = False

    def __init__(self, sock, peer):
        self.sock = sock
        sock.setblocking(False)
        self.name = "tcp client %s:%d" % peer[:2]
        self.closed = False

    def describe(self):
        return self.name

    def line_info(self):
        return {"type": "socket", "target": self.name.split(" ", 2)[2]}

    def read(self, n, timeout):
        r, _, _ = select.select([self.sock], [], [], max(0.0, timeout))
        if not r:
            return b""
        try:
            d = self.sock.recv(max(1, min(n, 65536)))
        except BlockingIOError:
            return b""
        if not d:
            self.closed = True
            raise ConnectionError("the caller closed the connection")
        return d

    def write(self, data):
        self.sock.setblocking(True)
        try:
            self.sock.sendall(bytes(data))
        finally:
            self.sock.setblocking(False)

    def flush_input(self):
        try:
            while self.read(65536, 0):
                pass
        except ConnectionError:
            pass

    def hangup(self):
        self.close()

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


class Listener(Line):
    """A listening TCP port (localhost by default): each accepted connection is a call; Telnet by
    default (we echo, as a BBS), raw bytes with telnet=False."""

    def __init__(self, host="127.0.0.1", port=2323, telnet=True):
        self.telnet = telnet
        self.sock = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((host, port))
        self.sock.listen(1)
        self.addr = self.sock.getsockname()

    def describe(self):
        return "%s %s:%d" % ("telnet listen" if self.telnet else "tcp listen", self.addr[0], self.addr[1])

    def wait_call(self, cancel):
        while not cancel():
            r, _, _ = select.select([self.sock], [], [], 0.2)
            if r:
                s, peer = self.sock.accept()
                try:
                    s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                except OSError:
                    pass
                if self.telnet:
                    from .telnet import TelnetConnection
                    return TelnetConnection.server(s, peer)
                return _Raw(s, peer)
        return None

    def end_call(self, ch):
        try:
            ch.close()
        except OSError:
            pass

    def close(self):
        self.sock.close()


def _default_transfer(job):
    from . import transfer
    ch = job["conn"]
    opts = dict(job.get("options") or {}, text=job.get("text", "binary"))
    if job.get("name"):
        opts["filename"] = job["name"]
    if job.get("kind") == "serve":
        return transfer.kermit_serve(ch, job["dest"], options=opts)[1]
    if job["direction"] == "send":
        return transfer.send(ch, job["paths"], job["protocol"], options=opts)
    return transfer.receive(ch, job["dest"], job["protocol"], options=opts)


class Session:
    """One call: password, menu, transfers, goodbye."""

    def __init__(self, ch, directory, cp, emulation="ansi", password=None, transfer=None, cancel=None,
                 idle=600, show=None, note=None, title="retroterm host"):
        self.ch, self.dir, self.cp = ch, os.path.realpath(directory), cp
        self.emu = {"avatar": "ansi", "vt52": "tty", "vt220": "vt100", "vt320": "vt100"}.get(emulation, emulation)
        if self.emu not in ("ansi", "vt100", "tty"):
            self.emu = "tty"
        self.password = password
        self.transfer = transfer or _default_transfer
        self.cancel = cancel or (lambda: False)
        self.idle = idle
        self.show = show or (lambda data: None)      # what we send, for our own screen
        self.note = note or (lambda text: None)      # one line for the status / session log
        self.title = title
        self.text = "binary"
        self.results = []
        self._pending = b""
        self._after_cr = False

    # ---- line I/O
    def _write(self, data):
        try:
            self.ch.write(data)
        except (OSError, ConnectionError) as e:
            raise Hangup(str(e)) from None

    def out(self, text):
        data = self.cp.encode_lossy(text.replace("\r\n", "\n").replace("\n", "\r\n"))
        self._write(data)
        self.show(data)

    def cls(self):
        if self.emu in ("ansi", "vt100"):
            self._write(b"\x1b[2J\x1b[H")
            self.show(b"\x1b[2J\x1b[H")
        else:
            self.out("\n\n")

    def bold(self, text):
        return "\x1b[1m%s\x1b[0m" % text if self.emu != "tty" else text

    def _byte(self):
        end = time.monotonic() + self.idle
        while True:
            if self.cancel():
                raise Hangup("ended here")
            if self._pending:
                b, self._pending = self._pending[0], self._pending[1:]
                after_cr, self._after_cr = self._after_cr, b == 0x0D
                if after_cr and b in (0x0A, 0x00):
                    continue        # the LF or NUL of a CR LF / CR NUL Enter (Telnet, CR LF terminals)
                return b
            try:
                d = self.ch.read(256, 0.2)
            except (OSError, ConnectionError) as e:
                raise Hangup(str(e)) from None
            if getattr(self.ch, "closed", False) and not d:
                raise Hangup("line closed")
            if d:
                self._pending += d
                end = time.monotonic() + self.idle
            elif time.monotonic() > end:
                raise Hangup("idle for %d s" % self.idle)

    def key(self):
        b = self._byte()
        if b == 0x1b:              # an arrow key or the like: its tail is not a choice
            t = time.monotonic() + 0.1
            while time.monotonic() < t and not self._pending:
                try:
                    self._pending += self.ch.read(16, 0.05)
                except (OSError, ConnectionError):
                    break
            self._pending = b""
            return "\x1b"
        return self.cp.decode(bytes([b]))

    def readline(self, prompt, secret=False, maxlen=70):
        """A line from the caller with echo; BS / DEL rub out; CR ends; Esc or Ctrl-C gives None."""
        self.out(prompt)
        buf = []
        while True:
            b = self._byte()
            if b in (0x0d,):
                self.out("\n")
                return "".join(buf)
            if b in (0x0a, 0x00):
                continue          # the LF or NUL after a CR (Telnet, CR LF terminals)
            if b in (0x1b, 0x03):
                self.out("\n")
                return None
            if b in (0x08, 0x7f):
                if buf:
                    buf.pop()
                    self._write(b"\x08 \x08")
                continue
            if b < 0x20 or len(buf) >= maxlen:
                continue
            ch = self.cp.decode(bytes([b]))
            buf.append(ch)
            self._write(b"*" if secret else bytes([b]))

    def pause(self):
        self.out("Press any key ...")
        self.key()
        self.out("\n")

    # ---- the call
    def run(self):
        """-> how it ended: "goodbye", "denied", or the Hangup reason."""
        try:
            self.cls()
            self.out(self.bold(self.title) + "\n")
            if self.password is not None and not self.login():
                self.out("Access denied.\n")
                self.note("host: wrong password three times")
                return "denied"
            return self.menu()
        except Hangup as e:
            self.note("host: call ended (%s)" % e)
            return str(e)

    def login(self):
        for _ in range(3):
            pw = self.readline("Password: ", secret=True)
            if pw == self.password:
                return True
            self.out("Wrong password.\n")
        return False

    def files(self):
        try:
            names = sorted(n for n in os.listdir(self.dir) if os.path.isfile(os.path.join(self.dir, n)))
        except OSError:
            return []
        return names

    def menu(self):
        while True:
            n = len(self.files())
            self.out("\n%s  %s (%d file%s)\n" % (self.bold("Files:"), os.path.basename(self.dir) or self.dir, n,
                                                  "" if n == 1 else "s"))
            self.out("  F  list the files            D  download (from here to you)\n"
                     "  U  upload (from you to here)   K  Kermit server here\n"
                     "  T  transfer type: %-11s G  goodbye\n" % self.text)
            self.out("Choice: ")
            c = self.key().lower()
            self.out(c if c.isprintable() else "")
            self.out("\n")
            if c == "f":
                self.list_files()
            elif c == "d":
                self.download()
            elif c == "u":
                self.upload()
            elif c == "k":
                self.kermit_server()
            elif c == "t":
                self.text = "text" if self.text == "binary" else "binary"
                self.out("Transfers are now %s%s.\n" % (self.text, " (CR LF lines, your codepage)"
                                                        if self.text == "text" else " (byte-exact)"))
            elif c == "g":
                self.out("Goodbye.\n")
                self.note("host: goodbye")
                return "goodbye"

    def list_files(self):
        names = self.files()
        if not names:
            self.out("(no files)\n")
            return
        shown = 0
        for name in names:
            try:
                st = os.stat(os.path.join(self.dir, name))
            except OSError:
                continue            # gone since the listing
            self.out("%-40s %10d  %s\n" % (name[:40], st.st_size, time.strftime("%Y-%m-%d %H:%M",
                                                                                 time.localtime(st.st_mtime))))
            shown += 1
            if shown % 20 == 0 and shown < len(names):
                self.out("-- more (any key, Esc stops) --")
                k = self.key()
                self.out("\r" + " " * 32 + "\r")
                if k == "\x1b":
                    return

    def protocol(self, multi):
        self.out("Protocol: " + "  ".join("%s %s" % (k.upper(), label) for k, _, label in PROTOCOL_KEYS) + "\n")
        self.out("Which (Enter: Zmodem, Esc: back)? ")
        while True:
            c = self.key().lower()
            if c == "\r":
                c = "z"
            if c == "\x1b":
                self.out("\n")
                return None
            for k, proto, label in PROTOCOL_KEYS:
                if c == k:
                    self.out(label + "\n")
                    if multi and proto not in BATCH:
                        self.out("%s carries one file: only the first is sent.\n" % label)
                    return proto

    def download(self):
        spec = self.readline("File name(s), wildcards allowed: ")
        if not spec:
            return
        paths = _kermit.Server(None, self.dir, None, {}).match(spec)
        if not paths:
            self.out("No such file here.\n")
            return
        proto = self.protocol(len(paths) > 1)
        if proto is None:
            return
        if proto not in BATCH:
            paths = paths[:1]
        if proto == "zmodem":
            self.out("Sending %d file(s) by Zmodem: your program starts its download by itself.\n" % len(paths))
        else:
            self.out("Start your %s download (receive) now. Sending %d file(s).\n" % (proto, len(paths)))
        self.note("host: download %s by %s" % (", ".join(os.path.basename(p) for p in paths), proto))
        res = self.transfer({"direction": "send", "protocol": proto, "paths": paths, "text": self.text,
                             "conn": self.ch})
        self.report(res)

    def upload(self):
        proto = self.protocol(True)
        if proto is None:
            return
        name = None
        if proto not in NAMED_BY_SENDER:
            name = self.readline("Name to store it under: ")
            if not name:
                return
            name = os.path.basename(name.replace("\\", "/"))
        self.out("Start your %s upload (send) now.\n" % proto)
        self.note("host: upload by %s" % proto)
        res = self.transfer({"direction": "receive", "protocol": proto, "dest": self.dir, "name": name,
                             "text": self.text, "conn": self.ch, "options": dict(UPLOAD_OPTIONS)})
        self.report(res)

    def kermit_server(self):
        self.out("Kermit server here: SEND and GET with your Kermit, FINISH (or BYE) ends it.\n")
        self.note("host: Kermit server")
        res = self.transfer({"direction": "receive", "protocol": "kermit", "kind": "serve", "dest": self.dir,
                             "text": self.text, "conn": self.ch, "options": dict(UPLOAD_OPTIONS)})
        self.report(res)

    def report(self, res):
        res = list(res or [])
        self.results += res
        time.sleep(0.3)
        try:
            self.ch.flush_input()      # the end of the protocol (a trailing ZFIN, "OO", NAKs)
        except (OSError, ConnectionError):
            pass
        good = [r for r in res if r.ok]
        self.out("\n%d file(s) transferred%s.\n" % (len(good), (", %d failed: %s" % (
            len(res) - len(good), next((r.error for r in res if not r.ok), ""))) if len(good) < len(res) else ""))
        self.note("host: %d of %d file(s) ok" % (len(good), len(res)))


def run_host(line, directory, cp, emulation="ansi", password=None, transfer=None, cancel=None, calls=None,
             note=None, show=None, idle=600, on_call=None):
    """Answer calls on `line` until cancel() (or `calls` calls). -> [(how each call ended, results)]."""
    cancel = cancel or (lambda: False)
    note = note or (lambda text: None)
    done = []
    while not cancel() and (calls is None or len(done) < calls):
        note("host: waiting for a call on %s" % line.describe())
        ch = line.wait_call(cancel)
        if ch is None:
            break
        note("host: call on %s" % (ch.describe() if hasattr(ch, "describe") else line.describe()))
        if on_call is not None:
            on_call(ch, line)
        s = Session(ch, directory, cp, emulation, password, transfer, cancel, idle, show, note)
        try:
            how = s.run()
            done.append((how, s.results))
        finally:
            line.end_call(ch)
            if on_call is not None:
                on_call(None, line)
    return done
