# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""retroterm's transfer event log: entries, the actions on them (mode bits, dates, text conversion)
with undo, the statistics, the `retroterm log` CLI; the line parameters (parity, software parity,
CONNECT results); the terminal and the one-shot CLI writing the log.

    python3 -m unittest tests.test_xferlog
"""
import contextlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest

from dosscreen.model import Screen
from retroterm import xferlog
from retroterm.transfer import Result
from retroterm.transfer.common import Progress
from retroterm.transfer.status import TransferStatus

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRATCH = os.path.join(tempfile.gettempdir(), "linkback-tests", "xferlog")
MTIME = 1700000000


def status(protocol="zmodem", direction="receive", cps=900, eff=0.9375, errors=0, quirks=(), line=None,
           check="CRC-32"):
    st = TransferStatus()
    p = Progress(st.feed, protocol, direction, line=line or {"type": "serial", "target": "/dev/ttyS0",
                                                             "baud": 9600, "data_bits": 8, "parity": "none",
                                                             "stop_bits": 1, "flow": "rtscts"})
    p.new_file("x", 10)
    p.set_negotiated(check=check, block_size=1024)
    for q in quirks:
        p.quirk(q)
    for _ in range(errors):
        p.error("crc", "crc")
    p.advance(10)
    # the transfer: `cps` bytes in one second; the last file alone was much faster (a small one)
    st.last = dict(st.last, avg_cps=99999, efficiency=eff, elapsed=1.0, batch_bytes=cps)
    return st


class Log(unittest.TestCase):
    def setUp(self):
        os.makedirs(SCRATCH, exist_ok=True)
        self.dir = tempfile.mkdtemp(prefix="xferlog-", dir=SCRATCH)
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.log = xferlog.EventLog(os.path.join(self.dir, "log"))

    def received(self, name, data, **ann):
        p = os.path.join(self.dir, name)
        with open(p, "wb") as f:
            f.write(data)
        os.chmod(p, 0o600)
        r = Result(name, p, len(data), True, size=len(data), mtime=ann.get("mtime"), mode=ann.get("mode"),
                   announced=dict(ann), applied={})
        return r

    def test_record_and_actions(self):
        r1 = self.received("note.txt", b"caf\x82\r\nline\r\n\x1a", mode=0o100755, mtime=MTIME,
                           type="text (ZCNL)", text=True)
        r2 = Result("gone.bin", "", 0, False, "file exists (skipped)")
        es = self.log.record([r1, r2], status(), "zmodem", "receive", peer="/dev/ttyS0 9600 8N1",
                             codepage="cp437", session="s1", options={"text": "binary", "apply_mode": False})
        self.assertEqual([e["id"] for e in es], [1, 2])
        self.assertEqual(es[0]["transfer"], es[1]["transfer"])
        e = self.log.get(1)
        self.assertEqual((e["announced"]["mode"], e["codepage"], e["line"]["flow"]), (0o100755, "cp437", "rtscts"))
        sug = self.log.suggestions(e)
        self.assertTrue(sug[0].startswith("convert (the sender marked it as text)"))
        self.assertIn("apply-mode", sug)
        path = r1.path
        # mode
        self.log.apply_mode(1)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o755)
        # date: announced, then the arrival time
        self.log.set_date(1)
        self.assertEqual(int(os.path.getmtime(path)), MTIME)
        self.log.set_date(1, arrival=True)
        self.assertAlmostEqual(os.path.getmtime(path), e["ts"], delta=1)
        # convert: in place, the original kept
        a = self.log.convert(1)
        with open(path, "rb") as f:
            self.assertEqual(f.read(), "café\nline\n".encode("utf-8"))
        with open(a["backup"], "rb") as f:
            self.assertEqual(f.read(), b"caf\x82\r\nline\r\n\x1a")
        # undo, one by one, newest first
        self.assertEqual(self.log.undo(1)["what"], "convert")
        with open(path, "rb") as f:
            self.assertEqual(f.read(), b"caf\x82\r\nline\r\n\x1a")
        self.assertEqual(self.log.undo(1)["what"], "date")
        self.assertEqual(int(os.path.getmtime(path)), MTIME)
        self.assertEqual(self.log.undo(1)["what"], "date")
        self.assertEqual(self.log.undo(1)["what"], "apply-mode")
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        with self.assertRaises(ValueError):
            self.log.undo(1)
        e = self.log.get(1)
        self.assertEqual([x["action"] for x in e["actions"]], ["apply-mode", "date", "date", "convert"])
        self.assertTrue(all(x["undone"] for x in e["actions"]))
        # every line in the file is JSON; actions were appended, the entry itself not rewritten
        with open(self.log.path, encoding="utf-8") as f:
            recs = [json.loads(x) for x in f]
        self.assertEqual([x["type"] for x in recs], ["file", "file"] + ["action"] * 4 + ["undo"] * 4)
        # entry 2 has no file
        with self.assertRaises(ValueError):
            self.log.apply_mode(2)
        # converting to the remote form and back
        self.log.convert(1, to="local")
        self.log.convert(1, to="remote")
        with open(path, "rb") as f:
            self.assertEqual(f.read(), b"caf\x82\r\nline\r\n")

    def test_stats(self):
        r = self.received("a.bin", b"x" * 2048)
        serial = {"type": "serial", "target": "/dev/ttyS0", "baud": 2400, "data_bits": 8, "parity": "none",
                  "stop_bits": 1, "flow": "none"}
        self.log.record([r, r], status(cps=200, eff=0.83, errors=2, quirks=["q-a"], line=serial), "zmodem",
                        "receive", peer="palmtop")
        self.log.record([r], status(cps=230, eff=0.96, line=dict(serial, flow="rtscts")), "zmodem", "send",
                        peer="palmtop")
        self.log.record([Result("b", "", 0, False, "timeout")], status("kermit", cps=0, eff=None,
                                                                         check="type 3"), "kermit", "receive",
                        peer="bbs")
        rows = self.log.stats()
        by = {tuple(x["group"].values()): x for x in rows}
        z = by[("palmtop", "zmodem")]
        self.assertEqual((z["transfers"], z["files"], z["ok"], z["failed"]), (2, 3, 3, 0))
        self.assertEqual((z["bytes_in"], z["bytes_out"]), (4096, 2048))
        # the transfers' own speed, not the last file's; efficiency = cps * 10 bits (8N1) / 2400
        self.assertEqual((z["avg_cps"], z["best_cps"]), (215, 230))
        self.assertAlmostEqual(z["avg_efficiency"], (2000 / 2400 + 2300 / 2400) / 2)
        self.assertEqual((z["errors"], z["crc"]), (2, 2))
        self.assertAlmostEqual(z["errors_per_kb"], 2 / 6.0)
        self.assertEqual(z["variants"][0], ("CRC-32, 1024", 2))
        self.assertEqual(z["quirks"], [("q-a", 1)])
        self.assertEqual(by[("bbs", "kermit")]["failed"], 1)
        # filters and other groupings: per baud and flow control
        self.assertEqual([x["group"] for x in self.log.stats(peer="palm", by=("flow",))],
                         [{"flow": "none"}, {"flow": "rtscts"}])
        self.assertEqual(self.log.stats(by=("baud",), where={"flow": "rtscts"})[0]["files"], 1)
        self.assertEqual(self.log.stats(since=time.time() + 3600), [])
        text = xferlog.fmt_stats(rows)
        self.assertIn("efficiency 90% average, 96% best", text)
        # a modem call: grouped by the dialled number and the CONNECT line; Telnet binary
        self.log.record([r], status(cps=180, line=dict(serial, number="5550123", connect="CONNECT 2400/ARQ")),
                        "zmodem", "receive", peer="modem")
        self.log.record([r], status(cps=5000, line={"type": "telnet", "target": "bbs:23", "telnet_binary": True}),
                        "zmodem", "receive", peer="bbs")
        g = [x["group"] for x in self.log.stats(by=("number", "connect"))]
        self.assertIn({"number": "5550123", "connect": "CONNECT 2400/ARQ"}, g)
        self.assertEqual(self.log.stats(by=("telnet_binary",), where={"telnet_binary": "True"})[0]["files"], 1)

    def test_cli(self):
        r = self.received("t.txt", b"a\r\nb\r\n", mode=0o100640, mtime=MTIME, type="AMJ", text=True)
        self.log.record([r], status("kermit"), "kermit", "receive", codepage="cp437")
        d = os.path.join(self.dir, "log")

        def run(*args):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                rc = xferlog.main(["--log-dir", d] + list(args))
            return rc, out.getvalue()
        rc, out = run("list")
        self.assertEqual(rc, 0)
        self.assertIn("t.txt", out)
        rc, out = run("show", "1")
        self.assertIn("announced", out)
        self.assertIn("convert (the sender marked it as text)", out)
        self.assertEqual(run("apply-mode", "1")[0], 0)
        self.assertEqual(stat.S_IMODE(os.stat(r.path).st_mode), 0o640)
        self.assertEqual(run("convert", "1")[0], 0)
        with open(r.path, "rb") as f:
            self.assertEqual(f.read(), b"a\nb\n")
        self.assertEqual(run("undo", "1")[0], 0)
        with open(r.path, "rb") as f:
            self.assertEqual(f.read(), b"a\r\nb\r\n")
        rc, out = run("stats", "--by", "protocol,baud")
        self.assertIn("protocol kermit, baud 9600", out)
        rc, out = run("show", "9")
        self.assertEqual(rc, 1)
        self.assertIn("no log entry 9", out)
        # through python3 -m retroterm log
        p = subprocess.run([sys.executable, "-m", "retroterm", "log", "--log-dir", d, "stats", "--json"],
                           cwd=ROOT, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout)[0]["files"], 1)


class LineParameters(unittest.TestCase):
    def test_framing_and_parity(self):
        from retroterm.connection import framing_with_parity
        self.assertEqual(framing_with_parity("8N1", "even"), "7E1")
        self.assertEqual(framing_with_parity("8N1", None), "8N1")
        self.assertEqual(framing_with_parity("7E1", "mark"), "7M1")
        self.assertEqual(framing_with_parity("7E1", "none"), "8N1")
        self.assertEqual(framing_with_parity("8E1", "odd"), "8O1")
        with self.assertRaises(ValueError):
            framing_with_parity("8N1", "sometimes")

    def test_serial_line_info(self):
        import tty
        from retroterm.connection import open_connection
        master, slave = os.openpty()
        tty.setraw(slave)
        try:
            c = open_connection(os.ttyname(slave), baud=4800, framing="8N1", flow="xonxoff", parity="even")
            info = c.line_info()
            self.assertEqual((info["type"], info["baud"], info["data_bits"], info["parity"], info["stop_bits"],
                              info["flow"]), ("serial", 4800, 7, "even", 1.0, "xonxoff"))
            self.assertTrue(c.seven_bit)
            c.close()
        finally:
            os.close(master)
            os.close(slave)

    def test_software_parity_on_exec(self):
        from retroterm.connection import ParityConnection, open_connection
        from retroterm.transfer.common import parity_table
        c = open_connection("exec:cat", parity="mark")
        try:
            self.assertIsInstance(c, ParityConnection)
            info = c.line_info()
            self.assertEqual((info["type"], info["data_bits"], info["parity"], info["soft_parity"]),
                             ("exec", 7, "mark", True))
            c.write(b"Hi\xe9")
            got = b""
            end = time.monotonic() + 5
            while len(got) < 3 and time.monotonic() < end:
                got += c.read(10, 0.2)
            self.assertEqual(got, b"Hii")       # through cat with bit 7 set (mark), stripped on the way in
            self.assertEqual(c.parity_errors, 0)
            self.assertEqual(parity_table("mark")[0x69], 0xe9)
        finally:
            c.close()

    def test_software_parity_on_pyserial_url(self):
        """socket:// and loop:// ignore pyserial's parity: done in software there."""
        from retroterm.connection import ParityConnection, open_connection
        c = open_connection("loop://", baud=1200, framing="7O1")
        try:
            self.assertIsInstance(c, ParityConnection)
            info = c.line_info()
            self.assertEqual((info["type"], info["data_bits"], info["parity"], info["soft_parity"]),
                             ("loop", 7, "odd", True))
            c.write(b"AB\xc3")
            self.assertEqual(c.conn.ser.read(3), b"\xc1\xc2\x43")    # odd parity added on the wire
            c.conn.ser.write(b"\xc1\x42")
            self.assertEqual(c.read(10, 1), b"AB")
            self.assertEqual(c.parity_errors, 1)                     # 42h has even parity
        finally:
            c.close()

    def test_telnet_line_info(self):
        import socket
        from retroterm.telnet import TelnetConnection
        a, b = socket.socketpair()
        t = TelnetConnection("h", 23, sock=a)
        info = t.line_info()
        self.assertEqual((info["type"], info["telnet_binary"]), ("telnet", False))
        t.close() if hasattr(t, "close") else None
        b.close()

    def test_connect_result_and_7bit_display(self):
        from retroterm.terminal import Terminal

        class Line:
            seven_bit = True

            def line_info(self):
                return {"type": "serial", "target": "/dev/ttyS0", "baud": 2400, "data_bits": 7, "parity": "even",
                        "stop_bits": 1, "flow": "none"}

            def write(self, data):
                pass

            is_modem_line = True
        t = Terminal(Line(), Screen(), "cp437", "tty")
        t.dial_number("5550123")
        t.feed(b"ATDT5550123\r\r\nCONN")
        t.feed(b"ECT 2400/ARQ\r\n\xc8\xc9")      # 'H' 'I' with even parity bits
        info = t.line_info()
        self.assertEqual((info["number"], info["connect"]), ("5550123", "CONNECT 2400/ARQ"))
        self.assertEqual(t.s.row_bytes(2)[:2], b"HI")


class Dialogs(unittest.TestCase):
    """The upload / download dialogs offer the transfer mode, the device's default preselected."""

    def test_mode_choice_and_phonebook_default(self):
        from retroterm.commands import Commands, apply_entry_transfer_options
        from retroterm.terminal import Terminal

        class Line:
            seven_bit = False

            def line_info(self):
                return {"type": "exec", "target": "x"}

        class UI(Commands):
            def __init__(self, term, answers):
                self.term, self.answers, self.asked = term, list(answers), []

            def choose(self, prompt, options, default=None):
                self.asked.append((prompt, options, default))
                a = self.answers.pop(0)
                return default if a == "default" else a

            def ask(self, prompt, default=""):
                return default

            def ask_files(self, prompt):
                return [__file__]
        t = Terminal(Line(), Screen(), "cp437", "tty")
        apply_entry_transfer_options(t, {"transfer": "auto", "apply_mode": "yes", "mtime": "no"})
        self.assertEqual((t.transfer_mode, t.apply_mode, t.apply_mtime), ("auto", True, False))
        protocols = list(__import__("retroterm.terminal", fromlist=["x"]).available_protocols())
        ui = UI(t, [protocols.index("kermit"), "default"])
        ui.cmd_download()
        job = t.jobs.get_nowait()
        self.assertEqual((job["protocol"], job["text"]), ("kermit", "auto"))
        prompt, options, default = ui.asked[1]
        self.assertEqual(len(options), 3)
        self.assertIn("(default)", options[default])
        # an upload offers binary and text; "auto" is not one there, so binary is preselected
        ui = UI(t, [protocols.index("zmodem"), 1])
        ui.cmd_upload()
        job = t.jobs.get_nowait()
        self.assertEqual((job["protocol"], job["text"], job["paths"]), ("zmodem", "text", [__file__]))
        self.assertEqual(ui.asked[1][2], 0)
        # X/Y/ZMODEM on a 7-bit line: refused before any dialog about files
        Line.seven_bit = True
        ui = UI(t, [protocols.index("zmodem")])
        ui.command("u")
        self.assertIn("8-bit clean", t.message)
        with self.assertRaises(Exception):
            t.jobs.get_nowait()


@unittest.skipUnless(shutil.which("sz") and os.name == "posix", "lrzsz not found")
class Logged(unittest.TestCase):
    def setUp(self):
        os.makedirs(SCRATCH, exist_ok=True)
        self.dir = tempfile.mkdtemp(prefix="xferlog-e2e-", dir=SCRATCH)
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.src = os.path.join(self.dir, "f.txt")
        with open(self.src, "wb") as f:
            f.write(b"one\ntwo\n")
        os.chmod(self.src, 0o640)
        os.utime(self.src, (MTIME, MTIME))

    def test_one_shot_cli(self):
        dl, logd = os.path.join(self.dir, "dl"), os.path.join(self.dir, "log")
        os.makedirs(dl)
        p = subprocess.run([sys.executable, "-m", "retroterm", f"exec:sz -q {self.src}", "--receive", dl,
                            "--log-dir", logd], cwd=ROOT, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("ZMODEM download", p.stdout)
        self.assertIn("1 of 1 file(s) ok", p.stdout)
        self.assertIn("mode 100640 not applied", p.stdout)
        self.assertIn("transfer average (whole time)", p.stdout)
        # stderr is no terminal: plain progress lines (no carriage returns), with the speed and ETA
        self.assertNotIn("\r", p.stderr)
        self.assertRegex(p.stderr, r"f\.txt 8/8 100%  [\d,]+ cps \(avg [\d,]+\)  ETA ")
        with open(os.path.join(dl, "f.txt"), "rb") as f:
            self.assertEqual(f.read(), b"one\ntwo\n")
        e = xferlog.EventLog(logd).entries()[0]
        self.assertIsNotNone(e["file_cps"])
        shown = xferlog.fmt_entry(e)
        self.assertIn("cps transfer average (whole time: 8 bytes in", shown)
        self.assertIn("cps file average (", shown)
        self.assertRegex(xferlog.fmt_entry_line(e), r" [\d,]+ cps  f\.txt")
        self.assertEqual((e["protocol"], e["direction"], e["ok"], e["line"]["type"]), ("zmodem", "receive", True, "exec"))
        self.assertEqual(e["announced"]["mode"] & 0o777, 0o640)
        self.assertEqual(e["applied"]["mtime"], MTIME)
        self.assertEqual(os.listdir(os.path.join(logd, "sessions"))[0][:8], "session-")
        # upload, one shot, to rz; a failing one gives exit code 1
        up = os.path.join(self.dir, "up")
        os.makedirs(up)
        p = subprocess.run([sys.executable, "-m", "retroterm", f"exec:sh -c 'cd {up} && rz -q'", "--send", self.src,
                            "--log-dir", logd], cwd=ROOT, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertTrue(os.path.isfile(os.path.join(up, "f.txt")))
        p = subprocess.run([sys.executable, "-m", "retroterm", "exec:cat", "--parity", "even", "--send", self.src,
                            "--log-dir", logd], cwd=ROOT, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 1)
        self.assertIn("8-bit clean", p.stdout)
        self.assertEqual(len(xferlog.EventLog(logd).entries()), 3)


if __name__ == "__main__":
    unittest.main()
