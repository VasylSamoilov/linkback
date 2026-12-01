# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""retroterm: a terminal program for old devices and BBSes (serial, modem, Telnet, DOSBox-X nullmodem).

    python3 -m retroterm /dev/ttyUSB0 --baud 19200 --codepage hp200lx-cm866     (the palmtop's Datacomm)
    python3 -m retroterm telnet:bbs.example.org:23 --view gui                   (a Telnet BBS, VGA look)
    python3 -m retroterm /dev/ttyS0 --baud 2400 --dial 5550123                  (a modem)
    python3 -m retroterm dosbox:127.0.0.1:7101 --view gui --look lcd            (DOSBox-X, palmtop LCD look)
    python3 -m retroterm                                                        (offline; Ctrl-A D dials)
    python3 -m retroterm /dev/ttyS0 --send a.txt b.txt --protocol zmodem        (one-shot, no screen)
    python3 -m retroterm /dev/ttyS0 --framing 7E1 --receive dl/ --protocol kermit --transfer-mode auto
    python3 -m retroterm /dev/ttyS0 --get '*.TXT' --receive dl/ --remote 'dir' --finish  (a Kermit server)
    python3 -m retroterm /dev/ttyS0 --server ~/palmtop            (be a Kermit server until FINISH / BYE)
    python3 -m retroterm log [list|show N|apply-mode N|date N|convert N|undo N|stats]  (the transfer log)
"""
import argparse
import logging
import os
import shutil
import sys

from dosscreen.model import Screen
from llra.codepage import Codepage, list_codepages

from . import emulation, flow, phonebook
from .connection import open_connection
from .terminal import Terminal


def parse_escape(text):
    t = text.strip()
    if t.startswith("^") and len(t) == 2:
        return ord(t[1].upper()) & 0x1F
    if t.lower().startswith("ctrl-") and len(t) == 6:
        return ord(t[5].upper()) & 0x1F
    raise argparse.ArgumentTypeError(f"{text!r}: give ^A or Ctrl-A style")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="retroterm", description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog=__doc__.split("\n\n", 1)[1])
    ap.add_argument("target", nargs="?", help="serial device, pyserial URL (rfc2217://, socket://), "
                    "telnet:HOST[:PORT] or HOST:PORT, dosbox:HOST:PORT, exec:COMMAND; none = start offline")
    ap.add_argument("-p", "--port", dest="port", help="the same as TARGET")
    line = ap.add_argument_group("line")
    line.add_argument("--baud", type=int, default=19200)
    line.add_argument("--framing", default="8N1", help="data bits, parity, stop bits: 8N1, 7E1, ...")
    line.add_argument("--parity", choices=["none", "even", "odd", "mark", "space"],
                      help="overrides the framing's parity (8N1 becomes 7E1 etc.); on a line that is not a serial "
                           "port (exec:, telnet, dosbox:, socket://) the parity is added and stripped in software")
    line.add_argument("--flow", default="none", type=flow.parse_flow, metavar="|".join(flow.FLOWS),
                      help="hardware and software together as rtscts+xonxoff; XON/XOFF on a line that is not a "
                           "serial port is done in software; it is suspended for X/YMODEM, SEAlink and raw "
                           "ASCII transfers (ZMODEM escapes DC1/DC3, Kermit prefixes them)")
    line.add_argument("--dial", metavar="NUMBER", help="dial this number through the modem on the port")
    line.add_argument("--init", default="", help="modem init string sent first, e.g. ATZ")
    line.add_argument("--phonebook", default=phonebook.DEFAULT, help="the dialling directory file")
    emu = ap.add_argument_group("emulation")
    emu.add_argument("--emulation", "-e", default="ansi", choices=list(emulation.NAMES),
                     help="ansi = ANSI-BBS, avatar = AVT/0+ over ANSI-BBS, vt100 (VT102, with VT52 mode), vt220, "
                          "vt320 (8-bit controls, G0-G3, national sets), vt52, tty")
    emu.add_argument("--codepage", "-c", default="cp437",
                     help="the device's character set (list: --codepage list): received bytes are its glyphs, "
                          "typed text is encoded to it")
    emu.add_argument("--ice", action="store_true", help="iCE colours: attribute bit 7 is a bright background")
    emu.add_argument("--backspace", choices=["bs", "del"], help="what Backspace sends (default per emulation)")
    emu.add_argument("--crlf", action="store_true", help="Enter sends CR LF")
    emu.add_argument("--echo", action="store_true", help="local echo (half duplex)")
    emu.add_argument("--term-type", help="Telnet terminal type to announce (default from the emulation)")
    emu.add_argument("--strip8", action="store_true", help="strip bit 7 of received bytes")
    emu.add_argument("--quirk", action="append", metavar="NAME=VALUE", default=[],
                     help="an emulation quirk flag (repeatable): wrap=immediate|deferred, bce, ff_clears, answer_da, "
                          "strip8, c1 (VT220 8-bit controls), gr=dec|codepage, debug_style=hex|glyph|dump, reveal, "
                          "minitel_scroll; yes/no for the flags")
    view = ap.add_argument_group("view")
    view.add_argument("--view", default="term", choices=["term", "gui"],
                      help="term = an 80x25 true-colour frame inside this terminal; gui = a Tk window")
    view.add_argument("--look", default="vga", choices=["vga", "vga-cp", "ega", "lcd"],
                      help="gui: vga = the bare VGA (IBM's 9-dot fonts in 9-dot cells, 720x400); vga-cp = a VGA "
                           "after DOS loaded a codepage font (8-dot glyphs, the MS-DOS font where this copy has "
                           "it, in 9-dot cells); ega = 8-dot glyphs in 8x14 cells (640x350); lcd = the HP 200LX "
                           "LCD with its own fonts")
    view.add_argument("--scale", type=int, default=2, help="gui: integer pixel scale (Ctrl+plus/minus)")
    view.add_argument("--theme", default="auto", choices=["auto", "light", "dark"],
                      help="gui: the window's light or dark theme; auto follows the desktop where it can be read")
    view.add_argument("--lcd-mode", default="80x25", choices=["80x25", "64x18", "40x16"],
                      help="lcd look: the palmtop's text mode; 64x18 and 40x16 show a window on 80x25 that "
                           "follows the cursor")
    view.add_argument("--lcd-colours", default="b4bea4,222a26",
                      help="lcd look: background,ink as hex RGB (assumed tint, not measured)")
    view.add_argument("--escape", type=parse_escape, default=0x01,
                      help="term view: the command prefix key, ^A by default (as minicom)")
    files = ap.add_argument_group("files")
    files.add_argument("--download-dir", default=".", help="where downloads go (default: here)")
    files.add_argument("--capture", metavar="FILE", help="capture received bytes to FILE from the start")
    files.add_argument("--no-auto", dest="auto", action="store_false",
                       help="no ZMODEM / Kermit auto-download and auto-upload")
    files.add_argument("--scrollback", type=int, default=2000, help="scrollback lines")
    files.add_argument("--transfer-mode", default="binary", choices=["binary", "text", "auto"],
                       help="binary: byte-exact (default); text: convert line endings (CR LF <-> LF) and the codepage "
                            "(<-> UTF-8); auto: on receive, convert only what the sender marks as text (Kermit type A, "
                            "ZMODEM ZCNL). The default of the transfer dialogs and of auto-start")
    files.add_argument("--apply-mode", action="store_true",
                       help="set the Unix mode bits a sender announces (YMODEM, ZMODEM, Kermit) on received files")
    files.add_argument("--no-mtime", dest="apply_mtime", action="store_false",
                       help="do not set the announced modification time on received files")
    files.add_argument("--log-dir", help="the transfer logs: transfers.jsonl and sessions/ (default "
                                         "$RETROTERM_LOG_DIR or ~/.local/share/retroterm)")
    files.add_argument("--no-log", dest="xfer_log", action="store_false", help="no transfer logs")
    once = ap.add_argument_group("one-shot transfer (no screen; prints the status summary, exit code 0 = all ok)")
    once.add_argument("--send", nargs="+", metavar="FILE", help="send these files and exit")
    once.add_argument("--receive", metavar="DIR", help="receive into DIR and exit")
    once.add_argument("--protocol", default="zmodem", help="zmodem (default), ymodem, ymodem-g, xmodem-1k, xmodem-1k-g, xmodem-crc, "
                                                         "xmodem, xmodem-relaxed, kermit, ascii, ascii-raw, sealink")
    once.add_argument("--filename", help="--receive with XMODEM/ASCII: the local file name")
    once.add_argument("--resume", action="store_true",
                      help="crash recovery: continue a partial file (ZMODEM both ways; Kermit: --send asks the "
                           "receiver, a Kermit sender's own RESEND is always honoured)")
    once.add_argument("--resume-check", choices=["crc", "date", "length"],
                      help="ZMODEM receive: how a local part is checked before it is continued: crc (default; "
                           "ZCRC of the part), date (its date is the sender's, Procomm's 'by date and time "
                           "match'), length (none)")
    once.add_argument("--zmanage", choices=["newer-or-longer", "crc", "append", "clobber", "newer", "diff",
                                            "protect", "rename"],
                      help="ZMODEM send: the ZF1 management option for files the receiver has (as sz -N, -n, "
                           "-+, -p ...); our receiver honours the sender's")
    files.add_argument("--kermit-charset", choices=["transparent", "ascii", "latin1", "latin2", "latin9",
                                                    "cyrillic-iso", "greek-iso", "hebrew-iso", "utf8"],
                       help="Kermit text transfers: the transfer character set on the wire (MS-DOS Kermit's SET "
                            "TRANSFER CHARACTER-SET), announced in the attribute packet; received text in an "
                            "announced set is converted from it whatever this says")
    files.add_argument("--ascii-echo-wait", action="store_true",
                       help="ASCII upload: wait for each character's echo (Windows Terminal's character-at-a-time "
                            "pacing)")
    once.add_argument("--quiet", "-q", action="store_true", help="no progress line on stderr")
    ks = ap.add_argument_group("Kermit server mode (one-shot; --send with --protocol kermit sends to a server)")
    ks.add_argument("--get", nargs="+", metavar="SPEC",
                    help="GET from the remote Kermit server: names and wildcards in its syntax, one R packet each, "
                         "into --receive DIR (default --download-dir)")
    ks.add_argument("--remote", metavar="'CMD [ARG]'", action="append",
                    help="a REMOTE command to the server: dir, cd, pwd, space, delete, type, help, who, host "
                         "(repeatable; the reply goes to stdout)")
    ks.add_argument("--finish", action="store_true", help="then end the remote server (FINISH)")
    ks.add_argument("--bye", action="store_true", help="then end the remote server and log it out (BYE)")
    ks.add_argument("--server", nargs="?", const="", metavar="DIR",
                    help="be a Kermit server until the client's FINISH or BYE: files sent to us go to DIR, GETs are "
                         "served from DIR (default --download-dir); refuses REMOTE commands, as the palmtop's Datacomm")
    hm = ap.add_argument_group("host mode (one-shot; as Qmodem's / Procomm's host mode: the caller gets a menu)")
    hm.add_argument("--host", nargs="?", const="", metavar="DIR",
                    help="answer calls and offer DIR (default --download-dir): file list, downloads, uploads "
                         "(ZMODEM, YMODEM, XMODEM, Kermit, ASCII), a Kermit server; TARGET may also be "
                         "listen:[HOST:]PORT (Telnet, localhost by default) or rawlisten:[HOST:]PORT")
    hm.add_argument("--answer", choices=["none", "ring", "auto"], default="none",
                    help="a modem on the port: ring = answer RING with ATA, auto = the modem answers (S0>0); "
                         "none (default) = a direct cable, a call starts with the caller's Enter")
    hm.add_argument("--host-password", metavar="TEXT", help="ask the caller for this password (3 tries)")
    hm.add_argument("--calls", type=int, help="end host mode after this many calls")
    ap.add_argument("--log", help="write a debug log to this file")
    if argv is None:
        argv = sys.argv[1:]
    if argv[:1] == ["log"]:
        from . import xferlog
        return xferlog.main(argv[1:])
    a = ap.parse_args(argv)
    if a.codepage == "list":
        for group, names in list_codepages().items():
            print(f"{group}: {' '.join(names) or '-'}")
        return 0
    if a.log:
        logging.basicConfig(filename=a.log, level=logging.DEBUG, format="%(asctime)s %(name)s: %(message)s")
    try:
        cp = Codepage(a.codepage)
    except ValueError as e:
        ap.error(str(e))
    target = a.target or a.port
    screen = Screen()
    screen.set_scrollback(a.scrollback)
    quirks = {"strip8": True} if a.strip8 else {}
    for q in a.quirk:
        name, sep, value = q.partition("=")
        if not sep:
            value = "yes"
        low = value.strip().lower()
        quirks[name.strip()] = (True if low in ("yes", "on", "true", "1") else
                                False if low in ("no", "off", "false", "0") else value.strip())
    quirks = quirks or None
    conn = None
    term_type = a.term_type or emulation.TERM_TYPES.get(a.emulation, a.emulation.upper())
    line_opts = {"baud": a.baud, "framing": a.framing, "flow": a.flow, "parity": a.parity}
    kermit_jobs = bool(a.get or a.remote or a.finish or a.bye or a.server is not None)
    if kermit_jobs:
        if a.server is not None and (a.get or a.remote or a.finish or a.bye or a.send or a.receive):
            ap.error("--server serves; --get / --remote / --finish / --bye / --send / --receive talk to one")
        if a.receive and not a.get:
            ap.error("--receive DIR with server commands: only for --get")
        if a.protocol.lower() not in ("kermit", "zmodem"):      # zmodem: the default, not given
            ap.error("server mode is Kermit's")
        a.protocol = "kermit"
    if (a.send or a.receive or kermit_jobs or a.host is not None) and not target:
        ap.error("--send / --receive / --host / the Kermit server options need a TARGET")
    host_line = None
    if a.host is not None and target.startswith(("listen:", "rawlisten:")):
        from .host import Listener
        kind, _, rest = target.partition(":")
        h, _, p = rest.rpartition(":")
        try:
            host_line = Listener(h.strip("[]") or "127.0.0.1", int(p), telnet=kind == "listen")
        except (OSError, ValueError) as e:
            print(f"retroterm: {target}: {e}", file=sys.stderr)
            return 2
        target = None
    if target:
        try:
            conn = open_connection(target, term_type=term_type, env={"TERM": term_type.lower()}, **line_opts)
        except (OSError, ValueError) as e:
            print(f"retroterm: {target}: {e}", file=sys.stderr)
            return 2
    log_dir = (a.log_dir or "") if a.xfer_log else None
    extra = {}
    if a.resume_check:
        extra["resume_check"] = a.resume_check
    if a.zmanage:
        extra["manage"] = a.zmanage
    if a.kermit_charset:
        extra["kermit_charset"] = a.kermit_charset
    if a.ascii_echo_wait:
        extra["echo_wait"] = True
    term = Terminal(conn, screen, cp, a.emulation, quirks=quirks, download_dir=a.download_dir,
                    backspace=a.backspace, enter_crlf=a.crlf, local_echo=a.echo, auto_transfer=a.auto,
                    ice=a.ice, transfer_mode=a.transfer_mode, apply_mode=a.apply_mode, apply_mtime=a.apply_mtime,
                    log_dir=log_dir, transfer_extra=extra)
    if a.host is not None:
        return host_mode(a, term, host_line)
    if a.send or a.receive or kermit_jobs:
        return one_shot(a, term)
    if conn is not None:
        term.set_message("connected")     # the line itself is in the status bar's line field
    else:
        term.set_message("offline: dial with the D command")
    if a.capture:
        term.open_capture(a.capture)
    if a.view == "gui":
        from .gui import GuiUI
        colours = tuple(tuple(bytes.fromhex(c)) for c in a.lcd_colours.split(","))
        ui = GuiUI(term, look=a.look, scale=a.scale, lcd_mode=a.lcd_mode, lcd_colours=colours,
                   title=f"retroterm {target or ''}".strip(), theme=a.theme)
    else:
        if not os.isatty(sys.stdin.fileno()):
            print("retroterm: the term view needs a terminal (or use --view gui)", file=sys.stderr)
            return 2
        from .termui import TermUI
        ui = TermUI(term, prefix=a.escape)
    ui.phonebook_path = a.phonebook
    ui.line_options = line_opts
    term.start()
    if a.init and conn is not None:
        term.send(a.init.encode("ascii") + b"\r")
    if a.dial:
        try:
            term.dial_number(a.dial)
        except ValueError as e:
            term.set_message(str(e))
    try:
        ui.run()
    except KeyboardInterrupt:
        pass
    finally:
        term.stop()
    return 0


def host_mode(a, term, line):
    """--host: answer calls without a screen; each note and transfer summary is printed. Ctrl-C ends it."""
    shown = {"msg": None}

    def message_changed(what):
        if what == "status" and term.message != shown["msg"]:
            shown["msg"] = term.message
            print(term.message.replace("  [Esc ends host mode]", ""))
            sys.stdout.flush()
    term.s.listeners.append(message_changed)
    if a.init and term.conn is not None and a.answer == "none":
        term.conn.write(a.init.encode("ascii") + b"\r")
    job = {"kind": "host", "dest": a.host or None, "password": a.host_password, "emulation": a.emulation,
           "line": line, "calls": a.calls, "answer": a.answer}
    if line is None and a.answer in ("ring", "auto"):
        from .host import ModemLine
        job["line"] = ModemLine(term.conn, a.answer, init=a.init)
    try:
        term.run_host(job)
    except KeyboardInterrupt:
        term.cancel.set()
    finally:
        if line is not None:
            line.close()
        if term.conn is not None:
            try:
                term.conn.close()
            except OSError:
                pass
    calls = getattr(term, "host_calls", [])
    return 0 if all(all(r.ok for r in res) for _, res in calls) else 1


def one_shot(a, term):
    """--send / --receive: the transfer without a screen, the status summary printed at the end."""
    import time
    from .terminal import BATCH, available_protocols
    protocol = a.protocol.lower()
    if protocol not in available_protocols():
        print(f"retroterm: unknown protocol {a.protocol!r}", file=sys.stderr)
        return 2
    conn = term.conn
    try:
        if a.init:
            conn.write(a.init.encode("ascii") + b"\r")
            time.sleep(0.5)
        if a.dial:
            term.dial_number(a.dial)
            end = time.monotonic() + 60
            while not term.connect_result and time.monotonic() < end:
                data = conn.read(4096, 0.2)
                if data:
                    term.feed(data)
            if not term.connect_result:
                print("retroterm: no CONNECT from the modem", file=sys.stderr)
                return 3
        jobs = []
        if a.send:
            missing = [p for p in a.send if not os.path.isfile(p)]
            if missing:
                print(f"retroterm: no such file: {missing[0]}", file=sys.stderr)
                return 2
            if protocol not in BATCH and len(a.send) > 1:
                print(f"retroterm: {protocol} sends one file at a time", file=sys.stderr)
                return 2
            jobs.append({"direction": "send", "protocol": protocol, "paths": a.send, "resume": a.resume})
        elif a.receive and not a.get:
            jobs.append({"direction": "receive", "protocol": protocol, "dest": a.receive, "name": a.filename,
                         "resume": a.resume})
        if a.get:
            jobs.append({"direction": "receive", "protocol": "kermit", "kind": "get", "specs": a.get,
                         "dest": a.receive, "resume": a.resume})
        from .transfer.kermit import REMOTE_COMMANDS
        for line in a.remote or ():
            cmd, _, args = line.strip().partition(" ")
            if cmd.lower() not in REMOTE_COMMANDS or cmd.lower() in ("finish", "bye", "logout"):
                print(f"retroterm: --remote {cmd!r}: one of dir, cd, pwd, space, delete, type, help, who, host",
                      file=sys.stderr)
                return 2
            jobs.append({"direction": "receive", "protocol": "kermit", "kind": "remote", "command": cmd.lower(),
                         "args": args.strip()})
        for cmd in ("finish", "bye"):
            if getattr(a, cmd):
                jobs.append({"direction": "receive", "protocol": "kermit", "kind": "remote", "command": cmd})
        if a.server is not None:
            jobs.append({"direction": "receive", "protocol": "kermit", "kind": "serve", "dest": a.server or None})
        from .transfer.status import compact
        tty = sys.stderr.isatty()
        show = not a.quiet
        inner = term._progress
        state = {"last": 0.0, "len": 0, "shown": False}

        def progress(ev):
            # on a terminal one line updated in place; otherwise (a log, a pipe) a plain line at each new
            # file and end of file, and at most one every 5 seconds in between
            inner(ev)
            if not show:
                return
            now = time.monotonic()
            if tty:
                if now - state["last"] < 0.2 and ev.get("kind") not in ("file", "done"):
                    return
                width = shutil.get_terminal_size((80, 24))[0] - 1
                line = compact(ev, width)[:width]
                sys.stderr.write("\r" + line + " " * max(0, state["len"] - len(line)))
                state["len"] = len(line)
            else:
                if now - state["last"] < 5.0 and ev.get("kind") not in ("file", "done"):
                    return
                sys.stderr.write(compact(ev) + "\n")
            state["last"] = now
            state["shown"] = True
            sys.stderr.flush()
        term._progress = progress
        printed = set()

        def summary():
            # a transfer's status summary, once (a server prints one per transaction)
            st = term.xstatus
            if st is None or st.results is None or id(st) in printed:
                return False
            printed.add(id(st))
            if show and tty and state["shown"]:
                sys.stderr.write("\n")
                state["shown"] = False
            print(st.summary())
            if term.event_log is not None:
                print(f"(logged in {term.event_log.path})")
            sys.stdout.flush()
            return True
        term.on_transfer = lambda what: what == "end" and summary()
        ok = True
        for job in jobs:
            term.results, term.reply = [], None
            term._run(job)
            kind = job.get("kind")
            if kind == "remote":
                rep = term.reply
                if rep is not None and rep.ok:
                    if rep.text:
                        print(rep.text.replace("\r\n", "\n").rstrip("\n"))
                else:
                    print(term.message)
                ok = ok and rep is not None and rep.ok and all(r.ok for r in rep.results)
            elif kind == "serve":
                print(term.message)
                ok = ok and term.serve_how in ("finish", "bye") and all(r.ok for r in term.serve_results)
            else:
                if term.xstatus is None or id(term.xstatus) not in printed and not summary():
                    print(term.message)
                ok = ok and bool(term.results) and all(r.ok for r in term.results)
            if not ok:
                break
        if show and tty and state["shown"]:
            sys.stderr.write("\n")
    except KeyboardInterrupt:
        term.cancel.set()
        return 130
    finally:
        try:
            conn.close()
        except OSError:
            pass
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
