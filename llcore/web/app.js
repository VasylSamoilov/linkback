// SPDX-License-Identifier: GPL-2.0-or-later
// Copyright 2026 Vasyl Samoilov
// The web interface: a client of the core. The core runs every task and keeps all status and events; this
// page streams them (one websocket: a snapshot, then live messages) and sends actions as REST requests.
// It keeps nothing of its own but view preferences (localStorage).

export const state = {
  tasks: new Map(), screens: new Map(), events: [], prompts: new Map(), lights: new Map(), core: null,
  current: { laplink: null, terminal: null }, page: null, ws: null, online: false, seq: 0,
};
const listeners = {};
export function on(type, fn) { (listeners[type] ||= []).push(fn); }
function emit(type, data) { for (const fn of listeners[type] || []) { try { fn(data); } catch (e) { console.error(e); } } }

// ---- DOM
export function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "class") el.className = v;
    else if (k === "dataset") Object.assign(el.dataset, v);
    else if (k === "style") Object.assign(el.style, v);
    else if (k === "value" || k === "checked" || k === "selected" || k === "disabled" || k === "hidden") el[k] = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat(Infinity)) {
    if (kid === null || kid === undefined || kid === false) continue;
    el.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
  return el;
}
export function clear(el, ...kids) { el.replaceChildren(...kids.flat(Infinity).filter(k => k !== null && k !== undefined && k !== false)); return el; }
export function select(options, value, attrs) {
  return h("select", attrs, options.map(o => {
    const [v, t] = Array.isArray(o) ? o : [o, o];
    return h("option", { value: v, selected: String(v) === String(value) }, t);
  }));
}

// ---- formatting
export function bytes(n) {
  if (n === null || n === undefined) return "";
  return Number(n).toLocaleString("en-US");
}
export function human(n) {
  if (n === null || n === undefined) return "";
  const u = ["bytes", "KB", "MB", "GB"]; let i = 0;
  while (n >= 1024 && i < 3) { n /= 1024; i++; }
  return i ? n.toFixed(1) + " " + u[i] : n + " bytes";
}
export function duration(s) {
  if (s === null || s === undefined || !isFinite(s)) return "";
  s = Math.round(s); const m = Math.floor(s / 60);
  return m >= 60 ? `${Math.floor(m / 60)}:${String(m % 60).padStart(2, "0")}:${String(s % 60).padStart(2, "0")}` : `${m}:${String(s % 60).padStart(2, "0")}`;
}
export function when(ts) {
  if (!ts) return "";
  const d = new Date(ts * 1000), p = n => String(n).padStart(2, "0");
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}
export function isoShort(s) { return s ? String(s).replace("T", " ").slice(0, 16) : ""; }

// ---- REST
export class ApiError extends Error { constructor(status, text) { super(text); this.status = status; } }
export async function api(method, path, body, raw) {
  const opts = { method, headers: {}, credentials: "same-origin" };
  if (raw !== undefined) { opts.body = raw; opts.headers["Content-Type"] = "application/octet-stream"; }
  else if (body !== undefined) { opts.body = JSON.stringify(body); opts.headers["Content-Type"] = "application/json"; }
  const r = await fetch(path, opts);
  let data = null;
  try { data = await r.json(); } catch (e) { data = null; }
  if (!r.ok) {
    if (r.status === 401 && path !== "/api/auth/state") showLogin();
    throw new ApiError(r.status, (data && data.error) || r.statusText);
  }
  return data;
}
const opWaiters = new Map(), opDone = new Map();
export async function act(task, action, args = {}) {
  const r = (await api("POST", `/api/tasks/${task}/${action}`, args)).result;
  if (r && r.pending && r.op) {
    if (opDone.has(r.op)) return opResult(opDone.get(r.op));
    return new Promise((resolve, reject) => opWaiters.set(r.op, { resolve, reject }));
  }
  return r;
}
function opResult(m) { if (!m.ok) throw new ApiError(409, m.error); return m.result; }
export function upload(url, file, onprogress) {
  return new Promise((resolve, reject) => {
    const x = new XMLHttpRequest();
    x.open("PUT", url);
    x.setRequestHeader("Content-Type", "application/octet-stream");
    x.upload.onprogress = e => onprogress && onprogress(e.loaded, e.total);
    x.onload = () => {
      let d = null; try { d = JSON.parse(x.responseText); } catch (e) { /* not JSON */ }
      if (x.status >= 200 && x.status < 300) resolve(d); else reject(new ApiError(x.status, (d && d.error) || x.statusText));
    };
    x.onerror = () => reject(new ApiError(0, "upload failed"));
    x.send(file);
  });
}
export function fileUrl(path) { return "/api/local/file?path=" + encodeURIComponent(path); }

// ---- toasts, notifications, dialogs
export function toast(text, kind = "", ms = 5000) {
  const t = h("div", { class: "toast " + kind, role: kind === "bad" ? "alert" : "status" }, text);
  document.getElementById("toasts").append(t);
  setTimeout(() => t.remove(), ms);
  if (document.hidden && pref("notify") === "on" && "Notification" in window && Notification.permission === "granted") {
    try { new Notification("linkback", { body: text }); } catch (e) { /* not allowed here */ }
  }
}
export function fail(e) { toast(e.message || String(e), "bad", 8000); }

export function dialog(title, body, buttons) {
  // buttons: [{text, value, kind, primary}] -> Promise(value); the form's fields are read by the caller
  return new Promise(resolve => {
    const d = h("dialog", { "aria-label": title });
    const form = h("form", { method: "dialog" }, h("h2", {}, title), body,
      h("div", { class: "buttons" }, buttons.map(b => h("button", {
        type: b.primary ? "submit" : "button", class: b.kind || (b.primary ? "primary" : ""), value: b.value,
        onclick: b.primary ? null : () => { d.close(); done(b.value); } }, b.text))));
    form.addEventListener("submit", e => { e.preventDefault(); const p = buttons.find(b => b.primary); d.close(); done(p ? p.value : true); });
    let finished = false;
    const done = v => { if (finished) return; finished = true; setTimeout(() => d.remove(), 0); resolve(v); };
    d.addEventListener("close", () => done(null));
    d.append(form);
    document.body.append(d);
    d.showModal();
    d._close = v => { d.close(); done(v); };
  });
}
export async function ask(title, fields, ok = "OK", intro) {
  // fields: [{key, label, type: text|password|number|check|select|textarea, value, options, hint}] -> {key: value} | null
  // (or {key, label, el}: a ready control with a value, its first control's id "f-" + key)
  // ok: the button's text, or buttons [{text, value, primary}] after Cancel: then the answer has button: its value
  const inputs = {};
  const rows = fields.map(f => {
    let el;
    if (f.el) el = f.el;
    else if (f.type === "check") el = h("input", { type: "checkbox", checked: !!f.value, id: "f-" + f.key });
    else if (f.type === "select") el = select(f.options, f.value, { id: "f-" + f.key });
    else if (f.type === "textarea") el = h("textarea", { id: "f-" + f.key, value: f.value ?? "" });
    else el = h("input", { type: f.type || "text", id: "f-" + f.key, value: f.value ?? "", autocomplete: "off", list: f.list });
    inputs[f.key] = el;
    return [h("label", { for: "f-" + f.key }, f.label), el, f.hint ? h("div", { class: "hint" }, f.hint) : null];
  });
  const body = h("div", {}, intro ? h("p", { class: "muted" }, intro) : null, h("div", { class: "form" }, rows));
  setTimeout(() => { const first = Object.values(inputs)[0]; if (first) first.focus(); }, 0);
  const v = await dialog(title, body, [{ text: "Cancel", value: null }, ...(Array.isArray(ok) ? ok : [{ text: ok, value: true, primary: true }])]);
  if (!v) return null;
  const out = Array.isArray(ok) ? { button: v } : {};
  for (const f of fields) {
    const el = inputs[f.key];
    out[f.key] = f.type === "check" ? el.checked : f.type === "number" ? Number(el.value) : el.value;
  }
  return out;
}
export async function confirmBox(title, text, ok = "OK", kind = "primary") {
  return !!(await dialog(title, h("p", {}, text), [{ text: "Cancel", value: null }, { text: ok, value: true, primary: true, kind }]));
}

// ---- preferences (the only things this page keeps)
export { applyTheme };
// the key that releases the keyboard a remote screen has captured (pref keys.release): keys no remote needs
export const RELEASE_KEYS = [["ctrl+shift+f12", "Ctrl+Shift+F12"], ["ctrl+shift+f11", "Ctrl+Shift+F11"], ["ctrl+shift+end", "Ctrl+Shift+End"],
  ["none", "none (a click outside the screen)"]];
export function pref(key, value) {
  try {
    if (value === undefined) return localStorage.getItem("llcore." + key);
    localStorage.setItem("llcore." + key, value);
  } catch (e) { /* private window */ }
  return value;
}
function applyTheme() {
  // dark (the approved mockups) unless light or the system's choice was picked
  const t = pref("theme") || "dark";
  if (t === "light" || t === "dark") document.documentElement.dataset.theme = t;
  else delete document.documentElement.dataset.theme;
}

// ---- tasks and sessions
export const DONE = ["closed", "failed", "interrupted"];
export function live(t) { return t && !DONE.includes(t.state); }
export function taskLabel(t) {
  if (!t) return "";
  return t.title || `task ${t.id}`;
}
export function ledClass(st) {
  return { connected: "on", busy: "act", connecting: "act", starting: "act", error: "err", failed: "err", disconnected: "err" }[st] || "";
}
// ---- the line and its flow control: the core's line_text and flow state (retroterm/flow.py), live from
// the "line" messages; hardware hold and XON/XOFF each have their light
export const FLOWS = [["none", "none"], ["rtscts", "RTS/CTS"], ["dsrdtr", "DSR/DTR"], ["xonxoff", "XON/XOFF"],
  ["rtscts+xonxoff", "RTS/CTS + XON/XOFF"], ["dsrdtr+xonxoff", "DSR/DTR + XON/XOFF"]];
export function flowState(t) {
  const m = state.lights.get(t.id);
  return (m && m.flow !== undefined ? m.flow : t.flow) || null;
}
export function flowLeds(f) {
  return [!f || !f.hw ? "" : f.held ? "err" : "on", !f || !f.soft || f.suspended ? "" : f.paused || f.stalled ? "err" : "on"];
}
function fillStrip(el, t) {
  const f = flowState(t), [hw, sw] = flowLeds(f);
  const led = (cls, name, title) => h("span", { class: "flowled", title }, h("span", { class: "led " + cls, "aria-hidden": "true" }), name);
  clear(el, h("span", { class: "mono" }, t.line_text || ""), f ? [f.hw ? led(hw, "HOLD", "hardware flow control: lit red while our output is held") : null,
    f.soft ? led(sw, "XOFF", f.soft === "ours" ? "XON/XOFF (ours): red while paused by XOFF" : "XON/XOFF (the serial driver's): red when output is not draining") : null,
    f.hw || f.soft ? h("span", { class: "muted", role: "status" }, f.text || "") : null] : null);
}
export function lineStrip(t) {
  const el = h("div", { class: "linestrip", "data-task": t.id });
  fillStrip(el, t);
  return el;
}
function refreshStrips(id) {
  const t = state.tasks.get(id);
  if (t) for (const el of document.querySelectorAll(`.linestrip[data-task="${id}"]`)) fillStrip(el, t);
}
export function laplinkTask(filter) {
  const want = state.current.laplink;
  const ok = t => t && t.kind === "laplink" && (!filter || filter(t));
  if (ok(state.tasks.get(want))) return state.tasks.get(want);
  return [...state.tasks.values()].reverse().find(t => ok(t) && live(t)) || null;
}
export function terminalTask() {
  const t = state.tasks.get(state.current.terminal);
  if (t && t.kind === "terminal") return t;
  return [...state.tasks.values()].reverse().find(x => x.kind === "terminal" && live(x)) || null;
}
export function choose(t) {
  if (t.kind === "laplink") state.current.laplink = t.id; else state.current.terminal = t.id;
  pref("current." + t.kind, t.id);
  emit("current", t);
  renderTabs();
}
function homePage(t) {
  if (t.kind === "terminal") return "terminal";
  const k = t.params && t.params.kind;
  if (k === "ll6") return "remote";
  if (k === "tcport" && t.params.role === "serve") return "server";
  return "files";
}
function renderTabs() {
  const el = document.getElementById("tabs");
  if (!state.online && !state.tasks.size) { clear(el); return; }
  const tabs = [...state.tasks.values()].filter(t => live(t) || t.state === "failed").map(t => {
    const on = state.current[t.kind] === t.id && ((t.kind === "terminal") === (state.page === "terminal"));
    return h("div", { class: "tab" + (on ? " on" : ""), role: "tab", "aria-selected": on ? "true" : "false", tabindex: 0,
      title: t.text || "", onclick: () => { choose(t); go(homePage(t)); },
      onkeydown: e => { if (e.key === "Enter") { choose(t); go(homePage(t)); } } },
      h("span", { class: "led " + ledClass(t.state), "aria-hidden": "true" }), h("span", { class: "label" }, taskLabel(t)),
      h("button", { type: "button", class: "x", "aria-label": "Close " + taskLabel(t), onclick: e => { e.stopPropagation(); closeTask(t); } }, "×"));
  });
  tabs.push(h("button", { type: "button", class: "tab add", onclick: () => go("connect") }, "+ Connect"));
  clear(el, tabs);
}
export async function closeTask(t) {
  if (live(t) && !(await confirmBox("Close the session", `Close ${taskLabel(t)}? The line is released.`, "Close", "danger"))) return;
  try { await api("DELETE", `/api/tasks/${t.id}?forget=1`); } catch (e) { fail(e); }
}

// ---- prompts: pending questions of the core, answered here or by any other client
let promptOpen = null;
async function showPrompts() {
  if (promptOpen) return;
  const p = [...state.prompts.values()].sort((a, b) => a.id - b.id)[0];
  if (!p) return;
  promptOpen = p.id;
  const t = state.tasks.get(p.task);
  const left = h("span", { class: "muted" });
  const tick = setInterval(() => { left.textContent = p.deadline ? `default "${((p.labels && p.labels[p.default]) || p.default) ?? "refuse"}" in ${Math.max(0, Math.round(p.deadline - Date.now() / 1000))} s` : ""; }, 500);
  let body, buttons;
  if (p.kind === "files") {
    const input = h("input", { type: "file", multiple: true });
    const note = h("div", { class: "muted" });
    body = h("div", { class: "xfer" }, h("p", {}, p.text), h("label", {}, "Files from this browser: ", input), note, left);
    buttons = [{ text: "Refuse", value: "refuse", kind: "danger" }, { text: "Send", value: "send", primary: true }];
    const v = await dialog(`${taskLabel(t)}: files to send`, body, buttons);
    if (v === "send" && input.files.length && state.prompts.has(p.id)) {
      const names = [];
      try {
        for (const f of input.files) {
          note.textContent = "uploading " + f.name;
          const r = await upload(`/api/uploads/${p.task}/${encodeURIComponent(f.name)}`, f);
          names.push(r.name);
        }
        await api("POST", `/api/prompts/${p.id}`, { answer: names });
      } catch (e) { fail(e); }
    } else if (state.prompts.has(p.id) && v !== null) {
      try { await api("POST", `/api/prompts/${p.id}`, { answer: null }); } catch (e) { fail(e); }
    }
  } else if (p.info && p.labels) {
    // a copy's file that exists: both files, then this file / all the rest side by side
    const i = p.info, opts = p.options || [], L = p.labels;
    const stamp = f => f && (f.size !== null || f.mtime) ? [f.size !== null && f.size !== undefined ? human(f.size) : "",
      f.mtime ? new Date(f.mtime * 1000).toLocaleString() : "date not known"].filter(Boolean).join(" · ") : "an earlier file of this copy";
    const pick = v => e => { const d = e.target.closest("dialog"); if (d && d._close) d._close(v); };
    const btn = o => opts.includes(o) ? h("button", { type: "button", class: o === p.default ? "primary" : "", onclick: pick(o) }, L[o] || o) : h("span");
    const rows = [["overwrite", "overwrite-all"], [null, "older-all"], ["skip", "skip-all"], ["rename", "rename-all"], ["resume", "resume-all"]]
      .filter(([a, b]) => opts.includes(a) || opts.includes(b));
    body = h("div", { class: "exists" },
      h("p", {}, h("strong", {}, i.name), ` already exists${i.of > 1 ? ` (${i.n} of ${i.of} that do)` : ""}.`),
      h("dl", { class: "facts" }, h("dt", {}, "There now"), h("dd", {}, stamp(i.existing)),
        h("dt", {}, "Copying"), h("dd", {}, stamp(i.source), i.newer ? h("span", { class: "muted" }, " (newer)") : null),
        i.keep_both ? [h("dt", {}, "Keep both as"), h("dd", { class: "mono" }, i.keep_both.split(/[\\/]/).pop())] : null),
      h("div", { class: "choices", role: "group", "aria-label": "What to do" },
        h("span", { class: "muted" }, "This file"), h("span", { class: "muted" }, i.of - i.n > 0 ? `It and the ${i.of - i.n} after it` : "All the rest"),
        rows.map(([a, b]) => [a ? btn(a) : h("span"), btn(b)])),
      left);
    const v = await dialog(`${taskLabel(t) || "Copy"}: the file exists`, body, [{ text: L.cancel || "Cancel", value: "cancel", kind: "danger" }]);
    if (v && state.prompts.has(p.id)) { try { await api("POST", `/api/prompts/${p.id}`, { answer: v }); } catch (e) { fail(e); } }
  } else {
    body = h("div", {}, h("p", {}, p.text), left);
    buttons = (p.options || []).map(o => ({ text: (p.labels && p.labels[o]) || o, value: o, primary: o === p.default }));
    const v = await dialog(taskLabel(t) || "Question", body, buttons);
    if (v && state.prompts.has(p.id)) { try { await api("POST", `/api/prompts/${p.id}`, { answer: v }); } catch (e) { fail(e); } }
  }
  clearInterval(tick);
  promptOpen = null;
  setTimeout(showPrompts, 50);
}
function closePromptDialog(id) {
  if (promptOpen !== id) return;
  for (const d of document.querySelectorAll("dialog[open]")) if (d._close) d._close(null);
}

// ---- the websocket
let wsDelay = 500;
function connect() {
  const ws = new WebSocket((location.protocol === "https:" ? "wss://" : "ws://") + location.host + "/api/ws");
  state.ws = ws;
  ws.onopen = () => { wsDelay = 500; };
  ws.onmessage = m => { try { handle(JSON.parse(m.data)); } catch (e) { console.error(e); } };
  ws.onclose = async () => {
    const was = state.online;
    state.online = false;
    setLinkState();
    if (was) toast("lost the core; reconnecting…", "warn", 3000);
    try {
      const s = await api("GET", "/api/auth/state");
      if (!s.logged_in) { showLogin(); return; }
    } catch (e) { /* the core is down: keep trying */ }
    setTimeout(connect, wsDelay);
    wsDelay = Math.min(wsDelay * 2, 8000);
  };
}
function handle(m) {
  switch (m.type) {
    case "snapshot":
      state.online = true;
      state.core = m.core;
      state.tasks = new Map(m.tasks.map(t => [t.id, t]));
      state.screens = new Map();
      for (const t of m.tasks) if (t.screen_state) state.screens.set(t.id, t.screen_state);
      state.events = m.events;
      state.prompts = new Map(m.prompts.map(p => [p.id, p]));
      state.seq = m.seq;
      for (const k of ["laplink", "terminal"]) {
        const id = Number(pref("current." + k));
        if (state.tasks.has(id)) state.current[k] = id;
      }
      setLinkState();
      renderTabs();
      emit("snapshot", m);
      showPrompts();
      break;
    case "event": {
      const ev = m.event;
      state.events.push(ev);
      if (state.events.length > 3000) state.events.splice(0, 1000);
      state.seq = ev.seq;
      if (ev.kind === "prompt") { state.prompts.set(ev.prompt.id, ev.prompt); showPrompts(); }
      if (ev.kind === "prompt-answered") { state.prompts.delete(ev.prompt); closePromptDialog(ev.prompt); }
      notifyEvent(ev);
      emit("event", ev);
      break;
    }
    case "task": {
      const old = state.tasks.get(m.task.id);
      state.tasks.set(m.task.id, m.task);
      if (!old) {
        if (!state.current[m.task.kind] || !live(state.tasks.get(state.current[m.task.kind]))) choose(m.task);
      }
      renderTabs();
      setLinkState();
      emit("task", m.task);
      break;
    }
    case "task-removed":
      state.tasks.delete(m.task);
      state.screens.delete(m.task);
      renderTabs();
      emit("task", { id: m.task, removed: true });
      break;
    case "screen":
      emit("screen", m);
      break;
    case "line":
      state.lights.set(m.task, m);
      refreshStrips(m.task);
      emit("line", m);
      break;
    case "op": {
      const w = opWaiters.get(m.op);
      opDone.set(m.op, m);
      if (opDone.size > 100) opDone.delete(opDone.keys().next().value);
      if (w) { opWaiters.delete(m.op); m.ok ? w.resolve(m.result) : w.reject(new ApiError(409, m.error)); }
      break;
    }
    case "bell":
      emit("bell", m);
      break;
  }
}
function notifyEvent(ev) {
  const t = state.tasks.get(ev.task);
  const who = t ? taskLabel(t) + ": " : "";
  if (ev.kind === "transfer-end") {
    if (ev.results) {
      const ok = ev.results.filter(r => r.ok).length;
      toast(who + (ev.text || `${ev.protocol} ${ev.direction}: ${ok} of ${ev.results.length} file(s)`), ok === ev.results.length ? "ok" : "bad");
    } else {
      toast(who + `${ev.title}: ${ev.ok} of ${ev.files} done` + (ev.state === "cancelled" ? ", cancelled" : "") +
        (ev.errors && ev.errors.length ? "; " + ev.errors[0].error : ""), ev.state === "done" ? "ok" : "bad");
    }
  } else if (ev.kind === "state" && ["error", "failed", "disconnected"].includes(ev.state)) {
    toast(who + (ev.text || ev.state), "bad", 8000);
  } else if (ev.kind === "state" && ev.state === "connected" && ev.text) {
    toast(who + ev.text, "ok", 3000);
  } else if (ev.kind === "message" && /\bRING\b|NO CARRIER|BUSY|CONNECT/.test(ev.text || "")) {
    toast(who + ev.text, /CONNECT/.test(ev.text) ? "ok" : "warn");
  } else if (ev.kind === "chat" && !ev.mine && state.page !== "chat") {
    toast(`${ev.who} says: ${ev.text}`, "", 8000);
  } else if (ev.kind === "error") {
    toast(who + ev.text, "bad", 8000);
  }
}
function setLinkState() {
  const el = document.getElementById("link-state");
  const led = el.querySelector(".led"), text = el.querySelector(".text");
  if (!state.online) { led.className = "led err"; text.textContent = "core offline"; return; }
  const t = state.page === "terminal" ? terminalTask() : laplinkTask();
  led.className = "led " + (t ? ledClass(t.state) : "on");
  const doing = t && t.state === "busy" && (t.caps || []).includes("sizes") && t.text;      // the Zaurus says what it does
  text.textContent = t ? `${taskLabel(t)} · ${doing || t.state}` : "core online";
  el.title = t && t.line_text ? t.line_text : "";
}

// ---- pages
const pages = {};
export function page(name, impl) { pages[name] = impl; }
export function go(name) { if (location.hash !== "#" + name) location.hash = name; else route(); }
function route() {
  const name = (location.hash || "#files").slice(1).split("/")[0] || "files";
  if (!pages[name]) { go("files"); return; }
  if (state.page && pages[state.page] && state.page !== name && pages[state.page].hide) pages[state.page].hide();
  for (const p of document.querySelectorAll(".page")) p.hidden = p.id !== "page-" + name;
  for (const a of document.querySelectorAll(".sections a")) a.classList.toggle("on", a.dataset.page === name);
  state.page = name;
  document.getElementById("dock").hidden = name !== "files";
  pages[name].show(document.getElementById("page-" + name));
  renderTabs();
  setLinkState();
}

function showLogin() {
  for (const p of document.querySelectorAll(".page")) p.hidden = p.id !== "page-login";
  document.querySelector(".sections").hidden = true;
  document.getElementById("dock").hidden = true;
  const form = document.getElementById("login-form");
  form.onsubmit = async e => {
    e.preventDefault();
    try {
      await api("POST", "/api/auth/cookie", { token: document.getElementById("login-token").value.trim() });
      location.reload();
    } catch (err) { document.getElementById("login-error").textContent = err.message; }
  };
}

function help() {
  const rows = [["Files", ""], ["Tab", "the other pane"], ["Enter", "open the folder"], ["Backspace", "up one folder"],
    ["Ins, Space", "mark / unmark"], ["Ctrl+A", "mark all"], ["F5", "copy to the other side"], ["F6", "move to the other side"],
    ["Shift+F6", "rename"], ["F7", "new folder"], ["F8, Del", "delete"], ["Screens", ""],
    ["click the screen", "keys go to the remote (the key bar has the ones the browser keeps)"],
    ["Ctrl+Shift+V", "paste text (encoded to the codepage)"], ["mouse wheel", "scrollback (terminal)"]];
  dialog("Keyboard", h("dl", { class: "facts" }, rows.map(([k, v]) => v ? [h("dt", {}, k), h("dd", {}, v)] : [h("dt", {}, h("strong", {}, k)), h("dd", {})])),
    [{ text: "Close", value: true, primary: true }]);
}

async function boot() {
  applyTheme();
  document.getElementById("theme-btn").onclick = () => {
    const dark = getComputedStyle(document.documentElement).colorScheme.includes("dark");
    pref("theme", dark ? "light" : "dark");
    applyTheme();
    emit("theme");
  };
  document.getElementById("help-btn").onclick = help;
  let s;
  try { s = await api("GET", "/api/auth/state"); } catch (e) { s = { logged_in: false }; }
  if (!s.logged_in) { showLogin(); return; }
  await Promise.all([import("./files.js"), import("./screens.js"), import("./pages.js")]);
  window.addEventListener("hashchange", route);
  route();
  connect();
}
boot();
