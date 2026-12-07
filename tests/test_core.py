# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""llcore end to end over HTTP and its websocket (urllib and llcore.ws, the core in this process on a free
port): tokens (owner, login, web link, revoke closing the websocket), an LLRA session against our own
FolderServer on a socket pair (list, copy both ways, the overwrite prompt answered over REST, events and
the transfer log), a retroterm session on exec: with sz (auto-download events, the file downloadable) and
rz (the "which files?" prompt answered with an uploaded file), and a reattach snapshot."""
import json
import os
import select
import shlex
import shutil
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request

from linkback import remote
from llcore import ws
from llcore.client import Client, ClientError
from llcore.core import Core
from llcore.server import Server
from tests.test_linkback_gui import LlraPeer
from tests.test_loop import PipeTransport

SCRATCH = os.path.join(tempfile.gettempdir(), "linkback-tests", "core")


def scratch(prefix):
    os.makedirs(SCRATCH, exist_ok=True)
    return tempfile.mkdtemp(prefix=prefix, dir=SCRATCH)


def until(cond, timeout=120, what="condition"):
    end = time.monotonic() + timeout
    while True:
        v = cond()
        if v:
            return v
        if time.monotonic() > end:
            raise AssertionError("timed out waiting for " + what)
        time.sleep(0.05)


class CoreCase(unittest.TestCase):
    def setUp(self):
        self.dir = scratch("core-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.core = Core(os.path.join(self.dir, "state"), os.path.join(self.dir, "xferlog"),
                         os.path.join(self.dir, "phonebook.txt"), os.path.join(self.dir, "downloads"))
        self.srv = Server(self.core, port=0).start()
        self.addCleanup(self.core.stop)
        self.addCleanup(self.srv.stop)
        self.c = Client(self.srv.url, self.core.owner_token)

    def act(self, tid, action, **args):
        """An action that waits long for its link (a loaded machine: the full suite runs beside it)."""
        args.setdefault("wait", 110)
        r = self.c.act(tid, action, **args)
        self.assertFalse(isinstance(r, dict) and r.get("pending"), "%s still pending" % action)
        return r

    def task(self, tid):
        return self.c.get("/api/tasks/%d" % tid)["task"]

    def wait_state(self, tid, states, timeout=120):
        return until(lambda: self.task(tid)["state"] in states and self.task(tid), timeout,
                     "task %d in %s" % (tid, states))

    def events(self, tid=None, kind=None):
        return self.c.get("/api/events", task=tid, kind=kind, limit=5000)["events"]

    def ws_messages(self, sock, cond, timeout=120):
        """Read websocket messages until cond(msg); -> that message."""
        sock.sock.settimeout(timeout)
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            m = sock.recv_json()
            if m is None:
                raise AssertionError("websocket closed")
            if cond(m):
                return m
        raise AssertionError("no such websocket message")


class Tokens(CoreCase):
    def test_owner_login_web_revoke(self):
        state = self.core.state_dir
        self.assertEqual(os.stat(os.path.join(state, "owner-token")).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(os.path.join(state, "tokens.json")).st_mode & 0o777, 0o600)
        with open(os.path.join(state, "tokens.json")) as f:
            self.assertNotIn(self.core.owner_token.split(".")[1], f.read())      # only salted hashes
        # no token, a wrong one: refused, localhost included
        for token in (None, "llc_nope.nope", self.core.owner_token + "x"):
            with self.assertRaises(ClientError) as e:
                Client(self.srv.url, token).get("/api/tasks")
            self.assertEqual(e.exception.status, 401)
        # login: the CLI stores a long-term token of its own (0600)
        cfg = os.path.join(self.dir, "core.json")
        os.environ["LLCORE_CONFIG"] = cfg
        self.addCleanup(os.environ.pop, "LLCORE_CONFIG", None)
        from llcore.__main__ import main
        import contextlib
        import io
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["--state-dir", state, "login", "--url", self.srv.url, "--name", "cli-test"]), 0)
        self.assertEqual(os.stat(cfg).st_mode & 0o777, 0o600)
        with open(cfg) as f:
            stored = json.load(f)
        self.assertEqual(Client(self.srv.url, stored["token"]).get("/api/whoami")["token"]["name"], "cli-test")
        # token create / list / revoke
        r = self.c.post("/api/tokens", {"name": "pi", "expires": "30d"})
        pi = Client(self.srv.url, r["token"])
        self.assertEqual(pi.get("/api/whoami")["token"]["kind"], "named")
        names = {t["name"]: t for t in self.c.get("/api/tokens")["tokens"]}
        self.assertEqual(set(names), {"owner", "cli-test", "pi"})
        self.assertIsNotNone(names["pi"]["expires"])
        self.assertEqual(names["pi"]["last_from"], "127.0.0.1")
        with self.assertRaises(ClientError) as e:
            self.c.post("/api/tokens", {"name": "pi"})
        self.assertEqual(e.exception.status, 409)
        # revoking closes that token's websocket at once
        sock = pi.websocket()
        self.assertEqual(sock.recv_json()["type"], "snapshot")
        r = self.c.delete("/api/tokens/pi")
        self.assertEqual(r["closed"], 1)
        sock.sock.settimeout(60)
        self.assertIsNone(sock.recv())
        with self.assertRaises(ClientError):
            pi.get("/api/whoami")
        # the web link: one use, an HttpOnly cookie, the token not in the URL afterwards
        code = self.c.post("/api/auth/web-code")
        self.assertTrue(code["url"].startswith(self.srv.url + "/login/"))

        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **kw):
                return None
        opener = urllib.request.build_opener(NoRedirect)
        with self.assertRaises(urllib.error.HTTPError) as e:
            opener.open(code["url"])
        self.assertEqual(e.exception.code, 303)
        self.assertEqual(e.exception.headers["Location"], "/")
        cookie = e.exception.headers["Set-Cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        value = cookie.split(";")[0]
        with self.assertRaises(urllib.error.HTTPError) as e:
            opener.open(code["url"])                                # used once
        self.assertEqual(e.exception.code, 410)
        req = urllib.request.Request(self.srv.url + "/api/whoami", headers={"Cookie": value})
        with urllib.request.urlopen(req) as r:
            self.assertEqual(json.load(r)["token"]["kind"], "web")
        # with the cookie, a request from another site is refused
        req = urllib.request.Request(self.srv.url + "/api/tokens", data=b'{"name": "evil"}', method="POST",
                                     headers={"Cookie": value, "Origin": "http://evil.example",
                                              "Content-Type": "application/json"})
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req)
        self.assertEqual(e.exception.code, 403)
        with self.assertRaises(ConnectionError):
            ws.connect(self.srv.url.replace("http", "ws") + "/api/ws", {"Cookie": value,
                                                                         "Origin": "http://evil.example"})
        # revoke --all keeps the one asking
        r = self.c.delete("/api/tokens", all=1)
        self.assertEqual({t["name"] for t in self.c.get("/api/tokens")["tokens"]}, {"owner"})
        # the owner token stays across restarts
        self.srv.stop()
        self.core.stop()
        core2 = Core(state, os.path.join(self.dir, "xferlog"))
        self.addCleanup(core2.stop)
        self.assertEqual(core2.owner_token, self.core.owner_token)


class Robust(CoreCase):
    def test_keepalive_after_refused_body(self):
        """A request refused before its body was read must not leave the body as the next request (a
        browser reuses the connection)."""
        import http.client
        u = urllib.parse.urlsplit(self.srv.url)
        conn = http.client.HTTPConnection(u.hostname, u.port, timeout=30)
        auth = {"Authorization": "Bearer " + self.core.owner_token, "Content-Type": "application/json"}
        conn.request("POST", "/api/tasks/999/list", body=json.dumps({"path": "C:\\" * 50}), headers=auth)
        r = conn.getresponse()
        r.read()
        self.assertEqual(r.status, 404)
        try:
            conn.request("GET", "/api/whoami", headers=auth)
            r = conn.getresponse()
        except (http.client.HTTPException, OSError):
            conn = http.client.HTTPConnection(u.hostname, u.port, timeout=30)     # closed, as it should be
            conn.request("GET", "/api/whoami", headers=auth)
            r = conn.getresponse()
        self.assertEqual(r.status, 200)
        r.read()
        conn.close()

    def test_stalled_client_and_owner(self):
        """A websocket client that never reads is dropped without stopping the core (events, revoke)."""
        r = self.c.post("/api/tokens", {"name": "slow"})
        slow = Client(self.srv.url, r["token"]).websocket()
        slow.sock.setsockopt(__import__("socket").SOL_SOCKET, __import__("socket").SO_RCVBUF, 4096)
        big = "x" * 20000
        t0 = time.monotonic()
        for i in range(6000):
            self.core.event("note", None, False, text=big)
        self.assertLess(time.monotonic() - t0, 60)
        t0 = time.monotonic()
        self.c.delete("/api/tokens/slow")
        self.assertLess(time.monotonic() - t0, 10)
        self.assertEqual(self.c.get("/api/whoami")["token"]["kind"], "owner")
        slow.sock.close()
        # the owner token is not revoked by a revoke-all or by name
        with self.assertRaises(ClientError) as e:
            self.c.delete("/api/tokens/owner")
        self.assertEqual(e.exception.status, 409)
        self.c.delete("/api/tokens", all=1)
        self.assertEqual(self.c.get("/api/whoami")["token"]["kind"], "owner")


class LapLink(CoreCase):
    def setUp(self):
        super().setUp()
        self.folder = scratch("peer-")
        self.local = scratch("local-")
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.addCleanup(shutil.rmtree, self.local, True)
        with open(os.path.join(self.folder, "README.TXT"), "wb") as f:
            f.write(b"hello\r\n" * 700)
        os.mkdir(os.path.join(self.folder, "docs"))
        with open(os.path.join(self.folder, "docs", "a.bin"), "wb") as f:
            f.write(os.urandom(6000))
        self.peer = LlraPeer(self.folder)
        self.addCleanup(self.peer.close)
        saved = remote.open_llra_transport
        remote.open_llra_transport = lambda spec: PipeTransport(self.peer.a)
        self.addCleanup(setattr, remote, "open_llra_transport", saved)

    def test_llra_session(self):
        sock = self.c.websocket()
        self.assertEqual(sock.recv_json()["type"], "snapshot")
        t = self.c.post("/api/tasks", {"type": "laplink", "kind": "llra", "port": "test", "password": "secret",
                                       "timeout": 90})["task"]
        tid = t["id"]
        self.assertNotIn("password", t["params"])
        info = self.wait_state(tid, ("connected",))
        self.assertEqual(info["peer"], "PALMTOP")
        self.assertIn("print", info["caps"])
        self.assertRegex(info["line_text"], r"^test · \d+ 8N1 · no flow · 3-wire, no handshake lines$")
        drives = self.act(tid, "drives")
        self.assertEqual([d["letter"] for d in drives], ["C"])
        listing = self.act(tid, "list", path="C:\\")
        self.assertEqual({i["name"] for i in listing["items"]}, {"README.TXT", "DOCS"})
        # get a file and a folder
        r = self.act(tid, "copy", direction="get", sources=["C:\\README.TXT", "C:\\DOCS"], target=self.local)
        self.assertIn("transfer", r)
        end = self.ws_messages(sock, lambda m: m.get("type") == "event" and m["event"]["kind"] == "transfer-end")
        self.assertEqual(end["event"]["state"], "done", end)
        self.assertEqual(end["event"]["ok"], 2)
        with open(os.path.join(self.folder, "docs", "a.bin"), "rb") as a, \
                open(os.path.join(self.local, "docs", "a.bin"), "rb") as b:
            self.assertEqual(a.read(), b.read())
        # put back: the name exists there, so the core asks (a pending prompt), answered over REST
        r = self.act(tid, "copy", direction="put", sources=[os.path.join(self.local, "readme.txt")],
                       target="C:\\")
        self.assertIn("prompt", r)
        prompts = self.c.get("/api/prompts")["prompts"]
        self.assertEqual([p["id"] for p in prompts], [r["prompt"]])
        self.assertIn("rename", prompts[0]["options"])
        with self.assertRaises(ClientError):
            self.c.post("/api/prompts/%d" % r["prompt"], {"answer": "explode"})
        self.c.post("/api/prompts/%d" % r["prompt"], {"answer": "rename"})
        until(lambda: len(self.events(tid, "transfer-end")) == 2, 120, "the second copy")
        names = {i["name"] for i in self.act(tid, "list", path="C:\\")["items"]}
        self.assertEqual(names, {"README.TXT", "README~2.TXT", "DOCS"})
        # mkdir, rename, attributes, delete
        self.act(tid, "mkdir", path="C:\\", name="New")
        self.act(tid, "rename", path="C:\\README~2.TXT", name="COPY.TXT")
        self.act(tid, "attrib", items=[{"path": "C:\\COPY.TXT", "attr": 0x20}], attr=0x21)
        items = {i["name"]: i for i in self.act(tid, "list", path="C:\\")["items"]}
        self.assertEqual(items["COPY.TXT"]["attr_text"], "R--A")
        self.assertTrue(items["NEW"]["dir"])
        self.act(tid, "attrib", items=[{"path": "C:\\COPY.TXT", "attr": 0x21}], attr=0x20)
        self.assertEqual(self.act(tid, "delete", items=[{"path": "C:\\COPY.TXT"}, {"path": "C:\\NEW", "dir": True}]),
                         {"errors": []})
        self.assertEqual(sorted(os.listdir(self.folder)), ["README.TXT", "docs"])
        with self.assertRaises(ClientError) as e:
            self.act(tid, "list", path="C:\\NOPE")
        self.assertEqual(e.exception.status, 409)
        # the store has it all: states, progress, prompt and answer, results; the transfer log too
        kinds = [e["kind"] for e in self.events(tid)]
        for k in ("state", "transfer", "progress", "transfer-end", "prompt", "prompt-answered", "done"):
            self.assertIn(k, kinds)
        with open(os.path.join(self.core.state_dir, "events.jsonl")) as f:
            stored = [json.loads(line) for line in f]
        self.assertTrue(any(e["kind"] == "prompt-answered" and e["answer"] == "rename" for e in stored))
        self.assertFalse(any("secret" in json.dumps(e) for e in stored))
        log = self.c.get("/api/xferlog")["entries"]
        self.assertEqual({(e["name"], e["direction"], e["ok"]) for e in log},
                         {("README.TXT", "receive", True), ("A.BIN", "receive", True), ("readme.txt", "send", True)})
        self.assertEqual(log[0]["protocol"], "LLRA")
        self.assertTrue(self.c.get("/api/xferlog/stats")["rows"])
        # reattach: a new client's snapshot has the task and the recent events
        snap = self.c.websocket().recv_json()
        self.assertEqual(snap["type"], "snapshot")
        self.assertEqual([t["state"] for t in snap["tasks"] if t["id"] == tid], ["connected"])
        self.assertIn("transfer-end", [e["kind"] for e in snap["events"]])
        # close
        self.c.delete("/api/tasks/%d" % tid)
        self.wait_state(tid, ("closed",))
        sock.close()

    def test_files_that_exist(self):
        """A copy of several files that exist asks once per file, or once for all of them ("… all"), and the
        "all" answer is kept for the rest of that copy (a copy-choice event); move with skip keeps the source."""
        for n in "ABCD":
            with open(os.path.join(self.folder, n + ".TXT"), "wb") as f:
                f.write(n.encode() * 100)
        tid = self.c.post("/api/tasks", {"type": "laplink", "kind": "llra", "port": "test", "timeout": 90})["task"]["id"]
        self.wait_state(tid, ("connected",))
        srcs = ["C:\\%s.TXT" % n for n in "ABCD"]

        def mine():
            for n in "abcd":
                with open(os.path.join(self.local, n + ".txt"), "wb") as f:
                    f.write(b"mine")

        def copy(answers, **kw):
            """The copy, answering each prompt in turn; -> the prompts it asked."""
            ends = len(self.events(tid, "transfer-end"))
            r = self.act(tid, "copy", direction="get", sources=srcs, target=self.local, **kw)
            asked, pid = [], r["prompt"]
            for i, ans in enumerate(answers):
                asked.append([p for p in self.c.get("/api/prompts")["prompts"] if p["id"] == pid][0])
                self.c.post("/api/prompts/%d" % pid, {"answer": ans})
                if i + 1 < len(answers):
                    pid = until(lambda: [p for p in self.c.get("/api/prompts")["prompts"] if p["id"] > pid], 60,
                                "the next prompt")[0]["id"]
            until(lambda: len(self.events(tid, "transfer-end")) > ends, 120, "the copy")
            self.assertEqual(self.c.get("/api/prompts")["prompts"], [])      # asked no more
            self.assertEqual(len([e for e in self.events(tid, "prompt") if e["prompt"]["id"] >= r["prompt"]]),
                             len(answers))
            return asked

        def content(n):
            with open(os.path.join(self.local, n + ".txt"), "rb") as f:
                return f.read()
        # overwrite all: one question for the four
        mine()
        asked = copy(["overwrite-all"])
        self.assertEqual(len(asked), 1)
        p = asked[0]
        self.assertEqual(p["options"], ["overwrite", "overwrite-all", "older-all", "skip", "skip-all", "rename",
                                        "rename-all", "cancel"])
        self.assertEqual((p["default"], p["labels"]["overwrite-all"]), ("skip-all", "Overwrite all"))
        self.assertEqual((p["info"]["name"], p["info"]["n"], p["info"]["of"], p["info"]["existing"]["size"]),
                         ("A.TXT", 1, 4, 4))
        self.assertEqual([content(n) for n in "abcd"], [n.encode() * 100 for n in "ABCD"])
        choice = self.events(tid, "copy-choice")[-1]
        self.assertEqual((choice["choice"], choice["files"]), ("overwrite-all", 4))
        # skip all: nothing changes, no further question
        mine()
        self.assertEqual(len(copy(["skip-all"])), 1)
        self.assertEqual([content(n) for n in "abcd"], [b"mine"] * 4)
        self.assertEqual(self.events(tid, "transfer-end")[-1]["skipped"], 4)
        # one by one, then all the rest: overwrite A, skip B, keep both for C and D
        asked = copy(["overwrite", "skip", "rename-all"])
        self.assertEqual([p["info"]["name"] for p in asked], ["A.TXT", "B.TXT", "C.TXT"])
        self.assertEqual([content(n) for n in "abcd"], [b"A" * 100, b"mine", b"mine", b"mine"])
        self.assertEqual(sorted(os.listdir(self.local)), ["a.txt", "b.txt", "c (2).txt", "c.txt", "d (2).txt",
                                                           "d.txt"])
        # move, skip all: the palmtop keeps its files
        self.assertEqual(len(copy(["skip-all"], move=True)), 1)
        self.assertEqual(sorted(os.listdir(self.folder)), ["A.TXT", "B.TXT", "C.TXT", "D.TXT", "README.TXT", "docs"])
        # cancel: no copy
        ends = len(self.events(tid, "transfer-end"))
        r = self.act(tid, "copy", direction="get", sources=srcs, target=self.local)
        self.c.post("/api/prompts/%d" % r["prompt"], {"answer": "cancel"})
        time.sleep(0.5)
        self.assertEqual(len(self.events(tid, "transfer-end")), ends)
        # a policy up front asks nothing: older only keeps the newer copies here
        mine()
        future = time.time() + 3600
        os.utime(os.path.join(self.local, "a.txt"), (future, future))
        os.utime(os.path.join(self.local, "b.txt"), (0, 0))
        r = self.act(tid, "copy", direction="get", sources=srcs[:2], target=self.local, policy="older")
        self.assertIn("transfer", r)
        until(lambda: len(self.events(tid, "transfer-end")) > ends, 120, "the copy")
        self.assertEqual((content("a"), content("b")), (b"mine", b"B" * 100))
        self.c.delete("/api/tasks/%d" % tid)


@unittest.skipUnless(shutil.which("sz") and shutil.which("rz"), "lrzsz is not installed")
class Terminal(CoreCase):
    def setUp(self):
        super().setUp()
        self.src = os.path.join(self.dir, "all256.bin")
        with open(self.src, "wb") as f:
            f.write(bytes(range(256)) * 100 + os.urandom(3000))

    def test_line_text_and_flow_in_the_snapshot(self):
        t = self.c.post("/api/tasks", {"type": "terminal", "target": "exec:cat", "flow": "RTS/CTS+XON/XOFF"})["task"]
        task = lambda: self.c.get("/api/tasks/%d" % t["id"])["task"]      # noqa: E731
        until(lambda: task()["state"] == "connected" and task().get("flow"), 20, "connected, flow state")
        got = task()
        self.assertEqual(got["params"]["flow"], "rtscts+xonxoff")
        self.assertEqual(got["line_text"], "cat · pty · RTS/CTS (no such lines here)+XON/XOFF (software)")
        self.assertEqual((got["flow"]["soft"], got["flow"]["paused"], got["flow"]["text"]),
                         ("ours", False, "XON/XOFF ok"))
        self.c.delete("/api/tasks/%d" % t["id"])

    def test_line_closed_while_receiving(self):
        """A serial terminal session receiving all the time: reconnects and a hang up go on without a
        reader crash; the line closed under the reader shows as disconnected (state and event), and
        Connect works again."""
        import tty
        master, slave = os.openpty()
        tty.setraw(master)
        tty.setraw(slave)
        os.set_blocking(master, False)
        stop = threading.Event()

        def feed():
            while not stop.is_set():
                try:
                    os.write(master, b"line noise 0123456789\r\n")
                except BlockingIOError:
                    pass
                except OSError:
                    return
                time.sleep(0.001)
        th = threading.Thread(target=feed, daemon=True)
        th.start()

        def done():
            stop.set()
            th.join(2)
            os.close(master)
            os.close(slave)
        self.addCleanup(done)
        escaped, old = [], threading.excepthook
        threading.excepthook = escaped.append
        self.addCleanup(setattr, threading, "excepthook", old)
        name = os.ttyname(slave)
        tid = self.c.post("/api/tasks", {"type": "terminal", "target": name, "baud": 9600})["task"]["id"]
        self.wait_state(tid, ("connected",), 20)
        task = self.core.tasks[tid]

        def flowing():
            n = task.io[0]
            return until(lambda: task.io[0] > n + 100, 10, "data")
        flowing()
        for i in range(20):
            before = task.term.conn
            self.c.act(tid, "connect", target=name)
            until(lambda: task.term.conn is not before and task.term.conn is not None, 10, "the new line")
            time.sleep(0.01 * (i % 5))
        self.c.act(tid, "hangup")
        flowing()
        for i in range(10):
            task.term.conn.close()              # closed under the reader
            self.wait_state(tid, ("disconnected",), 10)
            ev = [e for e in self.events(tid, "state") if e.get("state") == "disconnected"][-1]
            self.assertEqual(ev["text"], "disconnected: line closed")
            self.c.act(tid, "connect", target=name)
            self.wait_state(tid, ("connected",), 10)
            flowing()
        self.assertTrue(task.term.thread.is_alive())
        self.assertEqual(escaped, [])
        self.c.delete("/api/tasks/%d" % tid)
        self.wait_state(tid, ("closed",))
        self.assertEqual(escaped, [])

    def test_line_settings_live(self):
        """The line action on a connected serial port (a pty): RTS/CTS+XON/XOFF with our output held by
        XOFF in the driver, switched to no flow: the held keys go out without a reconnect, the port's
        termios has CRTSCTS, IXON and IXOFF cleared, the snapshot says "no flow"; the baud read back;
        lines that cannot change live and bad values refused."""
        import termios
        import tty
        master, slave = os.openpty()
        tty.setraw(master)
        tty.setraw(slave)
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        tid = self.c.post("/api/tasks", {"type": "terminal", "target": os.ttyname(slave), "baud": 9600,
                                         "flow": "rtscts+xonxoff"})["task"]["id"]
        self.wait_state(tid, ("connected",), 20)
        task = self.core.tasks[tid]
        conn = task.term.conn
        iflag, _, cflag = termios.tcgetattr(slave)[:3]
        self.assertTrue(cflag & termios.CRTSCTS and iflag & termios.IXON and iflag & termios.IXOFF)

        def received(want, timeout=5):
            got, end = b"", time.monotonic() + timeout
            while want not in got and time.monotonic() < end:
                r, _, _ = select.select([master], [], [], 0.05)
                if r:
                    got += os.read(master, 4096)
            return got
        os.write(master, b"\x13")                  # XOFF: the driver holds what we send
        time.sleep(0.2)
        # a pty has no room while stopped, so the write waits (a UART's queue would take it): its own thread
        keys = threading.Thread(target=self.c.act, args=(tid, "keys"), kwargs={"text": "held keys"}, daemon=True)
        keys.start()
        self.assertNotIn(b"held keys", received(b"held keys", 0.5))
        r = self.c.act(tid, "line", flow="none", baud=19200)
        self.assertEqual((r["line"]["flow"], r["line"]["baud"]), ("none", 19200))
        self.assertIn(b"held keys", received(b"held keys"))
        keys.join(10)
        self.assertFalse(keys.is_alive())
        iflag, _, cflag, _, ispeed = termios.tcgetattr(slave)[:5]
        self.assertEqual((cflag & termios.CRTSCTS, iflag & (termios.IXON | termios.IXOFF)), (0, 0))
        self.assertEqual(ispeed, termios.B19200)
        self.assertIs(task.term.conn, conn)        # the same open port
        snap = self.task(tid)
        self.assertEqual(snap["line_text"], "%s · 19200 8N1 · no flow" % os.ttyname(slave))
        self.assertEqual((snap["params"]["flow"], snap["params"]["baud"]), ("none", 19200))
        self.assertTrue(any(e["kind"] == "line-settings" for e in self.events(tid)))
        n = task.io[0]
        os.write(master, b"after the change\r\n")
        until(lambda: task.io[0] >= n + 18, 10, "data in")
        self.c.act(tid, "keys", text="more")
        self.assertIn(b"more", received(b"more"))
        r = self.c.act(tid, "line", framing="8N2")
        self.assertEqual((r["line"]["data_bits"], r["line"]["stop_bits"]), (8, 2))
        self.assertTrue(termios.tcgetattr(slave)[2] & termios.CSTOPB)
        # a pty takes no parity: refused by the port, everything as it was
        for bad, status in (({"framing": "9X1"}, 400), ({"flow": "sideways"}, 400), ({"framing": "7E1"}, 409)):
            with self.assertRaises(ClientError) as e:
                self.c.act(tid, "line", **bad)
            self.assertEqual(e.exception.status, status)
        self.assertEqual(self.task(tid)["line_text"], "%s · 19200 8N2 · no flow" % os.ttyname(slave))
        self.assertTrue(termios.tcgetattr(slave)[2] & termios.CSTOPB)
        self.c.delete("/api/tasks/%d" % tid)
        t = self.c.post("/api/tasks", {"type": "terminal", "target": "exec:cat"})["task"]
        self.wait_state(t["id"], ("connected",), 20)
        with self.assertRaises(ClientError) as e:
            self.c.act(t["id"], "line", flow="none")
        self.assertEqual(e.exception.status, 409)
        self.c.delete("/api/tasks/%d" % t["id"])

    def test_modem_lines_and_break(self):
        """A serial terminal's lights from the port's TIOCMGET (a fake one: a pty has no modem lines) in the
        snapshot and the line messages, RTS / DTR read back (no "set"); without TIOCMGET they are "as set".
        The break action: on the serial line, an event; refused on exec."""
        import struct
        import termios
        import tty
        from unittest import mock
        import fcntl
        master, slave = os.openpty()
        tty.setraw(master)
        tty.setraw(slave)
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        real = fcntl.ioctl
        bits = [termios.TIOCM_DTR | termios.TIOCM_CTS | termios.TIOCM_DSR]

        def ioctl(fd, req, *a):
            if req == termios.TIOCMGET:
                return struct.pack("i", bits[0])
            return real(fd, req, *a)
        tid = self.c.post("/api/tasks", {"type": "terminal", "target": os.ttyname(slave)})["task"]["id"]
        self.wait_state(tid, ("connected",), 20)

        def lights():
            return {k: v for k, v in (self.task(tid).get("lights") or {}).items() if k not in ("rx", "tx")}
        with mock.patch("fcntl.ioctl", ioctl):
            want = {"rts": False, "dtr": True, "cts": True, "dsr": True, "cd": False, "ri": False, "set": []}
            until(lambda: lights() == want, 10, "the lights read back")
            bits[0] |= termios.TIOCM_RTS | termios.TIOCM_CAR
            until(lambda: lights() == dict(want, rts=True, cd=True), 10, "RTS and DCD on")
        until(lambda: lights().get("set") == ["rts", "dtr"], 10, "as set without TIOCMGET")
        self.assertNotIn("cts", lights())
        r = self.c.act(tid, "break", ms=60)
        self.assertEqual(r, {"ms": 60})
        ev = [e for e in self.events(tid) if e["kind"] == "break"]
        self.assertEqual((ev[-1]["ms"], ev[-1]["line"]), (60, "serial"))
        for bad in ({"ms": 1}, {"ms": "x"}):
            with self.assertRaises(ClientError) as e:
                self.c.act(tid, "break", **bad)
            self.assertEqual(e.exception.status, 400)
        self.c.delete("/api/tasks/%d" % tid)
        t = self.c.post("/api/tasks", {"type": "terminal", "target": "exec:cat"})["task"]
        self.wait_state(t["id"], ("connected",), 20)
        with self.assertRaises(ClientError) as e:
            self.c.act(t["id"], "break")
        self.assertEqual(e.exception.status, 409)
        self.assertIn("no BREAK", str(e.exception))
        self.c.delete("/api/tasks/%d" % t["id"])

    def test_session_look(self):
        """The look is the session's: from a phonebook entry's look=, changed by the look action for every
        page, a look the pages do not have refused."""
        with open(self.core.phonebook_path, "w") as f:
            f.write("Box | exec:cat | codepage=cp1125 look=ega\n")
        t = self.c.post("/api/tasks", {"type": "terminal", "entry": "Box"})["task"]
        self.assertEqual((t["params"]["look"], t["params"]["codepage"]), ("ega", "cp1125"))
        self.assertEqual(self.c.act(t["id"], "look", look="vga-cp"), {"look": "vga-cp"})
        self.assertEqual(self.task(t["id"])["params"]["look"], "vga-cp")
        self.assertEqual(self.c.act(t["id"], "look", look="lcd:64x18"), {"look": "lcd:64x18"})
        with self.assertRaises(ClientError) as e:
            self.c.act(t["id"], "look", look="cga")
        self.assertEqual(e.exception.status, 400)
        self.c.delete("/api/tasks/%d" % t["id"])
        t = self.c.post("/api/tasks", {"type": "terminal", "target": "exec:cat"})["task"]
        self.assertEqual(t["params"]["look"], "")                    # each page's own choice
        self.c.delete("/api/tasks/%d" % t["id"])

    def test_sz_auto_download_and_rz_prompt(self):
        sock = self.c.websocket()
        self.assertEqual(sock.recv_json()["type"], "snapshot")
        up = os.path.join(self.dir, "up")
        os.mkdir(up)
        script = ("printf '\\033[2J\\033[1;31mHELLO\\033[0m BBS\\r\\n'; sz %s; echo sz-done; cd %s && rz; "
                  "echo rz-done; sleep 30" % (shlex.quote(self.src), shlex.quote(up)))
        t = self.c.post("/api/tasks", {"type": "terminal", "target": "exec:sh -c %s" % shlex.quote(script),
                                       "prompt_timeout": 300})["task"]
        tid = t["id"]
        self.assertTrue(t["screen"])
        # sz: the auto-download, as events; the file is the core's to hand to the browser
        end = self.ws_messages(sock, lambda m: m.get("type") == "event" and m["event"]["kind"] == "transfer-end"
                               and m["event"]["task"] == tid, 120)["event"]
        self.assertTrue(end["auto"])
        self.assertEqual([r["ok"] for r in end["results"]], [True])
        path = end["results"][0]["path"]
        self.assertEqual(os.path.dirname(path), self.core.download_dir)
        data = self.c.get("/api/local/file", path=path)
        with open(self.src, "rb") as f:
            self.assertEqual(data, f.read())
        # rz: the core asks which files; a client uploads one and answers
        prompt = self.ws_messages(sock, lambda m: m.get("type") == "event" and m["event"]["kind"] == "prompt",
                                  60)["event"]["prompt"]
        self.assertEqual(prompt["kind"], "files")
        with open(self.src, "rb") as f:
            self.c.put("/api/uploads/%d/sent.bin" % tid, f.read())
        self.c.post("/api/prompts/%d" % prompt["id"], {"answer": ["sent.bin"]})
        until(lambda: os.path.isfile(os.path.join(up, "sent.bin")) and
              any("rz-done" in line for line in self.act(tid, "text")["lines"]), 120, "rz")
        with open(self.src, "rb") as a, open(os.path.join(up, "sent.bin"), "rb") as b:
            self.assertEqual(a.read(), b.read())
        # the screen streamed as cells; the snapshot of a new client has the whole screen
        lines = self.act(tid, "text")["lines"]
        self.assertEqual(lines[0], "HELLO BBS")
        snap = self.c.websocket().recv_json()
        st = [x for x in snap["tasks"] if x["id"] == tid][0]["screen_state"]
        import base64
        chars, attrs = base64.b64decode(st["chars"]), base64.b64decode(st["attrs"])
        self.assertEqual(chars[:9], b"HELLO BBS")
        self.assertEqual(attrs[0], 0x0C)
        # keys reach the program; the transfer log has both transfers
        kinds = [e["kind"] for e in self.events(tid)]
        for k in ("transfer-start", "progress", "transfer-end", "prompt", "prompt-answered", "message"):
            self.assertIn(k, kinds)
        log = self.c.get("/api/xferlog")["entries"]
        self.assertEqual(sorted(e["direction"] for e in log), ["receive", "send"])
        # a prompt nobody answers takes its default after the timeout
        p = self.core.prompts.ask(tid, "choice", "test?", ["yes", "no"], "no", timeout=0.2)
        until(lambda: p.event.is_set(), 60, "the timeout")
        self.assertEqual(p.answer, "no")
        self.c.delete("/api/tasks/%d" % tid)
        self.wait_state(tid, ("closed",))
        sock.close()



class Fonts(CoreCase):
    def test_font_tables(self):
        f = self.c.get("/api/font", cp="cp437", h=16)
        self.assertEqual((f["w"], f["h"], f["rb"], len(f["glyphs"])), (9, 16, 2, 256))     # 9-dot cells
        self.assertEqual(f["glyphs"][65], "00000000100038006c00c600c600fe00c600c600c600c6000000000000000000")  # A
        self.assertEqual(f["glyphs"][0xC4][28:32], "ff80")       # ─ joins: the 9th column repeats the 8th
        f = self.c.get("/api/font", look="lcd", cp="hp200lx-cm866", mode="64x18")
        self.assertEqual((f["w"], f["h"]), (10, 11))
        # the PC looks: the bare VGA's 9-dot fonts, a DOS codepage font in 9-dot cells, the EGA's 8-dot cells
        for look, w, h in (("vga", 9, 16), ("vga-cp", 9, 16), ("ega", 8, 14), ("ega", 8, 8)):
            f = self.c.get("/api/font", look=look, cp="cp1125", h=h)
            self.assertEqual((f["look"], f["w"], f["h"], f["cell"]), (look, w, h, [w, h]))
        self.assertEqual(self.c.get("/api/font", look="vga", cp="cp437", h=16)["font"], "open-vga-cp437-9x16")
        with self.assertRaises(ClientError) as e:
            self.c.get("/api/font", look="cga", cp="cp437", h=16)
        self.assertEqual(e.exception.status, 400)

    def test_static_pages(self):
        """The web interface is served without a token (it holds no data); its API calls need one."""
        for path in ("/", "/files", "/app.js", "/app.css"):
            with urllib.request.urlopen(self.srv.url + path) as r:
                self.assertEqual(r.status, 200)
                self.assertIn("default-src 'self'", r.headers["Content-Security-Policy"])
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(self.srv.url + "/nope.js")
        self.assertEqual(e.exception.code, 404)
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(self.srv.url + "/../llcore/auth.py")
        self.assertEqual(e.exception.code, 404)
