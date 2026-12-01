# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""The terminal view: the remote screen as a frame of exactly 80x25 cells inside this terminal, each cell
its codepage glyph in true colour (dosscreen/termview.py), the status line under it.

Keys are read raw from this terminal; its escape sequences (xterm, VT220, rxvt styles) become PC key names
and those the emulation's sequences (retroterm/keys.py). The command prefix (Ctrl-A, --escape) then a
letter runs a command (Ctrl-A Z lists them); the prefix twice sends it. Prompts use the status line.
"""
import os
import queue
import re
import select
import shutil
import sys
import termios
import threading
import time
import tty

from dosscreen.model import Screen
from dosscreen.termview import TermView

from .commands import LOG_ACTIONS, Commands, log_action, split_paths, wrap_lines

HOST_KEYS = {b"\x1b[A": "up", b"\x1b[B": "down", b"\x1b[C": "right", b"\x1b[D": "left",
             b"\x1bOA": "up", b"\x1bOB": "down", b"\x1bOC": "right", b"\x1bOD": "left",
             b"\x1b[H": "home", b"\x1b[F": "end", b"\x1bOH": "home", b"\x1bOF": "end",
             b"\x1b[1~": "home", b"\x1b[7~": "home", b"\x1b[4~": "end", b"\x1b[8~": "end",
             b"\x1b[5~": "pgup", b"\x1b[6~": "pgdn", b"\x1b[2~": "ins", b"\x1b[3~": "del",
             b"\x1bOP": "f1", b"\x1bOQ": "f2", b"\x1bOR": "f3", b"\x1bOS": "f4",
             b"\x1b[11~": "f1", b"\x1b[12~": "f2", b"\x1b[13~": "f3", b"\x1b[14~": "f4",
             b"\x1b[15~": "f5", b"\x1b[17~": "f6", b"\x1b[18~": "f7", b"\x1b[19~": "f8",
             b"\x1b[20~": "f9", b"\x1b[21~": "f10", b"\x1b[23~": "f11", b"\x1b[24~": "f12",
             b"\x1b[Z": "backtab", b"\x7f": "bs", b"\x08": "bs", b"\r": "enter", b"\n": "enter",
             b"\t": "tab", b"\x1b": "esc"}


MODIFIED = re.compile(rb"^\x1b\[(\d*);\d+([~A-Z])$")


def parse_host_keys(data):
    """Split bytes from this terminal into ("key", name) and ("text", str) items. Modifier parameters
    (ESC [ 1 ; 5 A) are dropped; unknown sequences are skipped."""
    out = []
    i = 0
    text = bytearray()

    def flush():
        if text:
            out.append(("text", text.decode("utf-8", "replace")))
            text.clear()
    while i < len(data):
        b = data[i]
        if b == 0x1B and i + 1 < len(data) and data[i + 1] in b"[O":
            j = i + 2
            while j < len(data) and (0x30 <= data[j] <= 0x3F or 0x20 <= data[j] <= 0x2F):
                j += 1
            seq = bytes(data[i:j + 1])
            i = j + 1
            flush()
            m = MODIFIED.match(seq)
            if seq not in HOST_KEYS and m:
                num, final = m.group(1), m.group(2)
                seq = b"\x1b[" + (b"" if final != b"~" and num in (b"", b"1") else num) + final
                if final in b"PQRS":
                    seq = b"\x1bO" + final
            if seq in HOST_KEYS:
                out.append(("key", HOST_KEYS[seq]))
            continue
        if b == 0x1B and i + 1 < len(data) and data[i + 1] in b"abcdefghijklmnopqrstuvwxyz0123456789-=":
            flush()                       # Alt+key from a Meta-sending terminal: ESC and the key
            out.append(("key", "alt-" + chr(data[i + 1])))
            i += 2
            continue
        one = bytes([b])
        if one in HOST_KEYS:
            flush()
            out.append(("key", HOST_KEYS[one]))
        else:
            text.append(b)
        i += 1
    flush()
    return out


class TermUI(Commands):
    def __init__(self, term, prefix=0x01, fd=None, out=None, size=None):
        self.term, self.prefix = term, prefix
        self.fd = sys.stdin.fileno() if fd is None else fd
        self.out = out or sys.stdout
        self.view = TermView(term.s, term.cp, out=self.out, status=self.status_line, size=size)
        self.dirty = threading.Event()
        self.calls = queue.Queue()
        self.ui_thread = None
        self.done = False
        self.prompt = None
        self.pending = bytearray()
        self.prefix_name = "Ctrl-" + chr(prefix + 0x40) if prefix < 0x20 else repr(chr(prefix))
        self.how = self.prefix_name
        self.panel_old = None             # the remote screen while the status panel covers it
        self.panel_time = 0.0
        term.ui = self
        term.s.listeners.append(lambda what: self.dirty.set())

    # ---- the UI interface for Terminal
    def call(self, fn):
        if threading.current_thread() is self.ui_thread:
            return fn()
        box, ev = [], threading.Event()
        self.calls.put((fn, box, ev))
        while not ev.wait(0.2):
            if self.done:
                return None
        return box[0] if box else None

    def notify(self, text):
        self.term.set_message(text)

    # ---- drawing
    def status_line(self):
        if self.prompt is not None:
            # the typed text must stay visible: shorten the question, then the text from its start
            label, buf = self.prompt
            width = (self.view.size or shutil.get_terminal_size((80, 24)))[0] - 1
            room = width - len(buf) - 4
            if len(label) > room:
                label = label[:max(0, room - 1)] + "…" if room > 8 else ""
            line = f" {label}: {buf}_" if label else f" {buf}_"
            return line if len(line) <= width else " …" + line[len(line) - width + 2:]
        width = (self.view.size or shutil.get_terminal_size((80, 24)))[0] - 1
        if self.term.busy:
            return self.term.status(width)          # the transfer's progress has the whole line
        return self.term.status(width) + f" | {self.prefix_name} Z help"

    def redraw(self, full=False):
        if full:
            self.view.shown = None
        self.dirty.clear()
        self.view.draw()

    # ---- keys
    def read_input(self, timeout):
        """Raw bytes from this terminal (an escape sequence is read whole), or b"" after `timeout`."""
        if self.pending:
            data, self.pending = bytes(self.pending), bytearray()
            return data
        r, _, _ = select.select([self.fd], [], [], timeout)
        if not r:
            return b""
        data = os.read(self.fd, 1024)
        if data == b"\x1b":
            while select.select([self.fd], [], [], 0.03)[0]:
                more = os.read(self.fd, 1024)
                data += more
                if not more:
                    break
        return data

    def service(self):
        while True:
            try:
                fn, box, ev = self.calls.get_nowait()
            except queue.Empty:
                break
            try:
                box.append(fn())
            finally:
                ev.set()
        self._panel()
        if self.dirty.is_set():
            self.redraw()

    # ---- the transfer status panel: over the remote screen while a transfer runs
    def _panel(self):
        busy = self.term.transferring() and self.term.xstatus is not None
        if busy and self.prompt is None:
            now = time.monotonic()
            if self.panel_old is None:
                self.panel_old = self.view.s
            elif now - self.panel_time < 0.25:
                return
            self.panel_time = now
            lines = self.term.xstatus.lines(24) + ["", "Esc or Ctrl-X cancels"]
            self._overlay(wrap_lines(lines))
        elif not busy and self.panel_old is not None:
            self.view.s = self.view.ras.s = self.panel_old
            self.panel_old = None
            self.redraw(full=True)

    def show_status(self):
        st = self.term.xstatus
        self.show_text("Transfer status", "\n".join(wrap_lines(st.lines(24))))

    def show_log(self):
        """The transfer log: Up/Down choose an entry, Enter shows it; m d a c r u act on it (mode,
        announced date, arrival date, convert to local / remote, undo), t statistics, Esc back."""
        from . import xferlog
        log = self.term.event_log
        sel = None
        msg = ""
        old = self.view.s
        try:
            while not self.done:
                es = log.entries()
                if not es:
                    self.term.set_message("the transfer log is empty")
                    return
                if sel is None or sel >= len(es):
                    sel = len(es) - 1
                top = max(0, sel - 11)
                lines = ["Transfer log  (%s)" % log.path, ""]
                for i, e in enumerate(es[top:top + 12], top):
                    lines.append(("> " if i == sel else "  ") + xferlog.fmt_entry_line(e)[:76])
                lines += [""] + xferlog.fmt_entry(es[sel], log).split("\n")[1:6]
                lines += ["", msg, "Up/Down Enter: show  " + "  ".join("%s %s" % kv for kv in LOG_ACTIONS) +
                          "  t stats  Esc"]
                self._overlay(wrap_lines(lines))
                k = None
                while k is None and not self.done:
                    self.service()
                    k = self.next_key(0.1)
                if k is None:
                    return
                kind, v = k
                if kind == "key":
                    if v == "esc":
                        return
                    if v == "up":
                        sel = max(0, sel - 1)
                    elif v == "down":
                        sel = min(len(es) - 1, sel + 1)
                    elif v == "enter":
                        self.show_text("Entry %d" % es[sel]["id"], "\n".join(wrap_lines(
                            xferlog.fmt_entry(es[sel], log).split("\n"))))
                    continue
                v = v.lower()[:1]
                if v == "q":
                    return
                if v == "t":
                    self.show_text("Transfer statistics", "\n".join(wrap_lines(
                        xferlog.fmt_stats(log.stats()).split("\n"))))
                elif v in dict(LOG_ACTIONS):
                    msg = log_action(log, v, es[sel]["id"])
        finally:
            self.view.s = self.view.ras.s = old
            self.redraw(full=True)

    def next_key(self, timeout=0.05):
        """One key or character; what was read after it stays for the next read (keys typed quickly
        arrive in one read)."""
        data = self.read_input(timeout)
        if not data:
            return None
        if data[:1] == b"\x1b" and data[1:2] in (b"[", b"O"):
            items = parse_host_keys(data)
            return items[0] if items else None
        one, rest = data[:1], data[1:]
        if one[0] >= 0x80:
            one, rest = data, b""
        self.pending += rest
        items = parse_host_keys(one)
        return items[0] if items else None

    def next_items(self, timeout=0.05):
        data = self.read_input(timeout)
        return parse_host_keys(data) if data else []

    def run(self):
        self.ui_thread = threading.current_thread()
        saved = termios.tcgetattr(self.fd) if os.isatty(self.fd) else None
        if saved:
            tty.setraw(self.fd)
        self.out.write("\x1b[?1049h\x1b[?25l\x1b[2J")
        self.redraw(full=True)
        try:
            while not self.done:
                self.service()
                data = self.read_input(0.05)
                if data:
                    self.handle(data)
        finally:
            self.done = True
            self.out.write("\x1b[0m\x1b[?25h\x1b[?1049l")
            self.out.flush()
            if saved:
                termios.tcsetattr(self.fd, termios.TCSADRAIN, saved)

    def handle(self, data):
        t = self.term
        i = data.find(bytes([self.prefix]))
        if i >= 0:
            if i:
                self.handle(data[:i])
            rest = data[i + 1:]
            if not rest:
                rest = self.read_input(5.0)
            if rest[:1] == bytes([self.prefix]):
                if not t.busy:
                    t.send(bytes([self.prefix]))
            elif rest:
                self.command(rest[:1].decode("latin-1"))
                rest = rest[1:]
                if rest:
                    self.pending += rest
            return
        if t.busy:
            if b"\x1b" in data or b"\x18" in data:
                t.cancel_transfer()
            return
        for kind, v in parse_host_keys(data):
            if kind == "key":
                t.send_key(v)
            else:
                t.send_text(v)

    # ---- what Commands needs
    def ask(self, prompt, default=""):
        self.prompt = [prompt, default]
        self.redraw()
        try:
            while not self.done:
                self.service()
                for kind, v in self.next_items():
                    if kind == "key":
                        if v == "enter":
                            return self.prompt[1]
                        if v == "esc":
                            return None
                        if v == "bs":
                            self.prompt[1] = self.prompt[1][:-1]
                        elif v == "tab":
                            self.prompt[1] = complete(self.prompt[1])
                    else:
                        if "\x03" in v:
                            return None
                        if "\x15" in v:
                            self.prompt[1] = ""
                            v = v.replace("\x15", "")
                        self.prompt[1] += "".join(ch for ch in v if ch >= " ")
                    self.redraw()
            return None
        finally:
            self.prompt = None
            self.redraw()

    def choose(self, prompt, options, default=None):
        """The options listed over the screen, the answer (number or name) typed on the status line;
        Enter alone takes the default, when there is one."""
        short = "  ".join(f"{_digit(i)} {o}" for i, o in enumerate(options))
        lines = [prompt, ""] + [f"  {_digit(i)}  {o}" for i, o in enumerate(options)]
        if default is not None:
            lines += ["", f"Enter: {options[default]}"]
        old = self._overlay(lines)
        try:
            while True:
                ans = self.ask(f"{prompt}: {short}", "")
                if ans is None:
                    return None
                ans = ans.strip()
                if not ans:
                    if default is not None:
                        return default
                    continue
                for i, o in enumerate(options):
                    if ans == _digit(i) or o.lower() == ans.lower():
                        return i
                matches = [i for i, o in enumerate(options) if o.lower().startswith(ans.lower())]
                if len(matches) == 1:
                    return matches[0]
        finally:
            self.view.s = self.view.ras.s = old
            self.redraw(full=True)

    def _overlay(self, lines):
        """Show text lines in place of the remote screen; returns the screen to put back."""
        s = Screen()
        for r, line in enumerate(lines[:s.rows]):
            data = self.term.cp.encode_lossy(line)[:s.cols]
            s.put_text(r, 0, data, bytes([0x1F if r == 0 else 0x07]) * len(data))
        s.cursor_visible = False
        old = self.view.s
        self.view.s = self.view.ras.s = s
        self.redraw(full=True)
        return old

    def ask_files(self, prompt):
        ans = self.ask(prompt + " (Tab completes)", "")
        if not ans:
            return None
        paths = split_paths(ans)
        missing = [p for p in paths if not os.path.isfile(p)]
        if missing:
            self.term.set_message(f"no such file: {missing[0]}")
            return None
        return paths

    def show_text(self, title, text):
        """Show text over the terminal screen until a key is pressed."""
        self.prompt = [title, "(any key)"]
        old = self._overlay(text.split("\n"))
        try:
            while not self.done and self.next_key(0.1) is None:
                self.service()
        finally:
            self.prompt = None
            self.view.s = self.view.ras.s = old
            self.redraw(full=True)

    def scrollback(self):
        t = self.term
        if not t.s.scrollback:
            t.set_message("the scrollback is empty")
            return
        page = t.s.rows - 1
        t.scroll_view(to=page)
        try:
            while not self.done:
                self.service()
                for kind, v in self.next_items():
                    if kind != "key":
                        if v in ("q", "Q"):
                            return
                        continue
                    if v in ("esc", "enter"):
                        return
                    step = {"pgup": page, "pgdn": -page, "up": 1, "down": -1}.get(v)
                    if step:
                        t.scroll_view(step)
                    elif v == "home":
                        t.scroll_view(to=len(t.s.scrollback))
                    elif v == "end":
                        t.scroll_view(to=0)
        finally:
            t.scroll_view(to=0)

    def codepage_changed(self, cp):
        v = self.view
        v.cp = v.ras.cp = cp
        v.ras.fonts = {}
        self.redraw(full=True)

    def quit(self):
        self.done = True


def _digit(i):
    return "123456789abcdefghijklmnopqrstuvwxyz"[i] if i < 35 else str(i)


def complete(text):
    """Tab completion of the last path in a prompt."""
    import glob
    head, sep, last = text.rpartition(" ")
    cands = sorted(glob.glob(os.path.expanduser(last) + "*"))
    if not cands:
        return text
    common = os.path.commonprefix(cands)
    if len(cands) == 1 and os.path.isdir(common):
        common += "/"
    return head + sep + common
