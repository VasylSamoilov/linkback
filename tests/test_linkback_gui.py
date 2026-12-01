# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""The linkback window's session layer without a display: the Worker thread, copy plans and transfers, the file systems
over our own peers (LLRA against our FolderServer on a socket pair, tcport against our server on the
simulated parallel cable), the Windows peer's adapter against a stand-in FileTransfer, and the config."""
import datetime
import os
import shutil
import socket
import tempfile
import threading
import time
import unittest

from linkback import remote, tasks
from linkback.remote import Item, LocalFS, Params
from tests.test_loop import PipeTransport

SCRATCH = os.path.join(tempfile.gettempdir(), "linkback-tests", "gui")


def scratch(prefix):
    os.makedirs(SCRATCH, exist_ok=True)
    return tempfile.mkdtemp(prefix=prefix, dir=SCRATCH)


def wait(worker, cond, timeout=30):
    end = time.monotonic() + timeout
    while not cond():
        worker.deliver()
        if time.monotonic() > end:
            raise AssertionError("timed out")
        time.sleep(0.02)
    worker.deliver()


def call(worker, fn, timeout=30):
    """Run fn(fs) in the worker and return its result (or raise its exception)."""
    box = {}
    worker.submit(fn, lambda r: box.setdefault("r", r), lambda e: box.setdefault("e", e))
    wait(worker, lambda: box, timeout)
    if "e" in box:
        raise box["e"]
    return box["r"]


def open_worker(test, fs):
    w = tasks.Worker(fs)
    test.addCleanup(w.close)
    box = {}
    w.open(lambda r: box.setdefault("ok", r), lambda e: box.setdefault("e", e))
    wait(w, lambda: box)
    test.assertNotIn("e", box)
    test.assertEqual(w.state, "idle")
    return w


def run_transfer(worker, steps, title="copy"):
    t = tasks.Transfer(title, steps)
    worker.queue_transfer(t)
    wait(worker, lambda: t.state in ("done", "failed", "cancelled"), 60)
    return t


class LlraPeer:
    """Our LLRA server stack (the "palmtop") on one end of a socket pair; the GUI's LlraFS gets the other
    end through linkback.remote's transport seam."""

    def __init__(self, folder, cp="cp437", read_only=False):
        from llra.codepage import Codepage
        from llra.link import Link
        from llra.server import FolderServer
        from llra.session import Session
        self.a, b = socket.socketpair()
        self.b = Session(Link(PipeTransport(b)), "PALMTOP",
                         server=FolderServer({"C": folder}, read_only=read_only, cp=Codepage(cp)))
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        try:
            self.b.connect(30)
            self.b.start_background()
        except Exception:               # noqa: BLE001 - the client's side reports it
            pass

    def close(self):
        self.b.closed = True
        self.a.close()


class Llra(unittest.TestCase):
    def setUp(self):
        self.folder = scratch("peer-")
        self.local = scratch("local-")
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.addCleanup(shutil.rmtree, self.local, True)
        with open(os.path.join(self.folder, "Привіт.txt"), "wb") as f:
            f.write(b"hello\r\n" * 500)
        os.mkdir(os.path.join(self.folder, "docs"))
        with open(os.path.join(self.folder, "docs", "a.bin"), "wb") as f:
            f.write(os.urandom(5000))
        self.peer = LlraPeer(self.folder, "hp200lx-cm866")
        self.addCleanup(self.peer.close)
        saved = remote.open_llra_transport
        remote.open_llra_transport = lambda spec: PipeTransport(self.peer.a)
        self.addCleanup(setattr, remote, "open_llra_transport", saved)
        self.fs = remote.make_fs(Params(kind="llra", port="test", codepage="hp200lx-cm866", timeout=30))
        self.w = open_worker(self, self.fs)

    def test_browse_copy_both_ways(self):
        self.assertEqual(self.fs.peer, "PALMTOP")
        drives = call(self.w, lambda fs: fs.drives())
        self.assertEqual([d.letter for d in drives], ["C"])
        self.assertGreater(drives[0].free, 0)
        names = {i.name: i for i in call(self.w, lambda fs: fs.listdir("C:\\"))}
        self.assertEqual(set(names), {"ПРИВIТ.TXT", "DOCS"})       # cm866 has no і: folded as the palmtop does
        self.assertTrue(names["DOCS"].is_dir)
        # get: a file and a folder
        steps = call(self.w, lambda fs: tasks.plan_get(fs, [("C:\\ПРИВIТ.TXT", names["ПРИВIТ.TXT"]),
                                                            ("C:\\DOCS", names["DOCS"])], self.local))
        self.assertEqual([s.kind for s in steps], ["get", "mkdir", "get"])
        t = run_transfer(self.w, steps)
        self.assertEqual(t.state, "done", [(s.name, s.error) for s in t.steps])
        self.assertEqual(sorted(os.listdir(self.local)), ["docs", "привiт.txt"])
        self.assertEqual(open(os.path.join(self.local, "docs", "a.bin"), "rb").read(),
                         open(os.path.join(self.folder, "docs", "a.bin"), "rb").read())
        snap = t.snapshot()
        self.assertEqual((snap["done"], snap["total"], snap["files"], snap["file_no"]), (8500, 8500, 2, 2))
        # put back under a new folder, with a long Unicode name that becomes an 8.3 alias
        src = os.path.join(self.local, "Нотатки про все.txt")
        with open(src, "wb") as f:
            f.write(b"x" * 3000)
        call(self.w, lambda fs: fs.mkdir("C:\\NEW"))
        steps = call(self.w, lambda fs: tasks.plan_put(fs, [src, os.path.join(self.local, "docs")], "C:\\NEW"))
        self.assertEqual([s.kind for s in steps], ["put", "mkdir", "put"])
        self.assertEqual(steps[0].dst, "C:\\NEW\\НОТАТК~1.TXT")
        t = run_transfer(self.w, steps)
        self.assertEqual(t.state, "done", [(s.name, s.error) for s in t.steps])
        self.assertEqual(sorted(os.listdir(os.path.join(self.folder, "new"))), ["docs", "нотатк~1.txt"])
        # rename, attributes, delete a folder with its contents
        call(self.w, lambda fs: fs.rename("C:\\NEW\\НОТАТК~1.TXT", "NOTES.TXT"))
        call(self.w, lambda fs: fs.set_attr("C:\\NEW\\NOTES.TXT", 0x21))
        items = {i.name: i for i in call(self.w, lambda fs: fs.listdir("C:\\NEW"))}
        self.assertEqual(items["NOTES.TXT"].attr_text, "R--A")
        call(self.w, lambda fs: fs.set_attr("C:\\NEW\\NOTES.TXT", 0x20))
        call(self.w, lambda fs: fs.remove("C:\\NEW", True))
        self.assertFalse(os.path.exists(os.path.join(self.folder, "new")))

    def test_policies_errors_and_cancel(self):
        names = {i.name: i for i in call(self.w, lambda fs: fs.listdir("C:\\"))}
        item = names["ПРИВIТ.TXT"]
        with open(os.path.join(self.local, "привiт.txt"), "wb") as f:
            f.write(b"mine")
        skip = call(self.w, lambda fs: tasks.plan_get(fs, [("C:\\ПРИВIТ.TXT", item)], self.local, "skip"))
        self.assertEqual(skip[0].state, "skipped")
        ren = call(self.w, lambda fs: tasks.plan_get(fs, [("C:\\ПРИВIТ.TXT", item)], self.local, "rename"))
        self.assertEqual(os.path.basename(ren[0].dst), "привiт (2).txt")
        put = call(self.w, lambda fs: tasks.plan_put(fs, [os.path.join(self.local, "привiт.txt")], "C:\\",
                                                     "rename"))
        self.assertEqual(put[0].dst, "C:\\ПРИВIТ~2.TXT")
        # an error is reported on its step and the rest goes on
        steps = [tasks.Step("get", "C:\\NOPE.TXT", os.path.join(self.local, "nope.txt"), 10, "NOPE.TXT")] + ren
        t = run_transfer(self.w, steps)
        self.assertEqual(t.state, "failed")
        self.assertIn("file not found", t.steps[0].error)
        self.assertEqual(t.steps[1].state, "done")
        self.assertEqual(self.w.state, "idle")         # the link is fine
        self.assertFalse(os.path.exists(os.path.join(self.local, "nope.txt.part")))
        # cancel during a put: no half file left on the palmtop
        big = os.path.join(self.local, "big.bin")
        with open(big, "wb") as f:
            f.write(os.urandom(200_000))
        steps = call(self.w, lambda fs: tasks.plan_put(fs, [big], "C:\\"))
        t = tasks.Transfer("big", steps)
        self.w.queue_transfer(t)
        wait(self.w, lambda: t.done_bytes > 0)
        t.cancel.set()
        wait(self.w, lambda: t.state != "running" and t.ended)
        self.assertEqual(t.state, "cancelled")
        self.assertFalse(os.path.exists(os.path.join(self.folder, "big.bin")))
        # a move deletes the source only after its copy
        steps = call(self.w, lambda fs: tasks.plan_put(fs, [big], "C:\\", move=True))
        self.assertEqual([s.kind for s in steps], ["put", "delete"])
        t = run_transfer(self.w, steps)
        self.assertEqual(t.state, "done")
        self.assertFalse(os.path.exists(big))
        self.assertEqual(os.path.getsize(os.path.join(self.folder, "big.bin")), 200_000)


class LlraServerMode(unittest.TestCase):
    def test_requests_logged(self):
        folder = scratch("serve-")
        self.addCleanup(shutil.rmtree, folder, True)
        with open(os.path.join(folder, "x.txt"), "w") as f:
            f.write("x")
        fs = remote.LlraFS(Params(kind="llra", serve=[("E", folder)], printers=[(0, os.path.join(folder, "p.prn"))]))
        srv = remote.make_server(fs, fs.p)
        reply, _ = srv.handle(bytes([0x0F, 0x11]) + b"\0\0E:\\X.TXT\0", b"")
        self.assertEqual(reply[:2], b"\0\0")
        srv.printers[0](b"PRINT")
        srv.printers[0].close()
        ev = list(fs.events)
        self.assertEqual((ev[0]["op"], ev[0]["path"], ev[0]["status"]), ("get attributes", "E:\\X.TXT", "ok"))
        self.assertEqual(ev[1]["op"], "print")
        self.assertEqual(open(os.path.join(folder, "p.prn"), "rb").read(), b"PRINT")


class Tcport(unittest.TestCase):
    def setUp(self):
        from llra.codepage import Codepage
        from llra.parport import FakeCable
        from tcport.server import FolderServer
        from tests.test_tcport import fast
        self.root = scratch("tc-")
        self.local = scratch("tclocal-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.addCleanup(shutil.rmtree, self.local, True)
        with open(os.path.join(self.root, "Звіт.doc"), "wb") as f:
            f.write(os.urandom(9000))
        cable = FakeCable(data=0x00)
        self.srv = FolderServer(fast(cable.b), {"C": self.root}, Codepage("cp1251"), reply=2.0, utf8=False)
        th = threading.Thread(target=self.srv.serve, daemon=True)
        th.start()
        self.addCleanup(th.join, 10)
        self.addCleanup(self.srv.stop)
        saved = remote.open_parallel
        remote.open_parallel = lambda spec: cable.a
        self.addCleanup(setattr, remote, "open_parallel", saved)
        import tcport.cable
        saved_link = tcport.cable.CableLink
        tcport.cable.CableLink = lambda port, **kw: fast(port)
        self.addCleanup(setattr, tcport.cable, "CableLink", saved_link)
        self.fs = remote.make_fs(Params(kind="tcport", port="parport:test", codepage="cp1251", timeout=10))
        self.w = open_worker(self, self.fs)

    def test_copy_md5_resume(self):
        self.assertEqual([d.letter for d in call(self.w, lambda fs: fs.drives())], ["C"])
        items = call(self.w, lambda fs: fs.listdir("C:\\"))
        self.assertEqual([i.name for i in items], ["Звіт.doc"])
        dst = os.path.join(self.local, "Звіт.doc")
        with open(os.path.join(self.root, "Звіт.doc"), "rb") as f:
            data = f.read()
        with open(dst, "wb") as f:
            f.write(data[:5000])                # a partial copy: resumed
        steps = call(self.w, lambda fs: tasks.plan_get(fs, [("C:\\Звіт.doc", items[0])], self.local, "resume"))
        self.assertTrue(steps[0].resume)
        t = run_transfer(self.w, steps)
        self.assertEqual(t.state, "done", [s.error for s in t.steps])
        self.assertEqual(open(dst, "rb").read(), data)
        import hashlib
        self.assertEqual(call(self.w, lambda fs: fs.md5("C:\\Звіт.doc")), hashlib.md5(data).hexdigest().upper())
        call(self.w, lambda fs: fs.rename("C:\\Звіт.doc", "Новий.doc"))
        self.assertEqual(os.listdir(self.root), ["Новий.doc"])
        with self.assertRaises(Exception):
            call(self.w, lambda fs: fs.rmdir("C:\\nowhere"))
        self.assertEqual(self.w.state, "idle")


class FakeFT:
    """A stand-in for ll6.ft.FileTransfer at the adapter boundary (no fake Windows host exists)."""

    def __init__(self):
        from ll6.ftpacket import FileEntry
        self.files = {"C:\\AUTOEXEC.BAT": b"@echo off\r\n", "C:\\WINDOWS\\WIN.INI": b"[windows]\r\n"}
        self.dirs = {"C:\\", "C:\\WINDOWS"}
        self.compress, self.cp = True, "cp437"
        self.stats = {"file_bytes": 0, "wire_bytes": 0}
        self.FileEntry = FileEntry

    def volumes(self):
        class V:
            letter, n1, n2, label = "C", 500_000_000, 123_000_000, "WIN95      "
        return [V()]

    def listdir(self, path):
        p = path.rstrip("\\")
        out = [self.FileEntry(d.rsplit("\\", 1)[1], 0, 0x10, 0x5B2A6000) for d in self.dirs
               if d.rstrip("\\").rsplit("\\", 1)[0] == p and d.rstrip("\\") != p]
        out += [self.FileEntry(f.rsplit("\\", 1)[1], len(v), 0x20, 0x5B2A6000) for f, v in self.files.items()
                if f.rsplit("\\", 1)[0] == p]
        return out

    def get(self, remote_path, local, progress=None):
        data = self.files[remote_path]
        with open(local, "wb") as f:
            f.write(data)
        progress(remote_path, len(data), len(data))
        self.stats["file_bytes"] += len(data)
        self.stats["wire_bytes"] += len(data) // 2
        return [(remote_path, data)]

    def put(self, local, remote_dir, name=None, force=False, progress=None):
        with open(local, "rb") as f:
            self.files[remote_dir.rstrip("\\") + "\\" + name.upper()] = f.read()


class WinPeer(unittest.TestCase):
    def test_adapter(self):
        fs = remote.WinPeerFS(Params(kind="winpeer", codepage="cp437"))
        fs.ft = FakeFT()
        self.assertEqual(fs.drives()[0].text(), "C: WIN95  117.3 MB free")
        items = {i.name: i for i in fs.listdir("C:\\")}
        self.assertEqual(set(items), {"WINDOWS", "AUTOEXEC.BAT"})
        self.assertEqual(items["AUTOEXEC.BAT"].mtime, datetime.datetime(2025, 9, 10, 12, 0))
        self.assertEqual(fs.local_name("AUTOEXEC.BAT"), "autoexec.bat")
        self.assertEqual(fs.names_for(["readme long name.txt"]), {"readme long name.txt": "README~1.TXT"})
        local = scratch("win-")
        self.addCleanup(shutil.rmtree, local, True)
        w = tasks.Worker(LocalFS())
        self.addCleanup(w.close)
        dst = os.path.join(local, "autoexec.bat")
        got = []
        fs.get("C:\\AUTOEXEC.BAT", dst, lambda d, t: got.append(d), threading.Event())
        self.assertEqual(open(dst, "rb").read(), b"@echo off\r\n")
        self.assertEqual(fs.wire_bytes(), (11, 5))
        fs.put(dst, "C:\\WINDOWS\\AUTOEXEC.BAT", lambda d, t: None, threading.Event())
        self.assertIn("C:\\WINDOWS\\AUTOEXEC.BAT", fs.ft.files)


class Local(unittest.TestCase):
    def test_local_fs_and_worker(self):
        d = scratch("lfs-")
        self.addCleanup(shutil.rmtree, d, True)
        w = tasks.Worker(LocalFS())
        self.addCleanup(w.close)
        call(w, lambda fs: fs.mkdir(os.path.join(d, "Тека")))
        with open(os.path.join(d, "Тека", "f.txt"), "w") as f:
            f.write("12345")
        items = call(w, lambda fs: fs.listdir(d))
        self.assertEqual([(i.name, i.is_dir) for i in items], [("Тека", True)])
        self.assertEqual(LocalFS().parent(os.path.join(d, "Тека")), d)
        with self.assertRaises(FileNotFoundError):
            call(w, lambda fs: fs.listdir(os.path.join(d, "none")))
        call(w, lambda fs: fs.rename(os.path.join(d, "Тека"), "Папка"))
        call(w, lambda fs: fs.remove(os.path.join(d, "Папка"), True))
        self.assertEqual(os.listdir(d), [])
        self.assertEqual(tasks.existing(["A.TXT", "b"], [Item("a.txt"), Item("B")], upper=True), 2)

    def test_files_that_exist(self):
        """Planned with "ask", the files that exist wait for a choice: settle() answers one file, or with
        "… all" it and the rest; "older" compares the dates; the Tk window's settle() asks the same way."""
        d = scratch("exist-")
        self.addCleanup(shutil.rmtree, d, True)
        src, dst = os.path.join(d, "src"), os.path.join(d, "dst")
        os.makedirs(src)
        os.makedirs(dst)
        for n in "abcd":
            with open(os.path.join(src, n + ".txt"), "wb") as f:
                f.write(n.encode() * 10)
        for n in "abc":
            with open(os.path.join(dst, n + ".txt"), "wb") as f:
                f.write(b"mine")
        fs = LocalFS()
        items = {i.name: i for i in fs.listdir(src)}

        def plan(policy="ask", move=False):
            return tasks.plan_get(fs, [(os.path.join(src, n), items[n]) for n in sorted(items)], dst, policy, move)
        steps = plan()
        asks = tasks.conflicts(steps)
        self.assertEqual([s.name for s in asks], ["a.txt", "b.txt", "c.txt"])
        self.assertEqual((steps[3].name, steps[3].state), ("d.txt", "waiting"))
        self.assertEqual((asks[0].there["size"], asks[0].size, os.path.basename(asks[0].alt)), (4, 10, "a (2).txt"))
        self.assertEqual(tasks.choice_options(fs.caps), [c for c in tasks.CHOICES if not c.startswith("resume")])
        # all at once
        self.assertEqual(tasks.settle(asks, 0, "overwrite-all"), 3)
        self.assertEqual([s.state for s in steps], ["waiting"] * 4)
        asks = tasks.conflicts(plan())
        self.assertEqual(tasks.settle(asks, 0, "skip-all"), 3)
        self.assertEqual({s.state for s in asks}, {"skipped"})
        # one by one, then the rest
        asks = tasks.conflicts(plan())
        self.assertEqual(tasks.settle(asks, 0, "skip"), 1)
        self.assertEqual(asks[1].state, "ask")
        self.assertEqual(tasks.settle(asks, 1, "rename-all"), 3)
        self.assertEqual([(s.state, os.path.basename(s.dst)) for s in asks],
                         [("skipped", "a.txt"), ("waiting", "b (2).txt"), ("waiting", "c (2).txt")])
        # older only: a is newer here, b older, c the same (within DOS's 2 s)
        now = time.time()
        os.utime(os.path.join(dst, "a.txt"), (now + 3600, now + 3600))
        os.utime(os.path.join(dst, "b.txt"), (now - 3600, now - 3600))
        os.utime(os.path.join(dst, "c.txt"), (now, now))
        os.utime(os.path.join(src, "c.txt"), (now + 1, now + 1))
        items = {i.name: i for i in fs.listdir(src)}
        self.assertEqual([s.state for s in plan("older")], ["skipped", "waiting", "skipped", "waiting"])
        asks = tasks.conflicts(plan())
        tasks.settle(asks, 0, "older-all")
        self.assertEqual([s.state for s in asks], ["skipped", "waiting", "skipped"])
        # a move: the delete of a skipped file's source does not run (the Worker skips it)
        steps = plan("skip", move=True)
        self.assertEqual([(s.kind, s.state) for s in steps][:2], [("get", "skipped"), ("delete", "waiting")])
        # the Tk window: asked per file until an "… all" answer, then the copy starts; cancel starts nothing
        from linkback.gui import App

        class Win:
            fs = LocalFS()
            started, msgs = [], []
            settle = App.settle

            def start_transfer(self, title, steps, refresh=(), move=False):
                self.started.append(steps)

            def message(self, text, error=False):
                self.msgs.append(text)
        for answers, n_asked, states in ((["overwrite-all"], 1, ["waiting"] * 3),
                                         (["skip", "overwrite", "skip"], 3, ["skipped", "waiting", "skipped"]),
                                         (["rename", "skip-all"], 2, ["waiting", "skipped", "skipped"])):
            w, steps, seen = Win(), plan(), []
            w.started = []
            w.settle("copy", steps, ask=lambda s, n, of, caps: seen.append((s.name, n, of)) or answers[n - 1])
            self.assertEqual(len(seen), n_asked)
            self.assertEqual(seen[0], ("a.txt", 1, 3))
            self.assertEqual([s.state for s in steps[:3]], states)
            self.assertEqual(len(w.started), 1)
        w = Win()
        w.started = []
        w.settle("copy", plan(), ask=lambda s, n, of, caps: "cancel")
        self.assertEqual(w.started, [])

    def test_dos_paths_and_names(self):
        fs = remote.FS()
        self.assertEqual(fs.parent("C:\\A\\B"), "C:\\A")
        self.assertEqual(fs.parent("C:\\A"), "C:\\")
        self.assertIsNone(fs.parent("C:\\"))
        self.assertEqual(fs.join("C:\\", "X"), "C:\\X")
        self.assertEqual(fs.unique("REPORT.TXT", {"REPORT.TXT"}), "REPORT~2.TXT")
        self.assertEqual(remote.human(123_000_000), "117.3 MB")

    def test_transfer_numbers(self):
        t = tasks.Transfer("x", [tasks.Step("get", "a", "b", 1000, "a"), tasks.Step("get", "c", "d", 3000, "c")])
        t.started = 0
        t.steps[0].done = 1000
        t.sample(10.0)
        t.steps[1].done = 1000
        t.sample(11.0)
        snap = t.snapshot()
        self.assertEqual((snap["total"], snap["done"], snap["speed"], snap["eta"]), (4000, 2000, 1000.0, 2.0))


class ConfigFile(unittest.TestCase):
    def test_recent_without_password(self):
        d = scratch("cfg-")
        self.addCleanup(shutil.rmtree, d, True)
        c = tasks.Config(os.path.join(d, "sub", "gui.json"))
        c.remember(Params(kind="llra", port="/dev/ttyUSB0", password="secret"))
        c.remember(Params(kind="tcport", port="parport:/dev/parport0"))
        c.remember(Params(kind="llra", port="/dev/ttyUSB0", codepage="hp200lx-cm866"))
        c2 = tasks.Config(c.path)
        self.assertEqual([(r["kind"], r["codepage"]) for r in c2.recent],
                         [("llra", "hp200lx-cm866"), ("tcport", "cp437")])
        self.assertNotIn("secret", open(c.path).read())
        self.assertEqual(os.stat(c.path).st_mode & 0o777, 0o600)
        c2.forget(0)
        self.assertEqual(len(tasks.Config(c.path).recent), 1)


if __name__ == "__main__":
    unittest.main()
