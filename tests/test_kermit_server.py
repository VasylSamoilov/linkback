# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""Kermit server mode: our client (GET with wildcards, SEND, REMOTE commands, FINISH, BYE) against
C-Kermit's `server` and against our own server; C-Kermit as the client of our server (get, send,
finish, bye); the refusals our server gives (E packets, as the palmtop's Datacomm).

    python3 -m unittest tests.test_kermit_server
"""
import os
import select
import shlex
import shutil
import subprocess
import sys
import threading
import unittest

from retroterm import transfer
from retroterm.transfer import kermit
from tests.test_transfer import FAST, KERMIT, KERMIT_SET, MTIME, POSIX, Base, in_thread, join, mem_pair

BOUND = {"timeout": 5, "retries": 4}


class PtyLine:
    """A pty pair: the program opens the slave by name (C-Kermit's "set line"), we hold the master as
    a Channel. C-Kermit's BYE needs a line it opened: in remote mode it answers "No connection"."""

    def __init__(self):
        import pty
        import tty
        self.master, self.slave = pty.openpty()
        tty.setraw(self.slave)
        self.name = os.ttyname(self.slave)

    def read(self, n, timeout):
        r, _, _ = select.select([self.master], [], [], max(0.0, timeout))
        if not r:
            return b""
        try:
            return os.read(self.master, n)
        except OSError:
            return b""

    def write(self, data):
        data = memoryview(bytes(data))
        while data:
            data = data[os.write(self.master, data):]

    def flush_input(self):
        while self.read(65536, 0):
            pass

    def close(self):
        for fd in (self.master, self.slave):
            try:
                os.close(fd)
            except OSError:
                pass


class ServerBase(Base):
    def served(self, tag, names):
        """A fresh directory with copies of these source files (their dates kept)."""
        d = self.newdir(tag)
        for n in names:
            shutil.copy2(self.files[n], d)
        return d

    def assertGot(self, d, names):
        for n in names:
            self.assertSame(n, os.path.join(d, n), mtime=True)


class OursBoth(ServerBase):
    """Our client against our server on an in-memory line."""

    def start_server(self, d, notes):
        a, b = mem_pair()
        t, box = in_thread(transfer.kermit_serve, b, d, options=dict(FAST, server_timeout=0.5),
                           notify=lambda e: notes.append(e))
        return a, t, box

    def test_session(self):
        srv = self.served("srv", ["Small.TXT", "Mid.Bin", "ctl.bin", "Block128.bin"])
        notes = []
        a, t, box = self.start_server(srv, notes)
        dl = self.newdir("dl")
        # GET: several specifications, wildcards, one the server does not have
        res = transfer.kermit_get(a, ["m*.bin", "*.TXT", "nothing*"], dl, options=FAST)
        self.assertEqual([r.name for r in res], ["Mid.Bin", "Small.TXT", "nothing*"])
        self.assertEqual([r.ok for r in res], [True, True, False])
        self.assertIn("File not found", res[2].error)
        self.assertGot(dl, ["Mid.Bin", "Small.TXT"])
        # SEND to the server: a plain send, the server takes S in command wait
        res = transfer.send(a, [self.files["big.dat"], self.files["empty.bin"]], "kermit", options=FAST)
        self.assertTrue(all(r.ok for r in res), res)
        self.assertGot(srv, ["big.dat", "empty.bin"])
        # REMOTE commands are refused with an E packet, the server stays
        r = transfer.kermit_remote(a, "dir", options=FAST)
        self.assertFalse(r.ok)
        self.assertIn(kermit.UNIMPLEMENTED_REMOTE, r.error)
        r = transfer.kermit_remote(a, "host", "ls", options=FAST)
        self.assertIn(kermit.UNIMPLEMENTED_SERVER, r.error)
        res = transfer.kermit_get(a, "ctl.bin", dl, options=FAST)
        self.assertTrue(res[0].ok)
        self.assertGot(dl, ["ctl.bin"])
        r = transfer.kermit_remote(a, "finish", options=FAST)
        self.assertTrue(r.ok, r)
        how, res = join(t, box)
        self.assertEqual(how, "finish")
        self.assertEqual(sorted(x.name for x in res), ["Mid.Bin", "Small.TXT", "big.dat", "ctl.bin", "empty.bin"])
        events = [e["event"] for e in notes]
        self.assertEqual(events.count("start"), 4)
        self.assertEqual([e["direction"] for e in notes if e["event"] == "end"], ["send", "send", "receive", "send"])
        self.assertIn({"event": "command", "text": "GET m*.bin"}, notes)

    def test_bye_and_paths(self):
        srv = self.served("srv2", ["Small.TXT"])
        a, t, box = self.start_server(srv, [])
        dl = self.newdir("dl2")
        # nothing outside the served directory: a path keeps only its name
        res = transfer.kermit_get(a, ["../src/Mid.Bin", "/etc/passwd"], dl, options=FAST)
        self.assertEqual([r.ok for r in res], [False, False])
        self.assertEqual(os.listdir(dl), [])
        r = transfer.kermit_remote(a, "bye", options=FAST)
        self.assertTrue(r.ok)
        self.assertEqual(join(t, box)[0], "bye")

    def test_cancel_idle(self):
        ev = threading.Event()
        a, b = mem_pair()
        t, box = in_thread(transfer.kermit_serve, b, self.newdir("srv3"), options=dict(FAST, cancel=ev))
        ev.set()
        self.assertEqual(join(t, box, 10)[0], "cancelled")

    def test_generic_fields(self):
        d = kermit.generic_data("C", ["dir", "pw"])
        self.assertEqual(d, b"C#dir\"pw")
        self.assertEqual(kermit.generic_fields(d), ("C", [b"dir", b"pw"]))
        self.assertEqual(kermit.generic_fields(b"C/ab"), ("C", [b"ab"]))     # a length past the end


@unittest.skipUnless(KERMIT and POSIX, "C-Kermit not found: sudo apt install ckermit")
class CKermitServer(ServerBase):
    """C-Kermit's `server` on a pty, we its client. It runs under sh: its BYE logs out its parent."""

    def ck_server(self, d, tag):
        cmd = "%s -Y -H -q -C %s" % (KERMIT, shlex.quote(KERMIT_SET + ", set server timeout 0, server, exit"))
        return self.tool(["sh", "-c", cmd + "; echo kermit-rc=$? >&2"], d, tag)

    def test_get_send_remote_finish(self):
        srv = self.served("cksrv", ["Small.TXT", "Mid.Bin", "ctl.bin", "Block128.bin"])
        p = self.ck_server(srv, "cksrv")
        dl = self.newdir("ckdl")
        res = transfer.kermit_get(p, ["M*.Bin", "Small.TXT ctl.bin", "nothing*"], dl, options=BOUND)
        self.assertEqual([r.name for r in res], ["Mid.Bin", "Small.TXT", "ctl.bin", "nothing*"])
        self.assertEqual([r.ok for r in res], [True, True, True, False], res)
        self.assertGot(dl, ["Mid.Bin", "Small.TXT", "ctl.bin"])
        res = transfer.send(p, [self.files["big.dat"], self.files["empty.bin"]], "kermit", options=BOUND)
        self.assertTrue(all(r.ok for r in res), res)
        self.assertGot(srv, ["big.dat", "empty.bin"])
        r = transfer.kermit_remote(p, "pwd", options=BOUND)
        self.assertTrue(r.ok, r)
        self.assertIn(os.path.basename(srv), r.text)
        r = transfer.kermit_remote(p, "dir", "*.bin", options=BOUND)      # a long reply (S, X, D ...)
        self.assertTrue(r.ok, r)
        self.assertIn("ctl.bin", r.text)
        self.assertNotIn("Small.TXT", r.text)
        self.assertNotIn("Mid.Bin", r.text)       # its wildcards are case-sensitive
        r = transfer.kermit_remote(p, "finish", options=BOUND)
        self.assertTrue(r.ok, r)
        self.assertEqual(p.wait(20), 0)

    def test_bye(self):
        p = self.ck_server(self.served("ckbye", ["Small.TXT"]), "ckbye")
        r = transfer.kermit_remote(p, "bye", options=BOUND)
        self.assertTrue(r.ok, r)
        self.assertIsNotNone(p.wait(20))         # logged out: its sh is gone


@unittest.skipUnless(KERMIT and POSIX, "C-Kermit not found: sudo apt install ckermit")
class CKermitClient(ServerBase):
    """C-Kermit as the client of our server: get, send, finish in remote mode (its stdin and stdout on
    the pty); bye over "set line" (in remote mode it has no connection to log out)."""

    def test_get_send_finish(self):
        srv = self.served("srv", ["Small.TXT", "Mid.Bin", "Block128.bin"])
        cli = self.served("cli", ["ctl.bin"])
        p = self.tool([KERMIT, "-Y", "-H", "-q", "-C",
                       KERMIT_SET + ", get *.bin, get Small.TXT, send ctl.bin, remote dir, finish, exit"], cli, "ckcli")
        notes = []
        how, res = transfer.kermit_serve(p, srv, options=BOUND, notify=notes.append)
        self.assertEqual(how, "finish")
        self.assertEqual(p.wait(20), 1)           # its REMOTE DIR failed: refused
        # *.bin: the exact-case matches only (Mid.Bin would match only if nothing did exactly)
        self.assertEqual([r.name for r in res], ["Block128.bin", "Small.TXT", "ctl.bin"])
        self.assertTrue(all(r.ok for r in res), res)
        self.assertGot(cli, ["Block128.bin", "Small.TXT"])
        self.assertGot(srv, ["ctl.bin"])
        self.assertIn({"event": "error", "message": kermit.UNIMPLEMENTED_REMOTE}, notes)

    def test_bye(self):
        srv = self.served("srvb", ["Mid.Bin"])
        cli = self.newdir("clib")
        line = PtyLine()
        self.addCleanup(line.close)
        log = open(os.path.join(self.root, "ckbye.log"), "wb")
        self.addCleanup(log.close)
        proc = subprocess.Popen([KERMIT, "-Y", "-H", "-q", "-C", "set line %s, set carrier-watch off, %s, get Mid.Bin, "
                                 "bye, exit" % (line.name, KERMIT_SET)], cwd=cli, stdin=subprocess.DEVNULL,
                                stdout=log, stderr=log, start_new_session=True)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        how, res = transfer.kermit_serve(line, srv, options=BOUND)
        self.assertEqual(how, "bye")
        self.assertEqual(proc.wait(20), 0)
        self.assertTrue(res[0].ok)
        self.assertGot(cli, ["Mid.Bin"])
        self.assertEqual(int(os.path.getmtime(os.path.join(cli, "Mid.Bin"))), MTIME)


class MenuUI:
    """A stand-in view for retroterm's commands: canned answers to choose / ask / ask_files."""

    def __init__(self, term, answers, files=()):
        from retroterm.commands import Commands

        class UI(Commands):
            pass
        self.ui = UI()
        self.ui.term = term
        answers = list(answers)
        self.ui.choose = lambda prompt, options, default=None: (lambda a: default if a == "default" else a)(answers.pop(0))
        self.ui.ask = lambda prompt, default="": (lambda a: default if a == "default" else a)(answers.pop(0))
        self.ui.ask_files = lambda prompt: list(files)
        self.ui.show_text = lambda title, text: self.shown.append((title, text))
        self.shown = []
        term.ui = self.ui
        self.ui.call = lambda fn: fn()


class Terminal(ServerBase):
    """The G command's menu and the terminal running its jobs (logged per transaction)."""

    def terminal(self, ch):
        from dosscreen.model import Screen
        from retroterm.terminal import Terminal as T

        class Line:
            seven_bit = False

            def __init__(self, ch):
                self.read, self.write, self.flush_input = ch.read, ch.write, ch.flush_input

            def line_info(self):
                return {"type": "exec", "target": "test"}

            def describe(self):
                return "test line"

            def close(self):
                pass
        return T(Line(ch), Screen(), "cp437", "tty", download_dir=self.newdir("termdl"), log_dir=self.newdir("log"))

    def run_jobs(self, t):
        while not t.jobs.empty():
            t._run(t.jobs.get_nowait())

    def test_client_menu(self):
        srv = self.served("tsrv", ["Small.TXT", "Mid.Bin"])
        a, b = mem_pair()
        st, sbox = in_thread(transfer.kermit_serve, b, srv, options=dict(FAST, server_timeout=0.5))
        t = self.terminal(a)
        menu = MenuUI(t, [0, "*.TXT Mid.Bin", "default", 2, "dir", 1, "default", 3], files=[self.files["ctl.bin"]])
        for _ in range(4):
            menu.ui.command("g")
        jobs = list(t.jobs.queue)
        self.assertEqual([j.get("kind") for j in jobs], ["get", "remote", None, "remote"])
        self.assertEqual(jobs[0]["specs"], ["*.TXT", "Mid.Bin"])
        self.run_jobs(t)
        self.assertEqual(join(st, sbox)[0], "finish")
        self.assertGot(t.download_dir, ["Small.TXT", "Mid.Bin"])
        self.assertGot(srv, ["ctl.bin"])
        self.assertIn("ok", t.message)
        entries = t.event_log.entries()
        self.assertEqual([(e["name"], e["direction"]) for e in entries],
                         [("Small.TXT", "receive"), ("Mid.Bin", "receive"), ("ctl.bin", "send")])

    def test_serve_menu(self):
        a, b = mem_pair()
        t = self.terminal(b)
        srv = self.served("tsrv2", ["Block128.bin"])
        menu = MenuUI(t, [5, srv])
        menu.ui.command("g")
        job = t.jobs.get_nowait()
        self.assertEqual((job["kind"], job["dest"]), ("serve", srv))
        tt, tbox = in_thread(t._run, job)
        dl = self.newdir("tdl2")
        res = transfer.kermit_get(a, "Block128.bin", dl, options=FAST)
        self.assertTrue(res[0].ok)
        res = transfer.send(a, [self.files["Small.TXT"]], "kermit", options=FAST)
        self.assertTrue(res[0].ok)
        self.assertFalse(transfer.kermit_remote(a, "dir", options=FAST).ok)
        self.assertTrue(transfer.kermit_remote(a, "finish", options=FAST).ok)
        join(tt, tbox)
        self.assertEqual(t.serve_how, "finish")
        self.assertIsNone(t.busy)
        self.assertGot(srv, ["Small.TXT"])
        entries = t.event_log.entries()
        self.assertEqual([(e["name"], e["direction"]) for e in entries],
                         [("Block128.bin", "send"), ("Small.TXT", "receive")])
        self.assertIn("server ended (finish)", t.message)
        self.assertIsNotNone(t.conn)
        # a server command keeps the last transfer's status (S still shows it)
        last = t.xstatus
        st2, sbox2 = in_thread(transfer.kermit_serve, a, self.newdir("tsrv3"), options=dict(FAST, server_timeout=0.5))
        t.kermit_command("finish")
        self.run_jobs(t)
        self.assertEqual(join(st2, sbox2)[0], "finish")
        self.assertIs(t.xstatus, last)
        self.assertTrue(t.reply.ok)

    def test_serve_bye_hangs_up(self):
        """BYE is a logout: our server ends and the line is closed (a modem would hang up)."""
        a, b = mem_pair()
        t = self.terminal(b)
        t.kermit_serve(self.newdir("tsrvb"))
        tt, tbox = in_thread(self.run_jobs, t)
        self.assertTrue(transfer.kermit_remote(a, "bye", options=FAST).ok)
        join(tt, tbox)
        self.assertEqual(t.serve_how, "bye")
        self.assertIsNone(t.conn)
        self.assertIn("BYE: line closed", t.message)


@unittest.skipUnless(KERMIT and POSIX, "C-Kermit not found: sudo apt install ckermit")
class OneShot(ServerBase):
    """The one-shot CLI: --get / --remote / --finish against C-Kermit's server, --server for its client."""

    def cli(self, *args):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        return subprocess.run([sys.executable, "-m", "retroterm"] + list(args) + ["--no-log", "-q"], cwd=root,
                              capture_output=True, text=True, timeout=120)

    def test_client(self):
        srv = self.served("osrv", ["Small.TXT", "Mid.Bin", "ctl.bin"])
        dl = self.newdir("odl")
        ck = "%s -Y -H -q -C %s" % (KERMIT, shlex.quote(KERMIT_SET + ", server, exit"))
        p = self.cli("exec:sh -c %s" % shlex.quote("cd %s && %s" % (shlex.quote(srv), ck)),
                     "--get", "*.bin", "Small.TXT", "--receive", dl, "--remote", "dir *.TXT", "--finish")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertGot(dl, ["ctl.bin", "Small.TXT"])
        self.assertIn("Small.TXT", p.stdout.split("Result:")[-1])
        self.assertIn("DIRECTORY *.TXT", p.stdout)
        # a GET the server cannot answer: exit code 1, the rest not done
        p = self.cli("exec:sh -c %s" % shlex.quote("cd %s && %s" % (shlex.quote(srv), ck)),
                     "--get", "nothing*", "--receive", dl, "--finish")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)

    def test_server(self):
        srv = self.served("osrv2", ["Mid.Bin"])
        cli = self.served("ocli", ["Small.TXT"])
        ck = "%s -Y -H -q -C %s" % (KERMIT, shlex.quote(KERMIT_SET + ", get Mid.Bin, send Small.TXT, finish, exit"))
        p = self.cli("exec:sh -c %s" % shlex.quote("cd %s && %s" % (shlex.quote(cli), ck)), "--server", srv)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("server ended (finish)", p.stdout)
        self.assertEqual(p.stdout.count("Result:"), 2)
        self.assertGot(cli, ["Mid.Bin"])
        self.assertGot(srv, ["Small.TXT"])


if __name__ == "__main__":
    unittest.main()
