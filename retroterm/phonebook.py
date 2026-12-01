# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""The dialling directory: a text file, one entry per line, '#' starts a comment.

    NAME | TARGET | option=value ...

A line starting with '#' is a comment ('#' inside a line is kept: dial strings may have it).

TARGET is a phone number (dialled with the modem commands on the serial port) or anything --port takes
(telnet:host:port, /dev/ttyUSB0, dosbox:..., exec:...). Options: emulation, codepage, baud, framing,
flow (none rtscts dsrdtr xonxoff rtscts+xonxoff dsrdtr+xonxoff; XON/XOFF on a non-serial line done in
software), parity (none even odd mark space; on a non-serial line done in software), backspace (bs or del),
prefix (the dial command, ATDT by default), look (vga, vga-cp, ega or lcd: the GUI's and the web
Terminal's look for this device), and the transfer defaults for the device: transfer
(binary, text or auto: preselected in the upload / download dialogs and used by auto-start),
apply_mode (yes/no: set received Unix mode bits, default no), mtime (yes/no: set received dates,
default yes). Example:

    Palmtop Datacomm | /dev/ttyUSB0      | baud=19200 codepage=hp200lx-cm866 emulation=ansi
    A telnet BBS     | telnet:bbs.example.org:23 | emulation=ansi codepage=cp437
    Night line       | 555-0123          | baud=2400
    Old Unix box     | /dev/ttyS0        | baud=9600 framing=7E1 transfer=text

Default file: ~/.config/retroterm/phonebook.txt (--phonebook).
"""
import os
import re

DEFAULT = os.path.expanduser("~/.config/retroterm/phonebook.txt")
NUMBER = re.compile(r"^[0-9*#,;WPTwpt()\-+ ]+$")


class Entry:
    def __init__(self, name, target, options):
        self.name, self.target, self.options = name, target, options

    @property
    def is_number(self):
        return bool(NUMBER.match(self.target)) and any(c.isdigit() for c in self.target)

    def __repr__(self):
        return f"Entry({self.name!r}, {self.target!r}, {self.options!r})"

    def line(self):
        opts = " ".join(f"{k}={v}" for k, v in self.options.items() if v not in (None, ""))
        return f"{self.name} | {self.target}" + (f" | {opts}" if opts else "")


def save(entries, path=DEFAULT):
    """Write the entries, keeping the file's leading comment lines (its own notes)."""
    head = []
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as f:
            for line in f:
                if line.strip() and not line.lstrip().startswith("#"):
                    break
                head.append(line.rstrip("\n"))
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path + ".new", "w", encoding="utf-8") as f:
        f.write("".join(x + "\n" for x in head + [e.line() for e in entries]))
    os.replace(path + ".new", path)


def load(path=DEFAULT):
    entries = []
    if not os.path.isfile(path):
        return entries
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = [p.strip() for p in line.split("|")]
            if len(parts) < 2 or not parts[1]:
                continue
            opts = {}
            for word in (parts[2].split() if len(parts) > 2 else []):
                k, _, v = word.partition("=")
                opts[k.lower()] = v
            entries.append(Entry(parts[0], parts[1], opts))
    return entries
