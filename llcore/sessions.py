# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""The core's tasks: LapLink-compatible sessions (linkback.remote / linkback.tasks: LLRA, the LapLink for
Windows peer, tcport client and server, the Sharp Zaurus PC Link, the LapLink 6 remote screen) and retroterm
terminal sessions.

Every linkback.remote call is in LapLinkTask, so a change there lands in this one class. A task runs in its
own threads (linkback.tasks' Worker, retroterm's reader); the core's ticker calls tick() a few dozen times a second
to collect what changed (state, progress, requests, chat, the line lights) into the event store.
Requests that go over a link queue behind the file being copied: the REST call waits a bounded time and
otherwise answers {"op": id, "pending": true}; the result follows as an "op" message on the websocket."""
import base64
import hashlib
import itertools
import os
import threading
import time

from linkback import remote as lremote
from linkback import tasks as ltasks
from linkback.remote import Params

from retroterm.flow import FlowMonitor, flow_parts, line_text, parse_flow

from .screens import ScreenStream, screen_text
from .util import ApiError, item_dict, jsonable, need


def _flow(v):
    try:
        return parse_flow(v)
    except ValueError as e:
        raise ApiError(400, str(e))


def flow_snapshot(state):
    """The flow-control state for the snapshot and the "line" message (retroterm.flow.FlowMonitor)."""
    keys = ("flow", "hw", "hw_ok", "soft", "pending", "held", "stalled", "paused", "suspended", "hold_total", "text")
    return {k: state.get(k) for k in keys} if state else None

LL_STATES = {"connecting": "connecting", "idle": "connected", "busy": "busy", "error": "error", "closed": "closed"}
DONE_STATES = ("closed", "failed", "interrupted")
PROGRESS_EVERY = 0.5
_op_ids = itertools.count(1)


class Op:
    def __init__(self, name):
        self.id, self.name = next(_op_ids), name
        self.done = threading.Event()
        self.ok = self.result = self.error = None


class Task:
    kind = "task"

    def __init__(self, core, tid, title, params):
        self.core, self.id, self.title = core, tid, title
        self.params = params                  # public: never a password
        self.state, self.text = "starting", ""
        self.created, self.ended = time.time(), None
        self.stream = None                    # a ScreenStream when the task has a screen

    @property
    def live(self):
        return self.state not in DONE_STATES

    def info(self):
        d = {"id": self.id, "kind": self.kind, "title": self.title, "state": self.state, "text": self.text,
             "params": self.params, "created": self.created, "ended": self.ended, "screen": self.stream is not None}
        d.update(self.extra())
        return jsonable(d)

    def extra(self):
        return {}

    def set_state(self, state, text=None, quiet=False):
        """quiet: busy <-> connected while copying (shown live, not stored as an event each time)."""
        if state == self.state and (text is None or text == self.text):
            return
        self.state = state
        if text is not None:
            self.text = text
        if state in DONE_STATES and not self.ended:
            self.ended = time.time()
        if not quiet:
            self.core.event("state", self.id, state=state, text=self.text)
        self.core.task_changed(self)

    def event(self, kind, persist=True, **data):
        return self.core.event(kind, self.id, persist, **data)

    def act(self, name, args):
        fn = getattr(self, "do_" + name.replace("-", "_"), None)
        if fn is None:
            raise ApiError(404, "%s: no action %r" % (self.kind, name))
        if not self.live and name not in ("close",):
            raise ApiError(409, "the session has ended (%s)" % self.state)
        return fn(args)

    def tick(self):
        pass

    def close(self):
        pass


# ---- LapLink
KEYBAR = {"ctrl-alt-del": (0, 0x53, False, 0x0C), "ctrl-break": (0, 0x46, False, 0x04),
          "ctrl-esc": (0x1B, 0x01, False, 0x04), "alt-tab": (0, 0x0F, False, 0x08), "alt": (0, 0x38, False, 0x08),
          "prtsc": (0, 0x37, True, 0), "f11": (0, 0x57, False, 0), "f12": (0, 0x58, False, 0)}


def ll6_key(name):
    """A key name (ll6.keys.NAMED, the key bar's, ctrl-x / alt-x) -> (char, scan, extended, shift)."""
    from ll6 import keys
    n = name.lower()
    if n in KEYBAR:
        return KEYBAR[n]
    if n in keys.NAMED:
        ch, scan, ext = keys.NAMED[n]
        return ch, scan, ext, 0
    for pre, bit in (("ctrl-", keys.CTRL), ("alt-", keys.ALT), ("shift-", keys.SHIFT)):
        if n.startswith(pre):
            ch, scan, ext, sh = ll6_key(n[len(pre):]) if len(n) > len(pre) + 1 else (None, None, None, 0)
            if ch is None:
                c = n[len(pre):]
                if c not in keys.CHARS:
                    raise ApiError(400, "no key %r" % name)
                ch, scan, sh = keys.CHARS[c]
                ext = False
            if bit == keys.CTRL and 0x61 <= ch <= 0x7A:
                ch -= 0x60
            elif bit == keys.ALT:
                ch = 0
            return ch, scan, ext, sh | bit
    raise ApiError(400, "no key %r" % name)


class LapLinkTask(Task):
    kind = "laplink"

    def __init__(self, core, tid, args):
        d = {k: v for k, v in args.items() if k in Params.FIELDS}
        if "kind" not in d or d["kind"] not in lremote.KINDS:
            raise ApiError(400, "kind: one of " + ", ".join(lremote.KINDS))
        if not d.get("port"):
            raise ApiError(400, "port: which line (a serial port, dosbox:host:port, parport:...)")
        d.setdefault("codepage", lremote.DEFAULT_CP[d["kind"]])
        try:
            p = Params(**d)
        except TypeError as e:
            raise ApiError(400, str(e))
        p.serve = [tuple(x) for x in p.serve]
        p.printers = [(int(a), b) for a, b in p.printers]
        if p.timeout is not None:
            p.timeout = float(p.timeout)
        pub = p.as_dict()                       # no password
        if p.kind == "ll6":                     # the look the pages draw the DOS screen in ("" their own)
            pub["look"] = _look(args.get("look") or "", SCREEN_LOOKS)
        title = args.get("title") or "%s on %s" % (lremote.SHORT.get(p.kind, p.kind), p.port)
        super().__init__(core, tid, title, pub)
        self.p = p
        self.fs = lremote.make_fs(p)
        self.worker = ltasks.Worker(self.fs, "core-%s-%d" % (p.kind, tid))
        self.ops = {}
        self.transfers = []                    # ours, newest last (a few kept after they end)
        self.last_progress = {}
        self.io_seen = (0, 0)
        self.io_time = 0
        self.lights = {"rx": False, "tx": False}
        self.flowmon, self.flow_key = FlowMonitor(), None     # LapLink 6 / Windows peer: TX held by CTS
        self.peer = self.ready_text = ""
        self.state = "connecting"
        self.event("state", state="connecting", text="connecting to %s on %s" % (lremote.KINDS[p.kind], p.port))
        self.worker.open(self._opened, self._open_failed)

    # ---- state
    def _opened(self, fs):
        self.peer = fs.peer
        if fs.kind == "ll6":
            self.stream = ScreenStream(fs.screen)
        self.ready_text = "connected to %s" % fs.peer + (
            "; serving %s" % ", ".join("%s:" % k for k, _ in self.p.serve) if self.p.serve else "")
        self.set_state("connected", self.ready_text)

    def _open_failed(self, e):
        self.set_state("failed", "could not connect: %s" % ltasks.describe(e))
        self.worker.close(wait=0)

    def extra(self):
        fs, w = self.fs, self.worker
        opened = w.opened and not w.error
        info = fs.line_info() if hasattr(fs, "line_info") else {}
        d = {"peer": self.peer, "line": fs.line, "line_info": info, "line_text": line_text(info),
             "flow": flow_snapshot(self.flowmon.state), "caps": sorted(fs.caps), "files": fs.is_files,
             "compress": fs.compress if opened and fs.kind not in ("ll6", "tcport-serve") else None,
             "codepages": lremote.codepages(self.p.kind), "error": w.error,
             "transfers": [self._tsnap(t) for t in self.transfers[-8:]]}
        return d

    def _tsnap(self, t):
        s = t.snapshot()
        s["steps"] = [{"kind": st.kind, "name": st.name, "size": st.size, "done": st.done, "state": st.state,
                       "error": st.error, "src": st.src, "dst": st.dst if st.kind != "print" else None}
                      for st in t.steps if st.kind in ltasks.FILE_KINDS][:500]
        return s

    def tick(self):
        w, fs = self.worker, self.fs
        w.deliver()
        while fs.events:
            ev = fs.events.popleft()
            kind = ev.pop("kind", "note")
            ev.pop("time", None)
            if kind == "error":
                self.event("error", text=ev.get("text", ""))
            else:
                self.event(kind, **ev)
        if self.state in DONE_STATES:
            return
        st = LL_STATES.get(w.state, w.state)
        if w.state == "error":
            self.set_state("error", "link lost: %s" % w.error if w.opened else "not connected: %s" % w.error)
        elif w.state == "closed":
            self.set_state("closed", "disconnected")
        elif st in ("connected", "busy") and self.state in ("connected", "busy"):
            if hasattr(fs, "doing"):    # the Zaurus: the text says what the link does
                act = ltasks.activity(fs, w.current) if st == "busy" else ""
                self.set_state(st, act or ("busy" if st == "busy" else self.ready_text), quiet=True)
            else:
                self.set_state(st, quiet=True)
        cur = w.current
        now = time.monotonic()
        if cur is not None and now - self.last_progress.get(cur.id, 0) >= PROGRESS_EVERY:
            self.last_progress[cur.id] = now
            snap = cur.snapshot()
            self.event("progress", transfer=cur.id, **{k: v for k, v in snap.items() if k != "id"})
        io = tuple(fs.counts)
        if now - self.io_time >= 0.25:
            try:
                st = self.flowmon.poll(fs if w.opened and not w.error else None, io[1])
            except Exception:           # noqa: BLE001 - a port gone away: the worker reports it
                st = {}
            while self.flowmon.events:
                self.event("flow", **self.flowmon.events.popleft())
            fl = flow_snapshot(st)
            fkey = fl and {k: v for k, v in fl.items() if k not in ("pending", "hold_total", "text")}
            lights = {"rx": io[0] != self.io_seen[0], "tx": io[1] != self.io_seen[1]}
            if lights != self.lights or fkey != self.flow_key or (fl and fl["held"]):
                self.lights, self.flow_key = lights, fkey
                self.core.publish({"type": "line", "task": self.id, "lights": lights, "rx": io[0], "tx": io[1],
                                   "flow": fl})
            self.io_seen, self.io_time = io, now

    def close(self):
        w = self.worker
        if not w.opened:
            threading.Thread(target=self.fs.close, daemon=True).start()      # breaks a connect in progress
        w.close(wait=0)
        if self.stream is not None:
            self.stream.detach()
        self.set_state("closed", "disconnected")

    # ---- requests to the link
    def run(self, name, fn, args, persist=False, summary="", then=None):
        """fn(fs) in the worker; waits up to args["wait"] seconds (default 20) for the result. then(result):
        run on the result in the core's thread when it comes (whether or not anyone waits), its return
        value is the result."""
        if self.worker.error:
            raise ApiError(409, "the link is gone: %s" % self.worker.error)
        if not self.worker.opened and name != "close":
            raise ApiError(409, "not connected yet")
        op = Op(name)
        self.ops[op.id] = op

        def done(r):
            if then is not None:
                try:
                    r = then(r)
                except Exception as e:      # noqa: BLE001 - as a failed request
                    fail(e)
                    return
            op.ok, op.result = True, r
            op.done.set()
            if persist:
                self.event("done", op=op.id, action=name, ok=True, text=summary)
            self.core.publish({"type": "op", "task": self.id, "op": op.id, "action": name, "ok": True,
                               "result": jsonable(r)})
            self.ops.pop(op.id, None)

        def fail(e):
            op.ok, op.error = False, e.text if isinstance(e, ApiError) else ltasks.describe(e)
            op.done.set()
            self.event("done", op=op.id, action=name, ok=False, text=summary, error=op.error)
            self.core.publish({"type": "op", "task": self.id, "op": op.id, "action": name, "ok": False,
                               "error": op.error})
            self.ops.pop(op.id, None)
        self.worker.submit(fn, done, fail, name)
        wait = float(args.get("wait", 20))
        if not op.done.wait(max(0.0, min(wait, 120.0))):
            return {"op": op.id, "pending": True}
        if not op.ok:
            raise ApiError(409, op.error)
        return op.result

    def _files(self):
        if not self.fs.is_files:
            raise ApiError(409, "%s has no files to browse" % lremote.SHORT.get(self.fs.kind, self.fs.kind))

    def do_drives(self, a):
        self._files()
        return self.run("drives", lambda fs: [{"letter": d.letter, "root": d.root, "free": d.free, "total": d.total,
                                                "label": d.label, "text": d.text()} for d in fs.drives()], a)

    def do_list(self, a):
        self._files()
        path = need(a, "path")

        def op(fs):
            items = fs.listdir(path)
            return {"path": path, "parent": fs.parent(path), "free": fs.free(path) if "free" in fs.caps else None,
                    "items": [item_dict(i) for i in items]}
        return self.run("list", op, a)

    def do_mkdir(self, a):
        self._files()
        parent, name = need(a, "path"), need(a, "name").strip()

        def op(fs):
            n = fs.names_for([name]).get(name, name)
            fs.mkdir(fs.join(parent, n))
            return {"name": n}
        return self.run("mkdir", op, a, True, "new folder %s in %s" % (name, parent))

    def do_rename(self, a):
        self._files()
        path, new = need(a, "path"), need(a, "name").strip()
        return self.run("rename", lambda fs: fs.rename(path, new), a, True, "rename %s to %s" % (path, new))

    def do_delete(self, a):
        self._files()
        items = need(a, "items", list)

        def op(fs):
            errors = []
            for it in items:
                try:
                    fs.remove(it["path"], bool(it.get("dir")))
                except Exception as e:      # noqa: BLE001 - the others still go
                    if ltasks.link_lost(e):
                        raise
                    errors.append("%s: %s" % (it["path"], ltasks.describe(e)))
            return {"errors": errors}
        return self.run("delete", op, a, True, "delete %s" % ", ".join(i.get("path", "?") for i in items[:5]))

    def do_attrib(self, a):
        if "attrib" not in self.fs.caps:
            raise ApiError(409, "attributes can be set on an LLRA peer only")
        items, bits = need(a, "items", list), int(a.get("attr", 0)) & 0x27

        def op(fs):
            for it in items:
                fs.set_attr(it["path"], bits | (int(it.get("attr", 0)) & 0x10))
        return self.run("attrib", op, a, True, "attributes %s of %d item(s)" % (
            "".join(c if bits & b else "-" for c, b in (("R", 1), ("H", 2), ("S", 4), ("A", 0x20))), len(items)))

    def do_codepage(self, a):
        name = need(a, "name")
        if name not in lremote.codepages(self.p.kind):
            raise ApiError(400, "%s: not a codepage for %s" % (name, self.p.kind))
        r = self.run("codepage", lambda fs: fs.set_codepage(name), a, True, "remote names as %s" % name)
        self.params["codepage"] = name
        self.core.task_changed(self)
        return r

    def do_compress(self, a):
        on = bool(a.get("on", True))
        if "compress_live" not in self.fs.caps:
            raise ApiError(409, "compression is set when connecting on this link")
        r = self.run("compress", lambda fs: fs.set_compress(on), a, True, "compression %s" % ("on" if on else "off"))
        self.params["compress"] = on
        self.core.task_changed(self)
        return r

    def do_md5(self, a):
        if "md5" not in self.fs.caps:
            raise ApiError(409, "MD5 is there with Total Commander 11 servers")
        path = need(a, "path")
        local = a.get("local")
        r = self.run("md5", lambda fs: fs.md5(path), a)
        if isinstance(r, dict):
            return r
        out = {"path": path, "md5": r.hex() if isinstance(r, bytes) else r}
        if local:
            h = hashlib.md5()
            with open(local, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 16), b""):
                    h.update(chunk)
            out["local"], out["same"] = h.hexdigest(), h.hexdigest() == str(out["md5"]).lower()
        return out

    # copies
    def do_copy(self, a):
        """direction get (remote -> this computer) or put; sources: paths on the source side; target: the
        folder on the other; policy: ask (default), overwrite, skip, rename, resume; move."""
        self._files()
        direction = need(a, "direction")
        if direction not in ("get", "put"):
            raise ApiError(400, "direction: get or put")
        sources, target = need(a, "sources", list), need(a, "target")
        policy = a.get("policy", "ask")
        if policy not in ltasks.POLICIES + ("ask",):
            raise ApiError(400, "policy: ask, " + ", ".join(ltasks.POLICIES))
        if direction == "get" and not os.path.isdir(target):
            raise ApiError(400, "%s: no such folder here" % target)
        if direction == "put":
            for s in sources:
                if not os.path.exists(s):
                    raise ApiError(400, "%s: not found" % s)
        return self._plan(direction, sources, target, policy, bool(a.get("move")), a)

    def _plan(self, direction, sources, target, policy, move, a):
        names = [os.path.basename(s.rstrip("\\/")) if direction == "put" else self.fs.basename(s) for s in sources]
        what = names[0] if len(names) == 1 else "%d items" % len(names)
        title = "%s %s" % ("Moving" if move else "Copying", what)

        def plan(fs):
            if direction == "get":
                pairs, parents = [], {}
                for p in sources:
                    parent = fs.parent(p) or p[:3]
                    if parent not in parents:
                        parents[parent] = {i.name.upper(): i for i in fs.listdir(parent)}
                    item = parents[parent].get(fs.basename(p).upper())
                    if item is None:
                        raise FileNotFoundError(2, "not found", p)
                    pairs.append((p, item))
                return ltasks.plan_get(fs, pairs, target, policy, move)
            return ltasks.plan_put(fs, sources, target, policy, move, fs.listdir(target))

        def then(steps):
            asks = ltasks.conflicts(steps)
            if asks:
                return {"prompt": self._ask_exists(title, steps, asks, 0, move, float(a.get("timeout", 300)))}
            return self._start(title, steps, move)
        # still planning after the wait (the link is busy): {"op", "pending"}, the result follows
        return self.run("plan", plan, dict(a, wait=a.get("wait", 60)), then=then)

    def _ask_exists(self, title, steps, asks, i, move, timeout):
        """Ask about asks[i] (a file that exists): for it alone, or the same for it and the rest of this
        copy (an "-all" answer, stored as a copy-choice event, so the rest are not asked); the copy starts
        when every file is settled. Nobody answering: skip all (the default)."""
        s = asks[i]
        caps = self.fs.caps

        def info(size, mtime):
            return {"size": size, "mtime": mtime}
        where = os.path.dirname(s.dst) if s.kind == "get" else self.fs.parent(s.dst)
        text = "%s exists in %s%s: overwrite it, skip it, keep both (a new name)%s?" % (
            s.name or os.path.basename(s.src), where, " (%d of %d)" % (i + 1, len(asks)) if len(asks) > 1 else "",
            ", resume" if "resume" in caps else "")
        details = {"name": s.name or os.path.basename(s.src), "target": s.dst, "keep_both": s.alt, "n": i + 1,
                   "of": len(asks), "source": info(s.size, s.mtime), "existing": s.there or info(None, None),
                   "newer": ltasks.newer(s.mtime, (s.there or {}).get("mtime"))}

        def answer(v):
            if v in (None, "cancel") or self.worker.stopping or not self.live:
                return
            nxt = ltasks.settle(asks, i, v, caps)
            self.event("copy-choice", choice=v, file=s.name, files=nxt - i, title=title,
                       skipped=sum(1 for x in asks[i:nxt] if x.state == "skipped"))
            if nxt < len(asks):
                self._ask_exists(title, steps, asks, nxt, move, timeout)
            else:
                self._start(title, steps, move)
        p = self.core.prompts.ask(self.id, "choice", text, options=ltasks.choice_options(caps), default="skip-all",
                                  timeout=timeout, on_answer=answer,
                                  labels={k: ltasks.CHOICES[k] for k in ltasks.choice_options(caps)}, info=details)
        return p.id

    def _start(self, title, steps, move=False):
        if not steps:
            raise ApiError(409, "nothing to copy")
        t = ltasks.Transfer(title, steps, move)
        t.on_done = self._transfer_done
        t.flow_hold0 = self.flowmon.total_hold()       # the TX hold time from here goes in its log entry
        self.transfers.append(t)
        del self.transfers[:-20]
        self.worker.queue_transfer(t)
        files = t.files
        self.event("transfer", transfer=t.id, title=title, state="queued", files=len(files), total=t.total,
                   to=str(files[0].dst) if files and files[0].dst is not None else None)
        self.core.task_changed(self)
        return {"transfer": t.id}

    def _transfer_done(self, t):
        files = t.files
        ok = [s for s in files if s.state == "done"]
        failed = [s for s in t.steps if s.state == "failed"]
        snap = t.snapshot()
        if t.id not in self.last_progress:          # quicker than the ticker: its last step
            self.event("progress", transfer=t.id, **{k: v for k, v in snap.items() if k != "id"})
        self.last_progress.pop(t.id, None)
        self.event("transfer-end", transfer=t.id, title=t.title, state=t.state, ok=len(ok), files=len(files),
                   skipped=sum(1 for s in files if s.state == "skipped"), bytes=snap["done"], total=snap["total"],
                   elapsed=snap["elapsed"], ratio=snap["ratio"],
                   errors=[{"name": s.name or s.src, "error": s.error} for s in failed][:20])
        self._log(t)
        self.core.task_changed(self)

    def _log(self, t):
        """The copy's files in retroterm's transfer log (transfers.jsonl), next to the terminal's."""
        log = self.core.xferlog
        if log is None:
            return
        try:
            recs = log.records()
            nid = max([r.get("id", 0) for r in recs] + [0]) + 1
            num = max([r.get("transfer", 0) for r in recs] + [0]) + 1
            now = time.time()
            snap = t.snapshot()
            el = snap["elapsed"] or None
            # the line as the other interfaces show it (retroterm.flow.line_text), plus which LapLink link
            fs = self.fs
            line = dict(fs.line_info() if hasattr(fs, "line_info") else {"type": self.p.kind, "target": self.p.port},
                        link=self.p.kind, port=self.p.port)
            hold = round(self.flowmon.total_hold() - getattr(t, "flow_hold0", 0.0), 2)
            out = []
            for s in t.files:
                if s.state == "skipped" or s.kind == "size":
                    continue
                out.append({
                    "type": "file", "id": nid + len(out), "transfer": num, "time": time.strftime(
                        "%Y-%m-%dT%H:%M:%S", time.localtime(now)), "ts": now, "session": "core task %d" % self.id,
                    "peer": "%s (%s)" % (self.peer, lremote.SHORT.get(self.p.kind, self.p.kind)), "line": line,
                    "protocol": lremote.SHORT.get(self.p.kind, self.p.kind),
                    "direction": "receive" if s.kind == "get" else "send",
                    "negotiated": {"compression": round(t.ratio, 2)} if t.ratio else {}, "peer_info": {},
                    "quirks": [], "stats": {}, "errors": 1 if s.state == "failed" else 0, "blocks": 0,
                    "avg_cps": int(snap["done"] / el) if el else None, "efficiency": None, "elapsed": el,
                    "batch_bytes": snap["done"], "file_cps": None, "file_elapsed": None,
                    "name": s.name or os.path.basename(s.src), "path": s.dst if s.kind == "get" else s.src,
                    "size": s.size, "bytes": s.done, "ok": s.state == "done",
                    "error": s.error or (s.state if s.state != "done" else None), "offset": 0, "text": False,
                    "local_size": None, "mode": None, "mtime": None, "codepage": self.p.codepage,
                    "announced": {}, "applied": {}, "options": {"exists": "resume" if s.resume else None},
                    "flow_hold": hold or None})
            if out:
                log.append(out)
        except OSError as e:
            self.event("error", text="transfer log: %s" % e)

    def do_sizes(self, a):
        """The Zaurus: read the sizes of the files at paths, one request each, as a transfer (its progress,
        cancel between files); the listing has them after."""
        if "sizes" not in self.fs.caps:
            raise ApiError(409, "sizes are read on a Zaurus only (other links list them)")
        if not self.worker.opened:
            raise ApiError(409, "not connected yet")
        steps = [ltasks.Step("size", p, None, 0, self.fs.basename(p)) for p in need(a, "paths", list)]
        return self._start(ltasks.SIZES, steps)

    def do_print(self, a):
        if "print" not in self.fs.caps:
            raise ApiError(409, "printing goes to an LLRA peer's printer")
        path, lpt = need(a, "path"), int(a.get("lpt", 1))
        if lpt not in (1, 2, 3):
            raise ApiError(400, "lpt: 1, 2 or 3")
        try:
            with open(path, "rb") as f:
                data = f.read()
        except OSError as e:
            raise ApiError(400, ltasks.describe(e))
        s = ltasks.Step("print", path, lpt - 1, len(data), os.path.basename(path))
        s.data = data
        return self._start("Printing %s on LPT%d" % (os.path.basename(path), lpt), [s])

    def do_cancel(self, a):
        tid = a.get("transfer")
        n = 0
        for t in list(self.worker.transfers) + ([self.worker.current] if self.worker.current else []):
            if tid is None or t.id == int(tid):
                t.cancel.set()
                n += 1
        if n:
            self.event("cancel", transfer=tid, text="cancel asked")
        return {"cancelled": n}

    # chat, remote control
    def do_chat(self, a):
        if "chat" not in self.fs.caps:
            raise ApiError(409, "chat is there with a LapLink for Windows peer")
        text = need(a, "text")
        r = self.run("chat", lambda fs: fs.chat_send(text), dict(a, wait=a.get("wait", 10)))
        self.event("chat", who=self.p.name or "LINUX", text=text, mine=True)
        return r

    def do_keys(self, a):
        if self.fs.kind != "ll6":
            raise ApiError(409, "keys go to a LapLink 6 DOS host")
        if not self.worker.opened:
            raise ApiError(409, "not connected yet")
        from ll6.keys import parse_keys
        seq = []
        if a.get("text"):
            try:
                seq += parse_keys(a["text"].replace("{", "{{") if a.get("literal") else a["text"])
            except ValueError as e:
                raise ApiError(400, str(e))
        for k in a.get("keys") or []:
            if isinstance(k, dict):
                seq.append((int(k.get("char", 0)), int(k["scan"]), bool(k.get("ext")), int(k.get("shift", 0))))
            else:
                seq.append(ll6_key(str(k)))
        for ch, scan, ext, sh in seq:
            self.fs.send_key(ch, scan, True, ext, sh)
            self.fs.send_key(ch, scan, False, ext, sh)
        return {"sent": len(seq)}

    def do_repaint(self, a):
        if self.fs.kind != "ll6":
            raise ApiError(409, "repaint is for a LapLink 6 DOS host")
        return self.run("repaint", lambda fs: fs.repaint(), dict(a, wait=a.get("wait", 2)))

    def do_look(self, a):
        """LapLink 6: the look every page draws the DOS screen in (vga, vga-cp, ega; "" each page's own)."""
        if self.fs.kind != "ll6":
            raise ApiError(409, "a look is for a LapLink 6 DOS host's screen")
        self.params["look"] = _look(a.get("look", ""), SCREEN_LOOKS)
        self.core.task_changed(self)
        return {"look": self.params["look"]}

    def do_close(self, a):
        self.core.close_task(self.id)
        return {}


# ---- retroterm
TERM_DEFAULTS = dict(target="", baud=19200, framing="8N1", flow="none", parity=None, emulation="ansi",
                     codepage="cp437", download_dir="", auto=True, scrollback=2000, ice=False, echo=False,
                     transfer_mode="binary", apply_mode=False, apply_mtime=True, backspace=None, crlf=False,
                     init="", dial="", prefix="ATDT", entry="", name="", term_type="", prompt_timeout=120.0,
                     strip8=False, look="")
# a session's look: what the pages draw it in ("" = each page's own choice); the LCD with its mode
TERM_LOOKS = ("vga", "vga-cp", "ega", "lcd", "lcd:80x25", "lcd:64x18", "lcd:40x16")
SCREEN_LOOKS = ("vga", "vga-cp", "ega")          # LapLink 6's DOS screen


def _look(value, allowed):
    if value not in ("",) + allowed:
        raise ApiError(400, "look: one of " + ", ".join(allowed))
    return value


class CoreUI:
    """What retroterm's Terminal asks its view (terminal.py): answered through the core's prompts."""

    def __init__(self, task):
        self.task = task

    def call(self, fn):
        return fn()

    def ask_files(self, prompt):
        t = self.task
        ans = t.core.prompts.ask(t.id, "files", prompt, default=None,
                                 timeout=float(t.params.get("prompt_timeout") or 120), wait=True,
                                 options={"uploads": "/api/uploads/%d" % t.id})
        if not ans:
            return None
        paths = []
        for name in ans if isinstance(ans, list) else [ans]:
            p = name if os.path.isabs(name) else os.path.join(t.core.upload_dir(t.id), os.path.basename(name))
            if os.path.isfile(p):
                paths.append(p)
        return paths or None

    def show_text(self, title, text):
        self.task.event("text", title=title, text=text)

    def notify(self, text):
        self.task.term.set_message(text)


class TerminalTask(Task):
    kind = "terminal"

    def __init__(self, core, tid, args):
        from dosscreen.model import Screen
        from retroterm import emulation, phonebook
        from retroterm.terminal import Terminal
        p = dict(TERM_DEFAULTS)
        if args.get("entry"):
            ent = next((e for e in phonebook.load(core.phonebook_path) if e.name == args["entry"]), None)
            if ent is None:
                raise ApiError(404, "%s: not in the phonebook" % args["entry"])
            o = dict(ent.options)
            for k in ("baud", "framing", "flow", "parity", "emulation", "codepage", "backspace", "prefix", "look"):
                if k in o:
                    p[k] = int(o[k]) if k == "baud" else o[k]
            if "transfer" in o:
                p["transfer_mode"] = o["transfer"]
            p["name"] = ent.name
            if ent.is_number:
                p["dial"] = ent.target.replace(" ", "")
            else:
                p["target"] = ent.target
        for k, v in args.items():
            if k in TERM_DEFAULTS and v is not None and not (k in ("target", "dial") and p[k] and v == ""):
                p[k] = v
        unknown = set(args) - set(TERM_DEFAULTS) - {"type", "title"}
        if unknown:
            raise ApiError(400, "unknown parameters %s" % sorted(unknown))
        if p["emulation"] not in emulation.NAMES:
            raise ApiError(400, "emulation: one of " + ", ".join(emulation.NAMES))
        p["look"] = _look(p["look"] or "", TERM_LOOKS)
        p["flow"] = _flow(p["flow"])
        p["baud"] = int(p["baud"])
        p["download_dir"] = os.path.abspath(os.path.expanduser(p["download_dir"] or core.download_dir))
        if p["dial"] and not p["target"]:
            raise ApiError(400, "dialling needs the modem's port (target)")
        title = args.get("title") or p["name"] or p["target"] or "terminal"
        super().__init__(core, tid, title, p)
        self.screen = Screen()
        self.screen.set_scrollback(int(p["scrollback"]))
        try:
            self.term = Terminal(None, self.screen, p["codepage"], p["emulation"], download_dir=p["download_dir"],
                                 backspace=p["backspace"], enter_crlf=bool(p["crlf"]), local_echo=bool(p["echo"]),
                                 auto_transfer=bool(p["auto"]), ice=bool(p["ice"]),
                                 transfer_mode=p["transfer_mode"], apply_mode=bool(p["apply_mode"]),
                                 apply_mtime=bool(p["apply_mtime"]), log_dir=core.xferlog_dir)
        except (ValueError, LookupError, OSError) as e:
            raise ApiError(400, str(e))
        self.term.ui = CoreUI(self)
        self.term.on_transfer = self._on_transfer
        self.term.on_bell = lambda: self.core.publish({"type": "bell", "task": self.id})
        self.stream = ScreenStream(self.screen)
        self.io = [0, 0]
        self.io_seen, self.io_time, self.lines_time = (0, 0), 0, 0
        self.lights = {}
        self.flow_key = None
        self.message = ""
        self.busy = None
        self.last_progress = self.progress_sent = 0
        self.closing = False
        self.state = "connecting" if p["target"] else "offline"
        self.event("state", state=self.state, text="connecting to %s" % p["target"] if p["target"] else "no line")
        self.term.start()
        if p["target"]:
            threading.Thread(target=self._open, args=(p,), daemon=True, name="core-term-open").start()

    def _open(self, p):
        from retroterm.connection import open_connection
        try:
            conn = open_connection(p["target"], p["baud"], p["framing"], p["flow"],
                                   term_type=p["term_type"] or self.term.emu.label.upper(), parity=p["parity"])
        except Exception as e:          # noqa: BLE001 - shown as the task's state
            self.set_state("failed" if self.state == "connecting" else "disconnected",
                           "could not open %s: %s" % (p["target"], e))
            return
        if self.closing:
            conn.close()
            return
        self._count(conn)
        self.term.connect(conn)
        self.set_state("connected", conn.describe())
        if p["init"]:
            self.term.send(p["init"].encode("latin-1") + b"\r")
            time.sleep(0.5)
        if p["dial"]:
            try:
                self.term.dial_number(p["dial"], p["prefix"])
            except ValueError as e:
                self.term.set_message(str(e))

    def _count(self, conn):
        if getattr(conn, "_core_counted", False):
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
            conn.read, conn.write, conn._core_counted = counted_read, counted_write, True
        except AttributeError:
            pass

    def _on_transfer(self, what):
        t = self.term
        b = t.busy or self.busy or {}
        if what == "start":
            self.busy = dict(b)
            self.progress_sent = 0
            self.event("transfer-start", protocol=b.get("protocol"), direction=b.get("direction"),
                       auto=bool(b.get("auto")), job=b.get("kind"))
        else:
            if t.progress and self.progress_sent == 0:
                self._send_progress(t.progress, b)      # a transfer quicker than the ticker: its last step
            res = [{"name": r.name, "path": r.path, "size": r.size, "bytes": r.bytes, "ok": r.ok, "error": r.error}
                   for r in (t.results or [])]
            self.event("transfer-end", protocol=b.get("protocol"), direction=b.get("direction"),
                       auto=bool(b.get("auto")), job=b.get("kind"), text=t.message, results=jsonable(res),
                       summary=t.xstatus.summary() if t.xstatus is not None and t.xstatus.results is not None else "")
            self.busy = None
        self.core.task_changed(self)

    def extra(self):
        t = self.term
        return {"emulation": t.emu.label, "codepage": t.cp.name, "ice": t.ice, "echo": t.local_echo,
                "doorway": t.doorway, "capture": t.capture_path if t.capture else None, "message": t.message,
                "busy": jsonable({k: v for k, v in t.busy.items() if k not in ("first", "line", "options")})
                if t.busy else None, "line": jsonable(t.line_info()), "lights": self.lights,
                "line_text": line_text(t.line_info()) if t.conn is not None else "no line",
                "flow": flow_snapshot(t.flow.state) if t.conn is not None else None,
                "auto": t.auto_transfer, "transfer_mode": t.transfer_mode, "download_dir": t.download_dir}

    def tick(self):
        t = self.term
        if self.state in DONE_STATES:
            return
        if t.message != self.message:
            self.message = t.message
            self.event("message", text=t.message)
            self.core.task_changed(self)
        conn = t.conn
        if conn is None and self.state in ("connected", "busy"):
            self.set_state("disconnected", t.message)
        elif conn is not None and self.state in ("disconnected", "offline"):
            self._count(conn)
            self.set_state("connected", conn.describe())
        if conn is not None and self.state in ("connected", "busy"):
            self.set_state("busy" if t.transferring() else "connected", quiet=True)
        now = time.monotonic()
        busy = t.busy
        if busy and t.progress and now - self.last_progress >= PROGRESS_EVERY:
            self.last_progress = now
            self._send_progress(t.progress, busy)
        while t.flow.events:
            ev = t.flow.events.popleft()      # holds of HOLD_EVENT seconds or more: start, end + duration
            self.event("flow", **ev)
        if now - self.io_time >= 0.25:
            io = tuple(self.io)
            lights = {"rx": io[0] != self.io_seen[0], "tx": io[1] != self.io_seen[1]}
            self.io_seen, self.io_time = io, now
            if now - self.lines_time >= 0.5:
                self.lines_time = now
                lights.update(self._modem_lines(conn))
            else:
                lights.update({k: v for k, v in self.lights.items() if k not in ("rx", "tx")})
            fl = flow_snapshot(t.flow.state) if conn is not None else None
            fkey = fl and {k: v for k, v in fl.items() if k not in ("pending", "hold_total", "text")}
            if lights != self.lights or fkey != self.flow_key or (fl and (fl["held"] or fl["stalled"] or fl["paused"])):
                self.lights, self.flow_key = lights, fkey
                self.core.publish({"type": "line", "task": self.id, "lights": lights, "rx": io[0], "tx": io[1],
                                   "flow": fl})

    def _send_progress(self, progress, busy):
        from retroterm.transfer.status import compact
        d = {k: jsonable(v) for k, v in dict(progress).items() if k not in ("kind", "task", "seq", "ts", "line")}
        d.update(step=progress.get("kind"), text=compact(progress, 100))
        d.setdefault("protocol", busy.get("protocol"))
        d.setdefault("direction", busy.get("direction"))
        self.progress_sent += 1
        self.event("progress", **d)

    def _serial(self, conn):
        try:
            if conn is None or conn.line_info().get("type") not in ("serial", "loop", "rfc2217"):
                return None
        except (AttributeError, OSError, ValueError):
            return None
        return getattr(conn, "ser", None)

    def _modem_lines(self, conn, lines=None):
        """The lights of the modem lines: as the port has them (the terminal reads them ten times a second,
        retroterm.modemlines); "set": RTS / DTR shown as set, the port cannot read them back."""
        lines = lines if lines is not None else self.term.lines if conn is not None else None
        if not lines:
            return {}
        out = {k: bool(lines[k]) for k in ("rts", "dtr", "cts", "dsr", "cd", "ri") if lines.get(k) is not None}
        out["set"] = [k for k in lines.get("set", ()) if k in out]
        return out

    def close(self):
        self.closing = True
        self.core.prompts.cancel_task(self.id)
        threading.Thread(target=self.term.stop, daemon=True, name="core-term-stop").start()
        self.stream.detach()
        self.set_state("closed", "closed")

    # ---- actions
    def do_keys(self, a):
        t = self.term
        n = 0
        for k in a.get("keys") or []:
            t.send_key(str(k))
            n += 1
        if a.get("text"):
            t.send_text(a["text"])
            n += len(a["text"])
        if a.get("bytes"):
            t.send(base64.b64decode(a["bytes"]))
        return {"sent": n, "busy": bool(t.busy)}

    def do_emulation(self, a):
        from retroterm import emulation
        name = need(a, "name")
        if name not in emulation.NAMES:
            raise ApiError(400, "emulation: one of " + ", ".join(emulation.NAMES))
        self.term.set_emulation(name)
        self.params["emulation"] = name
        self.core.task_changed(self)
        return {}

    def do_codepage(self, a):
        try:
            cp = self.term.set_codepage(need(a, "name"))
        except (ValueError, LookupError, OSError) as e:
            raise ApiError(400, str(e))
        self.params["codepage"] = cp.name
        self.screen.changed("all")
        self.core.task_changed(self)
        return {"codepage": cp.name}

    def do_look(self, a):
        """The look every page draws this session in (vga, vga-cp, ega, lcd or lcd:MODE; "" each page's own)."""
        self.params["look"] = _look(a.get("look", ""), TERM_LOOKS)
        self.core.task_changed(self)
        return {"look": self.params["look"]}

    def do_ice(self, a):
        if bool(a.get("on", not self.term.ice)) != self.term.ice:
            self.term.toggle_ice()
        self.core.task_changed(self)
        return {"ice": self.term.ice}

    def do_echo(self, a):
        self.term.local_echo = bool(a.get("on", not self.term.local_echo))
        self.core.task_changed(self)
        return {"echo": self.term.local_echo}

    def do_doorway(self, a):
        if bool(a.get("on", not self.term.doorway)) != self.term.doorway:
            self.term.toggle_doorway()
        self.core.task_changed(self)
        return {"doorway": self.term.doorway}

    def do_auto(self, a):
        self.term.auto_transfer = bool(a.get("on", True))
        self.core.task_changed(self)
        return {"auto": self.term.auto_transfer}

    def do_clear(self, a):
        self.term.clear_screen()
        return {}

    def do_scroll(self, a):
        self.term.scroll_view(delta=a.get("delta"), to=a.get("to"))
        return {"view": self.screen.view_offset, "scrollback": len(self.screen.scrollback)}

    def do_capture(self, a):
        t = self.term
        if a.get("on", t.capture is None):
            path = a.get("path") or os.path.join(self.core.capture_dir, "task%d-%s.cap" % (
                self.id, time.strftime("%Y%m%d-%H%M%S")))
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
            t.open_capture(path)
            self.event("capture", on=True, path=t.capture_path)
        else:
            path = t.capture_path
            t.close_capture()
            self.event("capture", on=False, path=path)
        self.core.task_changed(self)
        return {"capture": t.capture_path if t.capture else None, "path": t.capture_path}

    def _protocol(self, a):
        from retroterm.terminal import available_protocols
        proto = a.get("protocol", "zmodem")
        if proto not in available_protocols():
            raise ApiError(400, "protocol: one of " + ", ".join(available_protocols()))
        return proto

    def _need_line(self):
        if self.term.conn is None:
            raise ApiError(409, "not connected")
        if self.term.busy:
            raise ApiError(409, "a transfer runs")

    def do_upload(self, a):
        self._need_line()
        proto = self._protocol(a)
        paths = []
        for name in need(a, "files", list):
            p = name if os.path.isabs(name) else os.path.join(self.core.upload_dir(self.id), os.path.basename(name))
            if not os.path.isfile(p):
                raise ApiError(400, "%s: not found" % name)
            paths.append(p)
        try:
            self.term.upload(proto, paths, a.get("text"))
        except ValueError as e:
            raise ApiError(409, str(e))
        return {"queued": len(paths)}

    def do_download(self, a):
        self._need_line()
        self.term.download(self._protocol(a), a.get("dest") or None, a.get("name") or None, a.get("text"))
        return {}

    def do_kermit(self, a):
        """command: get (specs), serve, finish, bye or a REMOTE command (dir, cd, type, ...) with args."""
        self._need_line()
        cmd = need(a, "command")
        try:
            if cmd == "get":
                self.term.kermit_get(need(a, "specs", list), a.get("dest") or None, a.get("text"))
            elif cmd == "serve":
                self.term.kermit_serve(a.get("dest") or None, a.get("text"))
            else:
                self.term.kermit_command(cmd, a.get("args", ""))
        except ValueError as e:
            raise ApiError(400, str(e))
        return {}

    def do_host(self, a):
        """Host mode: answer=ring|auto on a modem line, listen=PORT for Telnet callers, else the line as a
        direct cable."""
        from retroterm import host
        if self.term.busy:
            raise ApiError(409, "a transfer runs")
        line = None
        if a.get("listen"):
            line = host.Listener(a.get("bind", "127.0.0.1"), int(a["listen"]), telnet=bool(a.get("telnet", True)))
        elif self.term.conn is None:
            raise ApiError(409, "host mode needs a line (a port) or listen")
        self.term.host(a.get("directory") or None, a.get("password") or None, a.get("emulation") or None, line,
                       a.get("answer") or None)
        self.event("host", text="host mode started", listen=a.get("listen"), answer=a.get("answer"))
        return {}

    def do_cancel(self, a):
        self.term.cancel_transfer()
        return {}

    def do_hangup(self, a):
        self.term.hangup()
        return {}

    def do_dial(self, a):
        try:
            self.term.dial_number(need(a, "number").replace(" ", ""), a.get("prefix", self.params["prefix"]))
        except ValueError as e:
            raise ApiError(409, str(e))
        return {}

    def do_connect(self, a):
        """A new line for this terminal (the old one is closed)."""
        p = dict(self.params)
        for k in ("target", "baud", "framing", "flow", "parity", "init"):
            if k in a:
                p[k] = int(a[k]) if k == "baud" else a[k]
        p["flow"] = _flow(p["flow"])
        if not p["target"]:
            raise ApiError(400, "target: the line")
        p["dial"] = a.get("dial", "")
        self.params.update({k: p[k] for k in ("target", "baud", "framing", "flow", "parity")})
        threading.Thread(target=self._open, args=(p,), daemon=True, name="core-term-open").start()
        return {}

    def do_line(self, a):
        """New line settings (baud, framing, parity, flow) on the connected serial line, at once: the port
        stays open, DTR up. -> the line as the port reads it back."""
        from retroterm.connection import SerialConnection, framing_with_parity
        conn = self.term.conn
        if conn is None:
            raise ApiError(409, "not connected: the line settings apply on Connect")
        info = conn.line_info() if hasattr(conn, "line_info") else {}
        if not isinstance(conn, SerialConnection) or info.get("type") not in ("serial", "rfc2217"):
            raise ApiError(409, "this line (%s) cannot change its settings while connected: Connect with the "
                           "new ones" % (info.get("type") or "?"))
        try:
            baud = int(a["baud"]) if a.get("baud") else None
            framing = a.get("framing") or None
            if a.get("parity"):
                framing = framing_with_parity(framing or "%d%s%g" % (conn.bits, conn.parity[0].upper(), conn.stop),
                                              a["parity"])
        except ValueError as e:
            raise ApiError(400, str(e))
        flow = _flow(a["flow"]) if a.get("flow") else None
        if flow and info.get("type") == "rfc2217" and all(flow_parts(flow)):
            raise ApiError(409, "an RFC 2217 port takes one flow control, RTS/CTS or DSR/DTR or XON/XOFF, not both")
        try:
            conn.reconfigure(baud, framing, flow)
        except ValueError as e:
            raise ApiError(400, str(e))
        except (OSError, ConnectionError) as e:
            raise ApiError(409, "the line: %s" % e)
        info = self.term.line_info()
        text = line_text(info)
        self.params.update(baud=info.get("baud") or self.params["baud"], flow=info.get("flow") or "none",
                           framing="%d%s%g" % (conn.bits, conn.parity[0].upper(), conn.stop), parity=None)
        self.event("line-settings", line=jsonable(info), text=text)
        self.term.set_message("line: " + text)
        self.flow_key, self.io_time, self.lines_time = None, 0, 0      # the next tick sends lights and flow
        self.core.task_changed(self)
        return {"line": jsonable(info), "line_text": text}

    def do_lines(self, a):
        if a.get("resume"):
            # our XON/XOFF paused by XOFF: send on without XON (a driver's XON/XOFF cannot be told)
            fn = getattr(self.term.conn, "override", None)
            if fn is None:
                raise ApiError(409, "no software XON/XOFF on this line to override")
            fn()
            self.term.set_message("XOFF overridden: sending again")
            if not any(k in a for k in ("rts", "dtr")):
                return {}
        ser = self._serial(self.term.conn)
        if ser is None:
            raise ApiError(409, "this line has no RTS / DTR")
        for k in ("rts", "dtr"):
            if k in a:
                if k == "rts" and flow_parts(getattr(self.term.conn, "flow", "none"))[0] == "rtscts":
                    raise ApiError(409, "RTS is driven by the RTS/CTS flow control")
                setattr(ser, k, bool(a[k]))
                self.term.set_message("%s %s" % (k.upper(), "on" if a[k] else "off"))
        conn = self.term.conn
        fn = getattr(conn, "modem_lines", None)
        try:
            lines = fn() if fn is not None else None       # read back now, not at the next poll
        except Exception:               # noqa: BLE001 - a port gone away
            lines = None
        if lines is not None:
            self.term.lines = lines
        return self._modem_lines(conn, lines)

    def do_break(self, a):
        """BREAK on the line for ms milliseconds (default 250): a serial port (RFC 2217 too), Telnet's IAC BRK,
        the DOSBox-X nullmodem."""
        try:
            ms = int(a.get("ms", 250))
        except (TypeError, ValueError):
            raise ApiError(400, "ms: a number of milliseconds")
        if not 10 <= ms <= 5000:
            raise ApiError(400, "ms: 10 to 5000")
        info = self.term.line_info() if self.term.conn is not None else {}
        try:
            self.term.send_break(ms)
        except ValueError as e:
            raise ApiError(409, "%s%s" % (e, " (%s)" % info["type"] if info.get("type") else ""))
        except (OSError, ConnectionError) as e:
            raise ApiError(409, "BREAK: %s" % e)
        self.event("break", ms=ms, line=info.get("type"), text="BREAK sent (%d ms)" % ms)
        return {"ms": ms}

    def do_text(self, a):
        return {"lines": screen_text(self.screen, self.term.cp, bool(a.get("scrollback")))}

    def do_close(self, a):
        self.core.close_task(self.id)
        return {}
