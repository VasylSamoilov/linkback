# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""A remote DOS screen in a Tk window, VGA-exact (dosscreen/vga.py): integer factors per axis for a 4:3
picture (Ctrl+plus / Ctrl+minus), blinking cursor and characters at the VGA rates. Only changed cells (or
graphics rectangles) are redrawn. Keys go to `on_key(char, scan, down, extended, shift_state)`."""
import time
import tkinter as tk

from .vga import BLINK_HALF_PERIOD, CURSOR_HALF_PERIOD, Raster

# Tk keysym -> (scan code, extended); character keys take their scan code from SCAN below
SPECIAL = {"Escape": (0x01, False), "BackSpace": (0x0E, False), "Tab": (0x0F, False), "Return": (0x1C, False),
           "KP_Enter": (0x1C, True), "Up": (0x48, True), "Down": (0x50, True), "Left": (0x4B, True),
           "Right": (0x4D, True), "Home": (0x47, True), "End": (0x4F, True), "Prior": (0x49, True),
           "Next": (0x51, True), "Insert": (0x52, True), "Delete": (0x53, True),
           **{f"F{i}": (0x3A + i, False) for i in range(1, 11)}, "F11": (0x57, False), "F12": (0x58, False)}
SCAN = {c: s for s, row in ((0x02, "1234567890-="), (0x10, "qwertyuiop[]"), (0x1E, "asdfghjkl;'`"),
                            (0x2B, "\\zxcvbnm,./")) for s, c in ((s + i, ch) for i, ch in enumerate(row))}
SCAN[" "] = 0x39


def _hex(c):
    return "#%02x%02x%02x" % tuple(c)


class ScreenWindow:
    def __init__(self, screen, cp, scale=2, aspect="4:3", title="DOS screen", status=None, on_key=None,
                 raster=None, on_event=None, background="black", status_bar=True, master=None, look="vga"):
        """raster: what draws the cells (default the PC Raster in `look`: vga, vga-cp or ega, see vga.LOOKS;
        dosscreen.lcd.Rasterizer for the palmtop LCD). on_event(tk event): every key press instead of on_key,
        for a program with its own key map
        (its return value is the binding's: "break" keeps Tk's own key bindings out). status_bar=False:
        no status line under the screen (the program has its own). master: open as a Toplevel of that
        program's window instead of a Tk of its own (it stops drawing when closed)."""
        self.s, self.cp = screen, cp
        self.ras = raster or Raster(screen, cp, aspect, scale, look)
        self.status = status or (lambda: "")
        self.on_key = on_key
        self.on_event = on_event
        self.closed = False
        self.root = tk.Tk() if master is None else tk.Toplevel(master)
        if master is not None:
            self.root.bind("<Destroy>", lambda e: setattr(self, "closed", True) if e.widget is self.root else None)
        self.root.title(title)
        self.root.configure(bg=background)
        self.label = tk.Label(self.root, bd=0, bg="black")
        self.label.pack()
        self.st = tk.Label(self.root, anchor="w", font=("TkFixedFont", 9)) if status_bar else None
        if self.st is not None:
            self.st.pack(fill="x")
        self.root.bind("<KeyPress>", lambda e: self._key(e, True))
        self.root.bind("<KeyRelease>", lambda e: self._key(e, False))
        self.root.bind("<Control-plus>", lambda e: self._rescale(1))
        self.root.bind("<Control-minus>", lambda e: self._rescale(-1))
        self.dirty = {"all"}
        screen.listeners.append(self._changed)
        self.geom = None
        self.root.after(20, self._tick)

    def _changed(self, what):
        self.dirty.add(what if isinstance(what, str) else what[0] if what[0] == "rect" else what)

    def set_raster(self, raster):
        """Draw with another raster from now on (a new look): the picture is redrawn whole."""
        self.ras = raster
        self.geom = None
        self.dirty.add("all")

    def set_look(self, look):
        """The PC looks (vga.LOOKS) for this screen, at the present scale and aspect."""
        self.set_raster(Raster(self.s, self.cp, self.ras.aspect, self.ras.scale, look))

    def _rescale(self, d):
        self.ras.scale = max(1, min(6, self.ras.scale + d))
        self.geom = None
        self.dirty.add("all")

    def _phases(self):
        t = time.monotonic()
        return int(t / BLINK_HALF_PERIOD) % 2 == 0, int(t / CURSOR_HALF_PERIOD) % 2 == 0

    def _image(self):
        w, h = self.ras.size()
        sx, sy = self.ras.factors()
        if self.geom != (w, h, sx, sy, self.s.mode):
            self.geom = (w, h, sx, sy, self.s.mode)
            self.img = tk.PhotoImage(width=w * sx, height=h * sy)
            self.label.configure(image=self.img)
            self.shown = {}
            self.dirty.add("all")
        return sx, sy

    def _put(self, rows, x, y, sx, sy):
        lines = []
        for row in rows:
            line = "{" + " ".join(_hex(p) for p in row for _ in range(sx)) + "}"
            lines.extend([line] * sy)
        self.img.put(" ".join(lines), to=(x * sx, y * sy))

    def _tick(self):
        if self.closed:
            return
        blink_on, cursor_on = self._phases()
        with self.s.lock:
            sx, sy = self._image()
            if self.s.graphics:
                if self.dirty:
                    self._put(self.ras.frame(), 0, 0, sx, sy)
            else:
                rows, cols, cw, ch = self.ras.text_grid()
                for r in range(rows):
                    for c in range(cols):
                        key = self.ras.cell_key(r, c, blink_on, cursor_on)
                        if self.shown.get((r, c)) != key:
                            self._put(self.ras.cell_rgb(r, c, blink_on, cursor_on), c * cw, r * ch, sx, sy)
                            self.shown[(r, c)] = key
            self.dirty.clear()
        if self.st is not None:
            self.st.configure(text=self.status())
        self.root.after(30, self._tick)

    def _key(self, e, down):
        if self.on_event:
            return self.on_event(e) if down else None
        if not self.on_key:
            return
        shift = (1 if e.state & 1 else 0) | (4 if e.state & 4 else 0) | (8 if e.state & 8 else 0)
        if e.keysym in SPECIAL:
            scan, ext = SPECIAL[e.keysym]
            ch = {"Escape": 0x1B, "BackSpace": 0x08, "Tab": 0x09, "Return": 0x0D, "KP_Enter": 0x0D}.get(e.keysym, 0)
            if ext and e.keysym not in ("KP_Enter",):
                ch = 0xE0
            self.on_key(ch, scan, down, ext, shift)
        elif e.char:
            b = self.cp.encode(e.char)[:1] or b"?"
            scan = SCAN.get(e.char.lower(), 0)
            self.on_key(b[0], scan, down, False, shift)

    def run(self):
        self.root.mainloop()
