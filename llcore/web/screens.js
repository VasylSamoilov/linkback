// SPDX-License-Identifier: GPL-2.0-or-later
// Copyright 2026 Vasyl Samoilov
// The remote screens on a canvas, drawn cell by cell from the core's stream with the real PC fonts the core
// serves (/api/font: the PC looks VGA, VGA + DOS codepage and EGA from the codepage's PC fonts, or the
// palmtop's LCD fonts), and the two pages that show them: Remote control (LapLink 6's DOS host) and Terminal
// (retroterm). The look is the session's (its `look` parameter, set by the Look selector for every page),
// else the page's last choice.
import {
  act, api, ask, bytes, clear, confirmBox, dialog, fail, fileUrl, flowLeds, flowState, FLOWS, go, h, human, laplinkTask,
  ledClass, lineStrip, live, on, page,
  pref, RELEASE_KEYS, select, state, taskLabel, terminalTask, toast, upload, duration,
} from "./app.js";
import { cellHeight, fitScale, geometry, lcdWindow, PC_LOOKS, render, unpack } from "./raster.js";

// the PC looks as the selectors name them (dosscreen.vga.LOOKS)
const PC_LOOK_LABELS = [["vga", "VGA"], ["vga-cp", "VGA + DOS codepage"], ["ega", "EGA"]];
const drawLook = look => look === "lcd" || PC_LOOKS.includes(look) ? look : "vga";

// ---- the screen model (one per task with a screen; it gets every message, shown or not)
const models = new Map();
function b64(s) { const b = atob(s); const a = new Uint8Array(b.length); for (let i = 0; i < b.length; i++) a[i] = b.charCodeAt(i); return a; }
class Model {
  constructor() { this.views = new Set(); this.cols = 80; this.rows = 25; this.chars = new Uint8Array(2000).fill(32); this.attrs = new Uint8Array(2000).fill(7); }
  apply(m) {
    if (m.full) {
      Object.assign(this, { cols: m.cols, rows: m.rows, mode: m.mode, graphics: m.graphics, w: m.w, h: m.h, blink: m.blink,
        palette: m.palette, gpal: m.gpal || null, view: m.view, scrollback: m.scrollback, cursor: m.cursor, cv: m.cv, shape: m.shape });
      this.chars = b64(m.chars); this.attrs = b64(m.attrs);
      this.ext = m.mosaic ? b64(m.mosaic) : null; this.dh = m.dh ? b64(m.dh) : null;
      this.px = m.px ? b64(m.px) : null;
    }
    if (m.rows && Array.isArray(m.rows)) {
      for (const [r, c, a, e, d] of m.rows) {
        this.chars.set(b64(c), r * this.cols); this.attrs.set(b64(a), r * this.cols);
        if (e && this.ext) { this.ext.set(b64(e), r * this.cols); this.dh.set(b64(d), r * this.cols); }
      }
    }
    if (m.band && this.px) this.px.set(b64(m.band[2]), m.band[0] * this.w);
    for (const k of ["cursor", "cv", "shape", "scrollback"]) if (k in m) this[k] = m[k];
    for (const v of this.views) v.dirty(m.full);
  }
}
function model(id) { if (!models.has(id)) models.set(id, new Model()); return models.get(id); }
on("snapshot", () => { for (const [id, st] of state.screens) model(id).apply(Object.assign({ full: true }, st)); });
on("screen", m => model(m.task).apply(m));

// ---- fonts
const fonts = new Map();
async function font(look, cp, hgt, mode) {
  const key = [look, cp, hgt, mode].join("|");
  if (fonts.has(key)) return fonts.get(key);
  const p = api("GET", `/api/font?look=${look}&cp=${encodeURIComponent(cp)}&h=${hgt}&mode=${mode}`).then(unpack);
  fonts.set(key, p);
  return p;
}

// ---- the key that releases a captured keyboard (Settings, RELEASE_KEYS); Esc stays the remote's
const releasePref = () => pref("keys.release") || "ctrl+shift+f12";
function releaseKey(e) {
  const k = releasePref();
  if (k === "none") return false;
  const parts = k.split("+"), key = parts.pop();
  return e.key.toLowerCase() === key && e.ctrlKey === parts.includes("ctrl") && e.shiftKey === parts.includes("shift")
    && e.altKey === parts.includes("alt") && !e.metaKey;
}
function releaseLabel() { const k = releasePref(); return k === "none" ? "" : (RELEASE_KEYS.find(x => x[0] === k) || [k, k])[1]; }
// the shown page's screen takes the keys again (a page opened, a session chosen, a dialog, menu or editor closed),
// unless a dialog is open or a field of the page has the focus
function focusScreen() {
  const v = state.page === "terminal" ? T.view : state.page === "remote" ? RC.view : null;
  setTimeout(() => {
    if (!v || !v.model || !v.c.offsetParent || document.querySelector("dialog[open]")) return;
    const a = document.activeElement;
    if (a && a !== document.body && a !== v.c && a.matches("input:not([type=checkbox]), textarea, form.lineedit *")) return;
    v.capture();
  }, 0);
}

// ---- the canvas view: the picture at scale 1 (raster.js, as dosscreen draws it), shown at integer factors per
// axis (no smoothing): the LCD with square pixels, the VGA look 4:3 as vga.py makes it
export class ScreenView {
  constructor(canvas, onkey) {
    this.c = canvas; this.ctx = canvas.getContext("2d");
    this.model = null; this.look = "vga"; this.lcdMode = "80x25"; this.cp = "cp437";
    this.phase = 0; this.pending = false; this.origin = [0, 0]; this.shown = "";
    this.blinker = setInterval(() => { this.phase++; if (this.model && (this.model.cv || this.hasBlink)) this.dirty(); }, 1000 * 8 / 70);
    this.ro = window.ResizeObserver ? new ResizeObserver(() => this.fit()) : null;
    for (const ev of ["resize", "orientationchange"]) window.addEventListener(ev, () => this.fit());
    canvas.tabIndex = 0;
    if (onkey) {
      canvas.addEventListener("keydown", e => {
        if (releaseKey(e)) { e.preventDefault(); this.release(); return; }
        onkey(e);
      });
      canvas.addEventListener("paste", e => { e.preventDefault(); onkey({ paste: e.clipboardData.getData("text") }); });
    }
    canvas.addEventListener("mousedown", () => canvas.focus());
    // the keyboard captured or not, said on the box (a badge with Release, or "Click here to type") and in
    // the status line; a click anywhere in the box captures it
    this.target = () => "";
    this.box = h("div", { class: "screen-wrap", onclick: () => this.capture() }, canvas);
    this.badgeText = h("span", {});
    this.badge = h("div", { class: "keycap", role: "status", hidden: true }, h("span", { "aria-hidden": "true" }, "⌨"), this.badgeText,
      h("button", { type: "button", class: "small", onclick: e => { e.stopPropagation(); this.release(); } }, "Release"));
    this.banner = h("button", { type: "button", class: "keyhint", tabindex: -1, onclick: () => this.capture() }, "Click here to type");
    this.frame = h("div", { class: "screen-frame" }, this.box, this.badge, this.banner);
    this.keyState = h("span", { class: "statusline keystate" });
    canvas.addEventListener("focus", () => this.mark(true));
    canvas.addEventListener("blur", () => this.mark(false));        // activeElement may still be the canvas here
    // a press on something that takes no focus leaves the canvas without a blur in Firefox: look again after it
    document.addEventListener("pointerdown", () => setTimeout(() => this.mark(), 0), true);
    this.mark();
  }
  capture() { this.c.focus({ preventScroll: true }); this.mark(); }
  release() { this.c.blur(); this.mark(); }
  mark(on = document.activeElement === this.c) {
    const to = this.target() || "the line", rk = releaseLabel();
    this.box.classList.toggle("captured", on);
    this.badge.hidden = !on; this.banner.hidden = on || !this.model;
    this.badgeText.textContent = `Keyboard captured — keys go to ${to}` + (rk ? ` · ${rk} or a click outside releases` : " · a click outside releases");
    this.keyState.textContent = on ? `keys → ${to}` : this.model ? "click the screen to type" : "";
    this.keyState.classList.toggle("on", on);
  }
  bind(m) {
    if (this.model) this.model.views.delete(this);
    this.model = m;
    if (m) m.views.add(this);
    this.dirty(true);
    this.mark();
  }
  set(look, cp, lcdMode) {
    if (look !== this.look || (lcdMode || "80x25") !== this.lcdMode) this.origin = [0, 0];    // a new LCD window, as dosscreen's
    this.look = look; this.cp = cp; this.lcdMode = lcdMode || "80x25"; this.dirty(true);
  }
  dirty() {
    if (this.pending) return;
    this.pending = true;
    requestAnimationFrame(() => { this.pending = false; this.draw().catch(e => console.error(e)); });
  }
  async draw() {
    const m = this.model;
    if (!m) return;
    const look = drawLook(this.look);
    const f = m.graphics && m.px ? null : await font(look, this.cp, cellHeight(look === "lcd" ? "vga" : look, m.mode, m.rows), this.lcdMode);
    if (m !== this.model) return;
    const g = geometry(look, m, f);
    if (this.c.width !== g.w || this.c.height !== g.h) {
      this.c.width = g.w; this.c.height = g.h;
      this.img = this.ctx.createImageData(g.w, g.h); this.u32 = new Uint32Array(this.img.data.buffer);
    }
    this.fit();
    if (look === "lcd" && f) this.origin = lcdWindow(this.origin, m, f.cols, f.rows); else this.origin = [0, 0];
    const r = render(this.u32, look, m, f, { blinkOn: (this.phase >> 1) % 2 === 0, cursorOn: this.phase % 2 === 0, origin: this.origin });
    this.hasBlink = r.blinks;
    this.ctx.putImageData(this.img, 0, 0);
  }
  // the display size (raster.fitScale, in device pixels): whole factors, never below 1x1. Its width is the
  // box's inner width; its height #main's visible height less the box's and the page's padding, so the whole
  // screen is seen at once (the page may scroll up and down to it, never sideways). When even 1x1 does not
  // fit (a phone), the box (held to that height) scrolls. Neither depends on the canvas, so a fit never feeds
  // itself. Refit on the box's resize, the window's and the look's.
  fit() {
    const W = this.c.width, H = this.c.height;
    if (!W || !H) return;
    const box = this.c.parentElement, dpr = window.devicePixelRatio || 1;
    if (!box || !box.clientWidth) return;                   // a hidden page: fitted when shown
    if (this.ro && this.observed !== box) { this.ro.observe(box); this.observed = box; }
    const cs = getComputedStyle(box);
    const availW = box.clientWidth - parseFloat(cs.paddingLeft) - parseFloat(cs.paddingRight);
    const padY = parseFloat(cs.paddingTop) + parseFloat(cs.paddingBottom);
    const main = box.closest("#main") || document.documentElement;
    const cols = getComputedStyle(box.closest(".cols") || box);
    const boxH = main.clientHeight - (parseFloat(cols.paddingTop) || 0) - (parseFloat(cols.paddingBottom) || 0);
    const availH = boxH - padY;
    box.style.maxHeight = Math.max(0, Math.floor(boxH)) + "px";
    const gfx = !!(this.model && this.model.graphics && this.model.px);
    const look = drawLook(this.look);
    const [sx, sy] = fitScale(look, W, H, availW * dpr, availH * dpr, gfx);
    const cw = Math.round(W * sx) / dpr, ch = Math.round(H * sy) / dpr;
    const key = `${look}:${W}x${H}*${sx}x${sy}@${dpr}=${cw}x${ch}`;
    if (key === this.shown) return;
    this.shown = key;
    this.factors = [sx, sy];
    this.c.style.width = cw + "px"; this.c.style.height = ch + "px";
  }
}

// ---- keys: browser key -> what the core takes
const NAMES = { ArrowUp: "up", ArrowDown: "down", ArrowLeft: "left", ArrowRight: "right", Home: "home", End: "end",
  PageUp: "pgup", PageDown: "pgdn", Insert: "ins", Delete: "del", Enter: "enter", Tab: "tab", Escape: "esc" };
function keyFor(e, ll6) {
  if (e.paste !== undefined) return { text: e.paste };
  if (["Shift", "Control", "Alt", "Meta", "CapsLock", "NumLock"].includes(e.key)) return null;
  if (e.ctrlKey && e.shiftKey && e.key.toLowerCase() === "v") return null;            // the browser's paste
  let name = NAMES[e.key] || (/^F\d{1,2}$/.test(e.key) ? e.key.toLowerCase() : null);
  if (e.key === "Backspace") name = ll6 ? "backspace" : "bs";
  if (e.key === "Tab" && e.shiftKey && !ll6) name = "backtab";
  if (name) {
    if (e.altKey) name = "alt-" + name; else if (e.ctrlKey && ll6) name = "ctrl-" + name; else if (e.shiftKey && ll6 && name.startsWith("f")) name = "shift-" + name;
    return { keys: [name] };
  }
  if (e.key.length !== 1) return null;
  if (e.altKey) return { keys: ["alt-" + e.key.toLowerCase()] };
  if (e.ctrlKey) {
    if (ll6) return { keys: ["ctrl-" + e.key.toLowerCase()] };
    const k = e.key.toLowerCase().charCodeAt(0);
    if (k >= 97 && k <= 122) return { text: String.fromCharCode(k - 96) };
    if (e.key === "[") return { text: "\x1b" };
    return null;
  }
  return { text: e.key };
}
let sending = Promise.resolve();
function sendKeys(task, k) { sending = sending.then(() => act(task, "keys", Object.assign(ll6Literal(task, k)))).catch(fail); }
function ll6Literal(task, k) { const t = state.tasks.get(task); return t && t.kind === "laplink" && k.text ? Object.assign({}, k, { literal: true }) : k; }
function keyHandler(getTask, ll6) {
  return e => {
    const t = getTask();
    if (!t || !live(t)) return;
    const k = keyFor(e, ll6);
    if (!k) return;
    if (e.preventDefault) e.preventDefault();
    sendKeys(t.id, k);
  };
}
function keyBar(getTask, keys) {
  return h("div", { class: "keybar", "aria-label": "Keys the browser keeps" }, keys.map(([text, k]) => h("button", { type: "button", tabindex: -1,
    onclick: () => { const t = getTask(); if (t) sendKeys(t.id, typeof k === "string" ? { keys: [k] } : k); focusScreen(); } }, text)));
}
const FKEYS = Array.from({ length: 12 }, (_, i) => ["F" + (i + 1), "f" + (i + 1)]);

// ---- Remote control (LapLink 6's DOS host)
const RC = {};
function rcTask() { return laplinkTask(t => t.params && t.params.kind === "ll6"); }
page("remote", {
  show(el) {
    if (!RC.el) {
      RC.el = el;
      RC.canvas = h("canvas", { class: "screen", "aria-label": "The remote PC's screen: click it, then type" });
      RC.view = new ScreenView(RC.canvas, keyHandler(rcTask, true));
      RC.status = h("div", { class: "statusline" });
      RC.empty = h("div", { class: "empty" });
      RC.look = select(PC_LOOK_LABELS, pref("remote.look") || "vga", { "aria-label": "Look", onchange: e => {
        pref("remote.look", e.target.value);
        const t = rcTask();
        if (t) act(t.id, "look", { look: e.target.value }).catch(fail);
        renderRemote();
      } });
      RC.view.target = () => { const t = rcTask(); return t ? t.peer || taskLabel(t) : ""; };
      RC.look.addEventListener("change", focusScreen);
      RC.body = h("div", { class: "cols" }, h("div", { class: "main" },
        h("div", { class: "row muted" }, "Look", RC.look),
        RC.view.frame,
        keyBar(rcTask, [["Ctrl+Alt+Del", "ctrl-alt-del"], ["Ctrl+Break", "ctrl-break"], ["Ctrl+Esc", "ctrl-esc"], ["Alt+Tab", "alt-tab"],
          ["Alt", "alt"], ["Esc", "esc"], ...FKEYS, ["PrtSc", "prtsc"]]),
        h("div", { class: "row" }, RC.status, h("div", { class: "grow" }), RC.view.keyState,
          h("button", { type: "button", class: "small", onclick: () => { const t = rcTask(); if (t) act(t.id, "repaint").catch(fail); focusScreen(); } }, "Repaint"))));
      clear(el, RC.empty, RC.body);
    }
    renderRemote();
    focusScreen();
  },
});
function renderRemote() {
  if (!RC.el) return;
  const t = rcTask();
  const ok = t && ["connected", "busy"].includes(t.state);
  RC.empty.hidden = !!ok;
  RC.body.hidden = !ok;
  if (!ok) {
    clear(RC.empty, h("p", {}, t ? (t.text || t.state) : "No LapLink 6 DOS host connected."),
      h("button", { type: "button", class: "primary", onclick: () => { pref("connect.kind", "ll6"); go("connect"); } }, "Connect…"));
    RC.view.bind(null);
    return;
  }
  const m = model(t.id);
  if (RC.view.model !== m) RC.view.bind(m);
  if (PC_LOOKS.includes(t.params.look)) RC.look.value = t.params.look;       // the session's, else the last pick
  RC.view.set(RC.look.value || "vga", t.params.codepage);
  RC.view.mark();
  clear(RC.status, `${t.peer || taskLabel(t)} · mode ${(m.mode ?? 3).toString(16).toUpperCase().padStart(2, "0")}h · ${m.cols}×${m.rows}${m.graphics ? " graphics" : ""}`,
    lineStrip(t));
}
on("task", () => { if (state.page === "remote") renderRemote(); });
on("current", () => { if (state.page === "remote") { renderRemote(); focusScreen(); } });
on("snapshot", () => { if (state.page === "remote") renderRemote(); });

// ---- Terminal (retroterm)
const T = { results: [], progress: null, pending: new Map() };      // pending: task id -> line settings for the next Connect
const LEDS = [["tx", "TX"], ["rx", "RX"], ["rts", "RTS"], ["cts", "CTS"], ["dtr", "DTR"], ["dsr", "DSR"], ["cd", "DCD"], ["ri", "RI"]];
// the lights' tooltips: as retroterm.flow.LIGHT_TIPS (the window's status bar says the same)
const LED_TIPS = { tx: "TX: data sent", rx: "RX: data received",
  rts: "RTS (request to send): ours, click to toggle", dtr: "DTR (data terminal ready): ours, click to toggle",
  cts: "CTS (clear to send): set by the other end", dsr: "DSR (data set ready): set by the other end",
  cd: "DCD (carrier detect): set by the other end", ri: "RI (ring indicator): set by the other end",
  hold: "HOLD: red while our output is held by the hardware flow control (CTS / DSR low)",
  xoff: "XOFF: red while XON/XOFF holds our output (ours: click to send on without XON)" };
function ledTip(k, has, asSet, flow, serial) {
  if (k === "tx" || k === "rx") return LED_TIPS[k];
  if (!serial) return LED_TIPS[k].split(":")[0] + ": not a serial line";
  if (!has) return LED_TIPS[k] + "; the port cannot read it";
  let tip = k === "rts" && flow.startsWith("rtscts") ? "RTS (request to send): held by the RTS/CTS flow control" : LED_TIPS[k];
  if (k === "rts" || k === "dtr") tip += asSet ? "; as set, the port cannot read it back" : "; read back from the port";
  return tip;
}
function protoSelect(value) { return { key: "protocol", label: "Protocol", type: "select", options: (state.core && state.core.protocols) || ["zmodem"], value: value || "zmodem" }; }

async function uploadDialog(t) {
  const input = h("input", { type: "file", multiple: true });
  const proto = select((state.core && state.core.protocols) || ["zmodem"], pref("term.protocol") || "zmodem", { "aria-label": "Protocol" });
  const mode = select([["", "as the session (" + (t.transfer_mode || "binary") + ")"], "binary", "text"], "", { "aria-label": "Mode" });
  const note = h("div", { class: "muted" });
  const v = await dialog("Upload", h("div", { class: "form" }, h("label", {}, "Files"), input, h("label", {}, "Protocol"), proto, h("label", {}, "Mode"), mode, note),
    [{ text: "Cancel", value: null }, { text: "Send", value: true, primary: true }]);
  if (!v || !input.files.length) return;
  pref("term.protocol", proto.value);
  const names = [];
  for (const f of input.files) { const r = await upload(`/api/uploads/${t.id}/${encodeURIComponent(f.name)}`, f); names.push(r.name); }
  await act(t.id, "upload", { protocol: proto.value, files: names, text: mode.value || undefined });
}
async function downloadDialog(t) {
  // a remote Kermit server is asked for its files (GET) instead: that dialog, in place of this one
  const kermit = h("button", { type: "button", class: "small", onclick: e => {
    e.target.closest("dialog")._close(null); kermitDialog(t).catch(fail);
  } }, "Get from a Kermit server…");
  const v = await ask("Download", [protoSelect(pref("term.protocol")), { key: "name", label: "File name", value: "", hint: "XMODEM and ASCII only: the name to save as" },
    { key: "text", label: "Mode", type: "select", options: [["", "as the session"], "binary", "text", "auto"], value: "" }], "Receive",
  [`Files go to ${t.download_dir} on the core's computer; finished ones become links here.`, h("br"), kermit]);
  if (!v) return;
  pref("term.protocol", v.protocol);
  await act(t.id, "download", { protocol: v.protocol, name: v.name || undefined, text: v.text || undefined });
}
async function kermitDialog(t) {
  const v = await ask("Kermit server", [{ key: "command", label: "Command", type: "select", value: "get",
    options: [["get", "GET files (wildcards)"], ["dir", "REMOTE DIR"], ["cd", "REMOTE CD"], ["type", "REMOTE TYPE"], ["finish", "FINISH"], ["bye", "BYE"], ["serve", "be a Kermit server here"]] },
  { key: "args", label: "Files / argument", value: "" }], "Run");
  if (!v) return;
  if (v.command === "get") await act(t.id, "kermit", { command: "get", specs: v.args.split(/\s+/).filter(Boolean) });
  else await act(t.id, "kermit", { command: v.command, args: v.args });
}
async function hostDialog(t) {
  const v = await ask("Host mode", [{ key: "how", label: "Callers", type: "select", value: "direct", options: [["direct", "on this line (a cable)"], ["ring", "answer the modem on RING"], ["listen", "listen for Telnet on a port"]] },
    { key: "listen", label: "Port", value: "2323" }, { key: "directory", label: "Folder", value: t.download_dir }, { key: "password", label: "Password", type: "password", value: "" },
    { key: "emulation", label: "Menu emulation", type: "select", options: [["", "as the session"], "ansi", "vt100", "tty"], value: "" }], "Start",
  "Callers get a menu: list, download, upload, Kermit server. Esc on the terminal page ends it (Cancel).");
  if (!v) return;
  await act(t.id, "host", { directory: v.directory, password: v.password || undefined, emulation: v.emulation || undefined,
    listen: v.how === "listen" ? Number(v.listen) : undefined, answer: v.how === "ring" ? "ring" : undefined });
}
// ---- the line's settings: speed, framing, flow
const SPEEDS = ["300", "600", "1200", "2400", "4800", "9600", "19200", "38400", "57600", "115200", "230400"];
const PARITIES = [["N", "none"], ["E", "even"], ["O", "odd"], ["M", "mark"], ["S", "space"]];
// a connected serial port changes its settings at once (the core's line action); any other line on Connect
const liveLine = t => ["connected", "busy"].includes(t.state) && ["serial", "rfc2217"].includes((t.line || {}).type);
const connected = t => ["connected", "busy"].includes(t.state);
function framingOf(fr, parity) {
  // "8N1" (+ a parity word, as retroterm.connection.framing_with_parity) -> {bits, par, stop}
  const m = /^([5-8])([NEOMS])(1\.5|[12])$/i.exec(fr || "") || [null, "8", "N", "1"];
  let bits = m[1], par = m[2].toUpperCase();
  const word = PARITIES.find(x => x[1] === parity);
  if (word) {
    if (word[0] !== "N" && par === "N" && bits === "8") bits = "7";
    if (word[0] === "N" && par !== "N" && bits === "7") bits = "8";
    par = word[0];
  }
  return { bits, par, stop: m[3] };
}
function lineNow(t) {
  // the settings to show: the ones waiting for Connect, else the port's own, else the session's
  const p = t.params, ln = t.line || {};
  if (liveLine(t)) {
    const par = (PARITIES.find(x => x[1] === ln.parity) || PARITIES[0])[0];
    return { baud: String(ln.baud || p.baud), framing: `${ln.data_bits}${par}${ln.stop_bits}`, flow: ln.flow || "none" };
  }
  if (T.pending.has(t.id)) return T.pending.get(t.id);
  const f = framingOf(p.framing, p.parity);
  return { baud: String(p.baud), framing: f.bits + f.par + f.stop, flow: p.flow || "none" };
}
const flowLabel = flow => (FLOWS.find(x => x[0] === flow) || [flow, flow])[1];
const lineSummary = s => `${s.baud} ${s.framing} · ${flowLabel(s.flow)}`;
function speedField(value, id) {
  // a speed select with "other…" for a typed value; .value is the speed as text
  value = String(value || "");
  const known = SPEEDS.includes(value);
  const sel = select([...SPEEDS, ["other", "other…"]], known ? value : value ? "other" : "19200", { id, "aria-label": "Speed" });
  const other = h("input", { type: "number", min: "1", step: "1", value: known ? "" : value, placeholder: "baud",
    "aria-label": "Speed in baud", hidden: sel.value !== "other" });
  sel.addEventListener("change", () => { other.hidden = sel.value !== "other"; if (!other.hidden) other.focus(); });
  const wrap = h("span", { class: "speed" }, sel, other);
  Object.defineProperty(wrap, "value", { get: () => sel.value === "other" ? other.value.trim() : sel.value });
  return wrap;
}
function checkSpeed(v) {
  if (!/^\d+$/.test(v) || Number(v) <= 0) throw new Error("speed: a whole number of baud, e.g. 9600");
  return Number(v);
}

async function reconnectDialog(t) {
  const p = t.params;
  // a connected serial port: its settings change live (Apply, the values as the port has them); else on Connect
  const live = liveLine(t), now = lineNow(t);
  const v = await ask("Line", [{ key: "target", label: "Line", value: p.target }, { key: "baud", label: "Speed", el: speedField(now.baud, "f-baud") },
    { key: "framing", label: "Framing", value: now.framing }, { key: "flow", label: "Flow", type: "select", options: FLOWS, value: now.flow },
    { key: "dial", label: "Dial", value: "" }],
  live ? [{ text: "Connect", value: "connect" }, { text: "Apply", value: "apply", primary: true }] : "Connect",
  live ? "Apply: speed, framing and flow on the open port now (DTR stays up). Connect: a new line (the old one is closed)."
    : "A new line for this terminal (the old one is closed).");
  if (!v) return;
  const baud = checkSpeed(v.baud);
  if (live && v.button === "apply") {
    const r = await act(t.id, "line", { baud, framing: v.framing, flow: v.flow });
    toast("line: " + r.line_text, "ok", 3000);
    return;
  }
  await act(t.id, "connect", { target: v.target, baud, framing: v.framing, parity: null, flow: v.flow, dial: v.dial });
  T.pending.delete(t.id);
  renderTerminal();
}

// the Line panel's editor: the connected port's settings changed in place (Apply), or kept for the next Connect
function lineEditor() {
  const E = { task: null };
  E.bits = select(["8", "7", "6", "5"], "8", { id: "le-bits" });
  E.par = select(PARITIES.map(([k, w]) => [k, w]), "N", { id: "le-par" });
  E.stop = select(["1", "1.5", "2"], "1", { id: "le-stop" });
  E.flow = select(FLOWS, "none", { id: "le-flow" });
  E.speedRow = h("span", { class: "speed" });
  E.note = h("div", { class: "note", role: "status" });
  E.apply = h("button", { type: "submit", class: "primary small" }, "Apply");
  E.form = h("form", { class: "form lineedit", hidden: true, "aria-label": "Line settings", onsubmit: e => {
    e.preventDefault();
    applyLine().catch(fail);
  }, onkeydown: e => { if (e.key === "Escape") { e.preventDefault(); closeLineEditor(); } } },
  h("label", { for: "le-speed" }, "Speed"), E.speedRow,
  h("label", { for: "le-bits" }, "Data bits"), E.bits,
  h("label", { for: "le-par" }, "Parity"), E.par,
  h("label", { for: "le-stop" }, "Stop bits"), E.stop,
  h("label", { for: "le-flow" }, "Flow"), E.flow,
  E.note,
  h("div", { class: "buttons wide" }, h("button", { type: "button", class: "small", onclick: () => closeLineEditor() }, "Cancel"), E.apply));
  return E;
}
function openLineEditor(t) {
  const E = T.edit, s = lineNow(t), f = framingOf(s.framing);
  E.task = t.id;
  E.speed = speedField(s.baud, "le-speed");
  E.speedRow.replaceWith(E.speed); E.speedRow = E.speed;
  E.bits.value = f.bits; E.par.value = f.par; E.stop.value = f.stop; E.flow.value = s.flow;
  noteLineEditor(t);
  E.form.hidden = false; T.editBtn.hidden = true;
  E.speed.firstChild.focus();
  T.view.mark();
}
function noteLineEditor(t) {
  const E = T.edit;
  const live = liveLine(t);
  E.note.textContent = live ? "Applies to the open port now (DTR stays up)."
    : connected(t) ? `This line (${(t.line || {}).type || "?"}) cannot change these while connected: they apply on the next Connect.`
      : "Not connected: these apply on the next Connect.";
  E.apply.textContent = live ? "Apply" : "Keep for Connect";
}
function closeLineEditor() {
  if (T.edit.form.contains(document.activeElement)) document.activeElement.blur();
  T.edit.task = null; T.edit.form.hidden = true; T.editBtn.hidden = false;
  focusScreen();
}
async function applyLine() {
  const E = T.edit, t = terminalTask();
  if (!t || t.id !== E.task) { closeLineEditor(); return; }
  const s = { baud: String(checkSpeed(E.speed.value)), framing: E.bits.value + E.par.value + E.stop.value, flow: E.flow.value };
  if (liveLine(t)) {
    const r = await act(t.id, "line", { baud: Number(s.baud), framing: s.framing, flow: s.flow });
    T.pending.delete(t.id);
    toast("line: " + r.line_text, "ok", 3000);
  } else {
    T.pending.set(t.id, s);
    toast("kept for the next Connect: " + lineSummary(s), "ok", 3000);
  }
  closeLineEditor();
  renderTerminal();
}
async function sendBreak(t) { await act(t.id, "break", { ms: 250 }); toast("BREAK sent", "ok", 2000); }

// a "More" button with a short menu below it: the rarely used commands; a pick, Escape or a click elsewhere closes it
function moreMenu(items) {
  const menu = h("div", { class: "menu", role: "menu", hidden: true });
  const btn = h("button", { type: "button", "aria-haspopup": "menu", "aria-expanded": "false", onclick: () => toggle(menu.hidden) }, "More ▾");
  const toggle = open => {
    menu.hidden = !open; btn.setAttribute("aria-expanded", String(open));
    if (open) { document.addEventListener("pointerdown", away, true); document.addEventListener("keydown", esc, true); menu.firstChild.focus(); }
    else { document.removeEventListener("pointerdown", away, true); document.removeEventListener("keydown", esc, true); }
  };
  const away = e => { if (!wrap.contains(e.target)) toggle(false); };
  const esc = e => { if (e.key === "Escape") { e.preventDefault(); toggle(false); btn.focus(); focusScreen(); } };
  clear(menu, items.map(([text, fn]) => h("button", { type: "button", role: "menuitem", onclick: () => { toggle(false); fn(); } }, text)));
  const wrap = h("div", { class: "menu-wrap" }, btn, menu);
  return wrap;
}

page("terminal", {
  async show(el) {
    if (!T.el) buildTerminal(el);
    renderTerminal();
    focusScreen();
  },
});
function buildTerminal(el) {
  T.el = el;
  const tt = () => terminalTask();
  // a command; then the screen takes the keys again (not while the line editor is open)
  const run = fn => () => { const t = tt(); if (t) Promise.resolve().then(() => fn(t)).catch(fail).finally(focusScreen); };
  T.canvas = h("canvas", { class: "screen", "aria-label": "Terminal screen: click it, then type" });
  T.view = new ScreenView(T.canvas, keyHandler(tt, false));
  T.view.target = () => { const t = tt(); return t ? t.params.target || "" : ""; };
  T.canvas.addEventListener("wheel", e => {
    const t = tt(); if (!t) return;
    e.preventDefault();
    act(t.id, "scroll", { delta: e.deltaY < 0 ? 3 : -3 }).catch(fail);
  }, { passive: false });
  T.emu = select((state.core && state.core.emulations) || ["ansi"], "", { "aria-label": "Emulation", onchange: e => act(tt().id, "emulation", { name: e.target.value }).catch(fail) });
  T.cp = select([], "", { "aria-label": "Codepage", onchange: e => act(tt().id, "codepage", { name: e.target.value }).catch(fail) });
  T.look = select([...PC_LOOK_LABELS, ["lcd:80x25", "HP 200LX LCD 80×25"], ["lcd:64x18", "LCD 64×18"], ["lcd:40x16", "LCD 40×16"]], pref("term.look") || "vga",
    { "aria-label": "Look", onchange: e => {
      pref("term.look", e.target.value);
      const t = tt();
      if (t) act(t.id, "look", { look: e.target.value }).catch(fail);
      renderTerminal();
    } });
  for (const s of [T.emu, T.cp, T.look]) s.addEventListener("change", focusScreen);
  api("GET", "/api/codepages").then(r => clear(T.cp, Object.values(r.groups).flat().map(c => h("option", { value: c }, c)))).then(renderTerminal).catch(() => {});
  T.xfer = h("section", { class: "card xfer", "aria-label": "Transfer" });
  T.line = h("dl", { class: "facts mono" });
  T.edit = lineEditor();
  T.leds = h("div", { class: "leds" });
  T.checks = {};
  const chk = (key, label, action, arg) => {
    const c = h("input", { type: "checkbox", onchange: e => { act(tt().id, action, arg ? arg(e.target.checked) : { on: e.target.checked }).catch(fail); focusScreen(); } });
    T.checks[key] = c;
    return h("label", { class: "check" }, c, label);
  };
  T.status = h("div", { class: "statusline" });
  T.live = h("button", { type: "button", class: "small", hidden: true, onclick: run(t => act(t.id, "scroll", { to: 0 })) }, "Back to live");
  T.empty = h("div", { class: "empty" });
  T.head = h("div", { class: "toolbar" },
    h("button", { type: "button", onclick: run(reconnectDialog) }, "Connect…"),
    h("button", { type: "button", onclick: run(t => act(t.id, "hangup")) }, "Hang up"),
    h("button", { type: "button", class: "primary", onclick: run(uploadDialog) }, "Upload"),
    h("button", { type: "button", onclick: run(downloadDialog) }, "Download"),
    moreMenu([["Kermit server…", run(kermitDialog)], ["Host mode…", run(hostDialog)],
      ["Send BREAK", run(sendBreak)]]),
    h("div", { class: "grow" }),
    h("button", { type: "button", class: "small", title: "Copy the screen as text", onclick: run(async t => {
      const r = await act(t.id, "text", { scrollback: false });
      await navigator.clipboard.writeText(r.lines.join("\n")); toast("screen copied", "ok", 2000);
    }) }, "Copy text"),
    h("button", { type: "button", class: "small", onclick: run(t => act(t.id, "clear")) }, "Clear"));
  T.body = h("div", { class: "cols" },
    h("div", { class: "main" },
      h("div", { class: "row muted" }, "Emulation", T.emu, "Codepage", T.cp, "Look", T.look, h("div", { class: "grow" }), T.live),
      T.view.frame, h("div", { class: "row statusrow" }, T.status, h("div", { class: "grow" }), T.view.keyState),
      keyBar(tt, [...FKEYS, ["Ctrl+C", { text: "\x03" }], ["Ctrl+X", { text: "\x18" }], ["Ctrl+Z", { text: "\x1a" }], ["Esc", "esc"], ["Shift+Tab", "backtab"]]),
      T.xfer),
    h("aside", { class: "side", "aria-label": "Line" },
      h("section", { class: "card" },
        h("div", { class: "card-head" }, h("h2", {}, "Line"), h("div", { class: "grow" }),
          T.breakBtn = h("button", { type: "button", class: "small", title: "Send a BREAK (250 ms) on the line", onclick: run(sendBreak) }, "Send BREAK"),
          T.editBtn = h("button", { type: "button", class: "small", title: "Speed, framing and flow of this line", onclick: run(openLineEditor) }, "Edit")),
        T.line, T.edit.form),
      h("section", { class: "card" }, h("h2", {}, "Status lines"), T.leds),
      h("section", { class: "card xfer" }, h("h2", {}, "Session"),
        chk("auto", "Auto ZMODEM / Kermit", "auto"), chk("capture", "Capture to file", "capture"), chk("ice", "iCE colours", "ice"),
        chk("echo", "Local echo", "echo"), chk("doorway", "DoorWay keys", "doorway"), T.capLink = h("div", { class: "muted mono" }))));
  clear(el, T.head, T.empty, T.body);
}

function renderTerminal() {
  if (!T.el) return;
  const t = terminalTask();
  const show = !!t;
  T.empty.hidden = show; T.body.hidden = !show; T.head.hidden = !show;
  if (!t) {
    clear(T.empty, h("p", {}, "No terminal session."), h("button", { type: "button", class: "primary", onclick: () => { pref("connect.kind", "terminal"); go("connect"); } }, "New terminal…"));
    T.view.bind(null);
    return;
  }
  const m = model(t.id);
  if (T.view.model !== m) T.view.bind(m);
  const own = t.params.look === "lcd" ? "lcd:80x25" : t.params.look;      // the session's, else the last pick
  if (own && [...T.look.options].some(o => o.value === own)) T.look.value = own;
  const [look, mode] = (T.look.value || "vga").split(":");
  T.view.set(look, t.codepage, mode);
  T.emu.value = t.params.emulation;
  if (T.cp.options.length) T.cp.value = t.codepage;
  T.status.textContent = t.message || t.text || "";
  T.live.hidden = !(m.view > 0);
  for (const k of ["auto", "ice", "echo", "doorway"]) T.checks[k].checked = !!t[k];
  T.checks.capture.checked = !!t.capture;
  clear(T.capLink, t.capture ? h("a", { href: fileUrl(t.capture) }, "capture file") : null);
  const ln = t.line || {};
  // the line's text opens its editor too
  const lineBtn = h("button", { type: "button", class: "flat linetext", title: "Change speed, framing and flow",
    onclick: () => { const c = terminalTask(); if (c) openLineEditor(c); } }, t.line_text || t.params.target || "none");
  const next = !liveLine(t) && T.pending.has(t.id) ? lineSummary(T.pending.get(t.id)) : "";
  const facts = [["Line", lineBtn], ["Next Connect", next], ["State", t.state + (t.busy ? " (" + (t.busy.protocol || t.busy.kind || "busy") + ")" : "")],
    ["Number", ln.number || ""], ["Modem", ln.connect || ""], ["Since", t.created ? new Date(t.created * 1000).toLocaleTimeString() : ""]].filter(x => x[1]);
  clear(T.line, facts.map(([k, v]) => [h("dt", {}, k), h("dd", {}, v)]));
  if (T.edit.task !== null && T.edit.task !== t.id) closeLineEditor();
  else if (T.edit.task !== null) noteLineEditor(t);
  T.breakBtn.disabled = !connected(t);
  T.view.mark();
  renderLeds(t);
  renderXfer(t);
}
function renderLeds(t) {
  const L = (state.lights.get(t.id) || {}).lights || t.lights || {};
  const f = flowState(t), [hw, sw] = flowLeds(f);
  const setOnly = L.set || [], flow = (t.line || {}).flow || "none";
  clear(T.leds, LEDS.map(([k, label]) => {
    const has = k in L, asSet = has && setOnly.includes(k);
    const cls = "led " + (!has ? "" : k === "tx" || k === "rx" ? (L[k] ? "act" : "") : L[k] ? "on" : "") + (asSet ? " set" : "");
    const tip = ledTip(k, has, asSet, flow, "rts" in L || "dtr" in L);
    if (k === "rts" || k === "dtr") return h("button", { type: "button", class: "flat", title: tip,
      disabled: !has, onclick: () => act(t.id, "lines", { [k]: !L[k] }).catch(fail) }, h("span", { class: cls, "aria-hidden": "true" }), label);
    return h("span", { title: tip }, h("span", { class: cls, "aria-hidden": "true" }), label);
  }),
  // flow control: hardware hold and XON/XOFF, each a light, then the state in words
  h("span", { title: LED_TIPS.hold + (f && f.hw ? "" : "; no hardware flow control now") },
    h("span", { class: "led " + hw, "aria-hidden": "true" }), "HOLD"),
  f && f.soft === "ours" && f.paused
    ? h("button", { type: "button", class: "flat", title: LED_TIPS.xoff + "; paused by XOFF now",
      onclick: () => act(t.id, "lines", { resume: true }).catch(fail) }, h("span", { class: "led " + sw, "aria-hidden": "true" }), "XOFF")
    : h("span", { title: LED_TIPS.xoff + (f && f.soft === "ours" ? "" : f && f.soft ? "; the serial driver's: red when output is not draining" : "; no XON/XOFF now") },
      h("span", { class: "led " + sw, "aria-hidden": "true" }), "XOFF"),
  h("div", { class: "muted", role: "status", style: { gridColumn: "1 / -1" } }, f ? f.text : ""));
}
function renderXfer(t) {
  const busy = t.busy;
  const p = T.progress && T.progress.task === t.id ? T.progress : null;
  const res = T.results.filter(r => r.task === t.id).slice(-1)[0];
  if (!busy && !res) { T.xfer.hidden = true; return; }
  T.xfer.hidden = false;
  if (busy && p) {
    const fpct = p.total ? Math.floor(100 * (p.bytes || 0) / p.total) : 0;
    const bpct = p.batch_total ? Math.floor(100 * (p.batch_bytes || 0) / p.batch_total) : null;
    clear(T.xfer, h("div", { class: "row" }, h("strong", {}, `${(p.protocol || "").toUpperCase()} ${p.direction === "send" ? "upload" : "download"}`),
      h("span", { class: "muted" }, `${p.file || ""}${p.files_total ? " · file " + ((p.files_done || 0) + 1) + " of " + p.files_total : ""}`), h("div", { class: "grow" }),
      h("span", { class: "mono muted" }, `${p.cps ? bytes(p.cps) + " cps" : ""}${p.eta ? " · ETA " + duration(p.eta) : ""}`),
      h("button", { type: "button", class: "danger small", onclick: () => act(t.id, "cancel").catch(fail) }, "Cancel")),
    h("div", {}, h("div", { class: "labels" }, h("span", {}, "File"), h("span", {}, `${fpct}% · ${bytes(p.bytes)} / ${bytes(p.total)}`)), h("div", { class: "bar" }, h("div", { style: { width: fpct + "%" } }))),
    bpct !== null ? h("div", {}, h("div", { class: "labels" }, h("span", {}, "Batch"), h("span", {}, `${bpct}%`)), h("div", { class: "bar two" }, h("div", { style: { width: bpct + "%" } }))) : null,
    h("div", { class: "muted" }, p.text || ""));
  } else if (busy) {
    clear(T.xfer, h("div", { class: "row" }, h("strong", {}, busy.kind === "host" || busy.protocol === "host" ? "Host mode" : (busy.protocol || "") + " " + (busy.kind || busy.direction || "")),
      h("span", { class: "muted" }, t.message), h("div", { class: "grow" }), h("button", { type: "button", class: "danger small", onclick: () => act(t.id, "cancel").catch(fail) }, busy.idle ? "End" : "Cancel")));
  } else {
    clear(T.xfer, h("div", { class: "row" }, h("strong", {}, `${(res.protocol || "").toUpperCase()} ${res.direction === "send" ? "upload" : "download"}`),
      h("span", { class: "muted" }, res.text || ""), h("div", { class: "grow" }), h("button", { type: "button", class: "small", "aria-label": "Hide", onclick: () => { T.results = []; renderXfer(t); } }, "×")),
    h("table", { class: "list" }, h("tbody", {}, (res.results || []).map(r => h("tr", {},
      h("td", { class: "name" }, r.ok && r.path && res.direction !== "send" ? h("a", { href: fileUrl(r.path), download: r.name }, r.name) : r.name),
      h("td", { class: "num" }, bytes(r.bytes)), h("td", { class: r.ok ? "ok" : "bad" }, r.ok ? "ok" : r.error || "failed"))))),
    res.summary ? h("details", {}, h("summary", { class: "muted" }, "details"), h("pre", {}, res.summary)) : null);
  }
}
on("task", t => { if (state.page === "terminal" && t.kind === "terminal") renderTerminal(); });
on("current", () => { if (state.page === "terminal") { renderTerminal(); focusScreen(); } });
on("snapshot", () => {
  for (const ev of state.events) if (ev.kind === "transfer-end" && ev.results) T.results.push(ev);
  if (state.page === "terminal") renderTerminal();
});
on("line", m => { const t = terminalTask(); if (state.page === "terminal" && t && m.task === t.id) renderLeds(t); });
on("event", ev => {
  const t = terminalTask();
  if (ev.kind === "progress" && !ev.transfer) T.progress = ev;
  if (ev.kind === "transfer-end" && ev.results) { T.results.push(ev); T.progress = null; }
  if (state.page === "terminal" && t && ev.task === t.id && ["progress", "transfer-end", "message"].includes(ev.kind)) {
    if (ev.kind === "message") T.status.textContent = ev.text; else renderXfer(t);
  }
});
on("screen", m => { const t = terminalTask(); if (state.page === "terminal" && t && m.task === t.id && ("view" in m || "scrollback" in m)) T.live.hidden = !(model(t.id).view > 0); });
on("bell", () => { /* a short flash of the screen */ const c = T.canvas; if (c && state.page === "terminal") { c.style.filter = "invert(1)"; setTimeout(() => { c.style.filter = ""; }, 120); } });
