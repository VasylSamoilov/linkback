# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""The core's HTTP server: the REST API (llcore/API.md), the websocket stream and the web interface's
static files (llcore/web), on threads (http.server), bound to 127.0.0.1 unless told otherwise.

Every /api request but the login ones needs a token: "Authorization: Bearer <token>" or the HttpOnly
cookie a web login set. Requests with the cookie that change something, and every websocket, must come
from the core's own page (their Origin is checked), so another web page cannot drive the core."""
import email.utils
import glob
import http.cookies
import http.server
import json
import mimetypes
import os
import re
import shutil
import socket
import threading
import time
import urllib.parse

from . import ws
from .events import Client
from .util import ApiError, item_dict, jsonable, need, safe_name

WEB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
DEFAULT_PORT = 7471
PUBLIC = {"/api/auth/cookie", "/api/auth/state"}
ROUTES = []


def route(method, pattern):
    def deco(fn):
        ROUTES.append((method, re.compile("^" + pattern + "$"), fn))
        return fn
    return deco


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "llcore"
    core = None
    srv = None

    def log_message(self, fmt, *args):
        pass

    # ---- plumbing
    @property
    def cookie_name(self):
        return "llcore_%d" % self.server.server_address[1]

    def _token(self):
        h = self.headers.get("Authorization", "")
        if h.lower().startswith("bearer "):
            return h[7:].strip(), "bearer"
        c = http.cookies.SimpleCookie()
        try:
            c.load(self.headers.get("Cookie", ""))
        except http.cookies.CookieError:
            return None, None
        m = c.get(self.cookie_name)
        return (m.value, "cookie") if m else (None, None)

    def _origin_ok(self):
        o = self.headers.get("Origin")
        if not o:
            return True
        return o in ("http://" + (self.headers.get("Host") or ""),)

    def send_json(self, obj, status=200, headers=()):
        body = json.dumps(jsonable(obj), ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if not getattr(self, "body_read", True) and int(self.headers.get("Content-Length") or 0) > 0:
            self.send_header("Connection", "close")
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def error(self, status, text):
        self.send_json({"error": text}, status)

    def body(self, limit=4 << 20):
        n = int(self.headers.get("Content-Length") or 0)
        if n > limit:
            raise ApiError(413, "request too large")
        raw = self.rfile.read(n) if n else b""
        self.body_read = True
        if not raw:
            return {}
        try:
            d = json.loads(raw.decode("utf-8"))
        except ValueError:
            raise ApiError(400, "the body is not JSON")
        if not isinstance(d, dict):
            raise ApiError(400, "the body must be a JSON object")
        return d

    def query(self):
        return {k: v[-1] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).items()}

    def peer(self):
        return self.client_address[0]

    # ---- dispatch
    def do_GET(self):
        self.dispatch("GET")

    def do_HEAD(self):
        self.dispatch("GET")

    def do_POST(self):
        self.dispatch("POST")

    def do_PUT(self):
        self.dispatch("PUT")

    def do_DELETE(self):
        self.dispatch("DELETE")

    def dispatch(self, method):
        self.body_read = False
        try:
            self._dispatch(method)
        finally:
            # a body left unread (refused before it was read) must not be taken for the next request
            if not self.body_read and int(self.headers.get("Content-Length") or 0) > 0:
                self.close_connection = True

    def _dispatch(self, method):
        path = urllib.parse.unquote(urllib.parse.urlsplit(self.path).path)
        try:
            if path.startswith("/login/") and method == "GET":
                return self.web_login(path[7:])
            if not path.startswith("/api/"):
                return self.static(path)
            self.auth = None
            if path not in PUBLIC:
                token, how = self._token()
                rec = self.core.tokens.verify(token, self.peer()) if token else None
                if rec is None:
                    raise ApiError(401, "a token is needed (llcore login, or the web link of llcore login --web)")
                if how == "cookie" and (method != "GET" or path == "/api/ws") and not self._origin_ok():
                    raise ApiError(403, "the request comes from another site")
                if path == "/api/ws" and not self._origin_ok():
                    raise ApiError(403, "the websocket comes from another site")
                self.auth, self.token_text = rec, token
            for m, rx, fn in ROUTES:
                if m == method:
                    mt = rx.match(path)
                    if mt:
                        r = fn(self, *mt.groups())
                        if r is not None:
                            self.send_json(r)
                        return
            raise ApiError(404, "no such API path: %s %s" % (method, path))
        except ApiError as e:
            self.close_connection = self.close_connection or e.status in (401, 413)
            self.error(e.status, e.text)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception as e:          # noqa: BLE001 - a bug answers 500, the core goes on
            import traceback
            traceback.print_exc()
            try:
                self.error(500, "%s: %s" % (type(e).__name__, e))
            except OSError:
                self.close_connection = True

    # ---- static files
    def static(self, path):
        if path in ("", "/"):
            path = "/index.html"
        full = os.path.normpath(os.path.join(WEB, path.lstrip("/")))
        if not full.startswith(WEB + os.sep) or not os.path.isfile(full):
            if "." not in os.path.basename(path):
                full = os.path.join(WEB, "index.html")       # a page of the app: the app
            else:
                raise ApiError(404, "not found")
        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript",):
            ctype += "; charset=utf-8"
        with open(full, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' data: blob:; "
                         "style-src 'self'; connect-src 'self'; frame-ancestors 'none'")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    # ---- web login
    def set_cookie_headers(self, token, max_age=365 * 86400):
        return [("Set-Cookie", "%s=%s; HttpOnly; SameSite=Strict; Path=/; Max-Age=%d" % (
            self.cookie_name, token, max_age))]

    def web_login(self, code):
        by = self.core.tokens.use_code(code)
        if by is None:
            body = ("<!doctype html><meta charset=utf-8><title>Login link</title><p>This login link was used "
                    "already or has expired. Run <code>python3 -m llcore login --web</code> again, or "
                    "<a href=\"/\">paste a token</a>.").encode("utf-8")
            self.send_response(410)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        ua = (self.headers.get("User-Agent") or "browser").split(")")[0].split("(")[-1][:40]
        rec, token = self.core.tokens.create("web %s" % ua, kind="web", expires=365 * 86400, by=by)
        self.core.event("auth", None, text="web login from %s (token %s)" % (self.peer(), rec["id"]),
                        token=rec["id"])
        nxt = self.query().get("next", "/")
        if not nxt.startswith("/") or nxt.startswith("//"):
            nxt = "/"
        self.send_response(303)
        for k, v in self.set_cookie_headers(token):
            self.send_header(k, v)
        self.send_header("Location", nxt)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()


# ---- auth and tokens
@route("GET", "/api/auth/state")
def auth_state(h):
    token, how = h._token()
    rec = h.core.tokens.verify(token, h.peer()) if token else None
    return {"logged_in": rec is not None, "how": how if rec else None, "token": rec}


@route("POST", "/api/auth/cookie")
def auth_cookie(h):
    """The login page: a pasted token becomes the HttpOnly cookie (the token itself, not a new one)."""
    if not h._origin_ok():
        raise ApiError(403, "the request comes from another site")
    token = need(h.body(), "token").strip()
    rec = h.core.tokens.verify(token, h.peer())
    if rec is None:
        raise ApiError(401, "this token is not known (or revoked, or expired)")
    h.core.event("auth", None, text="web login with a pasted token %s from %s" % (rec["id"], h.peer()))
    h.send_json({"ok": True, "token": rec}, headers=h.set_cookie_headers(token))


@route("POST", "/api/auth/logout")
def auth_logout(h):
    """Ends this browser's login; a web token (made by a login link) is revoked with it."""
    if h.auth["kind"] == "web":
        revoke(h, h.auth["id"])
    h.send_json({"ok": True}, headers=h.set_cookie_headers("", 0))


@route("POST", "/api/auth/web-code")
def web_code(h):
    code = h.core.tokens.make_code(h.auth["id"])
    host = h.headers.get("Host") or "127.0.0.1:%d" % h.server.server_address[1]
    return {"code": code, "url": "http://%s/login/%s" % (host, code), "expires_in": 120}


@route("GET", "/api/whoami")
def whoami(h):
    return {"token": h.auth, "peer": h.peer()}


@route("GET", "/api/tokens")
def tokens_list(h):
    return {"tokens": h.core.tokens.list()}


@route("POST", "/api/tokens")
def tokens_create(h):
    from .auth import parse_duration
    b = h.body()
    name = need(b, "name").strip()
    if not name or h.core.tokens.find(name):
        raise ApiError(409, "a token named %r exists" % name)
    try:
        exp = parse_duration(b.get("expires"))
    except ValueError:
        raise ApiError(400, "expires: 30d, 12h, 90m or seconds")
    rec, token = h.core.tokens.create(name, kind=b.get("kind", "named") if b.get("kind") in ("named", "cli")
                                      else "named", expires=exp, by=h.auth["id"])
    h.core.event("auth", None, text="token %s (%s) created by %s" % (rec["name"], rec["id"], h.auth["name"]))
    return {"token": token, "record": rec}


def revoke(h, key, all_but=None):
    ids = h.core.tokens.revoke(key, all_but)
    closed = h.core.hub.drop_token(set(ids))
    if ids:
        h.core.event("auth", None, text="token(s) %s revoked by %s; %d websocket(s) closed" % (
            ", ".join(ids), h.auth["name"], closed), tokens=ids)
    return ids, closed


@route("DELETE", "/api/tokens")
def tokens_revoke_all(h):
    if h.query().get("all") not in ("1", "true", "yes"):
        raise ApiError(400, "DELETE /api/tokens?all=1 revokes every token but the one asking")
    ids, closed = revoke(h, None, all_but=h.auth["id"])
    return {"revoked": ids, "closed": closed}


@route("DELETE", "/api/tokens/([^/]+)")
def tokens_revoke(h, key):
    found = h.core.tokens.find(key)
    if not found:
        raise ApiError(404, "no token %r" % key)
    if all(t["kind"] == "owner" for t in found):
        raise ApiError(409, "the owner token stays (it is the core's own; delete its file and restart the core "
                            "for a new one)")
    ids, closed = revoke(h, key)
    return {"revoked": ids, "closed": closed}


# ---- the core
@route("GET", "/api/info")
def info(h):
    return h.core.info()


@route("GET", "/api/ports")
def ports(h):
    out = []
    try:
        from serial.tools import list_ports
        for p in sorted(list_ports.comports(), key=lambda p: p.device):
            out.append({"port": p.device, "text": p.description or "", "type": "serial"})
    except ImportError:
        for dev in sorted(glob.glob("/dev/ttyS[0-9]*") + glob.glob("/dev/ttyUSB*") + glob.glob("/dev/ttyACM*")):
            out.append({"port": dev, "text": "", "type": "serial"})
    for dev in sorted(glob.glob("/dev/parport*")):
        out.append({"port": "parport:" + dev, "text": "parallel port", "type": "parallel"})
    if os.name == "nt":
        out += [{"port": "lpt:%s" % a, "text": "parallel port", "type": "parallel"} for a in ("0x378", "0x278")]
    dosbox = [{"port": "dosbox:127.0.0.1:%d" % n, "text": t, "type": "dosbox"} for n, t in (
        (7101, "DOSBox-X: LLRA"), (7110, "DOSBox-X: LapLink 6 host"), (7120, "DOSBox-X: Windows peer"))]
    return {"ports": out, "dosbox": dosbox,
            "terminal": ["telnet:HOST:PORT", "socket://HOST:PORT", "rfc2217://HOST:PORT", "dosbox:HOST:PORT",
                         "exec:COMMAND", "parport:/dev/parport0"]}


@route("GET", "/api/codepages")
def codepages(h):
    from linkback import remote as lremote
    from llra.codepage import list_codepages
    q = h.query()
    if q.get("kind"):
        return {"codepages": lremote.codepages(q["kind"])}
    return {"groups": list_codepages()}


@route("GET", "/api/font")
def font(h):
    from .screens import font_table
    q = h.query()
    try:
        return font_table(q.get("look", "vga"), q.get("cp", "cp437"), int(q.get("h", 16)), q.get("mode", "80x25"))
    except (ValueError, LookupError, OSError) as e:
        raise ApiError(400, str(e))


@route("GET", "/api/tasks")
def tasks_list(h):
    return {"tasks": h.core.task_list(h.query().get("all") in ("1", "true"))}


@route("POST", "/api/tasks")
def tasks_create(h):
    t = h.core.create_task(h.body())
    return {"task": t.info()}


@route("GET", "/api/tasks/([0-9]+)")
def task_get(h, tid):
    return {"task": h.core.get_task(tid).info()}


@route("DELETE", "/api/tasks/([0-9]+)")
def task_close(h, tid):
    t = h.core.close_task(tid, forget=h.query().get("forget") in ("1", "true"))
    return {"task": t.info()}


@route("GET", "/api/tasks/([0-9]+)/screen")
def task_screen(h, tid):
    t = h.core.get_task(tid)
    if t.stream is None:
        raise ApiError(404, "this task has no screen")
    return t.stream.full()


@route("POST", "/api/tasks/([0-9]+)/([a-z0-9_-]+)")
def task_action(h, tid, action):
    t = h.core.get_task(tid)
    return {"result": t.act(action, h.body())}


@route("GET", "/api/events")
def events(h):
    q = h.query()
    try:
        task = int(q["task"]) if q.get("task") else None
        since = int(q["since"]) if q.get("since") else None
        before = int(q["before"]) if q.get("before") else None
        limit = max(1, min(5000, int(q.get("limit", 200))))
    except ValueError:
        raise ApiError(400, "task, since, before and limit are numbers")
    return {"events": h.core.store.query(task, q.get("kind"), since, before, limit), "seq": h.core.store.seq}


@route("GET", "/api/prompts")
def prompts(h):
    return {"prompts": h.core.prompts.list()}


@route("POST", "/api/prompts/([0-9]+)")
def prompt_answer(h, pid):
    b = h.body()
    if "answer" not in b:
        raise ApiError(400, "answer: missing (null refuses a file question)")
    p = h.core.prompts.answer(int(pid), b["answer"], by=h.auth["name"])
    return {"prompt": p.id, "answer": p.answer}


# ---- this computer's files
def _local_path(q, key="path"):
    p = q.get(key)
    if not p:
        raise ApiError(400, "%s: missing" % key)
    return os.path.abspath(os.path.expanduser(p))


@route("GET", "/api/local/list")
def local_list(h):
    from linkback.remote import LocalFS
    q = h.query()
    path = _local_path(q) if q.get("path") else os.path.expanduser("~")
    fs = LocalFS()
    try:
        items = fs.listdir(path)
    except OSError as e:
        raise ApiError(404 if isinstance(e, FileNotFoundError) else 403, "%s: %s" % (path, e.strerror or e))
    return {"path": path, "parent": fs.parent(path), "free": fs.free(path), "sep": os.sep,
            "drives": [d.letter for d in fs.drives()], "items": [item_dict(i) for i in items]}


@route("POST", "/api/local/mkdir")
def local_mkdir(h):
    b = h.body()
    path = os.path.join(_local_path(b), safe_name(need(b, "name")))
    try:
        os.mkdir(path)
    except OSError as e:
        raise ApiError(409, "%s: %s" % (path, e.strerror or e))
    h.core.event("local", None, action="mkdir", path=path, text="new folder %s" % path)
    return {"path": path}


@route("POST", "/api/local/rename")
def local_rename(h):
    from linkback.remote import LocalFS
    b = h.body()
    path = _local_path(b)
    try:
        LocalFS().rename(path, need(b, "name"))
    except (OSError, ValueError) as e:
        raise ApiError(409, str(e))
    h.core.event("local", None, action="rename", path=path, name=b["name"], text="rename %s to %s" % (path,
                                                                                                    b["name"]))
    return {}


@route("POST", "/api/local/delete")
def local_delete(h):
    from linkback.remote import LocalFS
    errors, paths = [], [os.path.abspath(os.path.expanduser(p)) for p in need(h.body(), "paths", list)]
    for path in paths:
        try:
            LocalFS().remove(path, os.path.isdir(path))
        except OSError as e:
            errors.append("%s: %s" % (path, e.strerror or e))
    h.core.event("local", None, action="delete", paths=paths, errors=errors,
                 text="delete %s" % ", ".join(paths[:5]))
    return {"errors": errors}


@route("GET", "/api/local/file")
def local_file(h):
    path = _local_path(h.query())
    if not os.path.isfile(path):
        raise ApiError(404, "%s: not a file" % path)
    size = os.path.getsize(path)
    name = os.path.basename(path)
    h.send_response(200)
    h.send_header("Content-Type", "application/octet-stream")
    h.send_header("Content-Length", str(size))
    h.send_header("Content-Disposition", "attachment; filename*=UTF-8''%s" % urllib.parse.quote(name))
    h.send_header("Last-Modified", email.utils.formatdate(os.path.getmtime(path), usegmt=True))
    h.end_headers()
    if h.command != "HEAD":
        with open(path, "rb") as f:
            shutil.copyfileobj(f, h.wfile, 1 << 16)


def _receive(h, path, overwrite):
    if os.path.exists(path) and not overwrite:
        raise ApiError(409, "%s: exists (overwrite=1 to replace it)" % path)
    n = int(h.headers.get("Content-Length") or -1)
    if n < 0:
        raise ApiError(411, "Content-Length is needed")
    tmp = path + ".part"
    left = n
    with open(tmp, "wb") as f:
        while left:
            chunk = h.rfile.read(min(left, 1 << 16))
            if not chunk:
                break
            f.write(chunk)
            left -= len(chunk)
    h.body_read = True
    if left:
        os.remove(tmp)
        raise ApiError(400, "the upload ended early")
    os.replace(tmp, path)
    return n


@route("PUT", "/api/local/file")
def local_upload(h):
    """The body is the file (raw bytes); path: the folder, name: the file's name."""
    q = h.query()
    folder = _local_path(q)
    if not os.path.isdir(folder):
        raise ApiError(404, "%s: no such folder" % folder)
    path = os.path.join(folder, safe_name(need(q, "name")))
    n = _receive(h, path, q.get("overwrite") in ("1", "true"))
    h.core.event("local", None, action="upload", path=path, size=n, text="uploaded %s (%d bytes)" % (path, n))
    return {"path": path, "size": n}


@route("PUT", "/api/uploads/([0-9]+)/([^/]+)")
def staged_upload(h, tid, name):
    """Files for a terminal's upload or an rz prompt, kept by the core until the task is gone."""
    h.core.get_task(tid)
    path = os.path.join(h.core.upload_dir(tid), safe_name(name))
    n = _receive(h, path, True)
    h.core.event("staged", int(tid), name=os.path.basename(path), size=n, text="file %s ready to send" % name)
    return {"name": os.path.basename(path), "path": path, "size": n}


@route("GET", "/api/uploads/([0-9]+)")
def staged_list(h, tid):
    d = h.core.upload_dir(int(tid))
    return {"files": [{"name": n, "size": os.path.getsize(os.path.join(d, n))} for n in sorted(os.listdir(d))
                      if os.path.isfile(os.path.join(d, n))]}


# ---- the transfer log (retroterm's), phonebook
@route("GET", "/api/xferlog")
def xferlog_list(h):
    q = h.query()
    entries = h.core.xferlog.entries()
    for k in ("peer", "protocol", "direction"):
        if q.get(k):
            entries = [e for e in entries if q[k].lower() in str(e.get(k, "")).lower()]
    if q.get("since"):
        entries = [e for e in entries if str(e.get("time", "")) >= q["since"]]
    limit = int(q.get("limit", 500))
    from retroterm.transfer.status import fmt_line
    out = [dict(e, line_text=fmt_line(e.get("line"))) for e in entries[-limit:][::-1]]   # as the CLI shows it
    return {"entries": out, "total": len(entries)}


@route("GET", "/api/xferlog/stats")
def xferlog_stats(h):
    q = h.query()
    by = tuple(x for x in q.get("by", "peer,protocol").split(",") if x)
    try:
        rows = h.core.xferlog.stats(peer=q.get("peer") or None, since=q.get("since") or None, by=by)
    except (ValueError, KeyError) as e:
        raise ApiError(400, str(e))
    return {"rows": rows, "by": by}


@route("POST", "/api/xferlog/([0-9]+)/(apply-mode|date|convert|undo)")
def xferlog_action(h, n, action):
    b = h.body()
    log = h.core.xferlog
    try:
        if action == "apply-mode":
            r = log.apply_mode(int(n))
        elif action == "date":
            r = log.set_date(int(n), bool(b.get("arrival")))
        elif action == "convert":
            r = log.convert(int(n), b.get("to", "local"), b.get("codepage"))
        else:
            r = log.undo(int(n))
    except (ValueError, KeyError, OSError, LookupError) as e:
        raise ApiError(409, str(e))
    h.core.event("xferlog", None, entry=int(n), action=action, text="%s on log entry %s" % (action, n))
    return {"result": r}


@route("GET", "/api/phonebook")
def phonebook_get(h):
    from retroterm import phonebook
    try:
        entries = phonebook.load(h.core.phonebook_path)
    except OSError:
        entries = []
    return {"path": h.core.phonebook_path, "entries": [{"name": e.name, "target": e.target, "options": e.options,
                                                        "number": e.is_number} for e in entries]}


@route("PUT", "/api/phonebook")
def phonebook_put(h):
    from retroterm import phonebook
    entries = []
    for e in need(h.body(), "entries", list):
        name, target = str(e.get("name", "")).strip(), str(e.get("target", "")).strip()
        if not name or not target or "|" in name + target:
            raise ApiError(400, "every entry needs a name and a target (no '|')")
        opts = {str(k): str(v) for k, v in (e.get("options") or {}).items() if v not in (None, "")}
        entries.append(phonebook.Entry(name, target, opts))
    phonebook.save(entries, h.core.phonebook_path)
    h.core.event("phonebook", None, text="phonebook saved (%d entries)" % len(entries))
    return {"saved": len(entries)}


# ---- the websocket
@route("GET", "/api/ws")
def websocket(h):
    if h.headers.get("Upgrade", "").lower() != "websocket" or not h.headers.get("Sec-WebSocket-Key"):
        raise ApiError(400, "a websocket upgrade is expected here")
    h.send_response(101)
    h.send_header("Upgrade", "websocket")
    h.send_header("Connection", "Upgrade")
    h.send_header("Sec-WebSocket-Accept", ws.accept_key(h.headers["Sec-WebSocket-Key"]))
    h.end_headers()
    h.wfile.flush()
    sock = ws.Socket(h.connection, h.rfile)
    client = Client(sock, h.auth["id"], h.auth["name"])
    events = int(h.query().get("events", 200))
    h.core.hub.subscribe(client, lambda: h.core.snapshot(events))
    try:
        while client.alive:
            msg = sock.recv()
            if msg is None:
                break
            if isinstance(msg, str) and msg.startswith("{"):
                try:
                    m = json.loads(msg)
                except ValueError:
                    continue
                if m.get("type") == "ping":
                    client.put({"type": "pong", "time": time.time(), "id": m.get("id")})
            if h.core.tokens.verify(h.token_text, h.peer()) is None:
                client.drop("token revoked")
                break
    finally:
        client.alive = False
        client.put(None)
        h.core.hub.remove(client)
        h.close_connection = True


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, core, host="127.0.0.1", port=DEFAULT_PORT):
        handler = type("CoreHandler", (Handler,), {"core": core})
        family = socket.AF_INET6 if ":" in host else socket.AF_INET
        self.address_family = family
        super().__init__((host, port), handler)
        self.core = core
        self.thread = None

    @property
    def url(self):
        host, port = self.server_address[:2]
        if host in ("0.0.0.0", "::"):
            host = "127.0.0.1"
        return "http://%s:%d" % ("[%s]" % host if ":" in host else host, port)

    def start(self):
        self.thread = threading.Thread(target=self.serve_forever, name="llcore-http", daemon=True)
        self.thread.start()
        return self

    def stop(self):
        self.core.hub.close()
        self.shutdown()
        self.server_close()
