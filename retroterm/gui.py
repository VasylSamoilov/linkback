# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""The GUI view: a Tk window drawing the remote screen pixel for pixel, either as a VGA monitor shows it
(dosscreen/vga.py: the PC font of the codepage, 9-dot cells, 4:3, blinking, iCE colours) or as the
HP 200LX LCD (dosscreen/lcd.py: the palmtop's own ROM / KEYBEZ fonts, monochrome), in a themed window
(retroterm/tkforms.py: Sun Valley light or dark): a menu bar, a toolbar, the transfer panel docked under
the screen, and a status bar with the line, the emulation, the codepage, the line parameters and lights
for the serial port's lines. Ctrl+plus / Ctrl+minus scale the screen. Program commands are Alt+letter
(Alt-Z lists them), as in Telix and Telemate; every other key goes to the remote, wherever the pointer
or the last click was.
"""
import os
import queue
import threading
import time
import tkinter as tk
from tkinter import filedialog, font, ttk

from dosscreen.tkview import ScreenWindow

from . import emulation, phonebook
from .commands import LOG_ACTIONS, Commands, log_action, transfer_line_check
from .connection import FRAMING, HOSTPORT, LETTER, PARITY_LETTER, open_connection
from .flow import FLOWS, flow_parts, lights as flow_lights, line_text, short_text
from .terminal import BATCH, available_protocols
from .tkforms import Form, Light, Table, centre, os_dark, set_text, set_theme, style_menu, text_box

TK_KEYS = {"Up": "up", "Down": "down", "Left": "left", "Right": "right", "Home": "home", "End": "end",
           "Prior": "pgup", "Next": "pgdn", "Insert": "ins", "Delete": "del", "BackSpace": "bs",
           "Return": "enter", "KP_Enter": "enter", "Tab": "tab", "ISO_Left_Tab": "backtab", "Escape": "esc",
           "KP_Up": "up", "KP_Down": "down", "KP_Left": "left", "KP_Right": "right", "KP_Home": "home",
           "KP_End": "end", "KP_Prior": "pgup", "KP_Next": "pgdn", "KP_Insert": "ins", "KP_Delete": "del",
           **{f"F{i}": f"f{i}" for i in range(1, 13)}}
# Alt+letter with a non-Latin layout active (Cyrillic_che ...): the letter of the key's position on a US
# keyboard, from the X11 evdev key codes (Linux)
EVDEV_LETTERS = {**dict(zip(range(24, 34), "qwertyuiop")), **dict(zip(range(38, 47), "asdfghjkl")),
                 **dict(zip(range(52, 59), "zxcvbnm"))}
ALT = 0x0008            # Mod1 on X11
CTRL = 0x0004
SHIFT = 0x0001
SHIFT_F = {f"f{i}": f"f{i + 10}" for i in range(3, 11)}     # Shift+F3..F10 -> F13..F20

LINE_TYPES = (("serial", "Serial port"), ("modem", "Modem on a serial port (dial a number)"), ("telnet", "Telnet"),
              ("socket", "TCP socket (raw)"), ("dosbox", "DOSBox-X nullmodem"), ("exec", "Local program (pty)"))
TYPE_FIELDS = {"serial": ("port", "baud", "data", "parity", "stop", "flow"),
               "modem": ("port", "baud", "data", "parity", "stop", "flow", "number", "prefix"),
               "telnet": ("host", "tcp", "parity", "flow"), "socket": ("host", "tcp", "parity", "flow"),
               "dosbox": ("host", "tcp", "parity", "flow"), "exec": ("command", "parity", "flow")}
BAUDS = ("300", "1200", "2400", "4800", "9600", "19200", "38400", "57600", "115200")
MODE_TEXT = {"binary": "Binary (byte-exact)", "text": "Text (line ends and codepage converted)",
             "auto": "Auto (text where the sender marks it)"}
LINES = (("rts", "RTS"), ("dtr", "DTR"), ("cts", "CTS"), ("dsr", "DSR"), ("cd", "DCD"), ("ri", "RI"))
# the looks (dosscreen.vga.LOOKS and the palmtop's LCD), as the menus, Settings and the status bar name them
LOOKS = (("vga", "VGA"), ("vga-cp", "VGA + DOS codepage"), ("ega", "EGA"), ("lcd", "HP 200LX LCD"))


def status_texts(info, flow_state, online=True):
    """The status bar's line item and flow item (no display needed): ("● /dev/ttyUSB0 · 19200 8N1 ·
    RTS/CTS", "TX held (CTS low) 2.5 s"), plus the dialled number and the CONNECT result."""
    if not online:
        return "○  Offline", ""
    text = "●  " + line_text(info)
    if info.get("number"):
        text += " · ☎ " + info["number"]
    if info.get("connect"):
        text += " · " + info["connect"]
    return text, short_text(flow_state)


def serial_ports():
    try:
        from serial.tools import list_ports
        return ["%s  (%s)" % (p.device, p.description) if p.description and p.description != "n/a" else p.device
                for p in sorted(list_ports.comports(), key=lambda p: p.device)]
    except ImportError:
        return []


def entry_fields(e, port=""):
    """A phonebook entry -> the connection form's values."""
    o, t = e.options, e.target
    m = FRAMING.match(o.get("framing", "8N1")) or FRAMING.match("8N1")
    v = {"name": e.name, "type": "serial", "port": port, "baud": o.get("baud", "19200"), "data": m.group(1),
         "parity": o.get("parity") or PARITY_LETTER[m.group(2).upper()], "stop": m.group(3),
         "flow": o.get("flow", "none"), "number": "", "prefix": o.get("prefix", "ATDT"), "host": "", "tcp": "",
         "command": ""}
    if e.is_number:
        v.update(type="modem", number=t)
    elif t.startswith("exec:"):
        v.update(type="exec", command=t[5:])
    elif t.startswith(("dosbox:", "socket://", "telnet:", "telnet://")) or HOSTPORT.match(t):
        kind = "dosbox" if t.startswith("dosbox:") else "socket" if t.startswith("socket://") else "telnet"
        rest = t.split("://", 1)[1] if "://" in t else t.split(":", 1)[1] if kind != "telnet" or \
            t.startswith("telnet:") else t
        host, _, p = rest.rpartition(":") if ":" in rest else (rest, "", "23")
        v.update(type=kind, host=host, tcp=p)
    else:
        v.update(port=t)
    return v


def fields_entry(v, options=None):
    """The connection form's values -> a phonebook entry (the entry's other options kept)."""
    o = {k: x for k, x in (options or {}).items() if k not in ("baud", "framing", "flow", "parity", "prefix")}
    kind = v["type"]
    if kind in ("serial", "modem"):
        o.update(baud=v["baud"], framing="%s%s%s" % (v["data"], LETTER[v["parity"]], v["stop"]), flow=v["flow"])
        if kind == "modem" and v["prefix"] not in ("", "ATDT"):
            o["prefix"] = v["prefix"]
        target = v["number"].strip() if kind == "modem" else v["port"].split("  (")[0].strip()
    else:
        if v["parity"] != "none":
            o["parity"] = v["parity"]
        if v.get("flow", "none") != "none":
            o["flow"] = v["flow"]                 # XON/XOFF in software on this line
        hp = "%s:%s" % (v["host"].strip(), v["tcp"].strip())
        target = {"telnet": "telnet:" + hp, "socket": "socket://" + hp, "dosbox": "dosbox:" + hp,
                  "exec": "exec:" + v["command"].strip()}[kind]
    return phonebook.Entry(v.get("name", "").strip() or target, target, o)


class GuiUI(Commands):
    how = "Alt"

    def __init__(self, term, look="vga", scale=2, lcd_mode="80x25", lcd_colours=None, title="retroterm",
                 theme="auto"):
        self.term = term
        self.look = look
        self.lcd_mode, self.lcd_colours = lcd_mode, lcd_colours
        self.win = ScreenWindow(term.s, term.cp, scale=scale, title=title, raster=self._raster(term.cp, scale),
                                on_event=self.on_key, background=self._screen_bg(), status_bar=False)
        self.root = self.win.root
        self.root.protocol("WM_DELETE_WINDOW", self.quit)
        self.theme = theme
        dark = os_dark() if theme == "auto" else theme == "dark"
        self.dark = tk.BooleanVar(value=bool(dark))
        set_theme(self.root, self.dark.get())
        self.calls = queue.Queue()
        self.ui_thread = threading.current_thread()
        self.scrolling = False
        term.ui = self
        self.bell = False
        term.on_bell = self._flag_bell        # called by the reader thread under the screen lock: no Tk here
        self.shown = {}                       # widget option values last set (configure only on change)
        self.io, self.io_seen = [0, 0], (0, 0)
        self.line_state, self.stopped = None, False
        self.status_time, self.status_dismissed, self.details_on, self.panel_on = 0.0, None, False, False
        self.last = {}                        # the last choices of the dialogs
        self._menus()
        self._toolbar()
        self._statusbar()
        self._panel()
        self.win.label.pack_configure(expand=True)
        self.win.label.bind("<Button-1>", lambda e: self.root.focus_set())
        threading.Thread(target=self._line_watch, name="retroterm-lines", daemon=True).start()
        self.root.after(30, self._service)
        self.root.after(100, self._poll)

    def _flag_bell(self):
        self.bell = True

    def _screen_bg(self):
        """Around the screen when the window is larger: a grey that sets the screen's own edges off."""
        return "#3a3a3a"

    def _raster(self, cp, scale):
        if self.look == "lcd":
            from dosscreen.lcd import DEFAULT_COLOURS, Rasterizer
            return Rasterizer(self.term.s, cp, self.lcd_mode, scale, colours=self.lcd_colours or DEFAULT_COLOURS)
        from dosscreen.vga import Raster
        return Raster(self.term.s, cp, "4:3", scale, self.look)

    def _set(self, w, **kw):
        """configure() only what changed (the status bar is refreshed ten times a second)."""
        new = {k: v for k, v in kw.items() if self.shown.get((str(w), k)) != v}
        if new:
            w.configure(**new)
            self.shown.update({(str(w), k): v for k, v in new.items()})

    def _state(self, w, on):
        if self.shown.get((str(w), "on")) != on:
            self.shown[(str(w), "on")] = on
            w.state(["!disabled"] if on else ["disabled"])

    def _do(self, fn, *a):
        """Run a GUI action: errors become the status message, the keys go back to the screen."""
        try:
            fn(*a)
        except (ValueError, OSError, ConnectionError) as e:
            self.term.set_message(str(e))
        self.root.focus_set()

    def _cmd(self, letter):
        return lambda: (self.command(letter), self.root.focus_set())

    # ---- the window: menus, toolbar, status bar, transfer panel
    def _menus(self):
        bar = tk.Menu(self.root, tearoff=0)
        self.root.configure(menu=bar)
        self.vars = {k: tk.BooleanVar() for k in ("capture", "echo", "doorway", "ice", "panel")}
        self.emu_var = tk.StringVar(value=self.term.emu.label)
        self.look_var = tk.StringVar(value=self.look)
        self.menu_items = []            # (menu, index, enabled())
        conn = lambda: self.term.conn is not None                 # noqa: E731
        idle = lambda: self.term.busy is None                     # noqa: E731
        line = lambda: conn() and idle()                          # noqa: E731
        emus = tk.Menu(bar, tearoff=0)
        for name in emulation.NAMES:
            emus.add_radiobutton(label=name, value=name, variable=self.emu_var,
                                 command=lambda n=name: self._do(self.term.set_emulation, n))
        looks = tk.Menu(bar, tearoff=0)
        for name, label in LOOKS:
            looks.add_radiobutton(label=label, value=name, variable=self.look_var,
                                  command=lambda n=name: self._do(self.set_look, n))
        spec = {
            "File": [("Capture to file…", "l", None, "capture"), ("Transfer log…", "f", None), None,
                     ("Settings…", self.settings, idle), None, ("Exit", "x")],
            "Connection": [("Connect…", self.connect_dialog, idle, None, "Alt+D"),
                           ("Dial a number…", lambda: self.connect_dialog("modem"), idle),
                           ("Hang up", "h", line), None, ("Host mode…", "w", line), None,
                           ("Local echo", "e", None, "echo"), ("DoorWay keys", "o", None, "doorway")],
            "Transfer": [("Upload…", "u", line), ("Download…", "r", line), ("Kermit server…", "g", line), None,
                         ("Transfer panel", self.toggle_panel, None, "panel", "Alt+S"),
                         ("Transfer log…", "f", None)],
            "View": [("Emulation", emus, None, None, "Alt+T"), ("Codepage…", "k", None), ("iCE colours", "i", None, "ice"),
                     ("Look", looks), None, ("Zoom in", lambda: self.win._rescale(1), None, None, "Ctrl++"),
                     ("Zoom out", lambda: self.win._rescale(-1), None, None, "Ctrl+-"),
                     ("Scrollback", "b"), ("Clear screen", "c"), None,
                     ("Dark mode", self.toggle_dark, None, "dark")],
            "Help": [("Keyboard commands", "z"), ("About retroterm", self.about, None, None, "")]}
        for title, items in spec.items():
            m = tk.Menu(bar, tearoff=0)
            bar.add_cascade(label=title, menu=m)
            for it in items:
                if it is None:
                    m.add_separator()
                    continue
                label, act, enabled, var, accel = (tuple(it) + (None, None, None))[:5]
                if accel is None:
                    accel = "Alt+" + act.upper() if isinstance(act, str) else ""
                cmd = self._cmd(act) if isinstance(act, str) else lambda a=act: self._do(a)
                if isinstance(act, tk.Menu):
                    m.add_cascade(label=label, menu=act, accelerator=accel)
                elif var:
                    # the check shows the terminal's state (_refresh sets it), the click runs the command
                    m.add_checkbutton(label=label, variable=self.dark if var == "dark" else self.vars[var],
                                      accelerator=accel, command=cmd)
                else:
                    m.add_command(label=label, command=cmd, accelerator=accel)
                if enabled:
                    self.menu_items.append((m, m.index("end"), enabled))
            style_menu(m)
        for m in (emus, looks):
            style_menu(m)
        self.emu_menu, self.look_menu = emus, looks

    def toggle_panel(self):
        if self.panel_on and self.term.busy is None:
            self._panel_button()
        elif not self.panel_on:
            self.command("s")

    def _toolbar(self):
        bar = ttk.Frame(self.root, padding=(6, 4))
        bar.pack(side="top", fill="x", before=self.win.label)
        ttk.Separator(self.root).pack(side="top", fill="x", before=self.win.label)
        conn = lambda: self.term.conn is not None                 # noqa: E731
        idle = lambda: self.term.busy is None                     # noqa: E731
        line = lambda: conn() and idle()                          # noqa: E731
        self.tools = []
        for tool in (("⇄", "Connect", self.connect_dialog, idle), ("☎", "Dial", lambda: self.connect_dialog("modem"),
                                                                 idle),
                     ("✕", "Hang up", "h", line), "|", ("⬆", "Upload", "u", line), ("⬇", "Download", "r", line),
                     "|", ("☰", "Log", "f", lambda: self.term.event_log is not None),
                     ("⚙", "Settings", self.settings, idle)):
            if tool == "|":
                ttk.Separator(bar, orient="vertical").pack(side="left", fill="y", padx=6, pady=2)
                continue
            glyph, text, act, enabled = tool
            b = ttk.Button(bar, text=f"{glyph}  {text}", style="Flat.Toolbutton", takefocus=0,
                           command=self._cmd(act) if isinstance(act, str) else lambda a=act: self._do(a))
            b.pack(side="left", padx=1)
            self.tools.append((b, enabled))

    def _statusbar(self):
        sb = ttk.Frame(self.root, padding=(4, 2))
        sb.pack(side="bottom", fill="x", before=self.win.label)
        ttk.Separator(self.root).pack(side="bottom", fill="x", before=self.win.label)
        self.statusbar = sb

        def item(cmd):
            b = ttk.Button(sb, style="Flat.Toolbutton", takefocus=0, command=lambda: self._do(cmd))
            b.pack(side="left")
            ttk.Separator(sb, orient="vertical").pack(side="left", fill="y", padx=2, pady=3)
            return b
        self.st_conn = item(self.connect_dialog)
        self.st_emu = item(lambda: self.emu_menu.tk_popup(self.st_emu.winfo_rootx(), self.st_emu.winfo_rooty()
                                                          - self.emu_menu.winfo_reqheight()))
        self.st_cp = item(lambda: self.command("k"))
        self.st_look = item(lambda: self.look_menu.tk_popup(self.st_look.winfo_rootx(), self.st_look.winfo_rooty()
                                                            - self.look_menu.winfo_reqheight()))
        self.st_look.configure(width=max(len(label) for _, label in LOOKS))     # the bar stays put on a switch
        lights = ttk.Frame(sb)
        lights.pack(side="right", before=self.st_conn)       # packed first: always shown whole
        self.lights = {}
        for key, name in (("tx", "TX"), ("rx", "RX"), ("|", "")) + LINES[:2] + (("|", ""),) + LINES[2:] + \
                (("|", ""), ("hold", "HOLD"), ("xoff", "XOFF")):
            if key == "|":
                ttk.Separator(lights, orient="vertical").pack(side="left", fill="y", padx=4, pady=3)
                continue
            cmd = (lambda k=key: self._do(self.toggle_line, k)) if key in ("rts", "dtr") else \
                (lambda: self._do(self.flow_override)) if key == "xoff" else None
            self.lights[key] = Light(lights, name, command=cmd)
            self.lights[key].pack(side="left")
        # the flow-control state beside its lights: hardware hold and XON/XOFF, each its own light
        self.st_flow = ttk.Label(lights, padding=(4, 0), width=24, anchor="w")     # fixed: the lights stay put
        self.st_flow.pack(side="left")
        ttk.Separator(sb, orient="vertical").pack(side="right", fill="y", padx=4, pady=3)
        self.st_msg = ttk.Label(sb, anchor="w", width=28, padding=(6, 0))     # the window's least width
        self.st_msg.pack(side="left", fill="x", expand=True)

    def _panel(self):
        """The transfer panel, docked between the screen and the status bar."""
        p = ttk.Frame(self.root, padding=(12, 8, 12, 8))
        self.panel = p
        self.panel_sep = ttk.Separator(self.root)
        head = ttk.Frame(p)
        head.pack(fill="x")
        self.x_fold = ttk.Button(head, text="▾", width=2, style="Flat.Toolbutton", takefocus=0,
                                 command=self._fold)
        self.x_fold.pack(side="left")
        self.x_title = ttk.Label(head, font="SunValleyBodyStrongFont", width=1)
        self.x_title.pack(side="left", padx=(4, 0))
        self.x_close = ttk.Button(head, text="Cancel", takefocus=0, command=self._panel_button, width=9)
        self.x_close.pack(side="right")
        self.x_more = ttk.Button(head, text="Details", style="Toggle.TButton", takefocus=0, width=9,
                                 command=lambda: self._details(not self.details_on))
        self.x_more.pack(side="right", padx=6)
        self.x_title.pack_configure(fill="x", expand=True)
        body = ttk.Frame(p)
        self.x_body = body
        body.columnconfigure(1, weight=1)
        # width=1: long texts are cut at the window's edge, they never widen the window
        self.x_variant = ttk.Label(body, anchor="w", width=1)
        self.x_variant.grid(row=0, column=0, columnspan=3, sticky="ew", pady=(2, 4))
        self.x_bars = {}
        for r, name in ((1, "File"), (2, "Batch")):
            lab = ttk.Label(body, text=name)
            bar = ttk.Progressbar(body, maximum=1000, length=280)
            txt = ttk.Label(body, anchor="w", width=46)
            lab.grid(row=r, column=0, sticky="w", padx=(0, 10), pady=2)
            bar.grid(row=r, column=1, sticky="ew", pady=2)
            txt.grid(row=r, column=2, sticky="w", padx=(10, 0))
            self.x_bars[name] = (lab, bar, txt)
        self.x_speed = ttk.Label(body, anchor="w", width=1)
        self.x_speed.grid(row=3, column=0, columnspan=3, sticky="ew", pady=(4, 0))
        self.x_errors = ttk.Label(body, anchor="w", width=1)
        self.x_errors.grid(row=4, column=0, columnspan=3, sticky="ew")
        self.x_text = text_box(p, height=12)
        self.folded = False
        body.pack(fill="x", pady=(4, 0))

    # ---- the UI interface for Terminal
    def call(self, fn):
        if threading.current_thread() is self.ui_thread:
            return fn()
        box, ev = [], threading.Event()
        self.calls.put((fn, box, ev))
        ev.wait()
        return box[0] if box else None

    def _service(self):
        while True:
            try:
                fn, box, ev = self.calls.get_nowait()
            except queue.Empty:
                break
            try:
                box.append(fn())
            finally:
                ev.set()
        if self.bell:
            self.bell = False
            self.root.bell()
        self._status_tick()
        self.root.after(30, self._service)

    # ---- the serial port's lines and the activity lights
    def _port(self):
        conn = self.term.conn
        try:
            if conn is None or conn.line_info().get("type") not in ("serial", "loop", "rfc2217"):
                return None
        except (AttributeError, OSError, ValueError):
            return None
        return getattr(conn, "ser", None)

    def _line_watch(self):
        """Reads the modem lines in a thread of its own (an RFC 2217 port answers over the network)."""
        while not self.stopped:
            ser = self._port()
            state = None
            if ser is not None:
                try:
                    state = {k: bool(getattr(ser, k)) for k, _ in LINES}
                except Exception:              # noqa: BLE001 - a port gone away, a closed one
                    state = None
            self.line_state = state
            time.sleep(0.1)

    def toggle_line(self, key):
        ser = self._port()
        if ser is None:
            raise ValueError("this line has no RTS / DTR")
        if key == "rts" and flow_parts(getattr(self.term.conn, "flow", "none"))[0] == "rtscts":
            raise ValueError("RTS is driven by the RTS/CTS flow control")
        setattr(ser, key, not getattr(ser, key))
        self.term.set_message("%s %s" % (key.upper(), "on" if getattr(ser, key) else "off"))

    def flow_override(self):
        """A click on XOFF: send on although no XON came (our XON/XOFF only; a driver's cannot be told)."""
        fn = getattr(self.term.conn, "override", None)
        if fn is None:
            raise ValueError("the XON/XOFF here is the serial driver's: it resumes on XON only")
        fn()
        self.term.set_message("XOFF overridden: sending again")

    def _count(self, conn):
        """Count the line's bytes for the TX / RX lights: its read and write wrapped on the object (the
        transfers use the same object)."""
        if conn is None or getattr(conn, "_gui_counted", False):
            return
        io, read, write = self.io, conn.read, conn.write

        def counted_read(n, timeout):
            data = read(n, timeout)
            if data:
                io[0] += len(data)
            return data

        def counted_write(data):
            io[1] += len(data)
            return write(data)
        try:
            conn.read, conn.write, conn._gui_counted = counted_read, counted_write, True
        except AttributeError:
            pass

    def _poll(self):
        try:
            self._refresh()
        finally:
            self.root.after(100, self._poll)

    def _refresh(self):
        t = self.term
        conn = t.conn
        self._count(conn)
        idle = t.busy is None
        for b, enabled in self.tools:
            self._state(b, bool(enabled()))
        for m, i, enabled in self.menu_items:
            st = "normal" if enabled() else "disabled"
            if self.shown.get((str(m), i)) != st:
                self.shown[(str(m), i)] = st
                m.entryconfigure(i, state=st)
        for k, v in (("capture", bool(t.capture)), ("echo", t.local_echo), ("doorway", t.doorway), ("ice", t.ice),
                     ("panel", self.panel_on)):
            if self.vars[k].get() != v:
                self.vars[k].set(v)
        if self.emu_var.get() != t.emu.label:
            self.emu_var.set(t.emu.label)
        # the status bar
        try:
            info = t.line_info() if conn is not None else {}
        except (AttributeError, OSError, ValueError):
            info = {}
        fstate = t.flow.state if conn is not None else {}
        what, flow_text = status_texts(info, fstate, conn is not None)
        self._set(self.st_conn, text=what if len(what) <= 64 else what[:63] + "…")
        self._set(self.st_flow, text=flow_text)
        hold, xoff = flow_lights(fstate)
        self.lights["hold"].set(hold)
        self.lights["xoff"].set(xoff)
        emu = t.emu.label + ("52" if getattr(t.emu, "vt_level", 0) and t.emu.vt52 and t.emu.label != "vt52" else "")
        self._set(self.st_emu, text=emu.upper())
        self._set(self.st_cp, text=t.cp.name)
        self._set(self.st_look, text=dict(LOOKS).get(self.look, self.look))
        flags = [f for f, on in (("CAPTURE", t.capture), ("ECHO", t.local_echo), ("DOORWAY", t.doorway),
                                 ("iCE", t.ice), ("XFER " + t.transfer_mode.upper(), t.transfer_mode != "binary"))
                 if on]
        msg = ("[%s]  " % " ".join(flags) if flags else "") + self.status_line()
        room, fnt = self.st_msg.winfo_width() - 14, font.nametofont("SunValleyBodyFont")
        if room > 20 and fnt.measure(msg) > room:          # cut with an ellipsis, not mid-letter at the edge
            while msg and fnt.measure(msg + "…") > room:
                msg = msg[:-1]
            msg += "…"
        self._set(self.st_msg, text=msg)
        # the lights
        rx, tx = self.io
        seen, self.io_seen = self.io_seen, (rx, tx)
        self.lights["rx"].set("na" if conn is None else "act" if rx != seen[0] else "off")
        self.lights["tx"].set("na" if conn is None else "act" if tx != seen[1] else "off")
        state = self.line_state if self._port() is not None else None
        for k, _ in LINES:
            self.lights[k].set("na" if state is None else "on" if state.get(k) else "off")
        if not idle and self.panel_on:
            self._set(self.x_close, text="Cancel")

    # ---- the transfer panel: opens when a transfer starts, stays with the final summary
    def _status_tick(self):
        t = self.term
        now = time.monotonic()
        if (t.transferring() and t.xstatus is not None and not self.panel_on
                and t.xstatus is not self.status_dismissed):
            self._show_panel()
        if self.panel_on and now - self.status_time > 0.25:
            self.status_time = now
            self._panel_fill()

    def _show_panel(self):
        if not self.panel_on:
            self.panel_on = True
            self.panel_sep.pack(side="bottom", fill="x", before=self.win.label)
            self.panel.pack(side="bottom", fill="x", before=self.panel_sep)
        self._panel_fill()

    def show_status(self):
        self._show_panel()
        if self.folded:
            self._fold()
        self._details(True)

    def _fold(self):
        self.folded = not self.folded
        self._set(self.x_fold, text="▸" if self.folded else "▾")
        if self.folded:
            self.x_body.pack_forget()
            self.x_text.frame.pack_forget()
        else:
            self.x_body.pack(fill="x", pady=(4, 0))
            if self.details_on:
                self.x_text.frame.pack(fill="both", expand=True, pady=(8, 0))
        self._panel_fill()

    def _details(self, on):
        self.details_on = on
        self.x_more.state(["selected"] if on else ["!selected"])
        if on and not self.folded:
            self.x_text.frame.pack(fill="both", expand=True, pady=(8, 0))
        else:
            self.x_text.frame.pack_forget()
        self._panel_fill()

    def _panel_button(self):
        if self.term.busy is not None:
            self.term.cancel_transfer()
            return
        self.panel_on = False
        self.panel.pack_forget()
        self.panel_sep.pack_forget()
        self.status_dismissed = self.term.xstatus        # not opened again for this transfer
        self.root.focus_set()

    def _panel_fill(self):
        from .transfer.status import LABELS, STAT_LABELS, batch_cps, batch_eta, duration, fmt_value, human
        st = self.term.xstatus
        if st is None:
            self._set(self.x_title, text="No transfer yet in this session")
            return
        e = st.last or {}
        busy = self.term.busy is not None
        proto = (e.get("protocol") or (self.term.busy or {}).get("protocol") or "?").upper()
        way = {"send": "upload", "receive": "download"}.get(e.get("direction"), "transfer")
        n, idx = e.get("files_total"), len(st.files)
        name = os.path.basename(e.get("file") or "") or "waiting for the other side…"
        title = "%s %s  ·  %s%s" % (proto, way, name, "  ·  file %d%s" % (idx, "/%d" % n if n else "") if idx else "")
        if st.results is not None:
            ok = sum(1 for r in st.results if r.ok)
            title += "  ·  done: %d of %d ok" % (ok, len(st.results))
        elif not busy:
            title += "  ·  ended"
        b, t = e.get("bytes", 0), e.get("total")
        if self.folded and busy:            # folded: the progress in the title line
            title += "  ·  %s%s cps  ·  ETA %s" % ("%d%%  ·  " % (b * 100 // t) if t else "",
                                                   human(e.get("cps", 0)), duration(e.get("eta")))
        self._set(self.x_title, text=title)
        self._set(self.x_close, text="Cancel" if busy else "Close")
        neg = e.get("negotiated") or {}
        variant = "; ".join("%s %s" % (LABELS.get(k, k.replace("_", " ")), fmt_value(v)) for k, v in neg.items()
                            if k not in ("ours", "detection", "recovery") and not isinstance(v, dict))
        self._set(self.x_variant, text=("Variant:  " + variant) if variant else "Variant:  negotiating…")
        finished = st.results is not None and not busy

        def bar(which, done, total, text):
            lab, pb, txt = self.x_bars[which]
            if total or finished:
                if str(pb.cget("mode")) != "determinate":
                    pb.stop()
                    pb.configure(mode="determinate")
                pb.configure(value=1000 * done // total if total else 1000)
            elif str(pb.cget("mode")) != "indeterminate":
                pb.configure(mode="indeterminate")
                pb.start(15)
            self._set(txt, text=text)
        bar("File", b, t, "%s%s / %s bytes   ETA %s" % ("%d%%   " % (b * 100 // t) if t else "", human(b),
                                                       human(t) if t else "?", duration(e.get("eta"))))
        bb, bt = e.get("batch_bytes", 0), e.get("batch_total")
        multi = (n or 0) > 1 or bt
        for w in self.x_bars["Batch"]:
            w.grid() if multi else w.grid_remove()
        if multi:
            bar("Batch", bb, bt, "%s%s bytes   files %d%s   ETA %s" % (
                "%d%%   " % (bb * 100 // bt) if bt else "", human(bb), e.get("files_done", 0),
                "/%d" % n if n else "", duration(batch_eta(e))))
        speed = "Speed:  %s cps now  ·  file average %s cps  ·  batch average %s cps  ·  elapsed %s" % (
            human(e.get("cps", 0)), human(e.get("avg_cps", 0)), human(batch_cps(e)), duration(e.get("elapsed")))
        if e.get("efficiency") is not None:
            speed += "  ·  %d%% of %s baud" % (round(e["efficiency"] * 100), (e.get("line") or {}).get("baud"))
        self._set(self.x_speed, text=speed)
        stats = e.get("stats") or {}
        nerr = e.get("errors", 0)
        counts = ", ".join("%s %d" % (lab, stats[k]) for k, lab in STAT_LABELS if stats.get(k))
        last = ("   last: " + st.messages[-1]) if st.messages else ""
        self._set(self.x_errors, text="Errors:  %d%s%s" % (nerr, " (" + counts + ")" if counts else "", last),
                  foreground="#c42b1c" if nerr or st.refused else "")
        if self.details_on:
            # what the rows above do not show: the line, the peer's and our parameters, quirks, results
            set_text(self.x_text, "\n".join([x for x in st.detail_lines() if not x.startswith(("Variant:", "Errors:"))]
                                            + (["Results:"] + st.result_lines()
                                                                  if st.results else [])))

    # ---- dialogs
    def connect_dialog(self, kind=None):
        """Connection: the line's type and parameters, with the phonebook beside them."""
        t = self.term
        entries = phonebook.load(self.phonebook_path)
        info = t.line_info() if t.conn is not None else {}
        lo = self.line_options or {}
        m = FRAMING.match(lo.get("framing") or "8N1")
        cur = {"name": "", "type": "serial", "port": "", "baud": str(lo.get("baud") or 19200), "data": m.group(1),
               "parity": lo.get("parity") or PARITY_LETTER[m.group(2).upper()], "stop": m.group(3),
               "flow": lo.get("flow") or "none", "number": "", "prefix": "ATDT", "host": "", "tcp": "23",
               "command": ""}
        if info:
            typ = {"loop": "serial", "rfc2217": "serial"}.get(info.get("type"), info.get("type"))
            tgt = info.get("target", "")
            if typ == "exec":
                cur.update(type="exec", command=tgt)
            elif typ in ("telnet", "dosbox", "socket"):
                h, _, p = tgt.split("://", 1)[-1].rpartition(":")
                cur.update(type=typ, host=h.strip("[]"), tcp=p, flow=info.get("flow") or "none")
            elif typ == "serial":
                cur.update(type="modem" if t.dialled else "serial", port=tgt, number=t.dialled or "")
            if info.get("baud"):
                cur.update(baud=str(info["baud"]), data=str(info.get("data_bits", 8)),
                           parity=info.get("parity") or "none", stop="%g" % (info.get("stop_bits") or 1),
                           flow=info.get("flow") or "none")
        if kind:
            cur["type"] = kind
        types = dict(LINE_TYPES)
        f = Form(self.root, "Connection", ok="Connect")
        f.add("name", "Name")
        f.add("type", "Type", "combo", value=types[cur["type"]], values=[x for _, x in LINE_TYPES], width=36)
        f.add("port", "Port", "edit", values=serial_ports() + ["loop://"])
        f.add("baud", "Speed (baud)", "edit", values=BAUDS)
        f.add("data", "Data bits", "combo", values=("8", "7", "6", "5"))
        f.add("parity", "Parity", "combo", values=("none", "even", "odd", "mark", "space"))
        f.add("stop", "Stop bits", "combo", values=("1", "1.5", "2"))
        f.add("flow", "Flow control", "combo", values=FLOWS)
        f.add("number", "Number")
        f.add("prefix", "Dial command", "edit", values=("ATDT", "ATDP", "ATD"))
        f.add("host", "Host")
        f.add("tcp", "TCP port")
        f.add("command", "Command")
        for k, v in cur.items():
            if k != "type":
                f.vars[k].set(v)
        rtypes = {x: k for k, x in LINE_TYPES}

        def shown(form):
            want = TYPE_FIELDS[rtypes.get(form.get("type"), "serial")]
            for k in ("port", "baud", "data", "parity", "stop", "flow", "number", "prefix", "host", "tcp", "command"):
                form.show(k, k in want)
        f.watch(shown)
        # the phonebook, beside the fields
        pb = ttk.Labelframe(f.body, text=" Phonebook ", padding=8)
        pb.grid(row=0, column=2, rowspan=f.row, sticky="nsew", padx=(20, 0))
        f.body.columnconfigure(2, weight=1)
        table = Table(pb, [("name", "Name", 150, "w"), ("target", "Number or address", 190, "w")], height=9)
        table.pack(fill="both", expand=True)
        row = ttk.Frame(pb)
        row.pack(fill="x", pady=(8, 0))

        def fill(keep=None):
            table.fill([(str(i), (e.name, e.target), (e.name, e.target)) for i, e in enumerate(entries)],
                       keep=keep)

        def pick(_e=None):
            sel = table.selected()
            if sel is None:
                return
            v = entry_fields(entries[int(sel)], port=f.get("port"))
            for k, x in v.items():
                if k == "type":
                    f.vars[k].set(types[x])
                elif x or k in ("name", "number", "host", "command"):
                    f.vars[k].set(x)

        def form_values():
            v = f.values()
            v["type"] = rtypes.get(v["type"], "serial")
            return v

        def edit(what):
            sel = table.selected()
            if what == "delete":
                if sel is None:
                    return
                del entries[int(sel)]
            else:
                v = form_values()
                if not v["name"].strip():
                    f.error("give the entry a name")
                    return
                if what == "update" and sel is not None:
                    entries[int(sel)] = fields_entry(v, entries[int(sel)].options)
                else:
                    entries.append(fields_entry(v))
                    sel = str(len(entries) - 1)
            try:
                phonebook.save(entries, self.phonebook_path)
                f.error("")
            except OSError as e:
                f.error("phonebook: %s" % e)
            fill(sel if what != "delete" else None)
        for text, what in (("Add", "add"), ("Update", "update"), ("Delete", "delete")):
            ttk.Button(row, text=text, command=lambda w=what: edit(w)).pack(side="left", padx=(0, 6))
        table.tree.bind("<<TreeviewSelect>>", pick)
        table.tree.bind("<Double-Button-1>", lambda e: f._ok())
        fill()
        ttk.Label(pb, text=os.path.basename(self.phonebook_path), foreground="#808080").pack(anchor="w",
                                                                                          pady=(6, 0))

        def check(v):
            v = form_values()
            try:
                self._connect(v, fields_entry(v, entries[int(table.selected())].options
                                              if table.selected() is not None else {}))
            except (ValueError, OSError, ConnectionError) as e:
                return str(e)
            return None
        f.check = check
        f.run(focus="number" if cur["type"] == "modem" else "port" if cur["type"] == "serial" else "type")
        self.root.focus_set()

    def _connect(self, v, entry):
        t = self.term
        kind = v["type"]
        need = {"serial": "port", "modem": "number", "telnet": "host", "socket": "host", "dosbox": "host",
                "exec": "command"}[kind]
        if not v[need].strip():
            raise ValueError("give the %s" % {"port": "port", "number": "number to dial", "host": "host",
                                              "command": "command"}[need])
        port = v["port"].split("  (")[0].strip()
        framing = "%s%s%s" % (v["data"], LETTER[v["parity"]], v["stop"])
        conn = t.conn
        same = conn is not None and kind in ("serial", "modem") and getattr(conn, "target", None) == port \
            and hasattr(conn, "reconfigure")
        if kind == "modem" and not port:
            raise ValueError("a modem needs its serial port")
        if same:
            conn.reconfigure(int(v["baud"]), framing, v["flow"])     # the line stays up
            self.apply_entry(entry.options)
            t.set_message("line: %s" % conn.describe())
        elif kind == "modem":
            t.connect(open_connection(port, baud=int(v["baud"]), framing=framing, flow=v["flow"],
                                      term_type=t.emu.label.upper()))
        if kind == "modem":
            self.dial(entry)
        elif not same:
            self.dial(entry)
        self.line_options = {"baud": int(v["baud"] or 19200), "framing": framing, "flow": v["flow"],
                             "parity": None}

    def _protocols(self):
        protocols = available_protocols()
        if not protocols:
            raise ValueError("no file-transfer protocols (retroterm/transfer is missing)")
        return list(protocols)

    def cmd_upload(self):
        protocols = self._protocols()
        files = []
        f = Form(self.root, "Upload files", ok="Send")
        f.add("protocol", "Protocol", "combo", value=self.last.get("up", "zmodem"), values=protocols)
        f.add("mode", "Send as", "radio", value=self.term.transfer_mode if self.term.transfer_mode != "auto"
              else "binary", values=[(m, MODE_TEXT[m]) for m in ("binary", "text")])

        def make(parent, var):
            fr = ttk.Frame(parent)
            lb = tk.Listbox(fr, height=7, width=52, selectmode="extended", activestyle="none", relief="flat",
                            borderwidth=4, exportselection=False)
            sb = ttk.Scrollbar(fr, orient="vertical", command=lb.yview)
            lb.configure(yscrollcommand=sb.set)
            lb.grid(row=0, column=0, rowspan=3, sticky="nsew")
            sb.grid(row=0, column=1, rowspan=3, sticky="ns")

            def add():
                for p in filedialog.askopenfilenames(title="Files to send", parent=f) or ():
                    if p not in files:
                        files.append(p)
                        lb.insert("end", p)
                f.error("")

            def remove():
                for i in reversed(lb.curselection()):
                    lb.delete(i)
                    del files[i]
            ttk.Button(fr, text="Add…", command=add).grid(row=0, column=2, sticky="ew", padx=(8, 0))
            ttk.Button(fr, text="Remove", command=remove).grid(row=1, column=2, sticky="ew", padx=(8, 0), pady=6)
            fr.columnconfigure(0, weight=1)
            fr.rowconfigure(2, weight=1)
            lb.bind("<Delete>", lambda e: remove())
            return fr
        f.add("files", "Files", "widget", make=make, grow=True, sticky="nsew")
        f.getters["files"] = lambda: list(files)
        f.watch(lambda form: form.enable("mode", form.get("protocol") != "ascii-raw"))

        def check(v):
            if not v["files"]:
                return "add the files to send"
            if v["protocol"] not in BATCH and len(v["files"]) > 1:
                return "%s sends one file at a time" % v["protocol"]
            return transfer_line_check(v["protocol"], self.term)
        f.check = check
        v = f.run(focus="protocol")
        if v:
            self.last["up"] = v["protocol"]
            self.term.upload(v["protocol"], v["files"], text="binary" if v["protocol"] == "ascii-raw" else v["mode"])

    def cmd_download(self):
        protocols = self._protocols()
        f = Form(self.root, "Download files", ok="Receive",
                 intro="ZMODEM and Kermit downloads also start by themselves when the remote starts sending.")
        f.add("protocol", "Protocol", "combo", value=self.last.get("down", "zmodem"), values=protocols)
        f.add("folder", "Save in", "folder", value=self.term.download_dir, width=40)
        f.add("name", "File name")
        f.add("mode", "Receive as", "radio", value=self.term.transfer_mode,
              values=[(m, MODE_TEXT[m]) for m in ("binary", "text", "auto")])

        def changed(form):
            p = form.get("protocol")
            named = p.startswith(("xmodem", "ascii"))
            form.enable("name", named)
            if named and not form.get("name"):
                form.vars["name"].set("ascii.txt" if p.startswith("ascii") else "xmodem.bin")
            form.enable("mode", p != "ascii-raw")
            auto = p in ("kermit", "zmodem")
            form.widgets["mode"].winfo_children()[2].state(["!disabled"] if auto else ["disabled"])
            if not auto and form.get("mode") == "auto":
                form.vars["mode"].set("binary")
        f.watch(changed)

        def check(v):
            if v["protocol"].startswith(("xmodem", "ascii")) and not v["name"].strip():
                return "XMODEM and ASCII carry no file name: give one"
            return transfer_line_check(v["protocol"], self.term)
        f.check = check
        v = f.run(focus="protocol")
        if v:
            self.last["down"] = v["protocol"]
            p = v["protocol"]
            name = v["name"].strip() if p.startswith(("xmodem", "ascii")) else None
            self.term.download(p, dest=os.path.expanduser(v["folder"]) or None, name=name,
                               text="binary" if p == "ascii-raw" else v["mode"])

    KERMIT_ACTIONS = (("get", "GET files from the remote server"), ("send", "SEND files to the remote server"),
                      ("remote", "REMOTE command (dir, cd, pwd, space, delete, type, help, who, host)"),
                      ("finish", "FINISH: end the remote server"),
                      ("bye", "BYE: end the remote server and log it out"),
                      ("serve", "Be a Kermit server here (until FINISH or BYE, or Esc)"))

    def cmd_kermit(self):
        if "kermit" not in available_protocols():
            raise ValueError("Kermit is not there (retroterm/transfer/kermit.py)")
        why = transfer_line_check("kermit", self.term)
        if why:
            raise ValueError(why)
        t = self.term
        f = Form(self.root, "Kermit server", ok="Start")
        f.add("action", "Action", "radio", value=self.last.get("kermit", "get"), values=self.KERMIT_ACTIONS)
        f.add("spec", "Files", width=40)
        f.add("command", "Command", value="dir")
        f.add("folder", "Folder", "folder", value=t.download_dir, width=40)
        f.add("mode", "Transfer as", "radio", value=t.transfer_mode, values=[(m, MODE_TEXT[m]) for m in MODE_TEXT])

        def changed(form):
            a = form.get("action")
            form.show("spec", a == "get")
            form.show("command", a == "remote")
            form.show("folder", a in ("get", "serve"))
            form.show("mode", a in ("get", "send", "serve"))
            form.widgets["mode"].winfo_children()[2].state(["disabled"] if a == "send" else ["!disabled"])
            form.labels["folder"].configure(text="Save in:" if a == "get" else "Serve folder:")
            form.labels["spec"].configure(text="Server's files:")
        f.watch(changed)
        f.check = lambda v: ("give the server's file names or wildcards" if v["action"] == "get" and
                             not v["spec"].strip() else "give the command" if v["action"] == "remote" and
                             not v["command"].strip() else None)
        v = f.run(focus="action")
        if not v:
            return
        a = self.last["kermit"] = v["action"]
        mode = v["mode"] if not (a == "send" and v["mode"] == "auto") else "binary"
        if a == "get":
            t.kermit_get(v["spec"].split(), dest=os.path.expanduser(v["folder"]), text=mode)
        elif a == "send":
            paths = self.ask_files("Files to send to the Kermit server")
            if paths:
                t.upload("kermit", paths, text=mode)
        elif a == "remote":
            cmd, _, args = v["command"].strip().partition(" ")
            t.kermit_command(cmd.lower(), args.strip())
        elif a in ("finish", "bye"):
            t.kermit_command(a)
        else:
            t.kermit_serve(os.path.expanduser(v["folder"]), text=mode)

    def cmd_host(self):
        t = self.term
        if t.conn is None:
            raise ValueError("host mode needs a line: connect first")
        f = Form(self.root, "Host mode", ok="Wait for calls",
                 intro="Callers get a menu: the folder's files, downloads, uploads and a Kermit server. Esc ends "
                       "host mode.")
        f.add("folder", "Offer folder", "folder", value=t.download_dir, width=40)
        f.add("password", "Password", "password")
        f.add("answer", "The line is", "radio", value="none",
              values=[("none", "A direct cable: a call starts with the caller's Enter"),
                      ("ring", "A modem: answer RING with ATA"),
                      ("auto", "A modem that answers by itself (S0>0): wait for CONNECT")])
        v = f.run(focus="folder")
        if v and v["folder"].strip():
            t.host(os.path.expanduser(v["folder"]), password=v["password"] or None,
                   answer=None if v["answer"] == "none" else v["answer"])

    def cmd_emulation(self):
        name = self.pick("Emulation", "Emulation", list(emulation.NAMES), self.term.emu.label)
        if name:
            self.term.set_emulation(name)

    def cmd_codepage(self):
        from llra.codepage import list_codepages
        names = [n for group in list_codepages().values() for n in group]
        name = self.pick("Codepage", "The device's codepage", names, self.term.cp.name, edit=True)
        if name:
            self.codepage_changed(self.term.set_codepage(name))

    def cmd_capture(self):
        if self.term.capture:
            self.term.close_capture()
            return
        path = filedialog.asksaveasfilename(title="Capture to file", parent=self.root,
                                            initialdir=self.term.download_dir, initialfile="capture.log")
        if path:
            self.term.open_capture(path)

    def settings(self):
        t = self.term
        from llra.codepage import list_codepages
        f = Form(self.root, "Settings")
        f.add("emulation", "Emulation", "combo", value=t.emu.label, values=list(emulation.NAMES))
        f.add("codepage", "Codepage", "edit", value=t.cp.name,
              values=[n for g in list_codepages().values() for n in g])
        f.add("look", "Look", "radio", value=self.look, side="left", values=list(LOOKS))
        f.add("lcd_mode", "LCD mode", "combo", value=self.lcd_mode, values=("80x25", "64x18", "40x16"))
        f.add("scale", "Scale", "spin", value=self.win.ras.scale, lo=1, hi=6)
        f.add("ice", "iCE colours (bright backgrounds instead of blink)", "check", value=t.ice)
        f.add("echo", "Local echo", "check", value=t.local_echo)
        f.add("theme", "Theme", "radio", value=self.theme, side="left",
              values=[("auto", "Follow the desktop"), ("light", "Light"), ("dark", "Dark")])
        f.add("scrollback", "Scrollback lines", "spin", value=t.s.scrollback.maxlen or 2000, lo=0, hi=100000,
              step=500)
        f.add("download_dir", "Download folder", "folder", value=t.download_dir, width=40)
        f.add("transfer_mode", "Transfer mode", "combo", value=t.transfer_mode, values=("binary", "text", "auto"))
        f.add("log", "Transfer log", "check", value=t.event_log is not None)
        f.add("log_dir", "Log folder", "folder", value=os.path.dirname(t.event_log.path) if t.event_log else
              "", width=40)
        f.watch(lambda form: (form.enable("lcd_mode", form.get("look") == "lcd"),
                              form.enable("log_dir", form.get("log"))))

        def check(v):
            try:
                int(v["scale"]), int(v["scrollback"])
                from llra.codepage import Codepage
                Codepage(v["codepage"])
            except ValueError as e:
                return str(e)
            return None
        f.check = check
        v = f.run(focus="emulation")
        if not v:
            return
        if v["emulation"] != t.emu.label:
            t.set_emulation(v["emulation"])
        if v["codepage"] != t.cp.name:
            self.codepage_changed(t.set_codepage(v["codepage"]))
        if v["ice"] != t.ice:
            t.toggle_ice()
        t.local_echo = v["echo"]
        t.s.set_scrollback(int(v["scrollback"]))
        t.download_dir = os.path.abspath(os.path.expanduser(v["download_dir"]))
        t.transfer_mode = v["transfer_mode"]
        if v["log"]:
            from . import xferlog
            want = v["log_dir"] or None
            if t.event_log is None or (want and os.path.abspath(want) != os.path.dirname(t.event_log.path)):
                t.event_log, t.session_log = xferlog.EventLog(want), xferlog.SessionLog(want)
        else:
            t.event_log = t.session_log = None
        if v["theme"] != self.theme:
            self.theme = v["theme"]
            self.dark.set(bool(os_dark()) if self.theme == "auto" else self.theme == "dark")
            self.toggle_dark()
        self.lcd_mode = v["lcd_mode"]
        self.set_look(v["look"], scale=int(v["scale"]))

    def set_look(self, look, scale=None):
        if look not in dict(LOOKS):
            raise ValueError("look: one of " + ", ".join(dict(LOOKS)))
        w = self.win
        self.look = look
        self.look_var.set(look)
        w.ras = self._raster(self.term.cp, scale or w.ras.scale)
        self.root.configure(bg=self._screen_bg())
        w.geom = None
        w.dirty.add("all")

    def toggle_dark(self):
        set_theme(self.root, self.dark.get())
        self.root.configure(bg=self._screen_bg())
        self.shown = {k: v for k, v in self.shown.items() if k[1] != "foreground"}

    def about(self):
        self.show_text("About retroterm",
                       "retroterm: a terminal program for old devices and BBSes (serial, modem, Telnet,\n"
                       "DOSBox-X nullmodem, a local program), part of linkback. GPL-2.0-or-later.\n\n"
                       "The window's theme is Sun Valley (sv-ttk 2.6.0) by rdbende, MIT licence\n"
                       "(retroterm/theme/LICENSE).")

    # ---- the transfer log window: entries with their actions, statistics
    def show_log(self):
        from . import xferlog
        from .transfer.status import duration
        log = self.term.event_log
        top = tk.Toplevel(self.root)
        top.title("Transfer log — %s" % log.path)
        top.transient(self.root)
        outer = ttk.Frame(top, padding=12)
        outer.pack(fill="both", expand=True)
        nb = ttk.Notebook(outer)
        nb.pack(fill="both", expand=True)
        page = ttk.Frame(nb, padding=8)
        nb.add(page, text="Entries")
        table = Table(page, [("id", "#", 50, "e"), ("time", "Time", 140, "w"), ("way", "Way", 90, "w"),
                             ("protocol", "Protocol", 90, "w"), ("name", "File", 220, "w"),
                             ("bytes", "Bytes", 100, "e"), ("cps", "Speed (cps)", 100, "e"),
                             ("time_", "Time taken", 90, "e"), ("result", "Result", 140, "w"),
                             ("acts", "Actions", 70, "e")], height=10)
        table.pack(fill="both", expand=True)
        detail = text_box(page, height=12)
        detail.frame.pack(fill="both", expand=True, pady=(8, 0))
        row = ttk.Frame(page)
        row.pack(fill="x", pady=(8, 0))
        msg = ttk.Label(page, anchor="w")
        msg.pack(fill="x", pady=(6, 0))
        entries = {}

        def fill(keep=None):
            entries.clear()
            rows = []
            for e in log.entries():
                entries[str(e["id"])] = e
                cps = e.get("file_cps") if e.get("file_cps") is not None else e.get("avg_cps")
                el = e.get("file_elapsed") if e.get("file_elapsed") is not None else e.get("elapsed")
                acts = sum(1 for a in e.get("actions", []) if not a["undone"])
                result = "ok" if e.get("ok") else "failed: " + (e.get("error") or "?")
                way = "download" if e.get("direction") == "receive" else "upload"
                when = (e.get("time") or "")[:19].replace("T", " ")
                rows.append((str(e["id"]),
                             (e["id"], when, way, e.get("protocol", ""), e.get("name") or "?",
                              "{:,}".format(e.get("bytes") or 0), "{:,}".format(int(cps)) if cps else "",
                              duration(el) if el is not None else "", result, acts or ""),
                             (e["id"], when, way, e.get("protocol", ""), e.get("name") or "", e.get("bytes") or 0,
                              cps or 0, el or 0, result, acts)))
            table.fill(rows, keep=keep)
            if keep is None and rows:
                table.select(rows[-1][0])
            show()

        def show(_e=None):
            sel = table.selected()
            set_text(detail, xferlog.fmt_entry(entries[sel], log) if sel else "")
            for b in buttons.values():
                b.state(["!disabled"] if sel else ["disabled"])

        def act(key):
            sel = table.selected()
            if sel:
                msg.configure(text=log_action(log, key, int(sel)))
                fill(sel)
        buttons = {}
        for key, label in LOG_ACTIONS:
            buttons[key] = ttk.Button(row, text=label.capitalize(), command=lambda k=key: act(k))
            buttons[key].pack(side="left", padx=(0, 6))
        ttk.Button(row, text="Refresh", command=lambda: fill(table.selected())).pack(side="right")
        table.tree.bind("<<TreeviewSelect>>", show)
        # statistics
        sp = ttk.Frame(nb, padding=8)
        nb.add(sp, text="Statistics")
        bar = ttk.Frame(sp)
        bar.pack(fill="x", pady=(0, 8))
        ttk.Label(bar, text="Group by:").pack(side="left", padx=(0, 8))
        by = tk.StringVar(value="peer, protocol")
        ttk.Combobox(bar, textvariable=by, state="readonly", width=22,
                     values=("peer, protocol", "protocol", "peer", "baud", "flow", "protocol, baud", "protocol, flow",
                             "type", "framing", "direction")).pack(side="left")
        stats = Table(sp, [("group", "Group", 220, "w"), ("transfers", "Transfers", 80, "e"),
                           ("files", "Files", 60, "e"), ("ok", "OK", 50, "e"), ("failed", "Failed", 60, "e"),
                           ("in", "Bytes in", 100, "e"), ("out", "Bytes out", 100, "e"),
                           ("avg", "Avg cps", 80, "e"), ("best", "Best cps", 80, "e"), ("eff", "Efficiency", 80, "e"),
                           ("errors", "Errors", 60, "e"), ("perkb", "Errors/KB", 80, "e"),
                           ("last", "Last seen", 140, "w")], height=12)
        stats.pack(fill="both", expand=True)
        st_detail = ttk.Label(sp, anchor="w", justify="left")
        st_detail.pack(fill="x", pady=(8, 0))
        st_rows = {}

        def fill_stats(*_a):
            rows = log.stats(by=tuple(k.strip() for k in by.get().split(",")))
            st_rows.clear()
            out = []
            for i, r in enumerate(rows):
                st_rows[str(i)] = r
                g = ", ".join(str(v) for v in r["group"].values())
                eff = "%d%%" % round(r["avg_efficiency"] * 100) if r["avg_efficiency"] is not None else ""
                num = lambda v: "{:,}".format(int(v)) if v is not None else ""     # noqa: E731
                out.append((str(i), (g, r["transfers"], r["files"], r["ok"], r["failed"], num(r["bytes_in"]),
                                     num(r["bytes_out"]), num(r["avg_cps"]), num(r["best_cps"]), eff, r["errors"],
                                     "%.3f" % r["errors_per_kb"], (r["last_seen"] or "")[:19].replace("T", " ")),
                            (g, r["transfers"], r["files"], r["ok"], r["failed"], r["bytes_in"], r["bytes_out"],
                             r["avg_cps"] or 0, r["best_cps"] or 0, r["avg_efficiency"] or 0, r["errors"],
                             r["errors_per_kb"], r["last_seen"] or "")))
            stats.fill(out)
            st_detail.configure(text="")

        def stat_detail(_e=None):
            r = st_rows.get(stats.selected())
            if r:
                st_detail.configure(text="Variants: %s\nQuirks: %s\nErrors: retries %d, CRC %d, timeouts %d, "
                                         "NAKs %d, ZRPOS %d" % (
                                             "; ".join("%s (%d)" % kv for kv in r["variants"]) or "-",
                                             "; ".join("%s (%d)" % kv for kv in r["quirks"]) or "-",
                                             r["retries"], r["crc"], r["timeouts"], r["naks"], r["zrpos"]))
        by.trace_add("write", fill_stats)
        stats.tree.bind("<<TreeviewSelect>>", stat_detail)
        nb.bind("<<NotebookTabChanged>>", fill_stats)
        foot = ttk.Frame(outer)
        foot.pack(fill="x", pady=(10, 0))
        ttk.Button(foot, text="Close", command=top.destroy, width=9).pack(side="right")
        top.bind("<Escape>", lambda e: top.destroy())
        fill()
        fill_stats()
        centre(top, self.root)
        self.log_win = top

    # ---- what Commands needs
    def pick(self, title, label, values, current=None, edit=False):
        f = Form(self.root, title)
        f.add("v", label, "edit" if edit else "combo", value=current or values[0], values=values)
        v = f.run()
        self.root.focus_set()
        return v["v"].strip() if v else None

    def ask(self, prompt, default=""):
        f = Form(self.root, "retroterm")
        f.add("v", prompt if len(prompt) < 40 else "Value", value=default, width=44)
        if len(prompt) >= 40:
            f.labels["v"].configure(text="")
            ttk.Label(f.body, text=prompt, wraplength=420, justify="left").grid(row=f.row, column=0, columnspan=2,
                                                                               sticky="w")
        v = f.run()
        self.root.focus_set()
        return v["v"] if v else None

    def choose(self, prompt, options, default=None):
        v = self.pick(prompt, prompt if len(prompt) < 30 else "Choice", list(options),
                      options[default or 0] if options else None)
        return list(options).index(v) if v in options else None

    def ask_files(self, prompt):
        paths = filedialog.askopenfilenames(title=prompt, parent=self.root)
        self.root.focus_set()
        return list(paths) or None

    def show_text(self, title, text):
        f = Form(self.root, title, ok="Close", cancel=None)
        lines = text.split("\n")
        box = text_box(f.body, height=min(30, len(lines) + 1), width=min(100, max(len(x) for x in lines) + 2))
        box.frame.grid(row=0, column=0, columnspan=2, sticky="nsew")
        f.body.rowconfigure(0, weight=1)
        set_text(box, text)
        f.run()
        self.root.focus_set()

    def notify(self, text):
        self.term.set_message(text)

    def status_line(self):
        if self.scrolling:
            return f"SCROLLBACK -{self.term.s.view_offset}  PgUp PgDn arrows Home End, Esc back"
        if self.term.busy:
            if self.panel_on and self.term.transferring():
                return "transfer running (Esc cancels)"
            return self.term.status(120).strip()
        return self.term.message

    def scrollback(self):
        if not self.term.s.scrollback:
            self.term.set_message("the scrollback is empty")
            return
        self.scrolling = True
        self.term.scroll_view(to=self.term.s.rows - 1)

    def codepage_changed(self, cp):
        w = self.win
        w.cp = cp
        if self.look == "lcd":
            w.ras = self._raster(cp, w.ras.scale)
        else:
            w.ras.cp, w.ras.fonts = cp, {}
        w.geom = None
        w.dirty.add("all")

    # ---- keys
    def on_key(self, e):
        """Every key pressed in the main window: ours (Alt+letter) or the remote's; "break" keeps Tk's own
        bindings (F10 and Alt+letter post the menus, Tab moves the focus, Space presses a button) out."""
        t = self.term
        ks = e.keysym
        if e.state & CTRL and ks in ("plus", "minus", "equal", "KP_Add", "KP_Subtract"):
            return "break"                             # the window's own scaling
        if self.scrolling:
            page = t.s.rows - 1
            step = {"Prior": page, "Next": -page, "Up": 1, "Down": -1}.get(ks)
            if step:
                t.scroll_view(step)
            elif ks == "Home":
                t.scroll_view(to=len(t.s.scrollback))
            elif ks in ("End", "Escape", "Return"):
                self.scrolling = False
                t.scroll_view(to=0)
            return "break"
        if e.state & ALT:
            letter = ks if len(ks) == 1 and ks.isascii() and ks.isalpha() else EVDEV_LETTERS.get(e.keycode)
            if t.doorway and not t.busy:
                # DoorWay: Alt+keys go to the remote, only Alt+O (the toggle) stays ours
                key = (letter or "").lower() or {"minus": "-", "equal": "="}.get(ks, ks if ks.isdigit() else "")
                if key and key != "o":
                    t.send_key("alt-" + key)
                    return "break"
                if ks in TK_KEYS and TK_KEYS[ks].startswith("f"):
                    t.send_key("alt-" + TK_KEYS[ks])
                    return "break"
            if letter:
                self.command(letter)
                self.root.focus_set()
                return "break"
        if t.busy:
            if ks == "Escape" or (e.state & CTRL and ks.lower() == "x"):
                t.cancel_transfer()
            return "break"
        if ks in TK_KEYS:
            name = TK_KEYS[ks]
            if t.doorway and name[:1] == "f" and name[1:].isdigit() and e.state & (SHIFT | CTRL):
                name = ("ctrl-" if e.state & CTRL else "shift-") + name
            elif e.state & SHIFT and name in SHIFT_F and getattr(t.emu, "vt_level", 0) >= 2:
                name = SHIFT_F[name]       # VT220 F13-F20 (keys.VT220_F; an assumption of ours)
            t.send_key(name)
        elif e.char:
            t.send_text(e.char)
        return "break"

    def quit(self):
        self.stopped = True
        self.root.quit()

    def run(self):
        self.root.focus_set()
        self.win.run()
        self.stopped = True
        try:
            self.root.destroy()
        except tk.TclError:
            pass
