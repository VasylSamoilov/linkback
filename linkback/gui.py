# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""The linkback window: this computer and the other end side by side.

Two panes (sortable tables with a path bar, the remote's drive picker with free space, back, up and
refresh), a toolbar (Copy →, ← Copy, Move, Rename, New folder, Delete, the codepage of the remote names,
compression), a transfer queue docked under the panes, and a status bar with the link light, the peer,
the line (port · speed and framing · flow control and wiring, retroterm.flow.line_text), compression, the
TX / RX lights and the flow-control HOLD light with its state (TX held while CTS is low). Keys as in a
commander: Tab switches panes,
Enter opens, Backspace goes up, F5 copy, F6 move, Shift+F6 rename, F7 new folder, F8 / Del delete,
Ins / Space mark, Ctrl+A all. Files can be dragged from one pane to the other.

The links run in linkback.tasks.Worker threads; this module only shows their results (a tick every 100 ms
reads the progress), so the window never waits for a link. Theme and form helpers: retroterm/tkforms.py.
"""
import glob
import os
import sys
import time
import tkinter as tk
import traceback
from tkinter import filedialog, ttk
from tkinter import font as tkfont

from retroterm.flow import FlowMonitor, lights as flow_lights, line_text, short_text
from retroterm.tkforms import (ERROR_FG, Form, Light, Table, centre, os_dark, set_text, set_theme, style_menu,
                               text_box)

from . import remote, tasks
from .remote import KINDS, SHORT, LocalFS, Params, human

ACCENT = "#2f6fdb"


def fmt_size(n):
    return "" if n is None else "{:,}".format(n)       # None: not known (a Zaurus listing)


def fmt_time(dt):
    return dt.strftime("%Y-%m-%d %H:%M") if dt else ""


def fmt_dur(s):
    if s is None:
        return "–"
    s = int(s + 0.5)
    return "%d:%02d:%02d" % (s // 3600, s // 60 % 60, s % 60) if s >= 3600 else "%d:%02d" % (s // 60, s % 60)


def port_suggestions(kind):
    from retroterm.gui import serial_ports
    serial = serial_ports()
    par = sorted(glob.glob("/dev/parport*"))
    par = ["parport:" + p for p in par] + (["lpt:0x378", "lpt:0x278", "lpt:0x3BC"] if os.name == "nt" else [])
    dosbox = {"llra": "dosbox:127.0.0.1:7101", "ll6": "dosbox:127.0.0.1:7110", "winpeer": "dosbox:127.0.0.1:7120"}
    if kind == "tcport":
        return par or ["parport:/dev/parport0"]
    out = serial + ([dosbox[kind]] if kind in dosbox else [])
    return out + (par if kind == "llra" else [])


def port_of(text):
    return text.split("  (")[0].strip()


class FileTable(Table):
    """A pane's listing: ".." first, folders before files whatever the column, several rows selectable."""
    COLUMNS = [("name", "Name", 200, "w"), ("size", "Size", 96, "e"), ("date", "Date", 132, "w"),
               ("attr", "Attr", 58, "center")]

    def __init__(self, parent):
        super().__init__(parent, self.COLUMNS, height=16, selectmode="extended")
        self.dirs = set()
        self.order = ("name", False)
        try:
            bold = tkfont.nametofont("LinkbackBold")
        except tk.TclError:
            body = tkfont.nametofont("SunValleyBodyFont").actual()
            bold = tkfont.Font(name="LinkbackBold", family=body["family"], size=body["size"], weight="bold")
        self.tree.tag_configure("dir", font=bold)
        self.tree.tag_configure("up", font=bold)
        self.tree.column("date", stretch=False)         # only the name column takes the spare width
        self.tree.column("name", minwidth=120)

    def sort(self, key):
        i = self.keys.index(key)
        rev = not self.order[1] if self.order and self.order[0] == key else False
        self.order = (key, rev)
        dirs = [iid for iid in self.raw if iid in self.dirs]
        files = [iid for iid in self.raw if iid not in self.dirs and iid != ".."]
        dk = 0 if key == "size" else i              # folders have no size: by name then
        rows = (([".."] if ".." in self.raw else []) +
                sorted(dirs, key=lambda d: self.sort_key(d, dk), reverse=rev) +
                sorted(files, key=lambda f: self.sort_key(f, i), reverse=rev))
        for n, iid in enumerate(rows):
            self.tree.move(iid, "", n)
        for kk, head in self.heads.items():
            self.tree.heading(kk, text=head + (("▼ " if rev else "▲ ") if kk == key else ""))


class Pane(ttk.Frame):
    """One side: a file system (fs) with its Worker, a path, the listing."""

    def __init__(self, app, parent, local):
        super().__init__(parent, padding=(10, 8, 10, 6))
        self.app, self.local = app, local
        self.fs = self.worker = None
        self.path, self.items, self.history = None, {}, []
        self.free = None
        self.drive_list = []
        self.error_text = ""
        head = ttk.Frame(self, height=34)               # the same height with and without the drive picker
        head.pack(fill="x")
        head.pack_propagate(False)
        self.mark = tk.Frame(head, width=4, height=20, bg=ACCENT)
        self.mark.pack(side="left", fill="y", padx=(0, 8), pady=6)
        self.title = ttk.Label(head, font="SunValleyBodyStrongFont")
        self.title.pack(side="left")
        self.sub = ttk.Label(head, foreground="#808080")
        self.sub.pack(side="left", padx=(8, 0))
        self.free_lab = ttk.Label(head, foreground="#808080")
        self.free_lab.pack(side="right")
        self.drive_var = tk.StringVar()
        self.drive = ttk.Combobox(head, textvariable=self.drive_var, state="readonly", width=24, takefocus=0)
        self.drive.bind("<<ComboboxSelected>>", self._drive_picked)
        nav = ttk.Frame(self)
        nav.pack(fill="x", pady=(8, 6))
        self.b_back = ttk.Button(nav, text="←", width=3, style="Flat.Toolbutton", takefocus=0, command=self.back)
        self.b_up = ttk.Button(nav, text="↑", width=3, style="Flat.Toolbutton", takefocus=0, command=self.up)
        self.b_refresh = ttk.Button(nav, text="⟳", width=3, style="Flat.Toolbutton", takefocus=0,
                                    command=lambda: self.refresh())
        for b in (self.b_back, self.b_up):
            b.pack(side="left")
        self.path_var = tk.StringVar()
        self.entry = ttk.Entry(nav, textvariable=self.path_var, font="TkFixedFont")
        self.entry.pack(side="left", fill="x", expand=True, padx=(4, 4))
        self.entry.bind("<Return>", lambda e: (self.go(self.path_var.get().strip()), "break")[1])
        self.entry.bind("<Escape>", lambda e: (self.path_var.set(self.path or ""), self.table.tree.focus_set()))
        self.entry.bind("<FocusIn>", lambda e: (self.path_var.set(self.path or ""), self.entry.select_range(0, "end")))
        self.entry.bind("<FocusOut>", lambda e: self.show_path())
        self.entry.bind("<Configure>", lambda e: self.show_path())
        self.b_refresh.pack(side="left")
        self.body = ttk.Frame(self)
        self.body.pack(fill="both", expand=True)
        self.table = FileTable(self.body)
        self.table.pack(fill="both", expand=True)
        self.placeholder = ttk.Label(self.body, anchor="center", justify="center", wraplength=380,
                                     font="SunValleyBodyLargeFont", foreground="#808080")
        foot = ttk.Frame(self)
        foot.pack(fill="x", pady=(6, 0))
        self.info = ttk.Label(foot, anchor="w", width=1)
        self.info.pack(side="left", fill="x", expand=True)
        self.err = ttk.Label(self, anchor="w", foreground=ERROR_FG, wraplength=520, justify="left")
        self._bind_keys()

    # ---- showing
    def show_path(self):
        """The path in the path bar; a long one with its middle elided while the bar is not being edited."""
        p = self.path or ""
        try:
            if self.entry.focus_get() is self.entry:
                return
        except (KeyError, tk.TclError):
            pass
        f = tkfont.nametofont("TkFixedFont")
        room = max(10, (self.entry.winfo_width() - 20) // max(1, f.measure("M")))
        if len(p) > room:
            keep = room - 1
            p = p[:keep // 3] + "…" + p[-(keep - keep // 3):]
        self.path_var.set(p)

    def set_active(self, on):
        self.mark.configure(bg=ACCENT if on else self.app.bg())

    def show_message(self, text, error=False):
        """Instead of the table (not connected, connecting, a screen-only link)."""
        self.table.pack_forget()
        self.placeholder.configure(text=text, foreground=ERROR_FG if error else "#808080")
        self.placeholder.pack(fill="both", expand=True)
        for w in (self.entry, self.b_back, self.b_up, self.b_refresh):
            w.state(["disabled"])
        self.drive.pack_forget()
        self.path_var.set("")
        self.error("")
        self.info.configure(text="")
        self.free_lab.configure(text="")

    def show_table(self):
        if not self.table.winfo_ismapped():
            self.placeholder.pack_forget()
            self.table.pack(fill="both", expand=True)
        for w in (self.entry, self.b_back, self.b_up, self.b_refresh):
            w.state(["!disabled"])
        self.app.root.after_idle(self.app._halve)

    def error(self, text):
        self.error_text = text or ""
        self.err.configure(text=self.error_text)
        if text:
            self.err.pack(fill="x", pady=(4, 0))
        else:
            self.err.pack_forget()

    # ---- attaching a side
    def attach(self, fs, worker, title, sub=""):
        self.fs, self.worker = fs, worker
        self.title.configure(text=title)
        self.sub.configure(text=sub)
        self.path, self.items, self.history = None, {}, []
        self.table.fill([])
        self.show_table()
        self.error("")
        if fs.kind != "local":
            self.drive.pack(side="right", padx=(0, 10))
            self.load_drives(go_home=True)
        else:
            self.go(fs.home())

    def detach(self, text, error=False):
        self.fs = self.worker = None
        self.path, self.items = None, {}
        self.table.fill([])
        self.show_message(text, error)

    def load_drives(self, go_home=False):
        def done(drives):
            self.drive_list = drives
            self.drive.configure(values=[d.text() for d in drives])
            if go_home:
                self.go(drives[0].root if drives else self.fs.home())
            else:
                self._show_drive()

        def fail(e):
            self.error("drives: %s" % tasks.describe(e))
            if go_home:
                self.go(self.fs.home())
        self.worker.submit(lambda fs: fs.drives(), done, fail, "drives")

    def _show_drive(self):
        if not self.path or self.fs is None or self.fs.kind == "local":
            return
        letter = self.path.partition(":")[0].upper()        # "C", or the Zaurus's "S1"
        d = next((d for d in self.drive_list if d.letter == letter), None)
        if d is None:                   # a drive the peer did not list (or no list): shown all the same
            d = remote.Drive(letter)
            self.drive_list.append(d)
        if self.free is not None:
            d.free = self.free
        self.drive.configure(values=[x.text() for x in self.drive_list])
        self.drive_var.set(d.text())

    def _drive_picked(self, _e=None):
        i = self.drive.current()
        if 0 <= i < len(self.drive_list):
            self.go(self.drive_list[i].root)
        self.table.tree.focus_set()

    # ---- moving around
    def go(self, path, select=None, history=True):
        if not self.worker or not path:
            return
        old = self.path

        def op(fs):
            return fs.listdir(path), fs.free(path)

        def done(r):
            items, free = r
            if history and old and old != path:
                self.history.append(old)
            self.path = path
            self.free = free
            self.error("")
            self._fill(items, select)
            self._show_drive()

        def fail(e):
            self.error("%s: %s" % (path, tasks.describe(e)))
            self.path_var.set(self.path or "")
            self.show_path()
            self.app.message("%s: %s" % (path, tasks.describe(e)), error=True)
        self.worker.submit(op, done, fail, "list")

    def refresh(self, select=None):
        if self.path:
            keep = select if select is not None else [self.items[i].name for i in self.table.tree.selection()
                                                      if i in self.items]
            self.go(self.path, keep, history=False)

    def _fill(self, items, select=None):
        hidden = self.app.show_hidden.get()
        rows, self.items, self.table.dirs = [], {}, set()
        if self.fs.parent(self.path) is not None:
            rows.append(("..", ("..", "", "", ""), ("", -1, "", "")))
        for n, it in enumerate(items):
            if not hidden and (it.attr & 0x06 or (self.local and it.name.startswith("."))):
                continue
            iid = "i%d" % n
            self.items[iid] = it
            if it.is_dir:
                self.table.dirs.add(iid)
            ts = it.mtime.timestamp() if it.mtime else 0
            rows.append((iid, (it.name, "<DIR>" if it.is_dir else fmt_size(it.size), fmt_time(it.mtime),
                               it.attr_text), (it.name, -1 if it.is_dir or it.size is None else it.size, ts,
                                               it.attr_text)))
        self.table.fill(rows)
        t = self.table.tree
        for iid in self.table.dirs:
            t.item(iid, tags=("dir",))
        if ".." in self.table.raw:
            t.item("..", tags=("up",))
        self.show_path()
        want = [select] if isinstance(select, str) else list(select or [])
        hit = [iid for iid, it in self.items.items() if it.name in want]
        first = (hit or [x for x in t.get_children()][:1] or [None])[0]
        if hit:
            t.selection_set(hit)
        elif first:
            t.selection_set(first)
        if first:
            t.focus(first)
            t.see(first)
        self.update_info()

    def update_info(self):
        if not self.fs or self.path is None:
            return
        its = list(self.items.values())
        nd = sum(1 for i in its if i.is_dir)
        text = "%d folders, %d files, %s" % (nd, len(its) - nd, human(sum(i.size or 0 for i in its if not i.is_dir)))
        sel = self.selected()
        if sel:
            text += "   ·   %d selected (%s)" % (len(sel), human(sum(i.size or 0 for _, i in sel if not i.is_dir)))
        self.info.configure(text=text)
        # the remote side's free space is in its drive picker
        self.free_lab.configure(text="%s free" % human(self.free) if self.free is not None and self.local else "")

    def back(self):
        if self.history:
            here = self.path
            self.go(self.history.pop(), history=False)
            self.app.message("back from %s" % here)

    def up(self):
        p = self.fs.parent(self.path) if self.fs and self.path else None
        if p is not None:
            self.go(p, select=self.fs.basename(self.path))

    def open_current(self):
        t = self.table.tree
        iid = t.focus() or (t.selection() or [None])[0]
        if iid == "..":
            self.up()
        elif iid in self.items and self.items[iid].is_dir:
            self.go(self.fs.join(self.path, self.items[iid].name))

    def selected(self):
        """[(path, Item)] of the selected rows ("..": none)."""
        return [(self.fs.join(self.path, self.items[i].name), self.items[i]) for i in self.table.tree.selection()
                if i in self.items]

    # ---- keys and the mouse
    def _bind_keys(self):
        t = self.table.tree
        app = self.app
        keys = {"<Tab>": app.switch_pane, "<ISO_Left_Tab>": app.switch_pane, "<Return>": self.open_current,
                "<KP_Enter>": self.open_current, "<BackSpace>": self.up, "<F5>": lambda: app.copy(self),
                "<F6>": lambda: app.copy(self, move=True), "<Shift-F6>": app.rename, "<F7>": app.mkdir,
                "<F8>": app.delete, "<Delete>": app.delete, "<Insert>": self.toggle_mark,
                "<space>": self.toggle_mark, "<Control-a>": self.select_all, "<Control-A>": self.select_all,
                "<Control-r>": lambda: self.refresh(), "<Alt-Left>": self.back, "<Alt-Up>": self.up}
        for seq, fn in keys.items():
            t.bind(seq, lambda e, f=fn: (app.guard(f), "break")[1])
        t.bind("<Double-Button-1>", lambda e: (self.open_current(), "break")[1] if t.identify_row(e.y) else None)
        t.bind("<FocusIn>", lambda e: app.set_active(self))
        t.bind("<<TreeviewSelect>>", lambda e: (self.update_info(), app.update_actions()))
        t.bind("<ButtonPress-1>", self._press, add="+")
        t.bind("<B1-Motion>", self._motion)
        t.bind("<ButtonRelease-1>", self._release, add="+")
        self.drag = None

    def toggle_mark(self):
        t = self.table.tree
        iid = t.focus()
        if not iid:
            return
        if iid in self.items:
            t.selection_toggle(iid)
        nxt = t.next(iid)
        if nxt:
            t.focus(nxt)
            t.see(nxt)

    def select_all(self):
        self.table.tree.selection_set(list(self.items))

    def _press(self, e):
        self.app.set_active(self)
        row = self.table.tree.identify_row(e.y)
        self.drag = {"x": e.x_root, "y": e.y_root, "row": row, "on": False} if row in self.items else None

    def _motion(self, e):
        d = self.drag
        if d is None:
            return "break"
        if not d["on"] and abs(e.x_root - d["x"]) + abs(e.y_root - d["y"]) > 10:
            t = self.table.tree
            if d["row"] not in t.selection():
                t.selection_set(d["row"])
            d["on"] = True
            self.app.root.configure(cursor="hand2")
            self.app.message("drop on the other side to copy %d item(s)" % len(self.selected()))
        return "break"

    def _release(self, e):
        d, self.drag = self.drag, None
        if not d or not d["on"]:
            return None
        self.app.root.configure(cursor="")
        other = self.app.other(self)
        w = self.app.root.winfo_containing(e.x_root, e.y_root)
        while w is not None and w is not other and w is not self:
            w = w.master
        if w is other:
            self.app.copy(self)
        else:
            self.app.message("")
        return "break"


class App:
    def __init__(self, theme="auto", config=None):
        self.root = tk.Tk()
        self.root.title("linkback")
        self.root.report_callback_exception = self._callback_error
        self.config = config if config is not None else tasks.Config()
        dark = os_dark() if theme == "auto" else theme == "dark"
        self.dark = tk.BooleanVar(value=bool(dark))
        set_theme(self.root, self.dark.get())
        self.show_hidden = tk.BooleanVar(value=True)
        self.queue_on = tk.BooleanVar(value=False)
        self.cp_var = tk.StringVar()
        self.compress_var = tk.BooleanVar()
        self.fs = self.worker = self.params = None
        self.windows = {}               # server, chat, screen: open tool windows
        self.events = []                # server requests seen (for the server window)
        self.chat_lines = []
        self.io_seen = (0, 0)
        self.shown_transfer = None
        self.msg_until = 0
        self.auto_msg = False
        self.local_worker = tasks.Worker(LocalFS(), "linkback-local")
        self._menus()
        self._toolbar()
        self._statusbar()
        self._queue_panel()
        self.panes = ttk.Panedwindow(self.root, orient="horizontal")
        self.panes.pack(side="top", fill="both", expand=True)
        self.left = Pane(self, self.panes, True)
        self.right = Pane(self, self.panes, False)
        self.panes.add(self.left, weight=1)
        self.panes.add(self.right, weight=1)
        self.panes.bind("<Configure>", self._halve)     # both sides the same width (until the sash is moved)
        self.sash_moved = False
        self.panes.bind("<ButtonRelease-1>", lambda e: setattr(self, "sash_moved", True), add="+")
        self.left.attach(LocalFS(), self.local_worker, "This computer")
        self.right.detach("Not connected.\n\nConnection › Connect… (Ctrl+N)")
        self.right.title.configure(text="Other computer")
        self.active = self.left
        self.set_active(self.left)
        self.root.protocol("WM_DELETE_WINDOW", self.quit)
        for seq, fn in (("<Control-n>", self.connect_dialog), ("<Control-q>", self.quit),
                        ("<Control-d>", self.disconnect), ("<F1>", self.keys_help), ("<F9>", self.focus_menu)):
            self.root.bind(seq, lambda e, f=fn: (self.guard(f), "break")[1])
        self.root.geometry("1220x760")
        self.root.minsize(900, 560)
        self.root.after(100, self._tick)
        self.root.after(50, lambda: self.left.table.tree.focus_set())

    # ---- helpers
    def _halve(self, e=None):
        if not self.sash_moved:
            w = self.panes.winfo_width()
            if w > 100:
                self.panes.sashpos(0, w // 2)

    def bg(self):
        return ttk.Style(self.root).lookup("TFrame", "background") or "#fafafa"

    def guard(self, fn, *a):
        """Run a window action; an error becomes the status message, never a crash."""
        try:
            return fn(*a)
        except Exception as e:          # noqa: BLE001
            traceback.print_exc()
            self.message(tasks.describe(e), error=True)

    def _callback_error(self, exc, val, tb):
        traceback.print_exception(exc, val, tb)
        self.message("internal error: %s" % tasks.describe(val), error=True)

    def message(self, text, error=False, seconds=8):
        self.auto_msg = False
        self.st_msg.configure(text=text, foreground=ERROR_FG if error else "")
        self.msg_until = time.monotonic() + (seconds * 2 if error else seconds) if text else 0

    def connected(self):
        return self.worker is not None and self.worker.opened and not self.worker.error

    def files_on(self):
        return self.connected() and self.fs.is_files and self.right.fs is not None

    def other(self, pane):
        return self.right if pane is self.left else self.left

    def set_active(self, pane):
        self.active = pane
        self.left.set_active(pane is self.left)
        self.right.set_active(pane is self.right)
        self.update_actions()

    def switch_pane(self):
        o = self.other(self.active)
        if o.fs is None:
            return
        self.set_active(o)
        o.table.tree.focus_set()
        t = o.table.tree
        if not t.focus() and t.get_children():
            t.focus(t.get_children()[0])

    def focus_menu(self):
        self.root.event_generate("<F10>")

    # ---- menus and toolbar
    def _menus(self):
        bar = tk.Menu(self.root, tearoff=0)
        self.root.configure(menu=bar)
        self.menu_items = []            # (menu, index, enabled())
        self.recent_menu = tk.Menu(bar, tearoff=0, postcommand=self._fill_recent)
        files = lambda: self.files_on()                                     # noqa: E731
        sel = lambda: self.files_on() and bool(self.active.selected())      # noqa: E731
        one = lambda: self.files_on() and len(self.active.selected()) == 1  # noqa: E731
        caps = lambda c: (lambda: self.connected() and c in self.fs.caps)   # noqa: E731
        spec = {
            "File": [("Refresh", lambda: self.refresh_both(), None, "Ctrl+R"), None,
                     ("Show hidden files", self.refresh_both, None, None, self.show_hidden), None,
                     ("Exit", self.quit, None, "Ctrl+Q")],
            "Connection": [("Connect…", self.connect_dialog, None, "Ctrl+N"), ("Recent", self.recent_menu),
                           ("Reconnect", self.reconnect, lambda: self.params is not None and self.worker is not None),
                           ("Disconnect", self.disconnect, lambda: self.worker is not None, "Ctrl+D")],
            "Commands": [("Copy to the other side", lambda: self.copy(), sel, "F5"),
                         ("Move to the other side", lambda: self.copy(move=True), sel, "F6"),
                         ("Rename…", self.rename, one, "Shift+F6"), ("New folder…", self.mkdir, files, "F7"),
                         ("Delete…", self.delete, sel, "F8, Del"),
                         ("Attributes…", self.attributes,
                          lambda: sel() and self.active is self.right and "attrib" in self.fs.caps, "Ctrl+T"),
                         None,
                         ("Select all", lambda: self.active.select_all(), files, "Ctrl+A"),
                         ("Mark / unmark", lambda: self.active.toggle_mark(), files, "Ins, Space"), None,
                         ("Read sizes", self.read_sizes, lambda: caps("sizes")() and self.right.path is not None),
                         ("Print a file on the palmtop…", self.print_file, caps("print")),
                         ("Server mode…", self.server_window, None),
                         ("Chat…", self.chat_window, caps("chat"), "Ctrl+H"),
                         ("Remote screen", self.screen_window, lambda: self.connected() and self.fs.kind == "ll6",
                          "Ctrl+E"),
                         ("Compare by MD5", self.md5_compare, lambda: caps("md5")() and self.files_on())],
            "View": [("Transfer queue", self.toggle_queue, None, "Ctrl+J", self.queue_on), None,
                     ("Dark mode", self.toggle_dark, None, None, self.dark)],
            "Help": [("Keyboard", self.keys_help, None, "F1"), ("About linkback", self.about)]}
        for title, items in spec.items():
            m = tk.Menu(bar, tearoff=0)
            bar.add_cascade(label=title, menu=m, underline=0)
            for it in items:
                if it is None:
                    m.add_separator()
                    continue
                label, act, enabled, accel, var = (tuple(it) + (None, None, None))[:5]
                if isinstance(act, tk.Menu):
                    m.add_cascade(label=label, menu=act)
                elif var is not None:
                    m.add_checkbutton(label=label, variable=var, accelerator=accel or "",
                                      command=lambda a=act: self.guard(a))
                else:
                    m.add_command(label=label, accelerator=accel or "", command=lambda a=act: self.guard(a))
                if enabled:
                    self.menu_items.append((m, m.index("end"), enabled))
            style_menu(m)
        style_menu(self.recent_menu)
        for seq, fn in (("<Control-r>", self.refresh_both), ("<Control-t>", self.attributes),
                        ("<Control-h>", self.chat_window), ("<Control-e>", self.screen_window),
                        ("<Control-j>", lambda: (self.queue_on.set(not self.queue_on.get()), self.toggle_queue()))):
            self.root.bind(seq, lambda e, f=fn: (self.guard(f), "break")[1])

    def _fill_recent(self):
        m = self.recent_menu
        m.delete(0, "end")
        rec = self.config.recent
        if not rec:
            m.add_command(label="(none yet)", state="disabled")
        for r in rec:
            m.add_command(label="%s  —  %s" % (SHORT.get(r["kind"], r["kind"]), r.get("port", "")),
                          command=lambda r=r: self.guard(self.connect, self.params_from(r)))

    def _toolbar(self):
        bar = ttk.Frame(self.root, padding=(8, 5))
        bar.pack(side="top", fill="x")
        ttk.Separator(self.root).pack(side="top", fill="x")
        self.tools = []
        sel_from = lambda p: (lambda: self.files_on() and bool(p().selected()))      # noqa: E731
        for tool in (("⇄", "Connect", self.connect_dialog, lambda: True), "|",
                     ("", "Copy  →", lambda: self.copy(self.left), sel_from(lambda: self.left)),
                     ("", "←  Copy", lambda: self.copy(self.right), sel_from(lambda: self.right)),
                     ("", "Move", lambda: self.copy(move=True), lambda: self.files_on() and bool(self.active.selected())),
                     ("", "Rename", self.rename, lambda: self.files_on() and len(self.active.selected()) == 1),
                     ("", "New folder", self.mkdir, lambda: self.files_on()),
                     ("", "Delete", self.delete, lambda: self.files_on() and bool(self.active.selected())), "|",
                     ("⟳", "Refresh", self.refresh_both, lambda: True)):
            if tool == "|":
                ttk.Separator(bar, orient="vertical").pack(side="left", fill="y", padx=6, pady=2)
                continue
            glyph, text, act, enabled = tool
            b = ttk.Button(bar, text=("%s  %s" % (glyph, text)) if glyph else text, style="Flat.Toolbutton",
                           takefocus=0, command=lambda a=act: self.guard(a))
            b.pack(side="left", padx=1)
            self.tools.append((b, enabled))
        self.compress_box = ttk.Checkbutton(bar, text="Compress", variable=self.compress_var, takefocus=0,
                                            command=lambda: self.guard(self.set_compress))
        self.compress_box.pack(side="right", padx=(12, 0))
        self.cp_box = ttk.Combobox(bar, textvariable=self.cp_var, state="readonly", width=16, takefocus=0, height=20)
        self.cp_box.pack(side="right")
        self.cp_box.bind("<<ComboboxSelected>>", lambda e: self.guard(self.set_codepage))
        self.cp_label = ttk.Label(bar, text="Remote names")
        self.cp_label.pack(side="right", padx=(0, 8))

    def _statusbar(self):
        sb = ttk.Frame(self.root, padding=(6, 3))
        sb.pack(side="bottom", fill="x")
        ttk.Separator(self.root).pack(side="bottom", fill="x")
        self.st_link = Light(sb, "Not connected")
        self.st_link.pack(side="left", padx=(2, 0))
        self.st_link.configure(padding=(3, 0, 8, 0))
        ttk.Separator(sb, orient="vertical").pack(side="left", fill="y", padx=4, pady=3)
        self.st_port = ttk.Label(sb, padding=(6, 0))
        self.st_port.pack(side="left")
        ttk.Separator(sb, orient="vertical").pack(side="left", fill="y", padx=4, pady=3)
        self.st_comp = ttk.Label(sb, padding=(6, 0))
        self.st_comp.pack(side="left")
        ttk.Separator(sb, orient="vertical").pack(side="left", fill="y", padx=4, pady=3)
        lights = ttk.Frame(sb)
        lights.pack(side="right")
        self.tx, self.rx = Light(lights, "TX"), Light(lights, "RX")
        self.tx.pack(side="left")
        self.rx.pack(side="left")
        ttk.Separator(lights, orient="vertical").pack(side="left", fill="y", padx=4, pady=3)
        self.hold = Light(lights, "HOLD")       # RTS/CTS: our output held by CTS low (LapLink 6, Windows peer)
        self.hold.pack(side="left")
        self.st_flow = ttk.Label(lights, padding=(4, 0), width=24, anchor="w")
        self.st_flow.pack(side="left")
        self.flowmon = FlowMonitor()
        ttk.Separator(sb, orient="vertical").pack(side="right", fill="y", padx=4, pady=3)
        self.st_msg = ttk.Label(sb, anchor="w", width=20, padding=(6, 0))
        self.st_msg.pack(side="left", fill="x", expand=True)

    def _queue_panel(self):
        p = ttk.Frame(self.root, padding=(12, 8, 12, 8))
        self.q = p
        self.q_sep = ttk.Separator(self.root)
        head = ttk.Frame(p)
        head.pack(fill="x")
        self.q_title = ttk.Label(head, font="SunValleyBodyStrongFont", width=1)
        self.q_title.pack(side="left", fill="x", expand=True)
        self.q_hide = ttk.Button(head, text="Hide", width=8, takefocus=0, command=lambda: (
            self.queue_on.set(False), self.toggle_queue()))
        self.q_hide.pack(side="right")
        self.q_cancel = ttk.Button(head, text="Cancel", width=8, takefocus=0, command=self.cancel_transfers)
        self.q_cancel.pack(side="right", padx=6)
        body = ttk.Frame(p)
        body.pack(fill="x", pady=(6, 0))
        body.columnconfigure(1, weight=1)
        self.q_bars = {}
        for r, name in ((0, "File"), (1, "Total")):
            ttk.Label(body, text=name).grid(row=r, column=0, sticky="w", padx=(0, 10), pady=2)
            bar = ttk.Progressbar(body, maximum=1000)
            bar.grid(row=r, column=1, sticky="ew", pady=2)
            txt = ttk.Label(body, anchor="w", width=44)
            txt.grid(row=r, column=2, sticky="w", padx=(10, 0))
            self.q_bars[name] = (bar, txt)
        self.q_speed = ttk.Label(body, anchor="w", width=1)
        self.q_speed.grid(row=2, column=0, columnspan=3, sticky="ew", pady=(4, 6))
        self.q_table = Table(p, [("name", "Name", 260, "w"), ("to", "To", 330, "w"), ("size", "Size", 90, "e"),
                                 ("state", "Status", 260, "w")], height=4)
        self.q_table.pack(fill="x")
        self.q_table.tree.tag_configure("failed", foreground=ERROR_FG)

    # ---- the tick: results, progress, lights
    def _tick(self):
        try:
            self.local_worker.deliver()
            if self.worker is not None:
                self.worker.deliver()
            self._drain_events()
            self._status()
            self._queue_fill()
            self.update_actions()
        except Exception:               # noqa: BLE001 - the tick must go on
            traceback.print_exc()
        self.root.after(100, self._tick)

    def _drain_events(self):
        fs = self.fs
        if fs is None:
            return
        while fs.events:
            ev = fs.events.popleft()
            if ev["kind"] == "chat":
                self.chat_lines.append(ev)
                w = self.windows.get("chat")
                if w is not None:
                    w.add(ev["who"], ev["text"])
                else:
                    self.message("%s says: %s" % (ev["who"], ev["text"]))
            elif ev["kind"] == "request":
                self.events.append(ev)
                w = self.windows.get("server")
                if w is not None:
                    w.add(ev)
            elif ev["kind"] == "error":
                self.message("link: %s" % ev["text"], error=True)

    def _status(self):
        w, fs = self.worker, self.fs
        if w is None:
            self.st_link.set("off")
            self.st_link.configure(text="Not connected")
            self.st_port.configure(text="no line")
            self.st_comp.configure(text="")
        else:
            state = w.state
            self.st_link.set({"idle": "on", "busy": "act", "connecting": "act", "error": "err"}.get(state, "off"))
            what = SHORT.get(self.params.kind, self.params.kind)
            if state == "connecting":
                text = "%s · connecting…" % what
            elif state == "error":
                text = "%s · link lost" % what if w.opened else "%s · not connected" % what
            else:
                text = "%s · %s" % (what, fs.peer)
            self.st_link.configure(text=text)
            self.st_port.configure(text=line_text(fs.line_info()) if hasattr(fs, "line_info") else
                                   "%s · %s" % (self.params.port, fs.line))
            c = fs.compress if w.opened else None
            self.st_comp.configure(text="no compression" if c is None and self.params.kind in ("tcport", "ll6", "zaurus")
                                   else
                                   "LZS on" if c else "LZS off" if c is not None else "")
            if state == "error" and w.error and not self.st_msg.cget("text"):
                self.message(w.error, error=True)
        io = tuple(fs.counts) if fs is not None else (0, 0)
        try:
            st = self.flowmon.poll(fs if w is not None and w.opened and hasattr(fs, "flow_probe") else None, io[1])
        except Exception:               # noqa: BLE001 - a port gone away: the link reports it
            st = {}
        self.hold.set(flow_lights(st)[0])
        self.st_flow.configure(text=short_text(st))
        self.rx.set("act" if io[0] != self.io_seen[0] else "off" if w else "na")
        self.tx.set("act" if io[1] != self.io_seen[1] else "off" if w else "na")
        self.io_seen = io
        if self.msg_until and time.monotonic() > self.msg_until:
            self.message("")
        snap = w.snapshot() if w is not None and w.current is not None else None
        doing = tasks.activity(fs, w.current) if w is not None and w.state == "busy" else ""
        if doing and hasattr(fs, "doing") and (not self.st_msg.cget("text") or self.auto_msg):
            self.st_msg.configure(text=doing, foreground="")        # the Zaurus: what the link does
            self.auto_msg, self.msg_until = True, 0
        elif snap and (not self.st_msg.cget("text") or self.auto_msg):
            verb = {"Moving": "moving", "Printing": "printing"}.get(snap["title"].split(" ")[0], "copying")
            self.st_msg.configure(text="%s %s (%d of %d)" % (verb, snap["file"], snap["file_no"], snap["files"]),
                                  foreground="")
            self.auto_msg, self.msg_until = True, 0
        elif self.auto_msg and not snap:
            self.st_msg.configure(text="")
            self.auto_msg = False

    def update_actions(self):
        for b, enabled in self.tools:
            try:
                on = bool(enabled())
            except Exception:           # noqa: BLE001
                on = False
            b.state(["!disabled"] if on else ["disabled"])
        for m, i, enabled in self.menu_items:
            try:
                on = bool(enabled())
            except Exception:           # noqa: BLE001
                on = False
            m.entryconfigure(i, state="normal" if on else "disabled")
        files = self.files_on()
        self.cp_box.state(["!disabled", "readonly"] if self.connected() else ["disabled"])
        live = files and "compress_live" in self.fs.caps
        self.compress_box.state(["!disabled"] if live else ["disabled"])
        if self.connected() and not live:
            self.compress_var.set(bool(self.fs.compress))

    # ---- the transfer queue
    def toggle_queue(self):
        if self.queue_on.get():
            # packed before the panes, so the panes give way to it (never the other way round)
            self.q.pack(side="bottom", fill="x", before=self.panes)
            self.q_sep.pack(side="bottom", fill="x", before=self.panes)
        else:
            self.q.pack_forget()
            self.q_sep.pack_forget()

    def show_queue(self):
        if not self.queue_on.get():
            self.queue_on.set(True)
            self.toggle_queue()

    def cancel_transfers(self):
        if self.worker is not None:
            self.worker.cancel_all()
            self.message("cancelling…" + ("" if "cancel_mid_file" in self.fs.caps or self.fs.kind == "llra"
                                          else " (after the file being copied)"))

    def _queue_fill(self):
        if not self.queue_on.get():
            return
        w = self.worker
        t = (w.current or (w.transfers[0] if w.transfers else None) or (w.finished[-1] if w.finished else None)
             ) if w is not None else None
        if t is None:
            self.q_title.configure(text="No transfers")
            for bar, txt in self.q_bars.values():
                bar.configure(value=0)
                txt.configure(text="")
            self.q_speed.configure(text="")
            self.q_cancel.state(["disabled"])
            if self.shown_transfer is not None:
                self.q_table.fill([])
                self.shown_transfer = None
            return
        s = t.snapshot()
        running = t.state in ("running", "waiting")
        more = len(w.transfers) - (0 if t in w.transfers else 0)
        state = {"running": "", "waiting": " · waiting", "done": " · done", "failed": " · finished with errors",
                 "cancelled": " · cancelled"}[t.state]
        self.q_title.configure(text="%s%s%s" % (t.title, state, ("   (+%d more queued)" % more) if more else ""))
        self.q_cancel.state(["!disabled"] if running else ["disabled"])
        fbar, ftxt = self.q_bars["File"]
        tbar, ttxt = self.q_bars["Total"]
        fs_ = s["file_size"] or 0
        if running:
            fbar.configure(value=1000 * s["file_done"] / fs_ if fs_ else 0)
        else:
            fbar.configure(value=1000 * s["done"] / s["total"] if s["total"] else 0)
        ftxt.configure(text="%s   %s / %s bytes" % (s["file"], fmt_size(s["file_done"]), fmt_size(fs_))
                       if running else "")
        tot = s["total"] or 0
        tbar.configure(value=1000 * s["done"] / tot if tot else (1000 if not running else 0))
        ttxt.configure(text="%d%%   file %d of %d   %s of %s" % (100 * s["done"] // tot if tot else 100, s["file_no"],
                                                                  s["files"], human(s["done"]), human(tot)))
        if t.title == tasks.SIZES:          # Read sizes: files, no bytes
            n = s["file_no"] if running else sum(1 for st in t.steps if st.state == "done")
            ftxt.configure(text=s["file"] if running else "")
            tbar.configure(value=1000 * n / s["files"] if s["files"] else 0)
            ttxt.configure(text="sizes %d/%d" % (n, s["files"]))
        bits = []
        if s["speed"] is not None and running:
            bits.append("%s/s" % human(int(s["speed"])))
            bits.append("ETA %s" % fmt_dur(s["eta"]))
        bits.append("elapsed %s" % fmt_dur(s["elapsed"]))
        if s["ratio"]:
            bits.append("LZS %.1f:1" % s["ratio"])
        if s["failed"]:
            bits.append("%d failed" % s["failed"])
        self.q_speed.configure(text="   ·   ".join(bits))
        rows = []
        for n, st in enumerate(t.steps):
            if st.kind not in tasks.FILE_KINDS and st.state != "failed":
                continue
            status = {"waiting": "waiting", "running": "%d%%" % (100 * st.done // st.size if st.size else 0),
                      "done": "done", "skipped": "skipped (exists)", "cancelled": "cancelled"}.get(st.state, "")
            if st.state == "failed":
                status = "failed: %s" % st.error
            to = "LPT%d" % (int(st.dst) + 1) if st.kind == "print" else st.src if st.kind == "size" else st.dst
            rows.append(("s%d" % n, (st.name, to, fmt_size(st.size), status), (n, to, st.size, status)))
        sig = (t.id, tuple(r[1] for r in rows))
        if sig != self.shown_transfer:
            cur = "s%d" % t.index
            self.q_table.fill(rows)
            for iid, _, _ in rows:
                st = t.steps[int(iid[1:])]
                if st.state == "failed":
                    self.q_table.tree.item(iid, tags=("failed",))
            if self.q_table.tree.exists(cur):
                self.q_table.tree.see(cur)
            self.shown_transfer = sig

    def start_transfer(self, title, steps, refresh=(), move=False):
        if not steps:
            self.message("nothing to copy")
            return
        t = tasks.Transfer(title, steps, move)

        def finished(t):
            files = t.files
            ok = sum(1 for s in files if s.state == "done")
            failed = [s for s in files if s.state == "failed"] + [s for s in t.steps if s.kind not in (
                "get", "put", "print") and s.state == "failed"]
            skipped = sum(1 for s in files if s.state == "skipped")
            text = "%s: %d of %d done" % (t.title, ok, len(files))
            if skipped:
                text += ", %d skipped" % skipped
            if t.state == "cancelled":
                text += ", cancelled"
            if failed:
                text += "; %s" % failed[0].error
            self.message(text, error=bool(failed))
            for p in refresh:
                p.refresh()
        t.on_done = finished
        self.message("")
        self.worker.queue_transfer(t)
        self.show_queue()

    def read_sizes(self):
        """The Zaurus: the sizes of the listed files, one request each, as a transfer (Cancel stops it
        between files); the pane is listed again at the end."""
        p = self.right
        names = [it.name for it in p.items.values() if not it.is_dir and it.size is None]
        if not names:
            self.message("all sizes are known")
            return
        self.start_transfer(tasks.SIZES, [tasks.Step("size", self.fs.join(p.path, n), None, 0, n) for n in names],
                            refresh=(p,))

    # ---- commands
    def copy(self, src=None, move=False):
        src = src or self.active
        dst = self.other(src)
        if not self.files_on():
            raise ValueError("connect first (Connection › Connect…)")
        items = src.selected()
        if not items:
            raise ValueError("select files or folders first")
        fs = self.fs
        names = [i.name for _, i in items]
        if src.local:
            mapped = fs.names_for(names)
            there = tasks.existing([mapped.get(n, n) for n in names], dst.items.values(), upper=True)
        else:
            there = tasks.existing([fs.local_name(n) for n in names], dst.items.values())
        nd = sum(1 for _, i in items if i.is_dir)
        what = ", ".join(x for x in ("%d file%s" % (len(items) - nd, "s" * (len(items) - nd != 1)) if len(items) > nd
                                     else "", "%d folder%s" % (nd, "s" * (nd != 1)) if nd else "") if x)
        size = sum(i.size or 0 for _, i in items if not i.is_dir)
        verb = "Move" if move else "Copy"
        f = Form(self.root, verb, ok=verb, intro="%s %s%s from %s to %s." % (
            verb, ("“%s”" % names[0]) if len(names) == 1 else what, " (%s)" % human(size) if size else "",
            src.title.cget("text"), dst.title.cget("text")))
        f.add("to", "To", value=dst.path, width=50)
        # the core's choices (linkback/tasks.py): ask for each file (this one or all the rest), or one for all
        choices = [("ask", "Ask for each file"), ("overwrite", "Overwrite all"), ("older", "Overwrite older only"),
                   ("skip", "Skip all"), ("rename", "Keep both (new names)")]
        if "resume" in fs.caps:
            choices.append(("resume", "Resume partial copies"))
        policy = self.config.get("policy", "ask")
        f.add("policy", "If it exists", "radio", value=policy if policy in dict(choices) else "ask", values=choices)
        note = ttk.Label(f.body, foreground="#808080",
                         text=("%d of these already exist%s there." % (there, "s" if there == 1 else "") if there
                               else "None of these exist there yet.") + ("" if src.local or fs.kind == "tcport" else
                                                                         "  Names become lower case here."))
        note.grid(row=f.row, column=1, sticky="w", pady=(2, 0))
        f.row += 1
        if move:
            ttk.Label(f.body, text="The originals are deleted after each one is copied.", foreground="#808080"
                      ).grid(row=f.row, column=1, sticky="w")
            f.row += 1
        f.check = lambda v: None if v["to"].strip() else "give the folder to copy to"
        v = f.run(focus="to")
        src.table.tree.focus_set()
        if v is None:
            return
        self.config.set("policy", v["policy"])
        target, policy = v["to"].strip(), v["policy"]
        title = "%s %s" % ("Moving" if move else "Copying", names[0] if len(names) == 1 else what)
        if src.local:
            listing = list(dst.items.values()) if target == dst.path else None
            op = lambda fs: tasks.plan_put(fs, [p for p, _ in items], target, policy, move, listing)  # noqa: E731
            refresh = (dst, src) if move else (dst,)
        else:
            if not os.path.isdir(target):
                raise ValueError("%s: no such folder here" % target)
            op = lambda fs: tasks.plan_get(fs, items, target, policy, move)                       # noqa: E731
            refresh = (dst, src) if move else (dst,)
        self.message("planning: listing the folders…")
        self.worker.submit(op, lambda steps: self.settle(title, steps, refresh, move),
                           lambda e: self.message("%s: %s" % (verb.lower(), tasks.describe(e)), error=True), "plan")

    def settle(self, title, steps, refresh=(), move=False, ask=None):
        """Planned with "Ask for each file": ask about each file that exists (ask_exists, as the core asks
        its clients), an answer "… all" settles the rest of this copy too; then the copy starts."""
        asks, caps = tasks.conflicts(steps), self.fs.caps if self.fs is not None else ()
        i = 0
        while i < len(asks):
            v = (ask or self.ask_exists)(asks[i], i + 1, len(asks), caps)
            if v in (None, "cancel"):
                self.message("%s: cancelled" % title)
                return
            i = tasks.settle(asks, i, v, caps)
        self.start_transfer(title, steps, refresh, move)

    def ask_exists(self, s, n, of, caps):
        """The question for a file that exists: one of tasks.CHOICES, or None (cancel the copy)."""
        d = tk.Toplevel(self.root)
        d.withdraw()
        d.title("The file exists")
        d.transient(self.root)
        f = ttk.Frame(d, padding=(16, 14, 16, 14))
        f.pack(fill="both", expand=True)
        f.columnconfigure((0, 1), weight=1, uniform="c")

        def stamp(size, mtime):
            if size is None and not mtime:
                return "an earlier file of this copy"
            return " · ".join(([human(size)] if size is not None else []) + [
                time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mtime)) if mtime else "date not known"])
        there = s.there or {}
        lines = ["“%s” already exists%s." % (s.name or os.path.basename(s.src),
                                             " (%d of %d that do)" % (n, of) if of > 1 else ""),
                 "There now: %s" % stamp(there.get("size"), there.get("mtime")),
                 "Copying: %s%s" % (stamp(s.size, s.mtime), " (newer)" if tasks.newer(s.mtime, there.get("mtime"))
                                    else "")]
        if s.alt:
            lines.append("Keep both as: %s" % s.alt.replace("\\", "/").rsplit("/", 1)[-1])
        for r, text in enumerate(lines):
            ttk.Label(f, text=text, wraplength=460, justify="left").grid(row=r, column=0, columnspan=2, sticky="w",
                                                                        pady=(0, 6 if r == 0 else 0))
        row = len(lines)
        ttk.Label(f, text="This file", foreground="#808080").grid(row=row, column=0, sticky="w", pady=(10, 2))
        ttk.Label(f, text="It and the %d after it" % (of - n) if of > n else "All the rest",
                  foreground="#808080").grid(row=row, column=1, sticky="w", pady=(10, 2))
        result = []

        def pick(v):
            result.append(v)
            d.destroy()
        opts = tasks.choice_options(caps)
        for a, b in (("overwrite", "overwrite-all"), (None, "older-all"), ("skip", "skip-all"),
                     ("rename", "rename-all"), ("resume", "resume-all")):
            if a not in opts and b not in opts:
                continue
            row += 1
            for col, v in enumerate((a, b)):
                if v in opts:
                    ttk.Button(f, text=tasks.CHOICES[v], command=lambda v=v: pick(v)).grid(
                        row=row, column=col, sticky="ew", padx=(0, 6) if col == 0 else 0, pady=2)
        ttk.Button(f, text="Cancel the copy", command=lambda: pick(None)).grid(row=row + 1, column=1, sticky="e",
                                                                                pady=(12, 0))
        d.bind("<Escape>", lambda e: pick(None))
        d.protocol("WM_DELETE_WINDOW", lambda: pick(None))
        centre(d, self.root)
        d.deiconify()
        d.lift()
        try:
            d.grab_set()
        except tk.TclError:
            pass
        self.root.wait_window(d)
        return result[0] if result else None

    def _side(self, pane=None):
        pane = pane or self.active
        if pane.fs is None:
            raise ValueError("connect first (Connection › Connect…)")
        return pane

    def rename(self):
        pane = self._side()
        sel = pane.selected()
        if len(sel) != 1:
            raise ValueError("select one file or folder to rename")
        path, item = sel[0]
        f = Form(self.root, "Rename", ok="Rename")
        f.add("name", "New name", value=item.name, width=40)
        f.check = lambda v: None if v["name"].strip() and v["name"].strip() != item.name else "give a new name"
        v = f.run(focus="name")
        pane.table.tree.focus_set()
        if v is None:
            return
        new = v["name"].strip()
        pane.worker.submit(lambda fs: fs.rename(path, new), lambda r: pane.refresh(new),
                           lambda e: self.message("rename: %s" % tasks.describe(e), error=True), "rename")

    def mkdir(self):
        pane = self._side()
        if pane.path is None:
            raise ValueError("no folder open")
        f = Form(self.root, "New folder", ok="Create")
        f.add("name", "Name", width=40)
        if not pane.local:
            ttk.Label(f.body, text="Names that DOS cannot hold become 8.3 names." if pane.fs.kind != "tcport" else "",
                      foreground="#808080").grid(row=f.row, column=1, sticky="w")
        f.check = lambda v: None if v["name"].strip() else "give the folder a name"
        v = f.run(focus="name")
        pane.table.tree.focus_set()
        if v is None:
            return
        name = v["name"].strip()
        if not pane.local:
            name = pane.fs.names_for([name]).get(name, name)
        path = pane.fs.join(pane.path, name)
        pane.worker.submit(lambda fs: fs.mkdir(path), lambda r: pane.refresh(name),
                           lambda e: self.message("new folder: %s" % tasks.describe(e), error=True), "mkdir")

    def delete(self):
        pane = self._side()
        sel = pane.selected()
        if not sel:
            raise ValueError("select what to delete")
        nd = sum(1 for _, i in sel if i.is_dir)
        f = Form(self.root, "Delete", ok="Delete", intro="Delete %s from %s?%s" % (
            "“%s”" % sel[0][1].name if len(sel) == 1 else "%d items" % len(sel), pane.title.cget("text"),
            "\nFolders are deleted with everything in them." if nd else ""))
        f.ok_button.configure(style="Accent.TButton")
        if f.run() is None:
            pane.table.tree.focus_set()
            return
        pane.table.tree.focus_set()

        def op(fs):
            errors = []
            for path, item in sel:
                try:
                    fs.remove(path, item.is_dir)
                except Exception as e:  # noqa: BLE001 - the others still go
                    if tasks.link_lost(e):
                        raise
                    errors.append("%s: %s" % (item.name, tasks.describe(e)))
            return errors

        def done(errors):
            pane.refresh()
            if errors:
                self.message("delete: " + "; ".join(errors), error=True)
            else:
                self.message("deleted %d item%s" % (len(sel), "s" * (len(sel) != 1)))
        pane.worker.submit(op, done, lambda e: (pane.refresh(), self.message("delete: %s" % tasks.describe(e),
                                                                              error=True)), "delete")

    def attributes(self):
        pane = self.right
        if pane is not self.active or not self.files_on() or "attrib" not in self.fs.caps:
            raise ValueError("attributes can be changed on the palmtop's side (LLRA) only")
        sel = pane.selected()
        if not sel:
            raise ValueError("select files first")
        a = sel[0][1].attr
        f = Form(self.root, "Attributes", ok="Apply", intro="Attributes of %s:" % (
            "“%s”" % sel[0][1].name if len(sel) == 1 else "%d items" % len(sel)))
        for key, label, bit in (("r", "Read-only", 1), ("h", "Hidden", 2), ("s", "System", 4), ("a", "Archive", 0x20)):
            f.add(key, label, "check", value=bool(a & bit))
        ttk.Label(f.body, text="LLRA has no request that sets a file's date; it is kept.", foreground="#808080"
                  ).grid(row=f.row, column=1, sticky="w", pady=(4, 0))
        v = f.run()
        pane.table.tree.focus_set()
        if v is None:
            return
        bits = (1 if v["r"] else 0) | (2 if v["h"] else 0) | (4 if v["s"] else 0) | (0x20 if v["a"] else 0)

        def op(fs):
            for path, item in sel:
                fs.set_attr(path, bits | (item.attr & 0x10))
        pane.worker.submit(op, lambda r: pane.refresh(),
                           lambda e: self.message("attributes: %s" % tasks.describe(e), error=True), "attrib")

    def refresh_both(self):
        for p in (self.left, self.right):
            if p.fs is not None:
                p.refresh()

    def set_codepage(self):
        name = self.cp_var.get()
        if not self.connected() or name == self.params.codepage:
            return

        def done(_r):
            self.message("remote names now read as %s" % name)
            self.right.refresh()
        self.worker.submit(lambda fs: fs.set_codepage(name), done,
                           lambda e: self.message("codepage: %s" % tasks.describe(e), error=True), "codepage")

    def set_compress(self):
        on = self.compress_var.get()
        if self.files_on() and "compress_live" in self.fs.caps:
            self.worker.submit(lambda fs: fs.set_compress(on), lambda r: self.message(
                "copies %s" % ("compressed (LZS)" if on else "not compressed")))

    def toggle_dark(self):
        set_theme(self.root, self.dark.get())
        for p in (self.left, self.right):
            p.set_active(p is self.active)
        self.config.set("theme", "dark" if self.dark.get() else "light")

    def keys_help(self):
        self.show_text("Keyboard", "\n".join((
            "Tab             the other pane",
            "Enter           open the folder",
            "Backspace       up one folder          Alt+Left   back",
            "Ins, Space      mark / unmark          Ctrl+A     mark all",
            "F5              copy to the other side",
            "F6              move to the other side Shift+F6   rename",
            "F7              new folder",
            "F8, Del         delete",
            "Ctrl+T          attributes (LLRA)",
            "Ctrl+R          refresh both panes",
            "Ctrl+N          connect                Ctrl+D     disconnect",
            "Ctrl+J          transfer queue         Ctrl+H     chat (Windows peer)",
            "Ctrl+E          remote screen (LapLink 6)",
            "Ctrl+Q          exit",
            "",
            "Drag files from one pane onto the other to copy them.")))

    def about(self):
        self.show_text("About linkback", "linkback – A Cable to the Past\nGPL-2.0-or-later.\n\n"
                       "Two-pane file transfer, compatible with LapLink Remote Access 2.11, LapLink 6,\n"
                       "LapLink for Windows 6.0, Total Commander's port connection\n"
                       "and the Sharp Zaurus ZR-5000/5800 PC Link.\n\n"
                       "The window's theme is Sun Valley (sv-ttk 2.6.0) by rdbende, MIT licence\n"
                       "(retroterm/theme/LICENSE).")

    def show_text(self, title, text):
        f = Form(self.root, title, ok="Close", cancel=None)
        lines = text.split("\n")
        box = text_box(f.body, height=min(30, len(lines) + 1), width=min(100, max(len(x) for x in lines) + 2))
        box.frame.grid(row=0, column=0, columnspan=2, sticky="nsew")
        set_text(box, text)
        f.run()

    # ---- connections
    def params_from(self, d):
        p = Params(**{k: v for k, v in d.items() if k in Params.FIELDS})
        p.serve = [tuple(x) for x in p.serve]
        p.printers = [tuple(x) for x in p.printers]
        return p

    def connect_dialog(self):
        from .windows import connect_dialog
        p = connect_dialog(self)
        if p is not None:
            self.connect(p)

    def server_settings(self):
        s = self.config.get("server") or {}
        return [tuple(x) for x in s.get("folders", [])], [tuple(x) for x in s.get("printers", [])], \
            bool(s.get("read_only", False))

    def connect(self, p):
        self.disconnect(quiet=True)
        folders, printers, ro = self.server_settings()
        if p.kind == "llra" and p.role == "serve" or p.kind == "tcport" and p.role == "serve":
            p.serve, p.printers, p.read_only = folders, (printers if p.kind == "llra" else []), ro
            if not folders and not (p.kind == "llra" and printers):
                raise ValueError("no folders to serve yet: add them in Commands › Server mode…")
        else:
            p.serve, p.printers = [], []
        fs = remote.make_fs(p)
        self.fs, self.params = fs, p
        self.worker = tasks.Worker(fs, "linkback-" + p.kind)
        self.events, self.chat_lines = [], []
        self.cp_box.configure(values=remote.codepages(p.kind))
        self.cp_var.set(p.codepage)
        self.compress_var.set(bool(p.compress))
        self.right.title.configure(text=SHORT.get(p.kind, p.kind))
        self.right.sub.configure(text="")
        self.right.show_message("Connecting to %s on %s…\n\n%s" % (KINDS[p.kind], p.port, {
            "llra": "On the palmtop: LLRAW (or the Server application set to Wire).",
            "ll6": "The host's COM port must be set up as a modem with AutoAnswer.",
            "winpeer": "On the PC: LapLink for Windows, its COM port as a Cable port.",
            "tcport": "On the PC: Total Commander, Connect to other PC by cable, %s." % (
                "Client" if p.role == "serve" else "Server"),
            "zaurus": "On the Zaurus: PC Link mode (9600 baud, the serial cable)."}[p.kind]))
        self.message("connecting…")
        self.worker.open(lambda fs: self._connected(fs), lambda e: self._connect_failed(e))

    def _connected(self, fs):
        p = self.params
        if fs is not self.fs:
            return
        self.config.remember(p)
        self.message("connected to %s" % fs.peer)
        self.root.title("linkback — %s (%s, %s)" % (fs.peer, SHORT.get(p.kind, p.kind), p.port))
        if fs.is_files:
            self.right.attach(fs, self.worker, fs.peer, SHORT.get(p.kind, p.kind))
        elif fs.kind == "ll6":
            self.right.title.configure(text=fs.peer)
            self.right.show_message("Remote control of %s.\n\nThe DOS screen is in its own window:\n"
                                    "Commands › Remote screen (Ctrl+E)." % fs.peer)
            self.screen_window()
        else:
            self.right.title.configure(text="Serving folders")
            self.right.show_message("Our folders are drives for Total Commander on the other PC\n"
                                    "(its Port connection, as Client).\n\nThe requests show in "
                                    "Commands › Server mode…")
            self.server_window()
        if fs.kind == "llra" and p.serve:
            self.message("connected to %s; serving %s" % (fs.peer, ", ".join("%s:" % k for k, _ in p.serve)))

    def _connect_failed(self, e):
        if self.worker is None:
            return
        self.right.show_message("Could not connect to %s on %s:\n%s\n\nConnection › Reconnect, or Connect… "
                                "to change the settings." % (KINDS[self.params.kind], self.params.port,
                                                             tasks.describe(e)), error=True)
        self.message("connect: %s" % tasks.describe(e), error=True)

    def reconnect(self):
        if self.params is not None:
            self.connect(self.params)

    def disconnect(self, quiet=False):
        w, fs = self.worker, self.fs
        if w is None:
            return
        self.worker = self.fs = None
        for key in ("chat", "screen"):
            win = self.windows.pop(key, None)
            if win is not None:
                win.close()
        if not w.opened:
            import threading
            threading.Thread(target=fs.close, daemon=True).start()     # breaks a connect in progress
        w.close(wait=0)
        self.right.detach("Not connected.\n\nConnection › Connect… (Ctrl+N)")
        self.right.title.configure(text="Other computer")
        self.right.sub.configure(text="")
        self.root.title("linkback")
        if self.active is self.right:
            self.set_active(self.left)
            self.left.table.tree.focus_set()
        self.closing = w
        if not quiet:
            self.message("disconnected")

    # ---- tool windows (linkback/windows.py)
    def server_window(self):
        from .windows import ServerWindow
        w = self.windows.get("server")
        if w is None:
            self.windows["server"] = ServerWindow(self)
        else:
            w.top.deiconify()
            w.top.lift()

    def chat_window(self):
        if not (self.connected() and "chat" in self.fs.caps):
            raise ValueError("chat is there with a LapLink for Windows peer")
        from .windows import ChatWindow
        w = self.windows.get("chat")
        if w is None:
            self.windows["chat"] = ChatWindow(self)
        else:
            w.top.deiconify()
            w.top.lift()

    def screen_window(self):
        if not (self.connected() and self.fs.kind == "ll6"):
            raise ValueError("the remote screen is there with a LapLink 6 DOS host")
        from .windows import ScreenView
        w = self.windows.get("screen")
        if w is None or w.win.closed:
            self.windows["screen"] = ScreenView(self)
        else:
            w.win.root.deiconify()
            w.win.root.lift()

    def print_file(self):
        if not (self.connected() and "print" in self.fs.caps):
            raise ValueError("printing goes to an LLRA peer's printer")
        f = Form(self.root, "Print on the palmtop", ok="Print",
                 intro="The file's bytes go to the palmtop's printer as they are (printer codes included).")
        start = self.left.path or os.path.expanduser("~")
        sel = [p for p, i in self.left.selected() if not i.is_dir]

        def make(parent, var):
            fr = ttk.Frame(parent)
            ttk.Entry(fr, textvariable=var, width=44).pack(side="left", fill="x", expand=True)
            ttk.Button(fr, text="Browse…", command=lambda: var.set(filedialog.askopenfilename(
                parent=f, initialdir=start) or var.get())).pack(side="left", padx=(6, 0))
            return fr
        f.add("file", "File", "widget", value=sel[0] if sel else "", make=make)
        f.add("lpt", "Printer", "combo", value="LPT1", values=("LPT1", "LPT2", "LPT3"), width=12, sticky="w")
        f.check = lambda v: None if os.path.isfile(v["file"]) else "choose a file"
        v = f.run(focus="file")
        if v is None:
            return
        with open(v["file"], "rb") as fh:
            data = fh.read()
        s = tasks.Step("print", v["file"], int(v["lpt"][3]) - 1, len(data), os.path.basename(v["file"]))
        s.data = data
        self.start_transfer("Printing %s on %s" % (os.path.basename(v["file"]), v["lpt"]), [s])

    def md5_compare(self):
        from .windows import md5_compare
        md5_compare(self)

    # ---- running
    def quit(self):
        self.disconnect(quiet=True)
        w = getattr(self, "closing", None)
        if w is not None:
            w.thread.join(3)            # the link's goodbye
        self.local_worker.close(1)
        self.root.destroy()

    def run(self):
        self.root.mainloop()


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(prog="linkback", description="linkback: two-pane file transfer, compatible with "
                                 "LapLink Remote Access 2.11, LapLink 6, LapLink for Windows 6.0 and Total "
                                 "Commander's port connection.")
    ap.add_argument("--theme", default=None, choices=["auto", "light", "dark"])
    ap.add_argument("--config", help="settings file (default ~/.config/linkback/gui.json)")
    ap.add_argument("--kind", choices=sorted(KINDS), help="connect at start: the other end")
    ap.add_argument("-p", "--port", help="connect at start: the port")
    ap.add_argument("--codepage", help="connect at start: the remote names' codepage")
    a = ap.parse_args(argv)
    cfg = tasks.Config(a.config)
    app = App(a.theme or cfg.get("theme", "auto"), cfg)
    if a.port:
        kind = a.kind or "llra"
        app.guard(app.connect, Params(kind=kind, port=a.port, codepage=a.codepage or remote.DEFAULT_CP[kind]))
    app.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
