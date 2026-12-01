# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""The program's own commands, shared by both views: Alt+letter in the GUI (as Telix and Telemate), the
command prefix (Ctrl-A by default, as minicom) then the letter in the terminal view.

A view implements: ask(prompt, default) -> str or None, choose(prompt, options, default=None) -> index
or None, ask_files(prompt) -> [paths] or None, show_text(title, text), scrollback(), quit(),
codepage_changed(cp), call(fn), show_status() (the transfer status panel), show_log() (the transfer
log with its actions and statistics).
"""
import os
import shlex

from . import emulation, phonebook
from .connection import open_connection
from .terminal import BATCH, TRANSFER_MODE_TEXT, TRANSFER_MODES, available_protocols


def transfer_line_check(protocol, term):
    from . import transfer
    return transfer.line_check(protocol, term.transfer_options())


def yes(v):
    return str(v).lower() in ("1", "yes", "on", "true", "y")

COMMANDS = [
    ("d", "dial", "dial: the phonebook, a number (modem) or an address"),
    ("h", "hangup", "hang up / disconnect"),
    ("r", "download", "receive files (download), choose the protocol"),
    ("u", "upload", "send files (upload), choose the protocol"),
    ("g", "kermit", "Kermit server: GET, SEND, REMOTE, FINISH, BYE to a remote server, or be one here"),
    ("w", "host", "host mode: wait for calls, give the caller a menu of this folder's files (Esc ends)"),
    ("s", "status", "the transfer status panel (the running or the last transfer)"),
    ("f", "log", "the transfer log: entries, actions on them (mode, date, convert, undo), stats"),
    ("l", "capture", "capture what arrives to a file (on / off)"),
    ("b", "scrollback", "scrollback: PgUp PgDn arrows Home End, Esc back"),
    ("t", "emulation", "emulation: " + ", ".join(emulation.NAMES)),
    ("k", "codepage", "the device's codepage"),
    ("i", "ice", "iCE colours (bright backgrounds instead of blink)"),
    ("e", "echo", "local echo (on / off)"),
    ("o", "doorway", "DoorWay keys (on / off): extended keys as NUL + scan code, Alt+keys to the remote"),
    ("c", "clear", "clear the screen"),
    ("z", "help", "this help"),
    ("x", "quit", "exit"),
]
BY_KEY = {k: name for k, name, _ in COMMANDS}


class Commands:
    term = None
    phonebook_path = phonebook.DEFAULT
    line_options = {}                 # --baud, --framing, --flow for connections opened by dial

    def command(self, letter):
        name = BY_KEY.get(letter.lower())
        if name is None:
            return False
        if self.term.busy and name not in ("quit", "help", "status"):
            self.term.set_message("a transfer is running (Esc cancels it)")
            return True
        try:
            getattr(self, "cmd_" + name)()
        except (ValueError, OSError, ConnectionError) as e:
            self.term.set_message(f"{name}: {e}")
        return True

    def help_text(self, how):
        lines = [f"retroterm commands: {how} then the letter", ""]
        lines += [f"  {k.upper()}  {text}" for k, _, text in COMMANDS]
        lines += ["", "ZMODEM downloads start by themselves when the remote runs sz; a remote rz asks for",
                  "the files to send. Kermit downloads start on the remote's Send-Init.",
                  f"Downloads go to {self.term.download_dir}"]
        return "\n".join(lines)

    # ---- commands
    def cmd_dial(self):
        entries = phonebook.load(self.phonebook_path)
        opts = [f"{e.name}  ({e.target})" for e in entries] + ["type a number or an address ..."]
        i = self.choose(f"Dial ({self.phonebook_path})", opts)
        if i is None:
            return
        if i < len(entries):
            entry = entries[i]
        else:
            target = self.ask("Number (modem) or address (telnet:host:port, /dev/ttyS0 ...)", "")
            if not target:
                return
            entry = phonebook.Entry(target, target, {})
        self.dial(entry)

    def apply_entry(self, o):
        """A phonebook entry's terminal options: backspace, emulation, codepage, look (a view that has
        looks: set_look), transfer defaults."""
        if o.get("backspace") in ("bs", "del"):
            self.term.backspace = o["backspace"]
        if "emulation" in o:
            self.term.set_emulation(o["emulation"])
        if "codepage" in o:
            self.codepage_changed(self.term.set_codepage(o["codepage"]))
        if o.get("look") and hasattr(self, "set_look"):
            self.set_look(o["look"])
        apply_entry_transfer_options(self.term, o)

    def dial(self, entry):
        o = entry.options
        self.apply_entry(o)
        if entry.is_number:
            conn = self.term.conn
            if "baud" in o and hasattr(conn, "set_baud"):
                conn.set_baud(int(o["baud"]))
            self.term.dial_number(entry.target.replace(" ", ""), o.get("prefix", "ATDT"))
            return
        lo = dict(self.line_options)
        for k in ("baud", "framing", "flow", "parity"):
            if k in o:
                lo[k] = int(o[k]) if k == "baud" else o[k]
        self.term.set_message(f"connecting to {entry.target} ...")
        conn = open_connection(entry.target, term_type=self.term.emu.label.upper(), **lo)
        self.term.connect(conn)

    def cmd_hangup(self):
        self.term.hangup()

    def _protocol(self, title):
        protocols = available_protocols()
        if not protocols:
            raise ValueError("no file-transfer protocols (retroterm/transfer is missing)")
        i = self.choose(title, list(protocols))
        return None if i is None else protocols[i]

    def _mode(self, title, modes):
        """The transfer mode for this transfer, the device's default preselected."""
        default = self.term.transfer_mode if self.term.transfer_mode in modes else modes[0]
        labels = [TRANSFER_MODE_TEXT[m] + ("  (default)" if m == default else "") for m in modes]
        i = self.choose(title, labels, default=modes.index(default))
        return None if i is None else modes[i]

    def cmd_download(self):
        p = self._protocol("Download protocol")
        if p is None:
            return
        why = transfer_line_check(p, self.term)
        if why:
            raise ValueError(why)
        name = None
        if p.startswith("xmodem") or p.startswith("ascii"):
            name = self.ask("File name (XMODEM carries none)", "xmodem.bin" if not p.startswith("ascii")
                            else "ascii.txt")
            if not name:
                return
        if p == "ascii-raw":
            self.term.download(p, name=name, text="binary")    # a capture of the bytes as they come
            return
        # "auto" needs a sender's text flag: Kermit (type A) and ZMODEM (ZCNL) have one
        modes = TRANSFER_MODES if p in ("kermit", "zmodem") else ("binary", "text")
        mode = self._mode("Download as", modes)
        if mode is None:
            return
        self.term.download(p, name=name, text=mode)

    def cmd_upload(self):
        p = self._protocol("Upload protocol")
        if p is None:
            return
        why = transfer_line_check(p, self.term)
        if why:
            raise ValueError(why)
        paths = self.ask_files(f"Files to send with {p}" + ("" if p in BATCH else " (one file)"))
        if not paths:
            return
        if p == "ascii-raw":
            self.term.upload(p, paths, text="binary")           # the file's bytes, nothing converted
            return
        mode = self._mode("Send as", ("binary", "text"))
        if mode is None:
            return
        self.term.upload(p, paths, text=mode)

    KERMIT_MENU = ("GET files from the remote server", "SEND files to the remote server",
                   "REMOTE command (dir, cd, pwd, space, delete, type, help, who, host)",
                   "FINISH: end the remote server", "BYE: end the remote server and log it out",
                   "be a Kermit server here (until the other side's FINISH or BYE, or Esc)")

    def cmd_kermit(self):
        """The palmtop Datacomm's "Kermit Get" and "Kermit Commands" in one menu."""
        if "kermit" not in available_protocols():
            raise ValueError("Kermit is not there (retroterm/transfer/kermit.py)")
        why = transfer_line_check("kermit", self.term)
        if why:
            raise ValueError(why)
        i = self.choose("Kermit server", list(self.KERMIT_MENU))
        if i is None:
            return
        t = self.term
        if i == 0:
            spec = self.ask("Files to get (the server's names and wildcards, several separated by spaces)", "")
            if not spec:
                return
            mode = self._mode("Download as", TRANSFER_MODES)
            if mode is not None:
                t.kermit_get(spec.split(), text=mode)
        elif i == 1:
            paths = self.ask_files("Files to send to the Kermit server")
            if paths:
                mode = self._mode("Send as", ("binary", "text"))
                if mode is not None:
                    t.upload("kermit", paths, text=mode)
        elif i == 2:
            line = self.ask("REMOTE command and its argument (dir *.txt, cd sub, pwd, type a.txt ...)", "dir")
            if line:
                cmd, _, args = line.strip().partition(" ")
                t.kermit_command(cmd.lower(), args.strip())
        elif i in (3, 4):
            t.kermit_command("finish" if i == 3 else "bye")
        else:
            d = self.ask("Serve this directory (files sent to us go there too)", t.download_dir)
            if d:
                t.kermit_serve(os.path.expanduser(d))

    HOST_ANSWER = ("a direct cable: a call starts with the caller's Enter", "a modem: answer RING with ATA",
                   "a modem that answers by itself (S0>0): wait for CONNECT")

    def cmd_host(self):
        """Host mode (as Qmodem's / Procomm's): wait for calls on this line and give the caller a menu."""
        t = self.term
        if t.conn is None:
            raise ValueError("host mode needs a line: open one first (D), or start with --host listen:PORT")
        d = self.ask("Offer this folder to callers (their uploads go there too)", t.download_dir)
        if not d:
            return
        pw = self.ask("Password for callers (empty: none)", "")
        if pw is None:
            return
        i = self.choose("The line is", list(self.HOST_ANSWER), default=0)
        if i is None:
            return
        t.host(os.path.expanduser(d), password=pw or None, answer=(None, "ring", "auto")[i])

    def cmd_status(self):
        st = self.term.xstatus
        if st is None:
            self.term.set_message("no transfer yet in this session")
            return
        self.show_status()

    def cmd_log(self):
        if self.term.event_log is None:
            self.term.set_message("the transfer log is off")
            return
        self.show_log()

    def cmd_capture(self):
        if self.term.capture:
            self.term.close_capture()
            return
        path = self.ask("Capture to file", os.path.join(self.term.download_dir, "capture.log"))
        if path:
            self.term.open_capture(path)

    def cmd_scrollback(self):
        self.scrollback()

    def cmd_emulation(self):
        i = self.choose("Emulation", list(emulation.NAMES))
        if i is not None:
            self.term.set_emulation(emulation.NAMES[i])

    def cmd_codepage(self):
        name = self.ask("Codepage (cp437, cp866, hp200lx-cm866, keyrus-866, ...)", self.term.cp.name)
        if name:
            self.codepage_changed(self.term.set_codepage(name))

    def cmd_ice(self):
        self.term.toggle_ice()

    def cmd_echo(self):
        self.term.local_echo = not self.term.local_echo
        self.term.set_message("local echo " + ("on" if self.term.local_echo else "off"))

    def cmd_doorway(self):
        self.term.toggle_doorway()

    def cmd_clear(self):
        self.term.clear_screen()

    def cmd_help(self):
        self.show_text("retroterm", self.help_text(self.how))

    def cmd_quit(self):
        self.quit()


LOG_ACTIONS = (("m", "apply mode"), ("d", "announced date"), ("a", "arrival date"), ("c", "convert to local"),
               ("r", "convert to remote"), ("u", "undo"))


def log_action(log, key, n, codepage=None):
    """A log screen key on entry n -> the message to show. Errors come back as text too."""
    try:
        if key == "m":
            r = log.apply_mode(n)
            return "entry %d: mode %o applied" % (n, r["after"]["mode"])
        if key in ("d", "a"):
            log.set_date(n, arrival=key == "a")
            return "entry %d: %s date set" % (n, "arrival" if key == "a" else "announced")
        if key in ("c", "r"):
            r = log.convert(n, "local" if key == "c" else "remote", codepage)
            return "entry %d: converted (%s), original kept in %s" % (n, r["codepage"], r["backup"])
        if key == "u":
            r = log.undo(n)
            return "entry %d: %s undone" % (n, r["what"])
    except (KeyError, ValueError, OSError) as e:
        return "entry %d: %s" % (n, e.args[0] if isinstance(e, KeyError) else e)
    return ""


def wrap_lines(lines, width=80):
    out = []
    for line in lines:
        while len(line) > width:
            cut = line.rfind(" ", 20, width)
            cut = cut if cut > 0 else width
            out.append(line[:cut])
            line = "           " + line[cut:].lstrip()
        out.append(line)
    return out


def apply_entry_transfer_options(term, o):
    """A phonebook entry's transfer defaults: transfer=binary|text|auto, apply_mode=yes|no,
    mtime=yes|no."""
    if "transfer" in o:
        if o["transfer"] not in TRANSFER_MODES:
            raise ValueError("phonebook: transfer=binary, text or auto")
        term.transfer_mode = o["transfer"]
    if "apply_mode" in o:
        term.apply_mode = yes(o["apply_mode"])
    if "mtime" in o:
        term.apply_mtime = yes(o["mtime"])


def split_paths(text):
    try:
        words = shlex.split(text)
    except ValueError:
        words = text.split()
    return [os.path.expanduser(w) for w in words]
