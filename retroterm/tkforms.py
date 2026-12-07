# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""Small Tk helpers for retroterm's GUI: the Sun Valley ttk theme (retroterm/theme: sv-ttk 2.6.0 by
rdbende, MIT licence in retroterm/theme/LICENSE, loaded from its Tcl files) in light or dark, the
desktop's dark mode where it can be read, a modal form (fields in a grid; OK / Cancel bottom right in
the platform's order; Enter = OK, Escape = Cancel), status lights, sortable tables and a scrolled text.
"""
import math
import os
import subprocess
import sys
import tkinter as tk
from tkinter import filedialog, font, ttk

THEME = os.path.join(os.path.dirname(os.path.abspath(__file__)), "theme", "sv.tcl")
ERROR_FG = "#c42b1c"


def os_dark():
    """True when the desktop prefers dark windows (Windows, macOS, GNOME / GTK), False when it prefers
    light ones, None when that cannot be read."""
    try:
        if sys.platform == "win32":
            import winreg
            k = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                               r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize")
            return winreg.QueryValueEx(k, "AppsUseLightTheme")[0] == 0
        if sys.platform == "darwin":
            r = subprocess.run(["defaults", "read", "-g", "AppleInterfaceStyle"], capture_output=True, text=True,
                               timeout=2)
            return "dark" in r.stdout.lower()
        if os.environ.get("GTK_THEME"):
            return "dark" in os.environ["GTK_THEME"].lower()
        for key in ("color-scheme", "gtk-theme"):
            r = subprocess.run(["gsettings", "get", "org.gnome.desktop.interface", key], capture_output=True,
                               text=True, timeout=2)
            if r.returncode == 0 and r.stdout.strip() not in ("", "'default'"):
                return "dark" in r.stdout.lower()
    except (OSError, ValueError, ImportError, subprocess.SubprocessError):
        pass
    return None


def set_theme(root, dark):
    """Sun Valley light or dark on this Tk (the theme's Tcl files sourced once)."""
    if not getattr(root, "_sv_loaded", False):
        root.tk.call("source", THEME)
        root._sv_loaded = True
        # Flat.Toolbutton: a toolbar button that stays flat when disabled (the theme's Toolbutton gets a frame)
        for theme, ns in (("sun-valley-light", "sv_light"), ("sun-valley-dark", "sv_dark")):
            i = "$ttk::theme::%s::I" % ns
            root.tk.eval("ttk::style theme settings %s {ttk::style element create Flat.button image [list %s(empty) "
                         "pressed %s(button-pressed) active %s(button-hover)] -border 4 -sticky nsew; "
                         "ttk::style layout Flat.Toolbutton {Flat.button -children {Toolbutton.padding -children "
                         "{Toolbutton.label -side left -expand 1}}}}" % (theme, i, i, i))
        if root.tk.call("tk", "windowingsystem") == "x11":
            # the theme asks for Segoe UI Variable: on X11 the desktop's own sans-serif instead
            family = font.nametofont("TkDefaultFont").actual("family")
            for name in ("SunValleyCaptionFont", "SunValleyBodyFont", "SunValleyBodyStrongFont",
                         "SunValleyBodyLargeFont", "SunValleySubtitleFont", "SunValleyTitleFont"):
                font.nametofont(name).configure(family=family)
            font.nametofont("SunValleyBodyFont").configure(size=-13)
    ttk.Style(root).theme_use("sun-valley-dark" if dark else "sun-valley-light")


def is_dark(root):
    return ttk.Style(root).theme_use() == "sun-valley-dark"


def style_menu(menu):
    """A menu made after the theme was set gets its colours (the theme styles menus on a theme change)."""
    try:
        menu.tk.call("config_menus", menu)
    except tk.TclError:
        pass


# ---- status lights
LIGHT_COLOURS = {"on": "#2fbf4f", "act": "#f2a900", "err": "#e0393e", "off": "#6b6f6b", "na": None,
                 "set-on": "#2fbf4f", "set-off": "#6b6f6b"}    # set-*: a ring, as set (not read back)


def _mix(c, k):
    r, g, b = (int(c[i:i + 2], 16) for i in (1, 3, 5))
    f = (lambda v: v + (255 - v) * k) if k > 0 else (lambda v: v * (1 + k))
    return "#%02x%02x%02x" % tuple(max(0, min(255, int(f(v)))) for v in (r, g, b))


def light_image(root, state, size=12):
    """A round light: a filled disc with a rim and a highlight, (set-on, set-off) a thick ring in its
    colour, or (na) only a thin grey ring."""
    img = tk.PhotoImage(master=root, width=size, height=size)
    colour = LIGHT_COLOURS[state]
    c, r = (size - 1) / 2, size / 2
    for y in range(size):
        for x in range(size):
            d = math.hypot(x - c, y - c)
            if d > r - 0.3:
                continue
            if colour is None:
                if d > r - 1.6:
                    img.put("#8a8a8a", (x, y))
                continue
            if state.startswith("set-"):
                if d > r - 2.8:
                    img.put(colour, (x, y))
                continue
            if d > r - 1.4:
                img.put(_mix(colour, -0.35), (x, y))
            elif math.hypot(x - c + size / 6, y - c + size / 6) < size / 6:
                img.put(_mix(colour, 0.55), (x, y))
            else:
                img.put(colour, (x, y))
    return img


class Light(ttk.Label):
    """A status light with its name; set(state): on, act, err, off, set-on / set-off (as set, not read
    back) or na (no such line); a tooltip (tip, set_tip)."""
    images = {}

    def __init__(self, parent, text, command=None, tip=None):
        super().__init__(parent, text=text, compound="left", padding=(3, 0), takefocus=0)
        root = self.winfo_toplevel()
        if not Light.images or Light.images.get("_root") is not root:
            Light.images = {s: light_image(root, s) for s in LIGHT_COLOURS}
            Light.images["_root"] = root
        self.state_ = None
        self.set("na")
        self.tip = Tooltip(self, tip or "")
        if command:
            self.bind("<Button-1>", lambda e: command())
            self.configure(cursor="hand2")

    def set(self, state):
        if state != self.state_:
            self.state_ = state
            self.configure(image=Light.images[state])

    def set_tip(self, text):
        self.tip.text = text


class Tooltip:
    """A small text above a widget while the pointer rests on it (after half a second)."""

    def __init__(self, widget, text=""):
        self.widget, self.text, self.win, self.after = widget, text, None, None
        widget.bind("<Enter>", self._enter, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")

    def _enter(self, e=None):
        self._hide()
        self.after = self.widget.after(500, self._show)

    def _show(self):
        self.after = None
        if not self.text:
            return
        w = self.widget
        self.win = tk.Toplevel(w)
        self.win.wm_overrideredirect(True)
        ttk.Label(self.win, text=self.text, padding=(6, 3), relief="solid", borderwidth=1).pack()
        self.win.update_idletasks()
        x = min(w.winfo_rootx(), w.winfo_screenwidth() - self.win.winfo_reqwidth() - 4)
        y = w.winfo_rooty() - self.win.winfo_reqheight() - 4        # above: the lights are at the bottom
        self.win.wm_geometry("+%d+%d" % (max(0, x), max(0, y)))

    def _hide(self, e=None):
        if self.after is not None:
            self.widget.after_cancel(self.after)
            self.after = None
        if self.win is not None:
            self.win.destroy()
            self.win = None


# ---- forms
def platform_buttons(parent, buttons):
    """buttons: [(text, command, affirmative)], packed to the right: the affirmative one rightmost on X11
    and macOS (GNOME, Apple), leftmost on Windows. -> {text: button}."""
    out = {}
    order = list(buttons) if parent.tk.call("tk", "windowingsystem") == "win32" else list(reversed(buttons))
    for text, command, aff in reversed(order):
        b = ttk.Button(parent, text=text, command=command, style="Accent.TButton" if aff else "TButton",
                       width=max(9, len(text) + 2))
        b.pack(side="right", padx=(8, 0))
        out[text] = b
    return out


def centre(win, over):
    win.update_idletasks()
    p = over.winfo_toplevel()
    x = p.winfo_rootx() + (p.winfo_width() - win.winfo_reqwidth()) // 2
    y = p.winfo_rooty() + max(0, (p.winfo_height() - win.winfo_reqheight()) // 3)
    win.geometry("+%d+%d" % (max(0, x), max(0, y)))


class Form(tk.Toplevel):
    """A modal dialog of labelled fields. add() a field, run() -> {name: value} or None (cancelled).
    check(values) -> an error text keeps it open with the text shown; watch(fn) calls fn(form) on
    every change (to show, hide or enable fields)."""

    def __init__(self, parent, title, ok="OK", cancel="Cancel", intro=None):
        super().__init__(parent)
        self.withdraw()
        self.title(title)
        self.transient(parent.winfo_toplevel())
        self.parent = parent
        outer = ttk.Frame(self, padding=(16, 14, 16, 14))
        outer.pack(fill="both", expand=True)
        if intro:
            ttk.Label(outer, text=intro, wraplength=460, justify="left").pack(fill="x", pady=(0, 10))
        self.body = ttk.Frame(outer)
        self.body.pack(fill="both", expand=True)
        self.body.columnconfigure(1, weight=1)
        self.msg = ttk.Label(outer, foreground=ERROR_FG, wraplength=460, justify="left")
        self.msg.pack(fill="x", pady=(8, 0))
        bar = ttk.Frame(outer)
        bar.pack(fill="x", pady=(10, 0))
        self.bar = bar
        buttons = [(ok, self._ok, True)] + ([(cancel, self._cancel, False)] if cancel else [])
        self.buttons = platform_buttons(bar, buttons)
        self.ok_button = self.buttons[ok]
        self.bind("<Return>", self._ok)
        self.bind("<KP_Enter>", self._ok)
        self.bind("<Escape>", lambda e: self._cancel())
        self.protocol("WM_DELETE_WINDOW", self._cancel)
        self.vars, self.widgets, self.labels, self.getters = {}, {}, {}, {}
        self.row = 0
        self.check = None
        self.watchers = []
        self.result = None

    def add(self, name, label, kind="entry", value="", values=(), width=30, **kw):
        """kind: entry, password, combo (a list), edit (a list or typed), spin, check, radio
        (values: [(value, text)]), folder (with Browse...), or a widget made by kw["make"](parent, var)."""
        var = tk.BooleanVar(value=bool(value)) if kind == "check" else tk.StringVar(value=str(value))
        p = self.body
        if kind in ("entry", "password"):
            w = ttk.Entry(p, textvariable=var, width=width, show="*" if kind == "password" else "")
        elif kind in ("combo", "edit"):
            w = ttk.Combobox(p, textvariable=var, values=list(values), width=width - 2,
                             state="readonly" if kind == "combo" else "normal", height=16)
        elif kind == "spin":
            w = ttk.Spinbox(p, textvariable=var, from_=kw.get("lo", 0), to=kw.get("hi", 100), width=8,
                            increment=kw.get("step", 1))
        elif kind == "check":
            w = ttk.Checkbutton(p, text=label, variable=var)
            label = ""
        elif kind == "radio":
            w = ttk.Frame(p)
            for v, text in values:
                ttk.Radiobutton(w, text=text, value=v, variable=var).pack(anchor="w", side=kw.get("side", "top"),
                                                                         padx=(0, 12))
        elif kind == "folder":
            w = ttk.Frame(p)
            ttk.Entry(w, textvariable=var, width=width).pack(side="left", fill="x", expand=True)
            ttk.Button(w, text="Browse…", command=lambda: self._browse(var)).pack(side="left", padx=(6, 0))
        else:
            w = kw["make"](p, var)
        lab = ttk.Label(p, text=label + ":" if label else "")
        lab.grid(row=self.row, column=0, sticky="nw" if kind in ("radio", "widget") else "w", padx=(0, 12), pady=4)
        w.grid(row=self.row, column=1, sticky=kw.get("sticky", "ew"), pady=4)
        if kw.get("grow"):
            self.body.rowconfigure(self.row, weight=1)
        self.row += 1
        self.vars[name], self.widgets[name], self.labels[name] = var, w, lab
        var.trace_add("write", lambda *a: self._changed())
        return w

    def _browse(self, var):
        d = filedialog.askdirectory(parent=self, initialdir=var.get() or ".", mustexist=False)
        if d:
            var.set(d)

    def show(self, name, visible=True):
        for w in (self.labels[name], self.widgets[name]):
            w.grid() if visible else w.grid_remove()

    def enable(self, name, on=True):
        w = self.widgets[name]
        for x in [w] + list(w.winfo_children()):
            try:
                x.state(["!disabled"] if on else ["disabled"])       # a readonly flag stays as it was
            except (AttributeError, tk.TclError):
                pass
        self.labels[name].state(["!disabled"] if on else ["disabled"])

    def watch(self, fn):
        self.watchers.append(fn)

    def _changed(self):
        for fn in self.watchers:
            fn(self)

    def get(self, name):
        return self.vars[name].get()

    def values(self):
        out = {n: v.get() for n, v in self.vars.items()}
        out.update({n: g() for n, g in self.getters.items()})
        return out

    def error(self, text):
        self.msg.configure(text=text or "")

    def _ok(self, _e=None):
        if _e is not None and isinstance(_e.widget, (tk.Listbox, tk.Text)):
            return None
        if str(self.ok_button.cget("state")) == "disabled":
            return "break"
        vals = self.values()
        err = self.check(vals) if self.check else None
        if err:
            self.error(err)
            return "break"
        self.result = vals
        self.destroy()
        return "break"

    def _cancel(self):
        self.result = None
        self.destroy()

    def run(self, focus=None):
        self._changed()
        centre(self, self.parent)
        self.deiconify()
        self.lift()
        try:
            self.grab_set()
        except tk.TclError:
            pass
        w = self.widgets.get(focus) if focus else next(iter(self.widgets.values()), None)
        if w is not None:
            target = w if not w.winfo_children() else w.winfo_children()[0]
            target.focus_set()
        else:
            self.ok_button.focus_set()
        self.parent.wait_window(self)
        return self.result


# ---- tables and text
class Table(ttk.Frame):
    """A Treeview with headings that sort on a click (numbers as numbers) and a vertical scrollbar.
    columns: [(key, heading, width, anchor)]; fill([(iid, shown values, sort values)])."""

    def __init__(self, parent, columns, height=10, selectmode="browse"):
        super().__init__(parent)
        self.keys = [c[0] for c in columns]
        self.tree = ttk.Treeview(self, columns=self.keys, show="headings", height=height, selectmode=selectmode)
        sb = ttk.Scrollbar(self, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.heads = {}
        for key, head, width, anchor in columns:
            head = " %s " % head            # a gap to the next column's heading
            self.heads[key] = head
            self.tree.heading(key, text=head, anchor=anchor, command=lambda k=key: self.sort(k))
            self.tree.column(key, width=width, anchor=anchor, stretch=anchor == "w")
        sb.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)
        self.raw, self.order = {}, None

    def fill(self, rows, keep=None):
        t = self.tree
        t.delete(*t.get_children())
        self.raw = {}
        for iid, shown, raw in rows:
            t.insert("", "end", iid=iid, values=shown)
            self.raw[iid] = raw
        if self.order:
            key, rev = self.order
            self.order = (key, not rev)
            self.sort(key)
        if keep is not None and t.exists(keep):
            self.select(keep)

    def sort_key(self, iid, i):
        v = self.raw[iid][i]
        return (0, v, "") if isinstance(v, (int, float)) else (1, 0, str(v or "").lower())

    def sort(self, key):
        i = self.keys.index(key)
        rev = not self.order[1] if self.order and self.order[0] == key else False
        self.order = (key, rev)
        for n, iid in enumerate(sorted(self.raw, key=lambda iid: self.sort_key(iid, i), reverse=rev)):
            self.tree.move(iid, "", n)
        for kk, head in self.heads.items():
            self.tree.heading(kk, text=head + (("▼ " if rev else "▲ ") if kk == key else ""))

    def selected(self):
        sel = self.tree.selection()
        return sel[0] if sel else None

    def select(self, iid):
        self.tree.selection_set(iid)
        self.tree.focus(iid)
        self.tree.see(iid)


def text_box(parent, height=10, width=80):
    """A read-only scrolled Text in the fixed font; set_text(box, text) fills it."""
    f = ttk.Frame(parent)
    t = tk.Text(f, height=height, width=width, font="TkFixedFont", wrap="word", relief="flat", borderwidth=6,
                takefocus=0)
    sb = ttk.Scrollbar(f, orient="vertical", command=t.yview)
    t.configure(yscrollcommand=sb.set, state="disabled")
    sb.pack(side="right", fill="y")
    t.pack(side="left", fill="both", expand=True)
    t.frame = f
    return t


def set_text(t, text):
    if t.get("1.0", "end-1c") == text:
        return
    top = t.yview()[0]
    t.configure(state="normal")
    t.delete("1.0", "end")
    t.insert("1.0", text)
    t.configure(state="disabled")
    t.yview_moveto(top)
