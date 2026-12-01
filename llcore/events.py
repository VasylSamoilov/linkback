# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""The event store and the live stream.

EventStore: every status change, progress step (a few a second at most), result, request, chat line and
prompt, as one JSON line in <state>/events.jsonl, with a sequence number; the recent ones in memory for
queries and snapshots. Screen cells are not stored (they stream; the current screen is in every snapshot).

Hub: the clients' websockets. Each client has a bounded queue and its own writer thread; a client that
falls behind is dropped (it reconnects and gets a new snapshot). subscribe() takes the snapshot and
registers the client under the store's lock, so no event falls between the two."""
import json
import os
import queue
import threading
import time

KEEP = 20000


class EventStore:
    def __init__(self, path, keep=KEEP):
        self.path = path
        self.keep = keep
        self.lock = threading.RLock()
        self.events = []
        self.seq = 0
        self.listeners = []
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as f:
                for line in f:
                    try:
                        ev = json.loads(line)
                    except ValueError:
                        continue            # a torn last line
                    self.events.append(ev)
                    if len(self.events) > keep * 2:
                        del self.events[:keep]
            del self.events[:-keep]
            self.seq = max([e.get("seq", 0) for e in self.events] + [0])
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.file = open(path, "a", encoding="utf-8")

    def add(self, kind, task=None, persist=True, **data):
        with self.lock:
            self.seq += 1
            ev = {"seq": self.seq, "ts": round(time.time(), 3), "kind": kind, "task": task}
            ev.update(data)
            if persist:
                self.events.append(ev)
                if len(self.events) > self.keep * 2:
                    del self.events[:self.keep]
                try:
                    self.file.write(json.dumps(ev, ensure_ascii=False, default=str) + "\n")
                    self.file.flush()
                except (OSError, ValueError):
                    pass
            for f in list(self.listeners):
                f({"type": "event", "event": ev})
        return ev

    def query(self, task=None, kind=None, since=None, before=None, limit=200):
        """The newest `limit` events matching, oldest first. kind: one name or a comma list."""
        kinds = set(kind.split(",")) if isinstance(kind, str) and kind else set(kind or ())
        out = []
        with self.lock:
            for ev in reversed(self.events):
                if before is not None and ev["seq"] >= before:
                    continue
                if since is not None and ev["seq"] <= since:
                    break
                if task is not None and ev.get("task") != task:
                    continue
                if kinds and ev["kind"] not in kinds:
                    continue
                out.append(ev)
                if len(out) >= limit:
                    break
        return out[::-1]

    def close(self):
        with self.lock:
            try:
                self.file.close()
            except OSError:
                pass


class Client:
    def __init__(self, ws, token_id, name=""):
        self.ws, self.token_id, self.name = ws, token_id, name
        self.q = queue.Queue(maxsize=4000)
        self.alive = True
        self.thread = threading.Thread(target=self._writer, name="ws-writer", daemon=True)

    def put(self, msg):
        if not self.alive:
            return
        try:
            self.q.put_nowait(msg)
        except queue.Full:
            self.drop("too slow")

    def drop(self, why=""):
        """Called from any thread, also the ticker's or under the store's lock: it must never block."""
        self.alive = False
        try:
            self.q.put_nowait(None)
        except queue.Full:
            pass
        self.ws.abort()

    def _writer(self):
        while self.alive:
            msg = self.q.get()
            if msg is None:
                break
            try:
                self.ws.send_json(msg)
            except OSError:
                break
        if self.alive:
            self.alive = False
            self.ws.close()
        else:
            self.ws.abort()
            try:
                self.ws.sock.close()
            except OSError:
                pass


class Hub:
    def __init__(self, store):
        self.store = store
        self.clients = []
        store.listeners.append(self.publish)

    def publish(self, msg):
        for c in list(self.clients):
            if c.alive:
                c.put(msg)
            else:
                self.remove(c)

    def subscribe(self, client, snapshot):
        """snapshot() runs under the store's lock; its result is the client's first message."""
        with self.store.lock:
            client.put(snapshot())
            self.clients.append(client)
        client.thread.start()

    def remove(self, client):
        try:
            self.clients.remove(client)
        except ValueError:
            pass

    def drop_token(self, ids):
        """Close the websockets that use these tokens (revoked)."""
        n = 0
        for c in list(self.clients):
            if c.token_id in ids:
                c.drop("token revoked")
                self.remove(c)
                n += 1
        return n

    def close(self):
        for c in list(self.clients):
            c.drop("")
        self.clients = []
