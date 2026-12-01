# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""Access by token only, localhost included.

A token is "llc_<id>.<secret>". The store keeps the id, a name, a random salt and SHA-256(salt + secret),
never the secret. The owner token is made at the core's first start and written to <state>/owner-token,
readable by the user only. Web logins exchange a one-time code (a short life, used once) for a token of
their own, which then lives in an HttpOnly cookie."""
import hashlib
import hmac
import json
import os
import secrets
import threading
import time

PREFIX = "llc_"
CODE_LIFE = 120.0


def write_private(path, text):
    """Write a file only the user can read (created 0600, not chmod-ed afterwards)."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".new"
    try:
        os.unlink(tmp)
    except FileNotFoundError:
        pass
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def parse_duration(text):
    """'30d', '12h', '90m', '3600' (seconds) -> seconds; None for empty / 'never'."""
    if text in (None, "", "never", 0):
        return None
    t = str(text).strip().lower()
    mult = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 7 * 86400}
    if t[-1] in mult:
        return float(t[:-1]) * mult[t[-1]]
    return float(t)


def _hash(salt, secret):
    return hashlib.sha256((salt + secret).encode("ascii")).hexdigest()


class TokenStore:
    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.tokens = []
        self.codes = {}                 # one-time web codes: code -> (expires, by token id)
        self.dirty_since = None
        try:
            with open(path, encoding="utf-8") as f:
                self.tokens = [t for t in json.load(f).get("tokens", []) if isinstance(t, dict) and t.get("id")]
        except (OSError, ValueError, AttributeError):
            self.tokens = []

    # ---- the file
    def _save(self):
        write_private(self.path, json.dumps({"tokens": self.tokens}, indent=1))
        self.dirty_since = None

    def flush(self):
        """Last-used times are kept in memory and written now and then (not on every request)."""
        with self.lock:
            if self.dirty_since is not None:
                self._save()

    # ---- tokens
    def create(self, name, kind="named", expires=None, by=None):
        """-> (public record, token). expires: seconds from now or None."""
        with self.lock:
            tid = secrets.token_hex(6)
            while any(t["id"] == tid for t in self.tokens):
                tid = secrets.token_hex(6)
            secret = secrets.token_urlsafe(32)
            salt = secrets.token_hex(16)
            now = time.time()
            rec = {"id": tid, "name": name or tid, "kind": kind, "salt": salt, "hash": _hash(salt, secret),
                   "created": now, "expires": now + expires if expires else None, "last_used": None,
                   "last_from": None, "by": by}
            self.tokens.append(rec)
            self._save()
        return public(rec), "%s%s.%s" % (PREFIX, tid, secret)

    def verify(self, token, peer=None):
        """The token's record (public fields) or None. Updates its last use."""
        if not token or not token.startswith(PREFIX) or "." not in token:
            return None
        tid, secret = token[len(PREFIX):].split(".", 1)
        with self.lock:
            rec = next((t for t in self.tokens if t["id"] == tid), None)
            if rec is None or not hmac.compare_digest(rec["hash"], _hash(rec["salt"], secret)):
                return None
            now = time.time()
            if rec.get("expires") and now > rec["expires"]:
                return None
            if rec.get("last_from") != peer or not rec.get("last_used") or now - rec["last_used"] > 60:
                self.dirty_since = self.dirty_since or now
            rec["last_used"], rec["last_from"] = now, peer
            return public(rec)

    def list(self):
        with self.lock:
            return [public(t) for t in self.tokens]

    def find(self, key):
        with self.lock:
            return [public(t) for t in self.tokens if key in (t["id"], t["name"])]

    def revoke(self, key=None, all_but=None):
        """Revoke by id or name, or every token except all_but (an id) when key is None -> revoked ids. The
        owner token is never revoked here (its file would go stale): ensure_owner replaces it."""
        with self.lock:
            if key is None:
                gone = [t for t in self.tokens if t["id"] != all_but and t.get("kind") != "owner"]
            else:
                gone = [t for t in self.tokens if key in (t["id"], t["name"]) and t.get("kind") != "owner"]
            ids = {t["id"] for t in gone}
            if ids:
                self.tokens = [t for t in self.tokens if t["id"] not in ids]
                self._save()
            for code, (_, by) in list(self.codes.items()):
                if by in ids:
                    del self.codes[code]
        return sorted(ids)

    def owner(self):
        with self.lock:
            return next((public(t) for t in self.tokens if t.get("kind") == "owner"), None)

    # ---- one-time web codes
    def make_code(self, by):
        code = secrets.token_urlsafe(24)
        with self.lock:
            now = time.time()
            for c, (exp, _) in list(self.codes.items()):
                if exp < now:
                    del self.codes[c]
            self.codes[code] = (now + CODE_LIFE, by)
        return code

    def use_code(self, code):
        """The id of the token that made the code, once; None when unknown, used or expired."""
        with self.lock:
            exp, by = self.codes.pop(code, (0, None))
        return by if exp >= time.time() else None


def public(rec):
    return {k: rec.get(k) for k in ("id", "name", "kind", "created", "expires", "last_used", "last_from", "by")}


def ensure_owner(store, state_dir):
    """The owner token: made at the first start (or when its file or record is gone) -> token text."""
    path = os.path.join(state_dir, "owner-token")
    text = None
    try:
        with open(path, encoding="ascii") as f:
            text = f.read().strip()
    except OSError:
        pass
    rec = store.verify(text, "core") if text else None
    if rec is not None and rec["kind"] == "owner":
        return text
    with store.lock:
        store.tokens = [t for t in store.tokens if t.get("kind") != "owner"]
    _, text = store.create("owner", kind="owner")
    write_private(path, text + "\n")
    return text
