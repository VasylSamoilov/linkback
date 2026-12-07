// SPDX-License-Identifier: GPL-2.0-or-later
// Copyright 2026 Vasyl Samoilov
// The Files page (the start page): this computer | the peer, side by side, with the copy progress docked
// under the panes.
import {
  act, api, ask, bytes, clear, confirmBox, fail, fileUrl, go, h, human, isoShort, laplinkTask, lineStrip, live, on, page, pref,
  select, state, taskLabel, toast, upload, duration,
} from "./app.js";

const L = { local: true, path: pref("local.path") || null, items: [], sel: new Set(), cur: 0, sort: ["name", false], free: null, sep: "/", parent: null };
const R = { local: false, path: null, drives: [], items: [], sel: new Set(), cur: 0, sort: ["name", false], free: null, parent: null, task: null, error: "" };
let active = L, root = null, refs = {};
const progress = new Map();        // transfer id -> the last progress event

function files(t) { return t && t.files !== false && t.kind === "laplink" && t.state !== "failed"; }
function peerTask() { return laplinkTask(t => t.files !== false); }
function ready(t) { return t && ["connected", "busy"].includes(t.state); }
function joinRemote(dir, name) { return dir.endsWith("\\") ? dir + name : dir + "\\" + name; }
function joinLocal(dir, name) { return dir.endsWith(L.sep) ? dir + name : dir + L.sep + name; }
function full(side, name) { return side.local ? joinLocal(side.path, name) : joinRemote(side.path, name); }

function sorted(side) {
  const [key, desc] = side.sort;
  const items = side.local && pref("hidden") !== "on" ? side.items.filter(i => !i.name.startsWith(".")) : [...side.items];
  items.sort((a, b) => {
    if (a.dir !== b.dir) return a.dir ? -1 : 1;
    let x = a[key], y = b[key];
    if (key === "name") { x = x.toLowerCase(); y = y.toLowerCase(); }
    const c = x < y ? -1 : x > y ? 1 : 0;
    return desc ? -c : c;
  });
  return items;
}

async function loadLocal(path) {
  try {
    const r = await api("GET", "/api/local/list" + (path || L.path ? "?path=" + encodeURIComponent(path || L.path) : ""));
    if (r.path !== L.path) { L.sel.clear(); L.cur = 0; }
    Object.assign(L, { path: r.path, items: r.items, free: r.free, sep: r.sep, parent: r.parent });
    pref("local.path", r.path);
  } catch (e) { fail(e); }
  renderPane(L);
}
async function loadRemote(path) {
  const t = peerTask();
  if (!ready(t)) { renderPane(R); return; }
  const seq = R.seq = (R.seq || 0) + 1;          // only the latest request shows (they overlap on a slow link)
  R.listing = true;
  try {
    if (R.task !== t.id || !R.drives.length) {
      if (R.task !== t.id || !R.drivesP) { R.task = t.id; R.drivesP = act(t.id, "drives"); R.path = null; }
      const drives = await R.drivesP;
      if (R.task === t.id) R.drives = drives;
    }
    path = path || R.path || (R.drives[0] && R.drives[0].root) || "C:\\";
    const r = await act(t.id, "list", { path });
    if (seq !== R.seq) return;
    if (r.path !== R.path) { R.sel.clear(); R.cur = 0; }
    Object.assign(R, { path: r.path, items: r.items, free: r.free, parent: r.parent, error: "" });
  } catch (e) { if (seq !== R.seq) return; R.error = e.message; R.drivesP = null; fail(e); }
  finally { if (seq === R.seq) R.listing = false; }
  renderPane(R);
}
function refresh() { loadLocal(); loadRemote(); }

function open(side, item) {
  if (!item) return;
  if (item.up) return side.local ? loadLocal(side.parent) : loadRemote(side.parent || side.path);
  if (item.dir) return side.local ? loadLocal(full(side, item.name)) : loadRemote(full(side, item.name));
}
function selected(side) {
  return side.items.filter(i => side.sel.has(i.name));
}

// ---- rendering
function build(el) {
  const t = () => peerTask();
  refs.cp = select([], "", { "aria-label": "Remote names codepage", onchange: async e => {
    try { await act(t().id, "codepage", { name: e.target.value }); loadRemote(); } catch (err) { fail(err); } } });
  refs.compress = h("input", { type: "checkbox", onchange: async e => {
    const tk = t();
    if (tk && tk.caps.includes("compress_live")) { try { await act(tk.id, "compress", { on: e.target.checked }); } catch (err) { fail(err); } }
  } });
  const b = (text, fn, kind, title) => h("button", { type: "button", class: kind || "", title, onclick: () => Promise.resolve().then(fn).catch(fail) }, text);
  refs.buttons = {
    put: b("Copy →", () => copy(L, false), "primary", "F5: copy the marked files to the other side"),
    get: b("← Copy", () => copy(R, false), "", "F5 in the right pane"),
    mput: b("Move →", () => copy(L, true), "", "F6"),
    mget: b("← Move", () => copy(R, true), "", "F6 in the right pane"),
    rename: b("Rename", () => rename(), "", "Shift+F6"),
    mkdir: b("New folder", () => mkdir(), "", "F7"),
    del: b("Delete", () => del(), "danger", "F8"),
    attrib: b("Attributes", () => attrib(), "", "LLRA: read-only, hidden, system, archive"),
    print: b("Print", () => printFile(), "", "LLRA: a file of this computer to the palmtop's printer"),
    sizes: b("Read sizes", () => readSizes(), "", "Zaurus: read the size of each listed file (one request a file; Cancel stops it)"),
  };
  refs.uploadInput = h("input", { type: "file", multiple: true, hidden: true, onchange: e => uploadFiles(e.target.files) });
  const toolbar = h("div", { class: "toolbar" }, Object.values(refs.buttons),
    h("div", { class: "grow" }),
    h("label", {}, "Remote names", refs.cp),
    h("label", { title: "LZS compression of copies (LLRA sets it when connecting)" }, refs.compress, "Compress"),
    h("button", { type: "button", class: "icon", "aria-label": "Refresh both panes", title: "Refresh", onclick: refresh }, "⟳"));
  refs.L = paneDom(L, "This computer");
  refs.R = paneDom(R, "Other computer");
  clear(el, toolbar, h("div", { class: "panes" }, refs.L.el, refs.R.el), refs.uploadInput);
  el.addEventListener("keydown", keys);
}

function paneDom(side, title) {
  const d = {};
  d.title = h("strong", {}, title);
  d.path = h("input", { class: "path", "aria-label": title + " path", onkeydown: e => {
    if (e.key === "Enter") { e.preventDefault(); e.stopPropagation(); side.local ? loadLocal(d.path.value) : loadRemote(d.path.value); }
  } });
  d.up = h("button", { type: "button", class: "small", "aria-label": "Up one folder", title: "Up (Backspace)", onclick: () => open(side, { up: true }) }, "↑");
  d.extra = h("span", { class: "row" });
  if (side.local) {
    d.extra.append(
      h("button", { type: "button", class: "small", title: "Upload files from this browser into this folder", onclick: () => refs.uploadInput.click() }, "Upload…"),
      h("button", { type: "button", class: "small", title: "Download the marked files to this browser", onclick: downloadFiles }, "Download"));
  } else {
    d.drive = select([], "", { "aria-label": "Drive", onchange: e => loadRemote(e.target.value) });
    d.extra.append(d.drive);
  }
  const cols = side.local ? [["name", "Name"], ["size", "Size", "num"], ["mtime", "Date"]]
    : [["name", "Name"], ["size", "Size", "num"], ["mtime", "Date"], ["attr", "Attr"]];
  d.head = h("tr", {}, cols.map(([k, t, c]) => h("th", { class: c || "", scope: "col", onclick: () => {
    side.sort = [k, side.sort[0] === k ? !side.sort[1] : false]; renderPane(side);
  } }, t)));
  d.body = h("tbody");
  d.table = h("table", { class: "list" }, h("thead", {}, d.head), d.body);
  d.scroll = h("div", { class: "scroll", tabindex: 0, onfocus: () => setActive(side) }, d.table);
  d.foot = h("div", { class: "pane-foot" });
  d.msg = h("div", { class: "empty", hidden: true });
  d.el = h("section", { class: "pane", "aria-label": title, onclick: () => setActive(side) },
    h("div", { class: "pane-head" }, d.title, d.extra, d.up, d.path), d.msg, d.scroll, d.foot);
  return d;
}

function setActive(side) {
  active = side;
  refs.L.el.classList.toggle("active", side === L);
  refs.R.el.classList.toggle("active", side === R);
}

function renderPane(side) {
  if (!refs.L) return;
  const d = side.local ? refs.L : refs.R;
  const t = peerTask();
  if (!side.local) {
    d.title.textContent = t ? (t.peer || taskLabel(t)) : "Other computer";
    if (!ready(t)) {
      d.msg.hidden = false;
      d.scroll.hidden = true;
      clear(d.msg, !t ? [h("p", {}, "Not connected."), h("button", { type: "button", class: "primary", onclick: () => go("connect") }, "Connect…")]
        : t.state === "connecting" ? h("p", {}, t.text || "Connecting…")
          : [h("p", { class: "error" }, t.text || t.state), h("button", { type: "button", onclick: () => go("connect") }, "Connections…")]);
      clear(d.foot);
      d.path.value = "";
      return;
    }
    d.msg.hidden = true;
    d.scroll.hidden = false;
    clear(d.drive, R.drives.map(dr => h("option", { value: dr.root, selected: R.path && R.path.toUpperCase().startsWith(dr.letter + ":") }, dr.text)));
  }
  d.path.value = side.path || "";
  const items = sorted(side);
  const rows = [];
  if (side.parent || (!side.local && side.path && side.path.length > 3)) rows.push({ name: "..", dir: true, up: true });
  rows.push(...items);
  side.rows = rows;
  side.cur = Math.min(side.cur, Math.max(0, rows.length - 1));
  clear(d.body, rows.map((it, i) => {
    const tr = h("tr", { class: (it.dir ? "dir" : "") + (side.sel.has(it.name) && !it.up ? " sel" : "") + (i === side.cur && active === side ? " cursor" : ""),
      onclick: e => clickRow(side, i, e), ondblclick: () => open(side, it) },
      h("td", { class: "name" }, h("span", { class: "dirmark", "aria-hidden": "true" }, it.dir ? "▸" : ""), it.name),
      h("td", { class: "num" }, it.dir ? "" : bytes(it.size)),
      h("td", {}, it.up ? "" : isoShort(it.mtime)),
      side.local ? null : h("td", {}, it.up ? "" : (it.attr_text || "").replace(/-/g, " ").trim()));
    return tr;
  }));
  const sel = selected(side);
  const size = sel.reduce((s, i) => s + (i.dir ? 0 : i.size), 0);
  const pt = side.local ? null : peerTask();
  clear(d.foot, h("span", {}, `${items.length} items`), sel.length ? h("span", {}, `${sel.length} marked, ${human(size)}`) : null,
    side.free !== null && side.free !== undefined ? h("span", {}, `${human(side.free)} free`) : null,
    pt ? lineStrip(pt) : null,
    side.local ? h("label", { class: "grow", style: { textAlign: "right" }, title: "Show dot files" }, h("input", {
      type: "checkbox", checked: pref("hidden") === "on", onchange: e => { pref("hidden", e.target.checked ? "on" : "off"); renderPane(L); } }), " hidden files") : null);
  updateTools();
}

function clickRow(side, i, e) {
  setActive(side);
  const it = side.rows[i];
  if (!it || it.up) { side.cur = i; renderPane(side); return; }
  if (e.shiftKey) {
    const [a, b] = [Math.min(side.cur, i), Math.max(side.cur, i)];
    for (let k = a; k <= b; k++) if (!side.rows[k].up) side.sel.add(side.rows[k].name);
  } else if (e.ctrlKey || e.metaKey) {
    side.sel.has(it.name) ? side.sel.delete(it.name) : side.sel.add(it.name);
  } else {
    side.sel = new Set([it.name]);
  }
  side.cur = i;
  renderPane(side);
}

function updateTools() {
  const t = peerTask(), ok = ready(t), caps = (t && t.caps) || [];
  const B = refs.buttons;
  B.put.disabled = B.mput.disabled = !ok || !L.sel.size;
  B.get.disabled = B.mget.disabled = !ok || !R.sel.size;
  B.rename.disabled = selected(active).length !== 1 || (!active.local && !ok);
  B.mkdir.disabled = !active.local && !ok;
  B.del.disabled = !selected(active).length || (!active.local && !ok);
  B.attrib.hidden = !caps.includes("attrib");
  B.attrib.disabled = !ok || !R.sel.size;
  B.print.hidden = !caps.includes("print");
  B.print.disabled = !ok || selected(L).filter(i => !i.dir).length !== 1;
  B.sizes.hidden = !caps.includes("sizes");
  B.sizes.disabled = !ok || !R.items.some(i => !i.dir && i.size === null);
  const cps = (t && t.codepages) || [];
  if (refs.cp.options.length !== cps.length) clear(refs.cp, cps.map(c => h("option", { value: c }, c)));
  refs.cp.value = t ? t.params.codepage : "";
  refs.cp.disabled = !ok;
  refs.compress.checked = !!(t && (t.compress ?? t.params.compress));
  refs.compress.disabled = !(ok && caps.includes("compress_live"));
}

// ---- actions
async function copy(src, move) {
  const t = peerTask();
  if (!ready(t)) throw new Error("connect first");
  const sel = selected(src);
  if (!sel.length) throw new Error("mark files or folders first");
  const dst = src === L ? R : L;
  const r = await act(t.id, "copy", { direction: src === L ? "put" : "get", sources: sel.map(i => full(src, i.name)), target: dst.path, move });
  if (r && r.prompt) toast("some of these exist there already: answer the question", "warn", 3000);
  src.sel.clear();
  renderPane(src);
}
async function rename() {
  const side = active, it = selected(side)[0];
  if (!it) return;
  const v = await ask("Rename", [{ key: "name", label: "New name", value: it.name }], "Rename",
    side.local ? null : "Names DOS cannot hold become 8.3 names.");
  if (!v || !v.name.trim() || v.name === it.name) return;
  if (side.local) { await api("POST", "/api/local/rename", { path: full(side, it.name), name: v.name.trim() }); loadLocal(); }
  else { await act(peerTask().id, "rename", { path: full(side, it.name), name: v.name.trim() }); loadRemote(); }
}
async function mkdir() {
  const side = active;
  const v = await ask("New folder", [{ key: "name", label: "Name" }], "Create");
  if (!v || !v.name.trim()) return;
  if (side.local) { await api("POST", "/api/local/mkdir", { path: side.path, name: v.name.trim() }); loadLocal(); }
  else { await act(peerTask().id, "mkdir", { path: side.path, name: v.name.trim() }); loadRemote(); }
}
async function del() {
  const side = active, sel = selected(side);
  if (!sel.length) return;
  const dirs = sel.filter(i => i.dir).length;
  if (!(await confirmBox("Delete", `Delete ${sel.length === 1 ? "“" + sel[0].name + "”" : sel.length + " items"} from ${side.local ? "this computer" : taskLabel(peerTask())}?` +
    (dirs ? " Folders are deleted with everything in them." : ""), "Delete", "danger"))) return;
  let r;
  if (side.local) r = await api("POST", "/api/local/delete", { paths: sel.map(i => full(side, i.name)) });
  else r = await act(peerTask().id, "delete", { items: sel.map(i => ({ path: full(side, i.name), dir: i.dir })) });
  if (r && r.errors && r.errors.length) toast("delete: " + r.errors.join("; "), "bad", 8000);
  side.sel.clear();
  side.local ? loadLocal() : loadRemote();
}
async function attrib() {
  const sel = selected(R);
  if (!sel.length) return;
  const a = sel[0].attr;
  const v = await ask("Attributes", [
    { key: "r", label: "Read-only", type: "check", value: a & 1 }, { key: "h", label: "Hidden", type: "check", value: a & 2 },
    { key: "s", label: "System", type: "check", value: a & 4 }, { key: "a", label: "Archive", type: "check", value: a & 0x20 }],
  "Apply", `Attributes of ${sel.length === 1 ? sel[0].name : sel.length + " items"}. LLRA has no request that sets a date; it is kept.`);
  if (!v) return;
  const bits = (v.r ? 1 : 0) | (v.h ? 2 : 0) | (v.s ? 4 : 0) | (v.a ? 0x20 : 0);
  await act(peerTask().id, "attrib", { items: sel.map(i => ({ path: full(R, i.name), attr: i.attr })), attr: bits });
  loadRemote();
}
async function printFile() {
  const it = selected(L).find(i => !i.dir);
  if (!it) throw new Error("mark one file of this computer");
  const v = await ask("Print on the palmtop", [{ key: "lpt", label: "Printer", type: "select", options: ["1", "2", "3"].map(n => [n, "LPT" + n]), value: "1" }],
    "Print", `“${it.name}” goes to the palmtop's printer as it is (printer codes included).`);
  if (!v) return;
  await act(peerTask().id, "print", { path: full(L, it.name), lpt: Number(v.lpt) });
}
async function readSizes() {
  const paths = R.items.filter(i => !i.dir && i.size === null).map(i => full(R, i.name));
  if (!paths.length) { toast("all sizes are known", "ok", 2500); return; }
  await act(peerTask().id, "sizes", { paths });
}
async function uploadFiles(list) {
  for (const f of list) {
    try {
      const url = `/api/local/file?path=${encodeURIComponent(L.path)}&name=${encodeURIComponent(f.name)}`;
      try { await upload(url, f); }
      catch (e) {
        if (e.status !== 409 || !(await confirmBox("Replace", `${f.name} exists in ${L.path}. Replace it?`, "Replace"))) throw e;
        await upload(url + "&overwrite=1", f);
      }
      toast(`uploaded ${f.name}`, "ok", 2500);
    } catch (e) { fail(e); }
  }
  refs.uploadInput.value = "";
  loadLocal();
}
function downloadFiles() {
  const sel = selected(L).filter(i => !i.dir);
  if (!sel.length) { toast("mark files of this computer to download", "warn"); return; }
  for (const it of sel) {
    const a = h("a", { href: fileUrl(full(L, it.name)), download: it.name });
    document.body.append(a); a.click(); a.remove();
  }
}

// ---- keyboard (as the Tk window: Tab, Enter, Backspace, Ins, F5-F8)
function keys(e) {
  if (e.target.closest("input, select, textarea, dialog") || document.querySelector("dialog[open]")) return;
  const side = active, rows = side.rows || [];
  const run = fn => { e.preventDefault(); Promise.resolve().then(fn).catch(fail); };
  switch (e.key) {
    case "Tab": run(() => { setActive(side === L ? R : L); renderPane(L); renderPane(R); }); break;
    case "ArrowDown": run(() => { side.cur = Math.min(rows.length - 1, side.cur + 1); renderPane(side); }); break;
    case "ArrowUp": run(() => { side.cur = Math.max(0, side.cur - 1); renderPane(side); }); break;
    case "Enter": run(() => open(side, rows[side.cur])); break;
    case "Backspace": run(() => open(side, { up: true })); break;
    case "Insert": case " ": run(() => {
      const it = rows[side.cur];
      if (it && !it.up) side.sel.has(it.name) ? side.sel.delete(it.name) : side.sel.add(it.name);
      side.cur = Math.min(rows.length - 1, side.cur + 1);
      renderPane(side);
    }); break;
    case "a": if (e.ctrlKey || e.metaKey) run(() => { side.sel = new Set(side.items.map(i => i.name)); renderPane(side); }); break;
    case "F5": run(() => copy(side, false)); break;
    case "F6": run(() => e.shiftKey ? rename() : copy(side, true)); break;
    case "F7": run(mkdir); break;
    case "F8": case "Delete": run(del); break;
  }
}

// ---- the dock: the copy running now (or the last one)
function renderDock() {
  const dock = document.getElementById("dock");
  const t = peerTask();
  const ts = (t && t.transfers) || [];
  const cur = [...ts].reverse().find(x => x.state === "running" || x.state === "waiting") || ts[ts.length - 1];
  if (state.page !== "files" || !cur) { dock.hidden = true; return; }
  dock.hidden = false;
  const running = ["running", "waiting"].includes(cur.state) && live(t);
  const p = running ? (progress.get(cur.id) || cur) : cur;
  const sizes = cur.title === "Sizes";            // Read sizes: counted in files, no bytes
  const read = running ? p.file_no : (cur.steps || []).filter(s => s.state === "done").length;
  const pct = p.total ? Math.floor(100 * p.done / p.total) : cur.state === "done" ? 100 : p.files ? Math.floor(100 * read / p.files) : 0;
  const bar = h("div", { class: "bar" }, h("div", { style: { width: pct + "%" } }));
  const figs = [pct + "%", p.speed ? bytes(Math.round(p.speed)) + " cps" : null, p.ratio ? "LZS " + p.ratio.toFixed(1) + ":1" : null,
    running && p.eta ? "ETA " + duration(p.eta) : null, !running ? `${cur.state} in ${duration(p.elapsed)}` : null].filter(Boolean).join(" · ");
  const file = sizes ? (running && p.file ? `${read}/${p.files} ${p.file}` : `${read}/${p.files}`)
    : running && p.file ? `${p.file} (${p.file_no} of ${p.files})` : `${p.files} file(s), ${human(p.total)}`;
  const failed = (cur.steps || []).filter(s => s.state === "failed");
  clear(dock, h("div", { class: "line" }, h("span", {}, cur.title), h("span", { class: "mono" }, file), bar, h("span", { class: "figures" }, figs),
    running ? h("button", { type: "button", class: "danger small", onclick: () => act(t.id, "cancel", { transfer: cur.id }).catch(fail) }, "Cancel")
      : h("button", { type: "button", class: "small", "aria-label": "Hide", onclick: () => { dock.hidden = true; } }, "×")),
  failed.length ? h("div", { class: "line bad" }, failed.slice(0, 3).map(s => `${s.name}: ${s.error}`).join(" · ")) : null);
}

page("files", {
  show(el) {
    if (!root) { root = el; build(el); setActive(L); }
    renderPane(R);
    if (!L.path || !L.items.length) loadLocal(); else renderPane(L);
    const t = peerTask();
    if (ready(t) && (R.task !== t.id || !R.items.length)) loadRemote();
    renderDock();
  },
});

on("snapshot", () => { if (state.page === "files") { refresh(); renderDock(); } });
on("current", t => { if (t.kind === "laplink" && t.id !== R.task) { R.drives = []; R.drivesP = null; R.items = []; R.path = null; if (state.page === "files") loadRemote(); } });
on("task", t => {
  const p = peerTask();
  if (!p || t.id !== p.id) { if (state.page === "files") renderPane(R); return; }
  if (state.page !== "files") return;
  // not on every task update (a Zaurus updates its text while busy): only when nothing is listed or listing
  if (ready(p) && (R.task !== p.id || (!R.path && !R.error && !R.listing))) loadRemote(); else renderPane(R);
  renderDock();
});
on("event", ev => {
  if (ev.kind === "progress" && ev.transfer) { progress.set(ev.transfer, ev); if (state.page === "files") renderDock(); }
  if (state.page !== "files") return;
  const p = peerTask();
  if (ev.kind === "transfer-end" && p && ev.task === p.id) { loadLocal(); loadRemote(); }
  if (ev.kind === "local") loadLocal();
});
