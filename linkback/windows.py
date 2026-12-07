# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""The linkback window's dialogs and tool windows: Connect (with the recent connections), Server mode (our
folders and printers for the other end, with its requests live), the Windows peer's chat, LapLink 6's
remote screen with a key bar, and the MD5 comparison with a Total Commander server."""
import hashlib
import os
import time
import tkinter as tk
from tkinter import filedialog, ttk

from dosscreen.vga import LOOKS
from llra.codepage import Codepage
from retroterm.tkforms import ERROR_FG, Form, Table, text_box

from . import remote, tasks
from .remote import KINDS, SHORT, Params

FIELDS = {"llra": ("port", "speed", "codepage", "password", "name", "compress", "serve"),
          "ll6": ("port", "speed", "codepage", "user", "password", "name"),
          "winpeer": ("port", "speed", "codepage", "user", "password", "name", "compress"),
          "tcport": ("port", "codepage", "role", "short"),
          "zaurus": ("port", "password", "wake", "names_only", "codepage")}
OPTIONS = ("port", "speed", "codepage", "user", "password", "name", "role", "compress", "serve", "short", "wake",
           "names_only")


def connect_dialog(app):
    """The Connect dialog -> Params or None."""
    from .gui import port_of, port_suggestions
    cfg = app.config
    rec = cfg.recent
    cur = app.params.as_dict() if app.params is not None else (rec[0] if rec else Params().as_dict())
    kinds = {v: k for k, v in KINDS.items()}
    f = Form(app.root, "Connect", ok="Connect")
    f.add("kind", "Other end", "combo", value=KINDS[cur.get("kind", "llra")], values=list(KINDS.values()), width=44)
    f.add("port", "Port", "edit", width=44)
    f.add("speed", "Speed (baud)", "edit", width=14, sticky="w")
    f.add("codepage", "Remote names", "combo", width=22, sticky="w")
    f.add("user", "User", width=24, sticky="w")
    f.add("password", "Password", "password", width=24, sticky="w")
    f.add("name", "Our name", width=24, sticky="w")
    f.add("role", "Role", "radio", values=[("client", "Browse the PC (Total Commander is Server)"),
                                           ("serve", "Serve our folders (Total Commander is Client)")])
    f.add("compress", "Compress copies (LZS)", "check")
    f.add("serve", "Serve our folders and printers to it", "check")
    f.add("short", "Ask for 8.3 names", "check")
    f.add("wake", "Send the wake sequence first", "check")
    f.add("names_only", "Names only (no sizes: faster listings)", "check")
    hint = ttk.Label(f.body, foreground="#808080", wraplength=380, justify="left")
    hint.grid(row=f.row, column=1, sticky="w", pady=(6, 0))
    f.row += 1
    state = {"kind": None}

    def fill(d):
        k = d.get("kind", "llra")
        state["kind"] = None
        f.vars["kind"].set(KINDS[k])
        for key in ("port", "speed", "codepage", "user", "name"):
            f.vars[key].set(str(d.get(key, Params.FIELDS[key])))
        f.vars["password"].set("")
        f.vars["role"].set("serve" if d.get("role") == "serve" and k == "tcport" else "client")
        f.vars["compress"].set(bool(d.get("compress", True)))
        f.vars["serve"].set(d.get("role") == "serve" and k == "llra")
        f.vars["short"].set(bool(d.get("short", False)))
        f.vars["wake"].set(bool(d.get("wake", False)))
        f.vars["names_only"].set(bool(d.get("names_only", False)))
        changed(f)

    def changed(form):
        k = kinds.get(form.get("kind"), "llra")
        for key in OPTIONS:
            form.show(key, key in FIELDS[k])
        if state["kind"] != k:
            state["kind"] = k
            form.widgets["port"].configure(values=port_suggestions(k))
            form.widgets["speed"].configure(values=remote.SPEEDS[k])
            cps = remote.codepages(k)
            form.widgets["codepage"].configure(values=cps)
            if form.get("codepage") not in cps:
                form.vars["codepage"].set(remote.DEFAULT_CP[k])
            if not form.get("port") or (k == "tcport") != form.get("port").startswith(("parport:", "lpt:")):
                form.vars["port"].set((port_suggestions(k) or [""])[0])
        folders, printers, _ = app.server_settings()
        hint.configure(text={
            "llra": "Speed: the top speed offered (the link starts at 19200). Served: %s." % (
                ", ".join("%s: %s" % (l, os.path.basename(d.rstrip("/\\")) or d) for l, d in folders)
                or "no folders yet (Commands › Server mode…)"),
            "ll6": "Speed: the host's fixed Baud=. The DOS screen opens in its own window.",
            "winpeer": "Speed: the host's Cable port speed. Remote names: the PC's DOS codepage.",
            "tcport": "Remote names: the PC's Windows codepage (TC 6.58); TC 11 on NT uses UTF-8 by itself.",
            "zaurus": "On the Zaurus: PC Link mode. 9600 8O1. Password: only if it is locked. Sizes are asked "
                      "file by file, which takes a while on a full Zaurus."}[k])
    f.watch(changed)
    # the recent connections, beside the fields
    box = ttk.Labelframe(f.body, text=" Recent ", padding=8)
    box.grid(row=0, column=2, rowspan=f.row, sticky="nsew", padx=(20, 0))
    f.body.columnconfigure(2, weight=1)
    table = Table(box, [("what", "Other end", 150, "w"), ("port", "Port", 190, "w")], height=9)
    table.pack(fill="both", expand=True)

    def fill_table(keep=None):
        table.fill([(str(i), (SHORT.get(r["kind"], r["kind"]) + (" (serve)" if r.get("role") == "serve" else ""),
                              r.get("port", "")), (i, r.get("port", ""))) for i, r in enumerate(cfg.recent)], keep)

    def pick(_e=None):
        sel = table.selected()
        if sel is not None and int(sel) < len(cfg.recent):
            fill(cfg.recent[int(sel)])

    def forget():
        sel = table.selected()
        if sel is not None:
            cfg.forget(int(sel))
            fill_table()
    row = ttk.Frame(box)
    row.pack(fill="x", pady=(8, 0))
    ttk.Button(row, text="Forget", command=forget).pack(side="left")
    ttk.Label(row, text="Passwords are not kept.", foreground="#808080").pack(side="left", padx=(10, 0))
    table.tree.bind("<<TreeviewSelect>>", pick)
    table.tree.bind("<Double-Button-1>", lambda e: f._ok())
    fill_table()
    fill(cur)

    def check(v):
        k = kinds.get(v["kind"])
        port = port_of(v["port"])
        if not port:
            return "give the port"
        par = port.startswith(("parport:", "lpt:"))
        if k == "tcport" and not par:
            return "Total Commander's port connection runs on a parallel port (parport:/dev/parport0, lpt:0x378)"
        if k in ("ll6", "winpeer") and par:
            return "%s runs on a serial port or a DOSBox nullmodem" % SHORT[k]
        if k == "zaurus" and (par or port.startswith("dosbox:")):
            return "the Zaurus PC Link runs on a serial port"
        if k == "zaurus" and v["password"] and not v["password"].isascii():
            return "the Zaurus password must be ASCII"
        if "speed" in FIELDS[k] and not v["speed"].strip().isdigit():
            return "give the speed in baud"
        try:
            Codepage(v["codepage"])
        except ValueError as e:
            return str(e)
        if (k == "tcport" and v["role"] == "serve" or k == "llra" and v["serve"]) and not app.server_settings()[0] \
                and not (k == "llra" and app.server_settings()[1]):
            return "nothing to serve yet: add folders in Commands › Server mode… first"
        return None
    f.check = check
    v = f.run(focus="port")
    if v is None:
        return None
    k = kinds[v["kind"]]
    role = "serve" if (k == "tcport" and v["role"] == "serve") or (k == "llra" and v["serve"]) else "client"
    return Params(kind=k, port=port_of(v["port"]), speed=v["speed"].strip() or "115200", codepage=v["codepage"],
                  user=v["user"].strip(), password=v["password"], name=v["name"].strip() or "LINUX",
                  compress=bool(v["compress"]), role=role, short=bool(v["short"]), wake=bool(v["wake"]),
                  names_only=bool(v["names_only"]))


class Tool:
    """A tool window of the app: closes itself, forgets itself."""
    key = ""

    def __init__(self, app, title, size):
        self.app = app
        self.top = tk.Toplevel(app.root)
        self.top.title(title)
        self.top.transient(app.root)
        self.top.geometry(size)
        self.top.protocol("WM_DELETE_WINDOW", self.close)
        self.outer = ttk.Frame(self.top, padding=(14, 12, 14, 12))
        self.outer.pack(fill="both", expand=True)

    def close(self):
        if self.app.windows.get(self.key) is self:
            del self.app.windows[self.key]
        try:
            self.top.destroy()
        except tk.TclError:
            pass


class ServerWindow(Tool):
    """Server mode: our folders (and, for LLRA, printers) offered to the other end, and its requests."""
    key = "server"

    def __init__(self, app):
        super().__init__(app, "Server mode", "820x600")
        o = self.outer
        ttk.Label(o, text="What the other end gets from us", font="SunValleyBodyStrongFont").pack(anchor="w")
        ttk.Label(o, foreground="#808080", wraplength=760, justify="left", text=(
            "LLRA (palmtop, DOS PC): the folders become drives and the printers its LPT ports, offered when the "
            "link starts (Connect with “Serve our folders and printers”). Total Commander: the folders become "
            "its drives (Connect, Role: Serve).")).pack(anchor="w", pady=(2, 8))
        top = ttk.Frame(o)
        top.pack(fill="x")
        left = ttk.Labelframe(top, text=" Folders ", padding=8)
        left.pack(side="left", fill="both", expand=True)
        self.folders = Table(left, [("letter", "Drive", 60, "center"), ("folder", "Folder", 330, "w")], height=4)
        self.folders.pack(fill="both", expand=True)
        r = ttk.Frame(left)
        r.pack(fill="x", pady=(6, 0))
        ttk.Button(r, text="Add folder…", command=self.add_folder).pack(side="left")
        ttk.Button(r, text="Remove", command=lambda: self.remove("folders")).pack(side="left", padx=6)
        right = ttk.Labelframe(top, text=" Printers (LLRA) ", padding=8)
        right.pack(side="left", fill="both", expand=True, padx=(12, 0))
        self.printers = Table(right, [("lpt", "Port", 60, "center"), ("target", "Goes to", 240, "w")], height=4)
        self.printers.pack(fill="both", expand=True)
        r = ttk.Frame(right)
        r.pack(fill="x", pady=(6, 0))
        ttk.Button(r, text="Add printer…", command=self.add_printer).pack(side="left")
        ttk.Button(r, text="Remove", command=lambda: self.remove("printers")).pack(side="left", padx=6)
        opts = ttk.Frame(o)
        opts.pack(fill="x", pady=(8, 0))
        self.ro = tk.BooleanVar(value=app.server_settings()[2])
        ttk.Checkbutton(opts, text="Read-only (the other end may not change our files)", variable=self.ro,
                        command=self.save).pack(side="left")
        self.apply = ttk.Button(opts, text="Reconnect to offer these", command=self.reconnect)
        self.apply.pack(side="right")
        ttk.Label(o, text="Requests", font="SunValleyBodyStrongFont").pack(anchor="w", pady=(12, 4))
        self.log = Table(o, [("time", "Time", 80, "w"), ("op", "Request", 130, "w"), ("path", "Path", 420, "w"),
                             ("status", "Result", 90, "w")], height=8)
        self.log.pack(fill="both", expand=True)
        self.log.order = None
        self.state = ttk.Label(o, foreground="#808080")
        self.state.pack(anchor="w", pady=(6, 0))
        self.fill()
        for ev in app.events:
            self.add(ev)
        self._tick()

    def settings(self):
        return self.app.server_settings()

    def fill(self):
        folders, printers, _ = self.settings()
        self.folders.fill([(str(i), (l + ":", d), (l, d)) for i, (l, d) in enumerate(folders)])
        self.printers.fill([(str(i), ("LPT%d" % (int(n) + 1), t), (n, t)) for i, (n, t) in enumerate(printers)])

    def save(self, folders=None, printers=None):
        f, p, _ = self.settings()
        self.app.config.set("server", {"folders": [list(x) for x in (f if folders is None else folders)],
                                       "printers": [list(x) for x in (p if printers is None else printers)],
                                       "read_only": bool(self.ro.get())})
        self.fill()

    def add_folder(self):
        d = filedialog.askdirectory(parent=self.top, initialdir=os.path.expanduser("~"), mustexist=True)
        if not d:
            return
        folders = self.settings()[0]
        used = {l for l, _ in folders}
        letter = next((c for c in "EFGHIJKLMNOPQRSTUVWXYZ" if c not in used), None)
        if letter is None:
            return
        self.save(folders=folders + [(letter, d)])

    def add_printer(self):
        printers = self.settings()[1]
        used = {int(n) for n, _ in printers}
        f = Form(self.top, "Printer for the palmtop", ok="Add", intro=(
            "A print job goes to a file (appended), or to a command as |command (e.g. |lp -o raw). "
            "A job ends after 10 s without data, as on the stock server."))
        free = [x for x in ("LPT1", "LPT2", "LPT3") if int(x[3]) - 1 not in used] or ["LPT1"]
        f.add("lpt", "Port", "combo", value=free[0], values=free, width=10, sticky="w")
        f.add("target", "Goes to", value=os.path.expanduser("~/palmtop-print.prn"), width=44)
        f.check = lambda v: None if v["target"].strip() else "give a file or |command"
        v = f.run(focus="target")
        if v is not None:
            self.save(printers=[x for x in printers if int(x[0]) != int(v["lpt"][3]) - 1] +
                      [(int(v["lpt"][3]) - 1, v["target"].strip())])

    def remove(self, which):
        table = self.folders if which == "folders" else self.printers
        sel = table.selected()
        if sel is None:
            return
        folders, printers, _ = self.settings()
        if which == "folders":
            del folders[int(sel)]
        else:
            del printers[int(sel)]
        self.save(folders, printers)

    def reconnect(self):
        p = self.app.params
        if p is None or p.kind not in ("llra", "tcport"):
            self.app.message("connect to an LLRA peer or Total Commander first", error=True)
            return
        p.role = "serve"
        self.app.guard(self.app.connect, p)

    def add(self, ev):
        t = self.log.tree
        iid = "e%d" % len(t.get_children())
        t.insert("", "end", iid=iid, values=(time.strftime("%H:%M:%S", time.localtime(ev["time"])), ev["op"],
                                             ev["path"], ev["status"]))
        t.see(iid)

    def _tick(self):
        if self.app.windows.get(self.key) is not self:
            return
        a = self.app
        p = a.params
        serving = a.connected() and p is not None and p.role == "serve"
        self.state.configure(text=("Serving %s to %s." % (", ".join("%s:" % l for l, _ in p.serve) or "printers",
                                                          a.fs.peer)) if serving else
                             "Not serving now: the settings apply from the next connection.")
        self.top.after(500, self._tick)


class ChatWindow(Tool):
    """Chat with a LapLink for Windows peer (its chat service; ANSI cp1252 text)."""
    key = "chat"

    def __init__(self, app):
        super().__init__(app, "Chat — %s" % app.fs.peer, "620x440")
        self.box = text_box(self.outer, height=14, width=70)
        self.box.configure(font="TkDefaultFont", wrap="word")
        self.box.frame.pack(fill="both", expand=True)
        self.box.tag_configure("me", foreground="#2f6fdb")
        self.box.tag_configure("err", foreground=ERROR_FG)
        self.box.tag_configure("who", font="SunValleyBodyStrongFont")
        row = ttk.Frame(self.outer)
        row.pack(fill="x", pady=(10, 0))
        self.var = tk.StringVar()
        e = ttk.Entry(row, textvariable=self.var)
        e.pack(side="left", fill="x", expand=True)
        e.bind("<Return>", lambda ev: self.send())
        ttk.Button(row, text="Send", style="Accent.TButton", command=self.send).pack(side="left", padx=(8, 0))
        self.entry = e
        for ev in app.chat_lines:
            self.add(ev["who"], ev["text"])
        app.worker.submit(lambda fs: fs._chat_open(), lambda r: self.note("chat open with %s" % app.fs.peer),
                          lambda err: self.note("chat: %s" % tasks.describe(err), True))
        e.focus_set()

    def _put(self, parts):
        self.box.configure(state="normal")
        for text, tag in parts:
            self.box.insert("end", text, tag)
        self.box.configure(state="disabled")
        self.box.see("end")

    def add(self, who, text, mine=False):
        self._put([("%s  " % time.strftime("%H:%M"), ()), (who, ("who", "me") if mine else ("who",)),
                   ("\n%s\n\n" % text, ("me",) if mine else ())])

    def note(self, text, error=False):
        self._put([(text + "\n\n", ("err",) if error else ())])

    def send(self):
        text = self.var.get()
        if not text.strip() or not self.app.connected():
            return
        self.var.set("")
        self.add(self.app.params.name or "LINUX", text, mine=True)
        self.app.worker.submit(lambda fs: fs.chat_send(text), None,
                               lambda err: self.note("not sent: %s" % tasks.describe(err), True))


KEYBAR = (("Ctrl+Alt+Del", 0, 0x53, False, 0x0C), ("Ctrl+Break", 0, 0x46, False, 0x04),
          ("Ctrl+Esc", 0x1B, 0x01, False, 0x04), ("Alt+Tab", 0, 0x0F, False, 0x08), ("Alt", 0, 0x38, False, 0x08),
          ("Esc", 0x1B, 0x01, False, 0), ("F10", 0, 0x44, False, 0), ("F11", 0, 0x57, False, 0),
          ("F12", 0, 0x58, False, 0), ("PrtSc", 0, 0x37, True, 0))


class ScreenView:
    """LapLink 6's DOS screen (dosscreen.tkview, VGA-exact) in a window of the app, with a key bar for the
    keys the desktop keeps for itself."""

    def __init__(self, app):
        from dosscreen.tkview import ScreenWindow
        self.app = app
        fs = app.fs
        self.fs = fs
        scale = 2 if app.root.winfo_screenheight() >= 1200 else 1        # Ctrl+plus / Ctrl+minus change it
        look = app.config.get("screen_look", "vga")
        if look not in LOOKS:
            look = "vga"
        self.win = ScreenWindow(fs.screen, Codepage(app.params.codepage), scale=scale, master=app.root,
                                title="%s — LapLink 6 remote control" % fs.peer, on_key=fs.send_key,
                                background="#3a3a3a", status_bar=False, look=look)
        top = self.win.root
        top.protocol("WM_DELETE_WINDOW", self.close)
        self.win.label.pack_configure(expand=True)
        bar = ttk.Frame(top, padding=(8, 6))
        bar.pack(side="bottom", fill="x", before=self.win.label)
        ttk.Label(bar, text="Keys:").pack(side="left", padx=(0, 6))
        for text, ch, scan, ext, shift in KEYBAR:
            ttk.Button(bar, text=text, takefocus=0, style="Flat.Toolbutton",
                       command=lambda k=(ch, scan, ext, shift): self.key(*k)).pack(side="left", padx=1)
        self.status = ttk.Label(bar, foreground="#808080")
        self.status.pack(side="right")
        ttk.Button(bar, text="Repaint", takefocus=0, command=lambda: self.app.worker.submit(
            lambda fs: fs.repaint())).pack(side="right", padx=(0, 10))
        # the PC look (dosscreen.vga.LOOKS), remembered for the next window
        self.look = tk.StringVar(value=LOOKS[look])
        pick = ttk.Combobox(bar, textvariable=self.look, values=list(LOOKS.values()), state="readonly",
                            width=max(len(x) for x in LOOKS.values()), takefocus=0)
        pick.pack(side="right", padx=(0, 10))
        pick.bind("<<ComboboxSelected>>", lambda e: self.set_look(
            next(k for k, v in LOOKS.items() if v == self.look.get())))
        ttk.Label(bar, text="Look:").pack(side="right", padx=(0, 4))
        self.win.label.bind("<Button-1>", lambda e: top.focus_set())
        top.focus_set()
        self._tick()

    def set_look(self, look):
        self.win.set_look(look)
        self.app.config.set("screen_look", look)
        self.win.root.focus_set()

    def key(self, ch, scan, ext, shift):
        self.fs.send_key(ch, scan, True, ext, shift)
        self.fs.send_key(ch, scan, False, ext, shift)
        self.win.root.focus_set()

    def _tick(self):
        if self.win.closed:
            return
        s = self.fs.screen
        self.status.configure(text="%s · mode %02Xh · %dx%d" % (self.app.fs.peer if self.app.fs else "closed",
                                                                 s.mode, s.cols, s.rows))
        self.win.root.after(500, self._tick)

    def close(self):
        if self.app.windows.get("screen") is self:
            del self.app.windows["screen"]
        try:
            self.win.root.destroy()
        except tk.TclError:
            pass


def md5_compare(app):
    """Remote files (the selection, or all files of the remote folder) against the files of the same name in
    the local folder: by the server's MD5 (Total Commander 11.x servers; 6.58 never answers)."""
    pane, here = app.right, app.left
    if not app.files_on() or "md5" not in app.fs.caps:
        raise ValueError("MD5 comparison is there with a Total Commander server")
    sel = [(p, i) for p, i in pane.selected() if not i.is_dir] or \
        [(pane.fs.join(pane.path, i.name), i) for i in pane.items.values() if not i.is_dir]
    if not sel:
        raise ValueError("no files to compare in %s" % pane.path)
    local_dir = here.path

    def op(fs):
        out, dead = [], None
        for path, item in sel:
            lp = os.path.join(local_dir, fs.local_name(item.name))
            mine = None
            if os.path.isfile(lp):
                h = hashlib.md5()
                with open(lp, "rb") as f:
                    for block in iter(lambda: f.read(1 << 16), b""):
                        h.update(block)
                mine = h.hexdigest().upper()
            theirs = err = None
            if dead:
                err = dead
            else:
                try:
                    theirs = fs.md5(path)
                except Exception as e:  # noqa: BLE001
                    err = tasks.describe(e)
                    if tasks.link_lost(e) or "timed out" in err or "no reply" in err.lower():
                        dead = "not asked (the server did not answer MD5: TC 11.x servers only)"
                        err = "no answer: the server has no MD5 (TC 11.x only)"
            out.append((item.name, item.size, os.path.getsize(lp) if mine else None, mine, theirs, err))
        return out

    def done(rows):
        f = Form(app.root, "Compare by MD5", ok="Close", cancel=None,
                 intro="%s  ⇄  %s" % (pane.path, local_dir))
        t = Table(f.body, [("name", "Name", 200, "w"), ("there", "There", 90, "e"), ("here", "Here", 90, "e"),
                           ("result", "Result", 340, "w")], height=min(14, max(4, len(rows))))
        t.grid(row=0, column=0, columnspan=2, sticky="nsew")
        t.tree.tag_configure("diff", foreground=ERROR_FG)
        out = []
        for n, (name, size, lsize, mine, theirs, err) in enumerate(rows):
            res = err or ("not here" if mine is None else "same" if mine == theirs else "different")
            out.append(("r%d" % n, (name, "{:,}".format(size), "{:,}".format(lsize) if lsize is not None else "",
                                    res), (name, size, lsize or 0, res)))
        t.fill(out)
        for n, r in enumerate(rows):
            if r[3] and r[4] and r[3] != r[4]:
                t.tree.item("r%d" % n, tags=("diff",))
        same = sum(1 for r in rows if r[3] and r[3] == r[4])
        app.message("MD5: %d of %d the same" % (same, len(rows)))
        f.run()
    app.message("comparing %d file(s) by MD5…" % len(sel))
    app.worker.submit(op, done, lambda e: app.message("MD5: %s" % tasks.describe(e), error=True), "md5")
