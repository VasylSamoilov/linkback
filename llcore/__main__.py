# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""llcore: the headless core of linkback (LapLink and retroterm sessions as tasks, a REST API and a
websocket stream, the web interface).

    python3 -m llcore serve [--bind ADDR] [--port N]      run the core (127.0.0.1:7471 by default)
    python3 -m llcore login [--url URL] [--token TOKEN]   store a long-term token for the CLI
    python3 -m llcore login --web [--no-open]             a one-time link that logs a browser in
    python3 -m llcore logout
    python3 -m llcore token create NAME [--expires 30d] | token list | token revoke NAME|ID | token revoke --all
    python3 -m llcore tasks                               the core's tasks
"""
import argparse
import datetime
import os
import socket
import sys
import time

from .client import DEFAULT_URL, Client, ClientError, config_path, load_config, save_config
from .core import default_state_dir


def cmd_serve(a):
    from .core import Core
    from .server import Server
    if a.bind not in ("127.0.0.1", "localhost", "::1"):
        print("note: listening on %s: other machines can reach the core (a token is still needed)" % a.bind,
              file=sys.stderr)
    core = Core(a.state_dir, a.log_dir, a.phonebook, a.download_dir)
    try:
        srv = Server(core, a.bind, a.port)
    except OSError as e:
        core.stop()
        print("llcore: cannot listen on %s:%d: %s" % (a.bind, a.port, e.strerror or e), file=sys.stderr)
        return 1
    srv.start()
    print("llcore on %s (state in %s; the owner token is in %s)" % (srv.url, core.state_dir,
                                                                    os.path.join(core.state_dir, "owner-token")))
    print("log in: python3 -m llcore login, then python3 -m llcore login --web for the browser")
    sys.stdout.flush()
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
    finally:
        srv.stop()
        core.stop()
    return 0


def _owner_token(state_dir):
    try:
        with open(os.path.join(state_dir or default_state_dir(), "owner-token"), encoding="ascii") as f:
            return f.read().strip()
    except OSError:
        return None


def cmd_login(a):
    cfg = load_config()
    url = (a.url or cfg.get("url") or DEFAULT_URL).rstrip("/")
    if a.web:
        token = a.token or cfg.get("token") or _owner_token(a.state_dir)
        if not token:
            print("llcore: log in first (python3 -m llcore login)", file=sys.stderr)
            return 1
        r = Client(url, token).post("/api/auth/web-code")
        print(r["url"])
        print("(one use, within %d seconds)" % r["expires_in"], file=sys.stderr)
        if not a.no_open:
            import webbrowser
            webbrowser.open(r["url"])
        return 0
    if a.token:
        who = Client(url, a.token).get("/api/whoami")
        save_config({"url": url, "token": a.token})
        print("logged in to %s as token %s (%s); stored in %s" % (url, who["token"]["name"], who["token"]["id"],
                                                                 config_path()))
        return 0
    owner = _owner_token(a.state_dir)
    if not owner:
        print("llcore: no owner token here (%s): start the core on this machine first, or paste a token made "
              "on the core's machine: login --url URL --token TOKEN" % os.path.join(
                  a.state_dir or default_state_dir(), "owner-token"), file=sys.stderr)
        return 1
    c = Client(url, owner)
    base = a.name or "cli@%s" % socket.gethostname()
    names = {t["name"] for t in c.get("/api/tokens")["tokens"]}
    name, n = base, 2
    while name in names:
        name, n = "%s-%d" % (base, n), n + 1
    r = c.post("/api/tokens", {"name": name, "kind": "cli"})
    save_config({"url": url, "token": r["token"]})
    print("logged in to %s: token %s (%s) stored in %s" % (url, name, r["record"]["id"], config_path()))
    return 0


def cmd_logout(a):
    cfg = load_config()
    if not cfg.get("token"):
        print("not logged in")
        return 0
    c = Client()
    try:
        me = c.get("/api/whoami")["token"]
        c.delete("/api/tokens/%s" % me["id"])
    except (ClientError, OSError) as e:
        print("note: the core did not revoke the token: %s" % e, file=sys.stderr)
    cfg.pop("token", None)
    save_config(cfg)
    print("logged out")
    return 0


def _when(t):
    return datetime.datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M") if t else "-"


def cmd_token(a):
    c = Client(token=load_config().get("token") or _owner_token(a.state_dir))
    if a.what == "create":
        if not a.name:
            print("token create NAME", file=sys.stderr)
            return 2
        r = c.post("/api/tokens", {"name": a.name, "expires": a.expires})
        print(r["token"])
        print("(shown once: keep it; revoke with: token revoke %s)" % a.name, file=sys.stderr)
    elif a.what == "list":
        rows = c.get("/api/tokens")["tokens"]
        print("%-14s %-24s %-6s %-16s %-16s %s" % ("ID", "NAME", "KIND", "CREATED", "LAST USED", "FROM"))
        for t in rows:
            exp = " (expires %s)" % _when(t["expires"]) if t.get("expires") else ""
            print("%-14s %-24s %-6s %-16s %-16s %s%s" % (t["id"], t["name"][:24], t["kind"], _when(t["created"]),
                                                       _when(t["last_used"]), t["last_from"] or "-", exp))
    elif a.what == "revoke":
        if a.all:
            r = c.delete("/api/tokens", all=1)
        elif a.name:
            r = c.delete("/api/tokens/%s" % a.name)
        else:
            print("token revoke NAME|ID, or --all", file=sys.stderr)
            return 2
        print("revoked %s; %d websocket(s) closed" % (", ".join(r["revoked"]) or "nothing", r["closed"]))
    return 0


def cmd_tasks(a):
    for t in Client().get("/api/tasks", all=1 if a.all else None)["tasks"]:
        print("%4d %-9s %-12s %s  %s" % (t["id"], t["kind"], t["state"], t["title"], t.get("text") or ""))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="llcore", description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__.split("\n\n", 1)[1])
    ap.add_argument("--state-dir", help="the core's state folder (default %s)" % default_state_dir())
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="run the core")
    s.add_argument("--bind", default="127.0.0.1", help="address to listen on (default 127.0.0.1; 0.0.0.0 for the "
                                                       "network)")
    s.add_argument("--port", type=int, default=7471)
    s.add_argument("--log-dir", help="retroterm's transfer log folder (default $RETROTERM_LOG_DIR or "
                                     "~/.local/share/retroterm)")
    s.add_argument("--phonebook", help="retroterm's dialling directory")
    s.add_argument("--download-dir", help="where terminal downloads go (default <state>/downloads)")
    s.set_defaults(fn=cmd_serve)
    s = sub.add_parser("login", help="store a token for the CLI, or make a web login link")
    s.add_argument("--url", help="the core (default %s)" % DEFAULT_URL)
    s.add_argument("--token", help="a token made on the core's machine (remote login)")
    s.add_argument("--name", help="the new token's name (default cli@HOST)")
    s.add_argument("--web", action="store_true", help="print and open a one-time link for the browser")
    s.add_argument("--no-open", action="store_true", help="--web: print the link only")
    s.set_defaults(fn=cmd_login)
    s = sub.add_parser("logout", help="revoke and forget the stored token")
    s.set_defaults(fn=cmd_logout)
    s = sub.add_parser("token", help="create, list or revoke tokens")
    s.add_argument("what", choices=["create", "list", "revoke"])
    s.add_argument("name", nargs="?")
    s.add_argument("--expires", help="create: 30d, 12h, 90m (default never)")
    s.add_argument("--all", action="store_true", help="revoke: every token but the one asking")
    s.set_defaults(fn=cmd_token)
    s = sub.add_parser("tasks", help="list the core's tasks")
    s.add_argument("--all", action="store_true", help="the ended ones too")
    s.set_defaults(fn=cmd_tasks)
    a = ap.parse_args(argv)
    try:
        return a.fn(a)
    except ClientError as e:
        print("llcore: %s" % e.text, file=sys.stderr)
        return 1
    except OSError as e:
        print("llcore: cannot reach the core: %s" % (getattr(e, "reason", None) or e), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
