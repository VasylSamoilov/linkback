# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""The core: its folders, the tokens, the event store and the hub, the tasks and the prompts, and the ticker
that collects what the tasks' threads changed (the backend executes every task and stores all
status and events; front ends only stream and show).

    state dir   $LLCORE_STATE_DIR, else $XDG_STATE_HOME/linkback/core (~/.local/state/...):
                owner-token (0600), tokens.json (0600), events.jsonl, tasks.json, uploads/, downloads/,
                captures/
    transfer log  retroterm's (transfers.jsonl in $RETROTERM_LOG_DIR or ~/.local/share/retroterm), which the
                terminal writes and LapLink copies are added to
"""
import itertools
import json
import logging
import os
import threading
import time
import traceback

from . import auth
from .events import EventStore, Hub
from .util import ApiError, jsonable

log = logging.getLogger("llcore")
TICK = 0.04


def default_state_dir():
    if os.environ.get("LLCORE_STATE_DIR"):
        return os.environ["LLCORE_STATE_DIR"]
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        return os.path.join(base, "linkback", "core")
    base = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(base, "linkback", "core")


class Prompt:
    """labels: {option: the button's text}; info: what the question is about, for a richer dialog (a copy's
    file that exists: its name, both sizes and dates)."""

    def __init__(self, pid, task, kind, text, options, default, timeout, on_answer, labels=None, info=None):
        self.id, self.task, self.kind, self.text = pid, task, kind, text
        self.options, self.default, self.on_answer = options, default, on_answer
        self.labels, self.info = labels, info
        self.created = time.time()
        self.deadline = self.created + timeout if timeout else None
        self.event = threading.Event()
        self.answer = None

    def public(self):
        d = {"id": self.id, "task": self.task, "kind": self.kind, "text": self.text, "options": self.options,
             "default": self.default, "created": self.created, "deadline": self.deadline}
        if self.labels:
            d["labels"] = self.labels
        if self.info:
            d["info"] = self.info
        return jsonable(d)


class Prompts:
    """Questions a task asks (pick files, overwrite?): pending events any client answers; the default
    when nobody does before the deadline."""

    def __init__(self, core):
        self.core = core
        self.lock = threading.Lock()
        self.pending = {}
        self.ids = itertools.count(1)

    def ask(self, task, kind, text, options=None, default=None, timeout=120.0, on_answer=None, wait=False,
            labels=None, info=None):
        with self.lock:
            p = Prompt(next(self.ids), task, kind, text, options, default, timeout, on_answer, labels, info)
            self.pending[p.id] = p
        self.core.event("prompt", task, prompt=p.public(), text=text)
        if wait:
            p.event.wait()
            return p.answer
        return p

    def answer(self, pid, value, by="", timed_out=False):
        with self.lock:
            p = self.pending.get(pid)
            if p is None:
                raise ApiError(404, "no such prompt (answered or timed out)")
            if not timed_out and p.kind == "choice" and value not in (p.options or []):
                raise ApiError(400, "answer: one of %s" % ", ".join(p.options or []))
            if not timed_out and p.kind == "files" and value is not None and not (
                    isinstance(value, list) and all(isinstance(v, str) for v in value)):
                raise ApiError(400, "answer: a list of file names (uploaded first) or paths, or null")
            del self.pending[pid]
        p.answer = value
        self.core.event("prompt-answered", p.task, prompt=pid, answer=value, by=by, timed_out=timed_out)
        p.event.set()
        if p.on_answer is not None:
            try:
                p.on_answer(value)
            except ApiError as e:
                self.core.event("error", p.task, text=e.text)
            except Exception as e:          # noqa: BLE001 - reported, the core goes on
                traceback.print_exc()
                self.core.event("error", p.task, text=str(e))
        return p

    def expire(self):
        now = time.time()
        for p in list(self.pending.values()):
            if p.deadline and now >= p.deadline:
                try:
                    self.answer(p.id, p.default, "timeout", True)
                except ApiError:
                    pass

    def cancel_task(self, task):
        for p in list(self.pending.values()):
            if p.task == task:
                try:
                    self.answer(p.id, p.default, "task closed", True)
                except ApiError:
                    pass

    def list(self):
        with self.lock:
            return [p.public() for p in self.pending.values()]


class Core:
    def __init__(self, state_dir=None, xferlog_dir=None, phonebook_path=None, download_dir=None):
        from retroterm import phonebook
        from retroterm import xferlog
        self.state_dir = os.path.abspath(os.path.expanduser(state_dir or default_state_dir()))
        os.makedirs(self.state_dir, mode=0o700, exist_ok=True)
        self.tokens = auth.TokenStore(os.path.join(self.state_dir, "tokens.json"))
        self.owner_token = auth.ensure_owner(self.tokens, self.state_dir)
        self.store = EventStore(os.path.join(self.state_dir, "events.jsonl"))
        self.hub = Hub(self.store)
        self.prompts = Prompts(self)
        self.xferlog_dir = xferlog.log_dir(xferlog_dir)
        self.xferlog = xferlog.EventLog(self.xferlog_dir)
        self.phonebook_path = phonebook_path or phonebook.DEFAULT
        self.download_dir = os.path.abspath(os.path.expanduser(download_dir or os.path.join(self.state_dir,
                                                                                            "downloads")))
        self.capture_dir = os.path.join(self.state_dir, "captures")
        self.tasks = {}
        self.lock = threading.RLock()
        self.changed = set()
        self.tasks_file = os.path.join(self.state_dir, "tasks.json")
        self.history = self._load_tasks()
        self.ids = itertools.count(max([t.get("id", 0) for t in self.history] + [0]) + 1)
        self.tasks_dirty = True
        self.stopping = False
        self.started = time.time()
        self.event("core", None, text="core started", state_dir=self.state_dir)
        self.ticker = threading.Thread(target=self._tick_loop, name="llcore-ticker", daemon=True)
        self.ticker.start()

    # ---- events
    def event(self, kind, task=None, persist=True, **data):
        return self.store.add(kind, task, persist, **jsonable(data))

    def publish(self, msg):
        self.hub.publish(msg)

    def task_changed(self, task):
        with self.lock:
            self.changed.add(task.id)
            self.tasks_dirty = True

    # ---- tasks
    def _load_tasks(self):
        try:
            with open(self.tasks_file, encoding="utf-8") as f:
                old = json.load(f).get("tasks", [])
        except (OSError, ValueError, AttributeError):
            return []
        out = []
        for t in old:
            if not isinstance(t, dict):
                continue
            if t.get("state") not in ("closed", "failed", "interrupted"):
                t["state"], t["text"] = "interrupted", "the core stopped while it ran"
                t["ended"] = t.get("ended") or time.time()
            out.append(t)
        return out[-200:]

    def _save_tasks(self):
        with self.lock:
            live = [t.info() for t in self.tasks.values()]
            ids = {t["id"] for t in live}
            rows = [t for t in self.history if t.get("id") not in ids] + live
            self.tasks_dirty = False
        rows = rows[-200:]
        for r in rows:
            r.get("params", {}).pop("password", None)
        tmp = self.tasks_file + ".new"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"tasks": rows}, f, ensure_ascii=False, default=str)
        os.replace(tmp, self.tasks_file)

    def create_task(self, args):
        from .sessions import LapLinkTask, TerminalTask
        kind = args.get("type", "laplink")
        cls = {"laplink": LapLinkTask, "terminal": TerminalTask}.get(kind)
        if cls is None:
            raise ApiError(400, "type: laplink or terminal")
        tid = next(self.ids)
        task = cls(self, tid, {k: v for k, v in args.items() if k != "type"} if cls is LapLinkTask else args)
        with self.lock:
            self.tasks[tid] = task
        self.event("task", tid, info=task.info(), text="new %s task: %s" % (kind, task.title))
        self.task_changed(task)
        return task

    def get_task(self, tid):
        try:
            tid = int(tid)
        except (TypeError, ValueError):
            raise ApiError(404, "no such task")
        t = self.tasks.get(tid)
        if t is None:
            raise ApiError(404, "no such task")
        return t

    def close_task(self, tid, forget=False):
        t = self.get_task(tid)
        if t.live:
            t.close()
        self.prompts.cancel_task(t.id)
        if forget:
            with self.lock:
                self.history.append(t.info())
                del self.tasks[t.id]
                self.tasks_dirty = True
            self.publish({"type": "task-removed", "task": t.id})
        return t

    def task_list(self, all_=False):
        with self.lock:
            live = [t.info() for t in self.tasks.values()]
            ids = {t["id"] for t in live}
            old = [t for t in self.history if t.get("id") not in ids] if all_ else []
        return old + live

    def upload_dir(self, tid):
        d = os.path.join(self.state_dir, "uploads", str(tid))
        os.makedirs(d, exist_ok=True)
        return d

    # ---- snapshot (under the store's lock: see Hub.subscribe)
    def snapshot(self, events=200):
        tasks = []
        for t in list(self.tasks.values()):
            info = t.info()
            if t.stream is not None and t.live:
                info["screen_state"] = t.stream.full()
            tasks.append(info)
        return {"type": "snapshot", "seq": self.store.seq, "time": time.time(), "tasks": tasks,
                "events": self.store.query(limit=events), "prompts": self.prompts.list(),
                "core": self.info()}

    def info(self):
        from linkback import remote as lremote
        from retroterm import emulation
        from retroterm.terminal import available_protocols
        return {"name": "llcore", "started": self.started, "state_dir": self.state_dir,
                "download_dir": self.download_dir, "xferlog": self.xferlog.path,
                "laplink_kinds": lremote.KINDS, "laplink_short": lremote.SHORT, "laplink_speeds": lremote.SPEEDS,
                "laplink_default_cp": lremote.DEFAULT_CP, "emulations": list(emulation.NAMES),
                "protocols": list(available_protocols()), "home": os.path.expanduser("~")}

    # ---- the ticker
    def _tick_loop(self):
        last_save = last_flush = 0
        while not self.stopping:
            t0 = time.monotonic()
            for task in list(self.tasks.values()):
                try:
                    task.tick()
                    if task.stream is not None and task.live:
                        d = task.stream.diff()
                        if d:
                            d.update(type="screen", task=task.id)
                            self.publish(d)
                except Exception:           # noqa: BLE001 - one task's trouble stops no other
                    log.exception("task %s tick", task.id)
            try:
                self.prompts.expire()
            except Exception:               # noqa: BLE001
                log.exception("prompts")
            with self.lock:
                changed, self.changed = self.changed, set()
            for tid in changed:
                task = self.tasks.get(tid)
                if task is not None:
                    self.publish({"type": "task", "task": task.info()})
            now = time.monotonic()
            if self.tasks_dirty and now - last_save > 1.0:
                last_save = now
                try:
                    self._save_tasks()
                except OSError:
                    log.exception("tasks.json")
            if now - last_flush > 30:
                last_flush = now
                try:
                    self.tokens.flush()
                except OSError:
                    pass
            time.sleep(max(0.005, TICK - (time.monotonic() - t0)))

    def stop(self):
        for t in list(self.tasks.values()):
            if t.live:
                try:
                    t.close()
                except Exception:           # noqa: BLE001
                    log.exception("closing task %s", t.id)
        self.stopping = True
        self.ticker.join(2)
        try:
            self._save_tasks()
        except OSError:
            pass
        self.tokens.flush()
        self.event("core", None, text="core stopped")
        self.hub.close()
        self.store.close()
