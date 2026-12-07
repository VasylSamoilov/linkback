# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""The session logic under the window, kept apart from the widgets (no Tk here), so that the core can
run it as tasks for any front end (the backend runs tasks, front ends only show):

- Worker: the one thread that owns a connection. Short requests (a listing, mkdir, rename) run in the
  order they come, also between the files of a copy; copies run one file at a time. Results come back
  through deliver(), which the window calls from its own thread; progress is read from snapshot().
- Transfer: a copy (or move, or print job) as a flat list of steps with byte counts, speed, ETA and the
  compression ratio, cancelled with its event.
- plan_get / plan_put: a selection expanded into those steps, with the choice for files that exist
  (overwrite, overwrite older only, skip, rename, resume), or "ask": such files are left as steps in state
  "ask" (conflicts()) for the front end to decide one by one or for all the rest (decide(), CHOICES).
- Config: recent connections and settings in a JSON file (passwords are never written).
"""
import collections
import json
import os
import queue
import threading
import time
import traceback

from .remote import Cancelled, LocalFS

POLICIES = ("overwrite", "older", "skip", "rename", "resume")
# the answers to "this file exists": for this file, or "-all" for it and every one after it in the copy
CHOICES = {"overwrite": "Overwrite", "overwrite-all": "Overwrite all", "older-all": "Overwrite older only",
           "skip": "Skip", "skip-all": "Skip all", "rename": "Keep both", "rename-all": "Keep both, all",
           "resume": "Resume", "resume-all": "Resume all", "cancel": "Cancel"}
DATE_SLACK = 2.0        # DOS times are in 2 s steps: "older" means older by more than that
SIZES = "Sizes"         # the title of a transfer of "size" steps (Read sizes)
FILE_KINDS = ("get", "put", "print", "size")


class Step:
    """One step of a transfer. kind: get, put, mkdir (on the target), print, delete (a moved source),
    rmdir (a moved source folder, when empty), size (a remote file's size read: "Read sizes", SIZES). A
    file whose target exists also has there (the target's {size, mtime}), mtime (the source's, a timestamp or None) and alt (the target for "keep both")."""
    __slots__ = ("kind", "src", "dst", "size", "name", "state", "done", "error", "resume", "data", "there",
                 "mtime", "alt")

    def __init__(self, kind, src, dst, size=0, name="", resume=False):
        self.kind, self.src, self.dst, self.size, self.name = kind, src, dst, size, name
        self.state, self.done, self.error, self.resume, self.data = "waiting", 0, None, resume, None
        self.there = self.mtime = self.alt = None


class Transfer:
    _ids = iter(range(1, 1 << 30))

    def __init__(self, title, steps, move=False):
        self.id = next(self._ids)
        self.title, self.steps, self.move = title, list(steps), move
        self.cancel = threading.Event()
        self.state = "waiting"          # waiting, running, done, cancelled, failed
        self.index = 0
        self.started = self.ended = None
        self.samples = collections.deque(maxlen=64)
        self.wire0 = None
        self.ratio = None

    @property
    def total(self):
        return sum(s.size for s in self.steps if s.kind in ("get", "put", "print") and s.state != "skipped")

    @property
    def done_bytes(self):
        return sum(s.done for s in self.steps if s.kind in ("get", "put", "print"))

    @property
    def files(self):
        return [s for s in self.steps if s.kind in FILE_KINDS]

    def sample(self, now=None):
        self.samples.append((now if now is not None else time.monotonic(), self.done_bytes))

    def speed(self):
        """Bytes per second over the last few seconds."""
        if len(self.samples) < 2:
            return None
        t1, b1 = self.samples[-1]
        t0, b0 = next(((t, b) for t, b in self.samples if t1 - t <= 3.0), self.samples[0])
        if t1 - t0 < 0.3:
            t0, b0 = self.samples[0]
        return (b1 - b0) / (t1 - t0) if t1 > t0 else None

    def snapshot(self):
        sp = self.speed()
        left = self.total - self.done_bytes
        cur = self.steps[self.index] if self.index < len(self.steps) else None
        files = self.files
        return {"id": self.id, "title": self.title, "state": self.state, "total": self.total,
                "done": self.done_bytes, "speed": sp, "eta": left / sp if sp else None, "ratio": self.ratio,
                "file": cur.name if cur is not None else "", "file_done": cur.done if cur is not None else 0,
                "file_size": cur.size if cur is not None else 0,
                "file_no": sum(1 for s in files if s.state in ("done", "skipped", "failed", "cancelled")) +
                (1 if cur is not None and cur.state == "running" else 0),
                "files": len(files), "failed": sum(1 for s in files if s.state == "failed"),
                "elapsed": (self.ended or time.monotonic()) - self.started if self.started else 0}


class Worker:
    """The owner thread of one file system (fs); see the module text. notify(): called from the worker
    thread when something is ready for deliver() (the window may ignore it and just poll)."""

    def __init__(self, fs, name="linkback", notify=None):
        self.fs = fs
        self.ops = queue.Queue()
        self.results = queue.Queue()
        self.transfers = collections.deque()
        self.finished = collections.deque(maxlen=50)
        self.current = None
        self.error = None               # why the link is gone
        self.notify = notify or (lambda: None)
        self.stopping = self.closed = self.in_op = False
        self.opened = fs.kind == "local"
        self.thread = threading.Thread(target=self._run, name=name, daemon=True)
        self.thread.start()

    @property
    def state(self):
        """connecting, idle, busy, error or closed: the link light."""
        if self.closed:
            return "closed"
        if self.error:
            return "error"
        if not self.opened:
            return "connecting"
        return "busy" if self.in_op or self.current else "idle"

    # ---- from the window
    def submit(self, fn, done=None, fail=None, label=""):
        """fn(fs) runs in the worker; done(result) or fail(exception) later in deliver()'s thread."""
        self.ops.put((fn, done, fail, label))

    def open(self, done=None, fail=None):
        def op(fs):
            fs.open()
            self.opened = True
            return fs
        self.submit(op, done, fail, "connect")

    def queue_transfer(self, t):
        self.transfers.append(t)
        self.ops.put(None)              # wake the thread

    def cancel_all(self):
        for t in list(self.transfers) + ([self.current] if self.current else []):
            t.cancel.set()

    def close(self, wait=5.0):
        self.cancel_all()
        self.stopping = True
        self.ops.put(None)
        if threading.current_thread() is not self.thread:
            self.thread.join(wait)

    def deliver(self, limit=200):
        """Run the callbacks of finished requests (in the caller's thread). Returns how many ran."""
        n = 0
        while n < limit:
            try:
                cb, value = self.results.get_nowait()
            except queue.Empty:
                break
            n += 1
            try:
                cb(value)
            except Exception:           # noqa: BLE001 - a callback must not stop the others
                traceback.print_exc()
        return n

    def snapshot(self):
        return self.current.snapshot() if self.current else None

    def pending(self):
        return len(self.transfers) + (1 if self.current else 0)

    # ---- the thread
    def _post(self, cb, value):
        if cb is not None:
            self.results.put((cb, value))
            self.notify()

    def _run_ops(self, wait):
        ran = False
        while not self.stopping:
            try:
                item = self.ops.get(timeout=0.05) if wait and not ran else self.ops.get_nowait()
            except queue.Empty:
                break
            if item is None:
                continue
            ran = True
            fn, done, fail, label = item
            self.in_op = True
            try:
                r = fn(self.fs)
            except Exception as e:      # noqa: BLE001 - every failure goes back to the window
                if link_lost(e) or label == "connect":
                    self.error = describe(e)
                self._post(fail, e)
            else:
                self._post(done, r)
            finally:
                self.in_op = False
        return ran

    def _run(self):
        try:
            while not self.stopping:
                live = self.opened and not self.error and self.fs.kind != "local"
                ran = self._run_ops(wait=not (self.current or self.transfers or live))
                if self.stopping:
                    break
                if self.current is None and self.transfers:
                    self.current = self.transfers.popleft()
                    self.current.state = "running"
                    self.current.started = time.monotonic()
                    self.current.wire0 = self.fs.wire_bytes()
                if self.current is not None:
                    self._step(self.current)
                elif not ran and live:
                    try:
                        self.fs.idle()
                    except Exception as e:      # noqa: BLE001 - the link is gone
                        self.error = describe(e)
                        self.fs.events.append({"kind": "error", "time": time.time(), "text": self.error})
                        self.notify()
        finally:
            try:
                self.fs.close()
            except Exception:           # noqa: BLE001
                traceback.print_exc()
            self.closed = True
            self.notify()

    def _step(self, t):
        if t.index >= len(t.steps):
            t.state = "cancelled" if t.cancel.is_set() else "failed" if any(
                s.state == "failed" for s in t.steps) else "done"
            t.ended = time.monotonic()
            self.finished.append(t)
            self.current = None
            self._post(getattr(t, "on_done", None), t)
            return
        s = t.steps[t.index]
        if s.state == "skipped":
            t.index += 1
            return
        if t.cancel.is_set():
            if s.state == "waiting":
                s.state = "cancelled"
            t.index += 1
            return
        if s.kind in ("delete", "rmdir") and any(
                x.state != "done" for x in t.steps[:t.index] if x.kind in ("get", "put") and (
                    x.src == s.src or x.src.startswith(s.src.rstrip("\\/") + ("\\" if s.name == "remote" else os.sep)))):
            s.state = "skipped"         # a moved file or folder whose copy did not complete stays
            t.index += 1
            return
        s.state = "running"
        try:
            run_step(self.fs, t, s)
            s.state = "done"
        except Cancelled:
            s.state = "cancelled"
            t.cancel.set()
        except Exception as e:          # noqa: BLE001 - the step fails, the transfer goes on
            s.state, s.error = "failed", describe(e)
            if link_lost(e):
                self.error = s.error
                t.cancel.set()
        w = self.fs.wire_bytes()
        if w and t.wire0 and w[1] > t.wire0[1]:
            t.ratio = (w[0] - t.wire0[0]) / (w[1] - t.wire0[1])
        t.sample()
        t.index += 1


def run_step(fs, t, s):
    """One step in the worker thread. fs is the remote side; the local side is this computer."""
    def progress(done, total):
        s.done = done
        if total and not s.size:        # a size not known when planned (a Zaurus listing)
            s.size = total
        now = time.monotonic()
        if not t.samples or now - t.samples[-1][0] > 0.1:
            t.sample(now)
    if s.kind == "get":
        if s.resume is False and os.path.exists(s.dst) and not os.access(s.dst, os.W_OK):
            raise PermissionError("%s: not writable" % s.dst)
        fs.get(s.src, s.dst, progress, t.cancel, resume=s.resume)
        s.done = s.size
    elif s.kind == "put":
        fs.put(s.src, s.dst, progress, t.cancel, resume=s.resume)
        s.done = s.size
    elif s.kind == "print":
        fs.print_file(s.data, int(s.dst), progress, t.cancel)
        s.done = s.size
    elif s.kind == "size":              # a cancel stops the transfer before the next one
        s.size = s.done = fs.read_size(s.src)
    elif s.kind == "mkdir":
        if s.name == "local":
            os.makedirs(s.dst, exist_ok=True)
        else:
            try:
                fs.mkdir(s.dst)
            except Exception:           # noqa: BLE001 - there already
                if not any(i.is_dir and i.name.upper() == fs.basename(s.dst).upper()
                           for i in fs.listdir(fs.parent(s.dst) or s.dst[:3])):
                    raise
    elif s.kind == "delete":
        if s.name == "local":
            os.remove(s.src)
        else:
            fs.delete(s.src)
    elif s.kind == "rmdir":
        if s.name == "local":
            os.rmdir(s.src)
        else:
            fs.rmdir(s.src)


def activity(fs, t=None):
    """What the link does now, for a status line: a Read sizes transfer's "reading sizes 37/166 NAME",
    else the file system's own word (fs.doing: "listing S1:", "copying NAME 3/12 KB"), else ""."""
    if t is not None and t.title == SIZES and t.state == "running":
        s = t.snapshot()
        if s["file"]:
            return "reading sizes %d/%d %s" % (s["file_no"], s["files"], s["file"])
    return getattr(fs, "doing", "") or ""


# ---- planning a copy
def plan_get(fs, sources, local_dir, policy="overwrite", move=False):
    """Remote items -> steps (runs in the worker: folders are listed). sources: [(remote path, Item)]."""
    steps, cleanup = [], []

    def add(path, item, target, taken):
        if item.is_dir:
            dst = os.path.join(target, fs.local_name(item.name))
            steps.append(Step("mkdir", path, dst, name="local"))
            children = fs.listdir(path)
            inside = set(os.listdir(dst)) if os.path.isdir(dst) else set()
            for c in children:
                add(fs.join(path, c.name), c, dst, inside)
            if move:
                cleanup.append(Step("rmdir", path, None, name="remote"))
            return
        name = fs.local_name(item.name)
        s = Step("get", path, os.path.join(target, name), item.size or 0, item.name)
        if name in taken or os.path.exists(s.dst):
            try:
                st = os.stat(s.dst)
                s.there = {"size": st.st_size, "mtime": st.st_mtime}
            except OSError:             # the name of an earlier file of this copy
                s.there = {"size": None, "mtime": None}
            s.mtime = timestamp(item.mtime)
            if policy in ("ask", "rename"):
                alt = LocalFS().unique(name, taken | (set(os.listdir(target)) if os.path.isdir(target) else set()))
                s.alt = os.path.join(target, alt)
                taken.add(alt)
            decide(s, policy, fs.caps)
        taken.add(name)
        steps.append(s)
        if move:
            steps.append(Step("delete", path, None, name="remote"))
    taken = set(os.listdir(local_dir))
    for path, item in sources:
        add(path, item, local_dir, taken)
    return steps + cleanup[::-1]


def plan_put(fs, sources, remote_dir, policy="overwrite", move=False, listing=None):
    """Local paths -> steps (runs in the worker: target folders are listed for names that exist).
    listing: the target folder's items when the window has them already."""
    steps, cleanup = [], []

    def items_in(d, known=None):
        try:
            return {i.name.upper(): i for i in (known if known is not None else fs.listdir(d))}
        except Exception:               # noqa: BLE001 - a folder not there yet
            return {}

    def add_dir(paths, target, items):
        taken = set(items)
        names = fs.names_for([os.path.basename(p) for p in paths])
        for p in paths:
            base = os.path.basename(p)
            rname = names.get(base, base)
            dst = fs.join(target, rname)
            if os.path.isdir(p) and not os.path.islink(p):
                steps.append(Step("mkdir", p, dst, name="remote"))
                add_dir(sorted(os.path.join(p, n) for n in os.listdir(p)), dst,
                        items_in(dst) if rname.upper() in taken else {})
                if move:
                    cleanup.append(Step("rmdir", p, None, name="local"))
                continue
            s = Step("put", p, dst, os.path.getsize(p), base)
            if rname.upper() in taken:
                it = items.get(rname.upper())
                s.there = {"size": it.size if it is not None and not it.is_dir else None,
                           "mtime": timestamp(it.mtime) if it is not None else None}
                s.mtime = os.path.getmtime(p)
                if policy in ("ask", "rename"):
                    alt = fs.unique(rname, taken)
                    s.alt = fs.join(target, alt)
                    taken.add(alt.upper())
                decide(s, policy, fs.caps)
            taken.add(rname.upper())
            steps.append(s)
            if move:
                steps.append(Step("delete", p, None, name="local"))
    add_dir(list(sources), remote_dir, items_in(remote_dir, listing))
    return steps + cleanup[::-1]


def decide(s, choice, caps=()):
    """Settle a file whose target exists (a step from plan_get / plan_put). choice: a policy or one of
    CHOICES ("-all" is the front end's business: it applies the same choice to the rest). overwrite;
    older: overwrite when the source is newer by more than DATE_SLACK, else skip (also when a date is not
    known); skip; rename: to s.alt; resume (overwrite where the link cannot resume); ask: left in state
    "ask"."""
    choice = choice[:-4] if choice.endswith("-all") else choice
    if choice == "ask":
        s.state = "ask"
        return s
    if choice == "older":
        choice = "overwrite" if newer(s.mtime, (s.there or {}).get("mtime")) else "skip"
    s.state, s.resume = "waiting", False
    if choice == "skip":
        s.state = "skipped"
    elif choice == "rename" and s.alt is not None:
        s.dst = s.alt
    elif choice == "resume":
        s.resume = "resume" in caps
    elif choice not in ("overwrite", "rename"):
        raise ValueError("%s: overwrite, older, skip, rename or resume" % choice)
    return s


def conflicts(steps):
    """The files still waiting for a choice (planned with policy "ask")."""
    return [s for s in steps if s.state == "ask"]


def settle(asks, i, choice, caps=()):
    """The answer for asks[i] (from conflicts()): one of CHOICES for this file, or with "-all" for it and every
    one after it. Returns the index of the next file to ask about (len(asks): all settled)."""
    rest = asks[i:] if choice.endswith("-all") else asks[i:i + 1]
    for s in rest:
        decide(s, choice, caps)
    return i + len(rest)


def choice_options(caps=()):
    """The answers to offer for a file that exists, in CHOICES order (resume where the link can)."""
    return [c for c in CHOICES if not c.startswith("resume") or "resume" in caps]


def newer(src, dst):
    """Is a source modified at src (a timestamp) newer than a target modified at dst? False when either is
    not known."""
    return src is not None and dst is not None and src > dst + DATE_SLACK


def timestamp(mtime):
    """An Item's mtime (a datetime, local time as DOS keeps it, or None) as a timestamp."""
    try:
        return mtime.timestamp() if mtime is not None else None
    except (AttributeError, OverflowError, ValueError, OSError):
        return None


def existing(names, listing, upper=False):
    """How many of names are in listing (a list of Items)."""
    have = {(i.name.upper() if upper else i.name) for i in listing}
    return sum(1 for n in names if (n.upper() if upper else n) in have)


# ---- errors as the user reads them
def link_lost(e):
    names = {c.__name__ for c in type(e).__mro__}
    return bool(names & {"LinkReset", "LinkDown", "LinkError", "ConnectionError", "SessionError", "BrokenPipeError",
                         "PortError"}) or (isinstance(e, OSError) and e.errno in (5, 9, 19))


def describe(e):
    text = str(e) or {"LinkReset": "the other end restarted its link (LLRA started again): connect again",
                      "Cancelled": "cancelled"}.get(type(e).__name__, type(e).__name__)
    if isinstance(e, TimeoutError) and not str(e):
        text = "timed out"
    if isinstance(e, FileNotFoundError) and e.filename:
        text = "%s: not found" % e.filename
    elif isinstance(e, PermissionError) and e.filename:
        text = "%s: access denied" % e.filename
    elif isinstance(e, FileExistsError) and e.filename:
        text = "%s: already exists" % e.filename
    return text


# ---- recent connections and settings
def config_path():
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    if os.name == "nt":
        base = os.environ.get("APPDATA") or base
    return os.path.join(base, "linkback", "gui.json")


class Config:
    MAX_RECENT = 12

    def __init__(self, path=None):
        self.path = path or os.environ.get("LINKBACK_CONFIG") or config_path()
        self.data = {}
        try:
            with open(self.path, encoding="utf-8") as f:
                self.data = json.load(f)
        except (OSError, ValueError):
            self.data = {}
        if not isinstance(self.data, dict):
            self.data = {}

    def get(self, key, default=None):
        return self.data.get(key, default)

    def set(self, key, value):
        self.data[key] = value
        self.save()

    @property
    def recent(self):
        return [r for r in self.data.get("recent", []) if isinstance(r, dict) and r.get("kind")]

    def remember(self, params):
        d = params.as_dict()            # no password
        d.pop("timeout", None)
        rest = [r for r in self.recent if (r.get("kind"), r.get("port"), r.get("role", "client"))
                != (d["kind"], d["port"], d.get("role", "client"))]
        self.data["recent"] = ([d] + rest)[:self.MAX_RECENT]
        self.save()

    def forget(self, index):
        r = self.recent
        if 0 <= index < len(r):
            del r[index]
            self.data["recent"] = r
            self.save()

    def save(self):
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + ".new"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.data, f, indent=1, ensure_ascii=False)
            if os.name != "nt":
                os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        except OSError:
            pass
