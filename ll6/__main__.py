# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
r"""View and type on the DOS screen of a PC running LapLink for Windows 6.00's DOS remote-control host.

    python3 -m ll6 -p /dev/ttyUSB0 dump
    python3 -m ll6 -p /dev/ttyUSB0 keys "dir{enter}" ; dump
    python3 -m ll6 -p dosbox:127.0.0.1:7110 --user GUEST dump          (a host in DOSBox-X)

On the host: LOADRC (TBCOM02, CMDOS, RCDOS) with LLW.INI's COM port set up as a modem (Type=Modem,
Enabled=Yes, AutoAnswer=Yes, DOSModem=<port>, Baud=...) and a TSI.PWD file; use a null-modem cable with
RTS/CTS and DTR->DCD. This program answers the host's modem commands itself.

Commands (several separated by ";"): dump (screen as text), keys TEXT (type; \r \n \t \e \b \\ \xNN, and
{enter} {esc} {f1}..{f12} {up} {down} {left} {right} {home} {end} {pgup} {pgdn} {ins} {del} {tab}
{backspace}; {{ for a brace), wait SECONDS, info.
view [gui|term]: show the remote screen pixel-exact (real PC fonts for --codepage in --look, blink, 4:3)
in a window or in this terminal, and send what you type; "~." at the start of a line leaves the term view.

A LapLink for Windows host on a Cable (Type=Serial) COM port: file transfer and chat (ll6/wincmd.py):
    python3 -m ll6 -p dosbox:127.0.0.1:7120 vols \\; ls 'C:\\' \\; get 'C:\\AUTOEXEC.BAT' . \\; put x.txt 'C:\\TEMP'
peer, vols, ls PATH, get REMOTE [LOCAL], put LOCAL [DIR], mkdir/rm/ren, chat TEXT (options such as
--listen S go before the commands: python3 -m ll6 -p ... --listen 60 chat hello).
"""
import argparse
import logging
import sys

from . import wincmd
from .cable import LinkDown as CableDown
from .client import Client
from .ft import FtError
from .keys import unescape
from .link import LinkDown
from .session import SessionError


def dump(c, out):
    s = c.sink
    if getattr(s, "graphics", False):
        out.write("[graphics mode %02Xh %sx%s, %d tiles]\n" % (s.mode, s.width_px, s.height_px, len(s.tiles)))
        return
    out.write(s.text(c.codepage) + "\n")


TERM_KEYS = {b"\r": (0x0D, 0x1C, False), b"\x1b": (0x1B, 0x01, False), b"\x7f": (0x08, 0x0E, False),
             b"\x08": (0x08, 0x0E, False), b"\t": (0x09, 0x0F, False),
             b"\x1b[A": (0xE0, 0x48, True), b"\x1b[B": (0xE0, 0x50, True), b"\x1b[C": (0xE0, 0x4D, True),
             b"\x1b[D": (0xE0, 0x4B, True), b"\x1b[H": (0xE0, 0x47, True), b"\x1b[F": (0xE0, 0x4F, True),
             b"\x1b[5~": (0xE0, 0x49, True), b"\x1b[6~": (0xE0, 0x51, True), b"\x1b[2~": (0xE0, 0x52, True),
             b"\x1b[3~": (0xE0, 0x53, True),
             **{seq: (0, 0x3A + i, False) for i, seq in enumerate(
                 (b"\x1bOP", b"\x1bOQ", b"\x1bOR", b"\x1bOS", b"\x1b[15~", b"\x1b[17~", b"\x1b[18~",
                  b"\x1b[19~", b"\x1b[20~", b"\x1b[21~"), 1)}}


def view(a, args):
    """The remote screen, VGA-exact: `view gui` (Tk window, default) or `view term` (this terminal)."""
    import threading
    import time
    from llra.codepage import Codepage
    from dosscreen.model import Screen
    kind = args[0] if args else "gui"
    cp = Codepage(a.codepage)
    screen = Screen()
    c = Client(a.port, a.user, a.password, a.name, a.baud, sink=screen)
    c.codepage = a.codepage
    state = {"text": "connecting...", "stop": False}

    def status():
        return f" {c.host_name or a.port}  {a.baud} baud  {cp.name}  mode {screen.mode:02X}h  {state['text']}"

    def pump():
        try:
            c.connect(a.timeout)
            state["text"] = "connected"
            while not state["stop"]:
                c.poll(0.05)
        except (LinkDown, SessionError, ConnectionError, OSError) as e:
            state["text"] = f"link lost: {e}"
        except Exception as e:      # else the thread ends and the status still says connected
            logging.getLogger("ll6").exception("view")
            state["text"] = f"stopped: {e}"
    threading.Thread(target=pump, daemon=True).start()
    try:
        if kind == "gui":
            from dosscreen.tkview import ScreenWindow
            w = ScreenWindow(screen, cp, scale=a.scale, title=f"DOS screen via LapLink 6 ({a.port})",
                             status=status, on_key=lambda *k: c.send_key(*k), look=a.look)
            w.run()
        else:
            import os
            import select
            import termios
            import tty
            from dosscreen.termview import TermView
            from dosscreen.tkview import SCAN
            v = TermView(screen, cp, status=status)
            fd = sys.stdin.fileno()
            saved = termios.tcgetattr(fd)
            tty.setraw(fd)
            v.open()
            at_line_start = True
            try:
                while True:
                    if not select.select([fd], [], [], 0.2)[0]:
                        v.draw()
                        continue
                    data = os.read(fd, 16)
                    if at_line_start and data == b"~":
                        nxt = os.read(fd, 1)
                        if nxt == b".":
                            break                    # "~." at the start of a line leaves the view
                        data = b"~" + nxt if nxt != b"~" else b"~"
                    k = TERM_KEYS.get(data)
                    if k:
                        ch, scan, ext = k
                        c.send_key(ch, scan, True, ext, 0)
                        c.send_key(ch, scan, False, ext, 0)
                        at_line_start = data == b"\r"
                        continue
                    for ch in data.decode("utf-8", "replace"):
                        b = cp.encode(ch)[:1] or b"?"
                        scan = SCAN.get(ch.lower(), 0)
                        c.send_key(b[0], scan, True, False, 1 if ch.isupper() else 0)
                        c.send_key(b[0], scan, False, False, 1 if ch.isupper() else 0)
                    at_line_start = False
            finally:
                v.close()
                termios.tcsetattr(fd, termios.TCSADRAIN, saved)
    finally:
        state["stop"] = True
        time.sleep(0.2)
        c.close()
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python3 -m ll6", description=__doc__.split("\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    ap.add_argument("-p", "--port", required=True, help="serial device, pyserial URL or dosbox:HOST:PORT")
    ap.add_argument("--baud", type=int, default=115200, help="the host's Baud= (fixed, no negotiation)")
    ap.add_argument("--user", default="", help="login name (checked against the host's login list, if any)")
    ap.add_argument("--password", default="")
    ap.add_argument("--name", default="LINUX", help="our machine name in the connect data")
    ap.add_argument("--codepage", default="cp437",
                    help="the host's codepage (cp437, cp866, keyrus-866 ...; see python3 -m llra --codepage list)")
    ap.add_argument("--scale", type=int, default=2, help="view gui: integer pixel scale (the picture is kept 4:3)")
    ap.add_argument("--look", default="vga", choices=["vga", "vga-cp", "ega"],
                    help="view gui: vga = the bare VGA (IBM's 9-dot fonts, 720x400); vga-cp = a VGA after DOS "
                         "loaded a codepage font (8-dot glyphs in 9-dot cells, the MS-DOS font where this copy "
                         "has it); ega = 8-dot glyphs in 8x14 cells (640x350)")
    ap.add_argument("--settle", type=float, default=1.5, help="seconds without updates that count as settled")
    ap.add_argument("--timeout", type=float, default=60, help="seconds to wait for the host")
    ap.add_argument("--listen", type=float, default=0, help="chat: seconds to print the peer's lines")
    ap.add_argument("--ansi", default="cp1252", help="chat: the Windows codepage of the peer")
    ap.add_argument("--no-compress", action="store_true",
                    help="get/put: plain file blocks (default: LZS-compressed blocks both ways)")
    ap.add_argument("-v", "--verbose", action="count", default=0)
    ap.add_argument("command", nargs=argparse.REMAINDER)
    a = ap.parse_args(argv)
    logging.basicConfig(level=[logging.WARNING, logging.INFO, logging.DEBUG][min(a.verbose, 2)],
                        format="%(relativeCreated)8.0f %(name)s %(message)s")
    words = a.command or ["dump"]
    cmds, cur = [], []
    for w in words:
        if w == ";":
            cmds.append(cur)
            cur = []
        elif w.endswith(";"):
            cur.append(w[:-1])
            cmds.append(cur)
            cur = []
        else:
            cur.append(w)
    if cur:
        cmds.append(cur)
    if cmds and cmds[0] and cmds[0][0] == "view":
        return view(a, cmds[0][1:])
    if cmds and cmds[0] and cmds[0][0] in wincmd.COMMANDS:
        try:
            return wincmd.run(a, cmds)
        except (LinkDown, CableDown, SessionError, FtError, ConnectionError, OSError) as e:
            print("ll6: %s" % e, file=sys.stderr)
            return 1
    c = Client(a.port, a.user, a.password, a.name, a.baud)
    c.codepage = a.codepage
    try:
        c.connect(a.timeout)
        c.settle(a.settle)
        for cmd in cmds:
            if not cmd:
                continue
            name, args = cmd[0], cmd[1:]
            if name == "dump":
                c.settle(a.settle)
                dump(c, sys.stdout)
            elif name == "keys":
                c.type_keys(unescape(" ".join(args)))
                c.settle(a.settle)
            elif name == "wait":
                c.run(float(args[0]))
            elif name == "info":
                d = c.decoder
                print("host %s, services %s" % (c.host_name, c.services))
                print("hello reply %s" % (d.hello_reply.hex(" ") if d.hello_reply else None))
                print("mode kind %s BIOS %s %sx%s, cursor %s" % (d.kind, d.mode, d.cols, d.rows, d.cursor))
                print("messages %s" % {"%02X" % k: v for k, v in sorted(d.counts.items())})
                print("link %s" % c.link.stats)
            else:
                raise SystemExit("unknown command %r" % name)
    except (LinkDown, SessionError, ConnectionError, OSError) as e:
        print("ll6: %s" % e, file=sys.stderr)
        return 1
    finally:
        c.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
