// SPDX-License-Identifier: GPL-2.0-or-later
// Copyright 2026 Vasyl Samoilov
// Connections (all LapLink peer types and retroterm's lines, the phonebook, past sessions) and Settings
// (look, notifications, the tokens).
import {
  act, api, applyTheme, ask, bytes, choose, clear, confirmBox, duration, fail, FLOWS, go, h, human, laplinkTask, lineStrip, live, on, page, pref,
  RELEASE_KEYS, select, state, taskLabel, toast, when,
} from "./app.js";

const KINDS = [
  ["llra", "HP 200LX / DOS PC: LapLink Remote Access 2.11 (LLRA)"],
  ["ll6", "LapLink 6 DOS host: remote control"],
  ["winpeer", "LapLink for Windows 6.0 peer: files and chat"],
  ["tcport", "Total Commander port connection: browse its PC"],
  ["tcport-serve", "Total Commander port connection: serve our folders to it"],
  ["zaurus", "Sharp Zaurus PC Link (ZR-5000/5800): files"],
  ["terminal", "Terminal (retroterm): serial, modem, Telnet, DOSBox, exec"],
];
const FIELDS = {
  llra: ["port", "speed", "codepage", "password", "name", "compress", "serve"],
  ll6: ["port", "speed", "codepage", "user", "password", "name"],
  winpeer: ["port", "speed", "codepage", "user", "password", "name", "compress"],
  tcport: ["port", "codepage", "short"],
  "tcport-serve": ["port", "codepage", "folders"],
  zaurus: ["port", "password", "wake", "names_only", "codepage"],
  terminal: ["target", "baud", "framing", "parity", "flow", "emulation", "tcodepage", "init", "dial", "transfer_mode", "auto", "ice", "echo"],
};
const HINTS = {
  llra: "On the palmtop: LLRAW, or the Server application set to Wire.",
  ll6: "The host's COM port is set up as a modem with AutoAnswer.",
  winpeer: "On the PC: LapLink for Windows, its COM port as a Cable port.",
  tcport: "On the PC: Total Commander, Net › Port connection, as Server.",
  "tcport-serve": "On the PC: Total Commander, Net › Port connection, as Client.",
  zaurus: "On the Zaurus: PC Link mode; a serial port at 9600 8O1. Sizes are asked file by file, which takes a while on a full Zaurus.",
  terminal: "A serial port (/dev/ttyUSB0), a modem's port with a number to dial, telnet:HOST:PORT, dosbox:HOST:PORT, exec:COMMAND, rfc2217://HOST:PORT.",
};
let root = null, f = {}, ports = null, cps = {}, serveRows = [], printerRows = [];

async function loadPorts() {
  if (ports) return ports;
  try { ports = await api("GET", "/api/ports"); } catch (e) { ports = { ports: [], dosbox: [], terminal: [] }; }
  return ports;
}
async function codepages(kind) {
  const k = kind === "terminal" ? "" : kind.replace("-serve", "");
  if (cps[k]) return cps[k];
  const r = await api("GET", "/api/codepages" + (k ? "?kind=" + k : ""));
  cps[k] = r.codepages || Object.values(r.groups).flat();
  return cps[k];
}

function field(key, label, el, hint) {
  return [h("label", { for: "c-" + key }, label), el, hint ? h("div", { class: "hint" }, hint) : null];
}
function input(key, value, attrs = {}) { return h("input", Object.assign({ id: "c-" + key, value: value ?? "", autocomplete: "off" }, attrs)); }
function check(key, value) { return h("input", { type: "checkbox", id: "c-" + key, checked: !!value }); }

function folderEditor(rows, withLetter, label) {
  const box = h("div", { class: "xfer" });
  const draw = () => clear(box, rows.map((r, i) => h("div", { class: "row" },
    withLetter ? h("input", { value: r[0], size: 2, maxlength: 1, "aria-label": "Drive letter", oninput: e => { r[0] = e.target.value.toUpperCase(); } })
      : select([["1", "LPT1"], ["2", "LPT2"], ["3", "LPT3"]], r[0], { "aria-label": "Printer", onchange: e => { r[0] = e.target.value; } }),
    h("input", { class: "grow", value: r[1], "aria-label": withLetter ? "Folder" : "Printer target (a file or a command)", oninput: e => { r[1] = e.target.value; } }),
    h("button", { type: "button", class: "small", "aria-label": "Remove", onclick: () => { rows.splice(i, 1); draw(); } }, "×"))),
  h("button", { type: "button", class: "small", onclick: () => {
    rows.push(withLetter ? [String.fromCharCode(69 + rows.length), state.core ? state.core.home : "~"] : [String(rows.length + 1), "~/palmtop-lpt" + (rows.length + 1) + ".prn"]); draw();
  } }, label));
  draw();
  return box;
}

async function build(el) {
  const p = await loadPorts();
  const portList = h("datalist", { id: "c-ports" }, [...p.ports, ...p.dosbox].map(x => h("option", { value: x.port }, x.text)));
  const termList = h("datalist", { id: "c-targets" }, [...p.ports.filter(x => x.type === "serial"), ...p.dosbox].map(x => h("option", { value: x.port }, x.text)),
    p.terminal.map(x => h("option", { value: x })));
  f.kind = select(KINDS, pref("connect.kind") || "llra", { id: "c-kind", onchange: () => { pref("connect.kind", f.kind.value); fill(); } });
  f.form = h("div", { class: "form" });
  f.hint = h("p", { class: "muted" });
  f.go = h("button", { type: "submit", class: "primary" }, "Connect");
  f.err = h("p", { class: "error" });
  const form = h("form", { class: "card xfer", onsubmit: e => { e.preventDefault(); start().catch(err => { f.err.textContent = err.message; }); } },
    h("h2", {}, "New connection"), h("div", { class: "form" }, field("kind", "Other end", f.kind)), f.hint, f.form, h("div", { class: "row" }, f.go), f.err, portList, termList);
  f.book = h("div", { class: "card xfer" });
  f.hist = h("div", { class: "card" });
  clear(el, h("div", { class: "cols" }, h("div", { class: "main" }, form, f.hist), h("div", { class: "side" }, f.book)));
  fill();
}

async function fill() {
  const kind = f.kind.value;
  const want = FIELDS[kind];
  f.hint.textContent = HINTS[kind];
  const last = JSON.parse(pref("connect." + kind) || "{}");
  const speeds = (state.core && state.core.laplink_speeds[kind.replace("-serve", "")]) || [];
  const cpl = await codepages(kind);
  const defCp = kind === "terminal" ? "cp437" : (state.core && state.core.laplink_default_cp[kind.replace("-serve", "")]) || "cp437";
  const rows = [];
  f.el = {};
  const add = (key, label, el, hint) => { f.el[key] = el; rows.push(field(key, label, el, hint)); };
  for (const k of want) {
    if (k === "port") add(k, "Port", input(k, last.port || "", { list: "c-ports", required: true, placeholder: "/dev/ttyUSB0" }));
    if (k === "speed") add(k, "Speed (baud)", select(speeds, last.speed || speeds[0], { id: "c-speed" }));
    if (k === "codepage") add(k, "Remote names", select(cpl, last.codepage || defCp, { id: "c-codepage" }), "how the other end's file names are read");
    if (k === "user") add(k, "User", input(k, last.user || ""));
    if (k === "password") add(k, "Password", input(k, "", { type: "password" }), "never stored");
    if (k === "name") add(k, "Our name", input(k, last.name || "LINUX"));
    if (k === "compress") add(k, "Compress copies (LZS)", check(k, last.compress ?? true));
    if (k === "short") add(k, "Ask for 8.3 names", check(k, last.short));
    if (k === "wake") add(k, "Send the wake sequence first", check(k, last.wake), "not needed when the Zaurus is in PC Link mode already");
    if (k === "names_only") add(k, "Names only", check(k, last.names_only), "listings without sizes: faster");
    if (k === "serve" || k === "folders") {
      serveRows = (last.serve || []).map(x => [...x]);
      printerRows = (last.printers || []).map(x => [String(Number(x[0]) + 1), x[1]]);
      if (k === "serve") add("serve_on", "LLRA server mode", check("serve_on", last.role === "serve"), "serve our folders (and printers) to the palmtop while connected");
      add("folders", "Folders as drives", folderEditor(serveRows, true, "+ folder"));
      if (k === "serve") add("printers", "Printers", folderEditor(printerRows, false, "+ printer"));
      add("read_only", "Read only", check("read_only", last.read_only));
    }
    if (k === "target") add(k, "Line", input(k, last.target || "", { list: "c-targets", placeholder: "/dev/ttyUSB0 or telnet:host:23" }));
    if (k === "baud") add(k, "Baud", select(["300", "1200", "2400", "9600", "19200", "38400", "57600", "115200"], last.baud || "19200", { id: "c-baud" }));
    if (k === "framing") add(k, "Framing", select(["8N1", "7E1", "7O1", "8E1", "7N1", "8N2"], last.framing || "8N1", { id: "c-framing" }));
    if (k === "parity") add(k, "Parity", select([["", "as the framing says"], "none", "even", "odd", "mark", "space"], last.parity || "", { id: "c-parity" }));
    if (k === "flow") add(k, "Flow control", select(FLOWS, last.flow || "none", { id: "c-flow" }),
      "XON/XOFF on a line without a UART (exec:, telnet, dosbox:, socket://) is done by the core; it is suspended for X/YMODEM, SEAlink and raw ASCII transfers");
    if (k === "emulation") add(k, "Emulation", select((state.core && state.core.emulations) || ["ansi"], last.emulation || "ansi", { id: "c-emulation" }));
    if (k === "tcodepage") add(k, "Codepage", select(cpl, last.tcodepage || "cp437", { id: "c-tcodepage" }));
    if (k === "init") add(k, "Modem init", input(k, last.init || "", { placeholder: "ATZ" }));
    if (k === "dial") add(k, "Dial number", input(k, ""), "dialled through the modem on the line");
    if (k === "transfer_mode") add(k, "Transfers", select([["binary", "binary (byte-exact)"], ["text", "text (CR LF ↔ LF, codepage ↔ UTF-8)"], ["auto", "auto (as the sender marks)"]], last.transfer_mode || "binary", { id: "c-transfer_mode" }));
    if (k === "auto") add(k, "Auto ZMODEM / Kermit", check(k, last.auto ?? true));
    if (k === "ice") add(k, "iCE colours", check(k, last.ice));
    if (k === "echo") add(k, "Local echo", check(k, last.echo));
  }
  clear(f.form, rows);
  f.err.textContent = "";
  renderBook();
  renderHistory();
}

function values() {
  const v = {};
  for (const [k, el] of Object.entries(f.el)) {
    if (el.tagName === "INPUT" && el.type === "checkbox") v[k] = el.checked;
    else if (el.tagName === "INPUT" || el.tagName === "SELECT") v[k] = el.value;
  }
  return v;
}

async function start() {
  const kind = f.kind.value, v = values();
  let body;
  if (kind === "terminal") {
    body = { type: "terminal", target: v.target.trim(), baud: Number(v.baud), framing: v.framing, parity: v.parity || null, flow: v.flow,
      emulation: v.emulation, codepage: v.tcodepage, init: v.init, dial: v.dial, transfer_mode: v.transfer_mode, auto: v.auto, ice: v.ice, echo: v.echo };
    if (!body.target) throw new Error("give the line");
  } else {
    if (!v.port || !v.port.trim()) throw new Error("give the port");
    body = { type: "laplink", kind: kind.replace("-serve", ""), port: v.port.trim(), codepage: v.codepage };
    for (const k of ["speed", "user", "password", "name", "compress", "short", "read_only", "wake", "names_only"]) if (k in v) body[k] = v[k];
    const serve = serveRows.filter(r => r[0] && r[1]);
    if (kind === "tcport-serve" || v.serve_on) {
      body.role = "serve";
      body.serve = serve;
      if (kind === "llra") body.printers = printerRows.filter(r => r[1]).map(r => [Number(r[0]) - 1, r[1]]);
      if (!serve.length && !(body.printers && body.printers.length)) throw new Error("add a folder (or a printer) to serve");
      if (kind === "llra") body.role = "client";       // LLRA: connects as client and serves at the same time
    }
  }
  const keep = Object.assign({}, body, kind === "terminal" ? { tcodepage: body.codepage } : {});
  delete keep.password;
  if (kind === "llra" && v.serve_on) keep.role = "serve";
  pref("connect." + kind, JSON.stringify(keep));
  f.go.disabled = true;
  try {
    const r = await api("POST", "/api/tasks", body);
    state.tasks.set(r.task.id, r.task);
    choose(r.task);
    go(kind === "terminal" ? "terminal" : kind === "ll6" ? "remote" : kind === "tcport-serve" || v.serve_on ? "server" : "files");
  } finally { f.go.disabled = false; }
}

// ---- the phonebook (retroterm's dialling directory, the core's file)
async function renderBook() {
  let pb;
  try { pb = await api("GET", "/api/phonebook"); } catch (e) { clear(f.book, h("p", { class: "error" }, e.message)); return; }
  const save = async entries => { await api("PUT", "/api/phonebook", { entries }); renderBook(); };
  const edit = async (i) => {
    const e = i === null ? { name: "", target: "", options: {} } : pb.entries[i];
    const o = e.options || {};
    const v = await ask(i === null ? "New phonebook entry" : "Edit " + e.name, [
      { key: "name", label: "Name", value: e.name }, { key: "target", label: "Number or line", value: e.target, hint: "a number (dialled through a modem) or a line" },
      { key: "baud", label: "Baud", value: o.baud || "" }, { key: "framing", label: "Framing", value: o.framing || "" },
      { key: "flow", label: "Flow control", type: "select", options: [["", "(default: none)"], ...FLOWS], value: o.flow || "" },
      { key: "emulation", label: "Emulation", type: "select", options: [["", "(default)"], ...((state.core && state.core.emulations) || [])], value: o.emulation || "" },
      { key: "codepage", label: "Codepage", value: o.codepage || "" },
      { key: "transfer", label: "Transfers", type: "select", options: [["", "(default)"], "binary", "text", "auto"], value: o.transfer || "" }], "Save");
    if (!v) return;
    const ent = { name: v.name.trim(), target: v.target.trim(), options: Object.assign({}, o, { baud: v.baud, framing: v.framing, flow: v.flow, emulation: v.emulation, codepage: v.codepage, transfer: v.transfer }) };
    const list = [...pb.entries];
    if (i === null) list.push(ent); else list[i] = ent;
    await save(list);
  };
  const dial = async (e) => {
    const body = { type: "terminal", entry: e.name };
    if (e.number) {
      const v = await ask("Dial " + e.name, [{ key: "target", label: "Modem port", value: pref("modem.port") || "", list: "c-targets" }, { key: "init", label: "Init", value: "ATZ" }], "Dial");
      if (!v) return;
      pref("modem.port", v.target);
      Object.assign(body, { target: v.target, init: v.init });
    }
    const r = await api("POST", "/api/tasks", body);
    choose(r.task);
    go("terminal");
  };
  clear(f.book, h("h2", {}, "Phonebook"), h("div", { class: "muted mono" }, pb.path),
    pb.entries.length ? h("div", { class: "xfer" }, pb.entries.map((e, i) => h("div", { class: "row" },
      h("div", { class: "grow" }, h("strong", {}, e.name), h("div", { class: "muted mono" }, e.target)),
      h("button", { type: "button", class: "small primary", onclick: () => dial(e).catch(fail) }, "Dial"),
      h("button", { type: "button", class: "small", onclick: () => edit(i).catch(fail) }, "Edit"),
      h("button", { type: "button", class: "small danger", "aria-label": "Delete " + e.name, onclick: async () => {
        if (await confirmBox("Delete", `Delete ${e.name} from the phonebook?`, "Delete", "danger")) save(pb.entries.filter((_, k) => k !== i)).catch(fail);
      } }, "×")))) : h("p", { class: "muted" }, "No entries yet."),
    h("div", {}, h("button", { type: "button", class: "small", onclick: () => edit(null).catch(fail) }, "+ Entry")));
}

// ---- sessions, the ended ones too
async function renderHistory() {
  let r;
  try { r = await api("GET", "/api/tasks?all=1"); } catch (e) { return; }
  const again = async t => {
    const p = Object.assign({}, t.params);
    if (t.kind === "terminal") { await api("POST", "/api/tasks", Object.assign(p, { type: "terminal", dial: p.dial || "" })).then(x => { choose(x.task); go("terminal"); }); return; }
    const body = Object.assign({ type: "laplink" }, p);
    if (["llra", "ll6", "winpeer", "zaurus"].includes(p.kind)) {
      const v = await ask("Connect again", [{ key: "password", label: "Password", type: "password", value: "" }], "Connect", `${t.title}: the password is not stored.`);
      if (!v) return;
      body.password = v.password;
    }
    const x = await api("POST", "/api/tasks", body);
    choose(x.task);
    go(p.kind === "ll6" ? "remote" : "files");
  };
  const rows = r.tasks.slice(-30).reverse();
  clear(f.hist, h("h2", {}, "Sessions"), rows.length ? h("div", { class: "scroll" }, h("table", { class: "list" },
    h("thead", {}, h("tr", {}, h("th", {}, "Session"), h("th", {}, "State"), h("th", { class: "hide-narrow" }, "Started"), h("th", {}))),
    h("tbody", {}, rows.map(t => h("tr", {},
      h("td", { class: "name" }, taskLabel(t)), h("td", { class: live(t) ? "ok" : t.state === "failed" ? "bad" : "" }, t.state),
      h("td", { class: "hide-narrow" }, when(t.created)),
      h("td", { class: "num" }, live(t) ? h("button", { type: "button", class: "small", onclick: () => { choose(state.tasks.get(t.id) || t); go(t.kind === "terminal" ? "terminal" : "files"); } }, "Show")
        : h("button", { type: "button", class: "small", onclick: () => again(t).catch(fail) }, "Again"))))))) : h("p", { class: "muted" }, "None yet."));
}

page("connect", { async show(el) { if (!root) { root = el; await build(el); } else { renderHistory(); renderBook(); } } });
on("task", () => { if (state.page === "connect" && f.hist) renderHistory(); });

// ---- Chat (the LapLink for Windows peer)
const C = {};
function chatTask() { return laplinkTask(t => (t.caps || []).includes("chat")); }
page("chat", {
  show(el) {
    if (!C.el) {
      C.el = el;
      C.list = h("div", { class: "chat", "aria-live": "polite" });
      C.input = h("input", { class: "grow", "aria-label": "Message", autocomplete: "off" });
      C.form = h("form", { class: "row", onsubmit: e => {
        e.preventDefault();
        const t = chatTask(), text = C.input.value.trim();
        if (!t || !text) return;
        C.input.value = "";
        act(t.id, "chat", { text }).catch(fail);
      } }, C.input, h("button", { type: "submit", class: "primary" }, "Send"));
      C.title = h("h2");
      C.card = h("div", { class: "card xfer" }, C.title, C.list, C.form);
      C.empty = h("div", { class: "empty" });
      clear(el, h("div", { class: "cols" }, h("div", { class: "main" }, C.empty, C.card)));
    }
    renderChat();
  },
});
function renderChat() {
  if (!C.el) return;
  const t = chatTask();
  C.empty.hidden = !!t; C.card.hidden = !t;
  if (!t) {
    clear(C.empty, h("p", {}, "Chat is there with a LapLink for Windows peer."), h("button", { type: "button", class: "primary", onclick: () => { pref("connect.kind", "winpeer"); go("connect"); } }, "Connect…"));
    return;
  }
  clear(C.title, "Chat with " + (t.peer || taskLabel(t)), lineStrip(t));
  C.form.querySelector("button").disabled = !["connected", "busy"].includes(t.state);
  const msgs = state.events.filter(e => e.task === t.id && e.kind === "chat");
  clear(C.list, msgs.length ? msgs.map(m => h("div", { class: "msg" + (m.mine ? " mine" : "") }, h("div", { class: "who" }, `${m.who} · ${when(m.ts)}`), m.text))
    : h("p", { class: "muted" }, "No messages yet."));
  C.list.scrollTop = C.list.scrollHeight;
}

// ---- LLRA server (our folders and printers for the palmtop) and Total Commander serving
const S = {};
function serverTask() { return laplinkTask(t => (t.params.serve && t.params.serve.length) || (t.params.printers && t.params.printers.length) || t.params.role === "serve"); }
page("server", {
  show(el) { S.el = el; renderServer(); },
});
function renderServer() {
  if (!S.el || state.page !== "server") return;
  const t = serverTask();
  if (!t) {
    clear(S.el, h("div", { class: "cols" }, h("div", { class: "main" }, h("div", { class: "card xfer" }, h("h2", {}, "LLRA server mode"),
      h("p", {}, "Serve folders of this computer as drives to the palmtop (and its LPT ports to files or commands), while the link is up; " +
        "or serve folders to Total Commander on another PC (its port connection as Client)."),
      h("div", { class: "row" },
        h("button", { type: "button", class: "primary", onclick: () => { pref("connect.kind", "llra"); go("connect"); } }, "Set up LLRA server mode…"),
        h("button", { type: "button", onclick: () => { pref("connect.kind", "tcport-serve"); go("connect"); } }, "Serve to Total Commander…"))))));
    return;
  }
  const reqs = state.events.filter(e => e.task === t.id && e.kind === "request").slice(-300).reverse();
  const p = t.params;
  clear(S.el, h("div", { class: "cols" },
    h("div", { class: "main" }, h("div", { class: "card", style: { display: "flex", flexDirection: "column", minHeight: "0" } },
      h("h2", {}, `Requests from ${t.peer || taskLabel(t)} (${reqs.length}${reqs.length >= 300 ? "+" : ""}, newest first)`),
      h("div", { class: "scroll" }, h("table", { class: "list" }, h("thead", {}, h("tr", {}, ["Time", "Request", "Path", "Status"].map(x => h("th", {}, x)))),
        h("tbody", {}, reqs.map(r => h("tr", {}, h("td", {}, when(r.ts)), h("td", {}, r.op), h("td", { class: "name" }, r.path || ""),
          h("td", { class: !r.status || r.status === "ok" ? "ok" : "bad" }, r.status || "")))))))),
    h("aside", { class: "side" }, h("div", { class: "card" }, h("h2", {}, "Served"), h("dl", { class: "facts" },
      h("dt", {}, "Session"), h("dd", {}, `${taskLabel(t)} · ${t.state}`),
      h("dt", {}, "Line"), h("dd", {}, lineStrip(t)),
      (p.serve || []).map(([d, f]) => [h("dt", {}, d + ":"), h("dd", { class: "mono" }, f)]),
      (p.printers || []).map(([n, f]) => [h("dt", {}, "LPT" + (Number(n) + 1)), h("dd", { class: "mono" }, f)]),
      h("dt", {}, "Access"), h("dd", {}, p.read_only ? "read only" : "read and write"))))));
}
on("event", ev => {
  if (ev.kind === "chat" && state.page === "chat") renderChat();
  if (ev.kind === "request" && state.page === "server") renderServer();
});
on("task", () => { if (state.page === "chat") renderChat(); if (state.page === "server") renderServer(); });
on("snapshot", () => { if (state.page === "chat") renderChat(); if (state.page === "server") renderServer(); });

// ---- Transfers: retroterm's transfer log (LapLink copies are in it too), its statistics and actions, and the
// core's event store
const X = { sel: null, by: "peer,protocol", filter: "", kind: "" };
page("transfers", { show(el) { X.el = el; renderTransfers(); } });
async function renderTransfers() {
  let log, stats, evs;
  try {
    [log, stats, evs] = await Promise.all([api("GET", "/api/xferlog?limit=1000"), api("GET", "/api/xferlog/stats?by=" + X.by),
      api("GET", "/api/events?limit=300" + (X.kind ? "&kind=" + X.kind : ""))]);
  } catch (e) { fail(e); return; }
  const q = X.filter.toLowerCase();
  const rows = log.entries.filter(e => !q || [e.name, e.peer, e.protocol, e.direction, e.error].join(" ").toLowerCase().includes(q));
  const ok = log.entries.filter(e => e.ok).length;
  const effs = log.entries.map(e => e.efficiency).filter(x => x !== null && x !== undefined);
  const kb = log.entries.reduce((s, e) => s + (e.bytes || 0), 0) / 1024, errs = log.entries.reduce((s, e) => s + (e.errors || 0), 0);
  const tile = (k, v) => h("div", { class: "tile" }, h("div", { class: "k" }, k), h("div", { class: "v" }, v));
  const sel = log.entries.find(e => e.id === X.sel) || rows[0];
  const filter = h("input", { "aria-label": "Filter", placeholder: "filter: name, peer, protocol…", value: X.filter, oninput: e => { X.filter = e.target.value; clearTimeout(X.t); X.t = setTimeout(renderTransfers, 300); } });
  const by = select([["peer,protocol", "peer, protocol"], ["protocol", "protocol"], ["peer", "peer"], ["baud", "baud"], ["flow", "flow control"], ["direction", "direction"]], X.by,
    { "aria-label": "Group by", onchange: e => { X.by = e.target.value; renderTransfers(); } });
  const exportBtn = (fmt) => h("button", { type: "button", class: "small", onclick: () => {
    const data = fmt === "json" ? JSON.stringify(log.entries, null, 1) : ["time,direction,protocol,peer,name,bytes,cps,ok,error",
      ...log.entries.map(e => [e.time, e.direction, e.protocol, e.peer, e.name, e.bytes, e.avg_cps, e.ok, e.error].map(v => `"${String(v ?? "").replace(/"/g, '""')}"`).join(","))].join("\n");
    const a = h("a", { href: URL.createObjectURL(new Blob([data], { type: fmt === "json" ? "application/json" : "text/csv" })), download: "transfers." + fmt });
    document.body.append(a); a.click(); a.remove();
  } }, "Export " + fmt.toUpperCase());
  const action = (name, body) => async () => {
    try { const r = await api("POST", `/api/xferlog/${sel.id}/${name}`, body || {}); toast(`${name}: ${typeof r.result === "string" ? r.result : "done"}`, "ok"); renderTransfers(); } catch (e) { fail(e); }
  };
  const focus = document.activeElement && document.activeElement.getAttribute("aria-label") === "Filter";
  clear(X.el,
    h("div", { class: "tiles" }, tile("Transfers (files)", log.total), tile("Succeeded", ok), tile("Best efficiency", effs.length ? Math.round(100 * Math.max(...effs)) + "%" : "—"),
      tile("Errors per KB", kb ? (errs / kb).toFixed(3) : "—")),
    h("div", { class: "cols" },
      h("section", { class: "main card", "aria-label": "Transfer log" },
        h("div", { class: "row" }, h("strong", {}, "Log"), filter, h("div", { class: "grow" }), exportBtn("csv"), exportBtn("json")),
        h("div", { class: "scroll" }, h("table", { class: "list" },
          h("thead", {}, h("tr", {}, ["When", "", "Protocol", "File", "Bytes", "cps", "Result"].map((x, i) => h("th", { class: i === 4 || i === 5 ? "num" : "" }, x)))),
          h("tbody", {}, rows.slice(0, 500).map(e => h("tr", { class: sel && e.id === sel.id ? "sel" : "", onclick: () => { X.sel = e.id; renderTransfers(); } },
            h("td", {}, String(e.time || "").slice(5, 16).replace("T", " ")), h("td", { "aria-label": e.direction }, e.direction === "send" ? "↑" : "↓"),
            h("td", {}, e.protocol), h("td", { class: "name" }, e.name), h("td", { class: "num" }, bytes(e.bytes)), h("td", { class: "num" }, e.avg_cps ? bytes(e.avg_cps) : "—"),
            h("td", { class: e.ok ? (e.errors ? "warn" : "ok") : "bad" }, e.ok ? (e.errors ? `${e.errors} errors` : "ok") : (e.error || "failed"))))))),
        h("div", { class: "row" }, h("strong", {}, "Statistics by"), by),
        h("div", { class: "scroll" }, h("table", { class: "list" },
          h("thead", {}, h("tr", {}, ["Group", "Transfers", "Files", "In", "Out", "Failed", "Avg cps", "Best eff.", "Err/KB"].map(x => h("th", {}, x)))),
          h("tbody", {}, stats.rows.map(r => h("tr", {}, h("td", { class: "name" }, Object.values(r.group).join(" · ")), h("td", {}, r.transfers), h("td", {}, r.files),
            h("td", {}, human(r.bytes_in)), h("td", {}, human(r.bytes_out)), h("td", { class: r.failed ? "bad" : "" }, r.failed),
            h("td", {}, r.avg_cps ? bytes(Math.round(r.avg_cps)) : "—"), h("td", {}, r.best_efficiency ? Math.round(100 * r.best_efficiency) + "%" : "—"),
            h("td", {}, r.errors_per_kb.toFixed(3)))))))),
      h("aside", { class: "side" },
        sel ? h("div", { class: "card xfer", "aria-label": "Selected transfer" }, h("h2", {}, sel.name), h("dl", { class: "facts" },
          [["Peer", sel.peer], ["Line", sel.line_text || Object.entries(sel.line || {}).map(([k, v]) => `${k} ${v}`).join(", ")],
            ["Flow hold", sel.flow_hold ? `output held, stalled or paused ${sel.flow_hold.toFixed(1)} s` : ""], ["Variant", Object.entries(sel.negotiated || {}).map(([k, v]) => `${k} ${v}`).join(", ")],
            ["Peer said", Object.entries(sel.peer_info || {}).map(([k, v]) => `${k} ${v}`).join(", ")], ["Announced", Object.entries(sel.announced || {}).map(([k, v]) => `${k} ${v}`).join(", ")],
            ["Quirks", (sel.quirks || []).join(", ") || "none"], ["Efficiency", sel.efficiency ? Math.round(100 * sel.efficiency) + "% of line rate" : "—"],
            ["Elapsed", sel.elapsed ? duration(sel.elapsed) : ""], ["File", sel.path], ["Actions", (sel.actions || []).map(a => a.action + (a.undone ? " (undone)" : "")).join(", ")]]
            .filter(x => x[1]).map(([k, v]) => [h("dt", {}, k), h("dd", {}, v)])),
        sel.ok && sel.direction === "receive" && sel.path ? h("div", { class: "row" },
          h("a", { href: "/api/local/file?path=" + encodeURIComponent(sel.path), download: sel.name }, "Download the file")) : null,
        h("div", { class: "row" }, h("button", { type: "button", class: "small", onclick: action("apply-mode") }, "Apply mode"),
          h("button", { type: "button", class: "small", onclick: action("date") }, "Set date"),
          h("button", { type: "button", class: "small", onclick: action("convert") }, "Convert text"),
          h("button", { type: "button", class: "small", onclick: action("undo") }, "Undo"))) : h("div", { class: "card muted" }, "No transfers logged yet."))),
    h("div", { class: "cols" },
        h("div", { class: "main card", style: { display: "flex", flexDirection: "column", minHeight: "0", maxHeight: "50vh" } },
          h("div", { class: "row" }, h("h2", {}, "Events"), h("div", { class: "grow" }),
            select([["", "all"], ["state", "state"], ["transfer-end", "results"], ["progress", "progress"], ["prompt,prompt-answered,copy-choice", "prompts"], ["request", "requests"], ["chat", "chat"], ["error", "errors"], ["auth", "access"]],
              X.kind, { "aria-label": "Event kind", onchange: e => { X.kind = e.target.value; renderTransfers(); } })),
          h("div", { class: "scroll" }, h("table", { class: "list" }, h("tbody", {}, evs.events.slice().reverse().map(e => h("tr", {},
            h("td", {}, when(e.ts)), h("td", {}, e.task ? "#" + e.task : ""), h("td", {}, e.kind),
            h("td", { class: "name" }, eventText(e))))))))));
  if (focus) { const f = X.el.querySelector("input[aria-label=Filter]"); f.focus(); f.setSelectionRange(f.value.length, f.value.length); }
}
function eventText(e) {
  if (e.kind === "progress") return e.transfer ? `${e.title}: ${e.file || ""} ${e.total ? Math.floor(100 * e.done / e.total) + "%" : ""} ${e.speed ? bytes(Math.round(e.speed)) + " cps" : ""}` : e.text || "";
  if (e.kind === "transfer-end" && !e.results) return `${e.title}: ${e.state}, ${e.ok} of ${e.files} file(s), ${human(e.bytes)}`;
  if (e.kind === "request") return `${e.op} ${e.path || ""} ${e.status || ""}`;
  if (e.kind === "chat") return `${e.who}: ${e.text}`;
  if (e.kind === "prompt") return e.prompt.text;
  if (e.kind === "prompt-answered") return `answer ${JSON.stringify(e.answer)} by ${e.by}`;
  if (e.kind === "transfer") return `${e.title}: ${e.state}`;
  if (e.kind === "copy-choice") return `${e.title}: ${e.choice} for ${e.files > 1 ? e.file + " and the " + (e.files - 1) + " after it" : e.file}`;
  return e.text || e.state || e.op || "";
}
on("event", ev => { if (state.page === "transfers" && ["transfer-end", "xferlog", "request"].includes(ev.kind)) { clearTimeout(X.r); X.r = setTimeout(renderTransfers, 500); } });

// ---- settings
page("settings", {
  async show(el) {
    const tokens = h("div");
    const draw = async () => {
      let r, me;
      try { r = await api("GET", "/api/tokens"); me = (await api("GET", "/api/whoami")).token; } catch (e) { clear(tokens, h("p", { class: "error" }, e.message)); return; }
      clear(tokens, h("div", { class: "scroll" }, h("table", { class: "list" },
        h("thead", {}, h("tr", {}, ["Name", "Kind", "Created", "Last used", "From", ""].map(x => h("th", {}, x)))),
        h("tbody", {}, r.tokens.map(t => h("tr", {}, h("td", { class: "name" }, t.name + (t.id === me.id ? " (this browser)" : "")), h("td", {}, t.kind),
          h("td", {}, when(t.created)), h("td", {}, when(t.last_used)), h("td", {}, t.last_from || ""),
          h("td", { class: "num" }, t.kind === "owner" ? "" : h("button", { type: "button", class: "small danger", onclick: async () => {
            if (!(await confirmBox("Revoke", `Revoke ${t.name}? Its sessions are closed at once.`, "Revoke", "danger"))) return;
            await api("DELETE", "/api/tokens/" + t.id).catch(fail); draw();
          } }, "Revoke"))))))),
      h("div", { class: "row" }, h("button", { type: "button", class: "small", onclick: async () => {
        const v = await ask("New token", [{ key: "name", label: "Name" }, { key: "expires", label: "Expires", value: "", hint: "30d, 12h, or empty for never" }], "Create");
        if (!v || !v.name.trim()) return;
        try {
          const x = await api("POST", "/api/tokens", { name: v.name.trim(), expires: v.expires || null });
          await ask("Token created", [{ key: "t", label: "Token", value: x.token }], "Done", "Shown once: copy it now (python3 -m llcore login --url URL --token TOKEN).");
          draw();
        } catch (e) { fail(e); }
      } }, "+ Token"), h("button", { type: "button", class: "small", onclick: async () => {
        await api("POST", "/api/auth/logout").catch(fail); location.reload();
      } }, "Log out this browser")));
    };
    const theme = select([["system", "as the system"], ["light", "light"], ["dark", "dark"]], pref("theme") || "dark", { id: "s-theme", onchange: e => {
      pref("theme", e.target.value); applyTheme();
    } });
    const notify = h("input", { type: "checkbox", id: "s-notify", checked: pref("notify") === "on", onchange: async e => {
      if (e.target.checked && "Notification" in window && Notification.permission !== "granted") await Notification.requestPermission();
      pref("notify", e.target.checked ? "on" : "off");
    } });
    const release = select(RELEASE_KEYS, pref("keys.release") || "ctrl+shift+f12", { id: "s-release", onchange: e => pref("keys.release", e.target.value) });
    const c = state.core || {};
    clear(el, h("div", { class: "cols" }, h("div", { class: "main" },
      h("div", { class: "card" }, h("h2", {}, "View"), h("div", { class: "form" },
        h("label", { for: "s-theme" }, "Theme"), theme,
        h("label", { for: "s-notify" }, "Desktop notifications"), notify, h("div", { class: "hint" }, "when this tab is in the background: transfers done, line dropped, RING"),
        h("label", { for: "s-release" }, "Release the keyboard"), release,
        h("div", { class: "hint" }, "a terminal or remote screen takes every key (Esc too) while it has them; this key or a click outside gives them back"))),
      h("div", { class: "card" }, h("h2", {}, "Access (tokens)"), tokens)),
    h("div", { class: "side" }, h("div", { class: "card" }, h("h2", {}, "Core"), h("dl", { class: "facts" },
      h("dt", {}, "State"), h("dd", { class: "mono" }, c.state_dir || ""), h("dt", {}, "Downloads"), h("dd", { class: "mono" }, c.download_dir || ""),
      h("dt", {}, "Transfer log"), h("dd", { class: "mono" }, c.xferlog || ""), h("dt", {}, "Started"), h("dd", {}, when(c.started)))))));
    draw();
  },
});
