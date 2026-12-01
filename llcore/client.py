# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""A client of the core's REST API (urllib), and the user's login: the core's URL and a long-term token in
$LLCORE_CONFIG, else $XDG_CONFIG_HOME/linkback/core.json (~/.config/...; %APPDATA% on Windows),
readable by the user only."""
import json
import os
import urllib.error
import urllib.parse
import urllib.request

from .auth import write_private

DEFAULT_URL = "http://127.0.0.1:7471"


def config_path():
    if os.environ.get("LLCORE_CONFIG"):
        return os.environ["LLCORE_CONFIG"]
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    if os.name == "nt":
        base = os.environ.get("APPDATA") or base
    return os.path.join(base, "linkback", "core.json")


def load_config(path=None):
    try:
        with open(path or config_path(), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_config(d, path=None):
    write_private(path or config_path(), json.dumps(d, indent=1) + "\n")


class ClientError(Exception):
    def __init__(self, status, text):
        super().__init__("%s: %s" % (status, text))
        self.status, self.text = status, text


class Client:
    def __init__(self, url=None, token=None, timeout=60.0):
        cfg = load_config()
        self.url = (url or cfg.get("url") or DEFAULT_URL).rstrip("/")
        self.token = token if token is not None else cfg.get("token")
        self.timeout = timeout

    def request(self, method, path, body=None, raw=None, headers=None):
        data = raw if raw is not None else (json.dumps(body).encode("utf-8") if body is not None else None)
        req = urllib.request.Request(self.url + path, data=data, method=method)
        if self.token:
            req.add_header("Authorization", "Bearer " + self.token)
        if body is not None:
            req.add_header("Content-Type", "application/json")
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                out = r.read()
                if r.headers.get_content_type() == "application/json":
                    return json.loads(out.decode("utf-8"))
                return out
        except urllib.error.HTTPError as e:
            text = e.read().decode("utf-8", "replace")
            try:
                text = json.loads(text).get("error", text)
            except ValueError:
                pass
            raise ClientError(e.code, text) from None

    def get(self, _path, **query):
        q = {k: v for k, v in query.items() if v is not None}
        return self.request("GET", _path + ("?" + urllib.parse.urlencode(q) if q else ""))

    def post(self, path, body=None):
        return self.request("POST", path, body if body is not None else {})

    def put(self, _path, data, **query):
        q = urllib.parse.urlencode(query)
        return self.request("PUT", _path + ("?" + q if q else ""), raw=data,
                            headers={"Content-Type": "application/octet-stream"})

    def delete(self, _path, **query):
        q = urllib.parse.urlencode({k: v for k, v in query.items() if v is not None})
        return self.request("DELETE", _path + ("?" + q if q else ""))

    def act(self, task, action, **args):
        return self.post("/api/tasks/%d/%s" % (task, action), args)["result"]

    def websocket(self):
        from . import ws
        u = urllib.parse.urlsplit(self.url)
        return ws.connect("ws://%s/api/ws" % u.netloc, {"Authorization": "Bearer " + (self.token or "")})
