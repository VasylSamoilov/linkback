# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""The terminal itself, without a window: the line, the emulation writing into a dosscreen Screen, the
ZMODEM/Kermit auto-start detector, file transfers, capture, dialling. The views (retroterm/termui.py,
retroterm/gui.py) give it keys and commands and answer its questions through a UI object:

    ui.call(fn) -> fn()'s result, run in the UI's own thread (the reader thread waits for it)
    ui.ask_files(prompt) -> [paths] or None      ui.notify(text)

One thread reads the line (Terminal.start): received bytes go to the capture file, the detector and the
emulation. A file transfer runs in that same thread and owns the line until it ends; keys typed meanwhile
are not sent (Esc or Ctrl-X cancels it).
"""
import logging
import os
import queue
import re
import threading
import time

from llra.codepage import Codepage

from . import emulation
from .flow import FlowMonitor, line_text, short_text, would_hold
from .keys import doorway_key, key_bytes

try:
    from . import transfer
except ImportError:                 # the transfer package is optional for the terminal itself
    transfer = None

log = logging.getLogger("retroterm")
STRIP7 = bytes(i & 0x7f for i in range(256))
PROTOCOLS = ("zmodem", "ymodem", "ymodem-g", "xmodem-1k", "xmodem-1k-g", "xmodem-crc", "xmodem", "kermit",
             "ascii", "ascii-raw", "sealink", "xmodem-relaxed")
BATCH = {"zmodem", "ymodem", "ymodem-g", "kermit", "ascii", "ascii-raw", "sealink"}
ZABORT = b"\x18" * 8 + b"\x08" * 8           # the ZMODEM/X/YMODEM cancel sequence
MODULE = {"zmodem": "zmodem", "kermit": "kermit", "ascii": "ascii", "ascii-raw": "ascii", "sealink": "sealink"}
CONNECT = re.compile(rb"CONNECT(?: [^\r\n]*)?(?=[\r\n])")
TRANSFER_MODES = ("binary", "text", "auto")
TRANSFER_MODE_TEXT = {"binary": "binary (byte-exact)",
                      "text": "text (CR LF <-> LF, the codepage <-> UTF-8)",
                      "auto": "auto (convert what the sender marks as text)"}


def available_protocols():
    """The protocols whose module is there (retroterm/transfer is written step by step)."""
    import importlib.util
    if transfer is None:
        return ()
    return tuple(p for p in PROTOCOLS
                 if importlib.util.find_spec(f"retroterm.transfer.{MODULE.get(p, 'xmodem')}") is not None)


def transfer_options(conn, cp, text="binary", apply_mode=False, apply_mtime=True, line=None, cancel=None,
                     filename=None):
    """The transfer options for a line: file names and text in the device codepage (`cp`, an llra
    Codepage), the text mode, what to apply on receive, and the line parameters (the 7-bit check, the
    efficiency against the baud rate)."""
    line = dict(line if line is not None else (conn.line_info() if hasattr(conn, "line_info") else {}))
    opts = {"codepage": (cp.decode, cp.encode), "text_codepage": cp, "text": text, "apply_mode": apply_mode,
            "apply_mtime": apply_mtime, "line": line, "seven_bit": bool(getattr(conn, "seven_bit", False)),
            "parity": line.get("parity", "none")}
    if cancel is not None:
        opts["cancel"] = cancel
    if filename:
        opts["filename"] = filename
    return opts


class Terminal:
    def __init__(self, conn, screen, cp, emulation_name="ansi", quirks=None, download_dir=".",
                 backspace=None, enter_crlf=False, local_echo=False, auto_transfer=True, ice=False,
                 transfer_mode="binary", apply_mode=False, apply_mtime=True, log_dir=None, transfer_extra=None):
        self.conn = conn
        self.s = screen
        self.cp = cp if isinstance(cp, Codepage) else Codepage(cp)
        self.quirks = quirks
        self.emu = emulation.make(emulation_name, screen, self.cp, reply=self._reply, quirks=quirks)
        if ice:
            screen.blink_enabled = False
        self.ice = ice
        self.download_dir = os.path.abspath(os.path.expanduser(download_dir))
        self.backspace, self.enter_crlf, self.local_echo = backspace, enter_crlf, local_echo
        self.doorway = False                  # DoorWay keyboard mode (keys.DOORWAY)
        self.auto_transfer = auto_transfer and transfer is not None
        self.detector = transfer.Detector() if transfer is not None else None
        self.ui = None
        self.capture = None
        self.capture_path = None
        self.jobs = queue.Queue()
        self.busy = None                      # a running transfer: {"direction", "protocol", ...}
        self.progress = {}
        self.cancel = threading.Event()
        self.message = ""
        self.results = []                     # the last transfer's results
        self.reply = None                     # the last Kermit server command's (transfer.kermit.Reply)
        self.serve_how, self.serve_results = None, []   # how our last Kermit server ended, its files
        self.stopped = False
        self.thread = None
        self.flow = FlowMonitor()             # TX held / stalled / XOFF received, and the hold time
        self.flow_thread = None
        self.lines = None                     # the modem lines (retroterm.modemlines), read with the flow state
        self.held_out, self.held_busy = [], False    # keys waiting while the line holds our output
        self.wlock = threading.Lock()
        self.on_bell = lambda: None
        self.emu.bell = lambda: self.on_bell()
        self._emu_hooks()
        # transfers: the defaults for the dialogs and auto-start, the status, the logs
        self.transfer_mode = transfer_mode    # binary / text / auto (receive)
        self.apply_mode, self.apply_mtime = apply_mode, apply_mtime
        # more transfer options for every transfer (resume_check, manage, kermit_charset ...)
        self.transfer_extra = dict(transfer_extra or {})
        self.xstatus = None                   # transfer.status.TransferStatus of the running / last one
        self.on_transfer = lambda what: None  # "start" / "end": the views open or update their panel
        self.event_log = self.session_log = None
        if log_dir is not None:
            from . import xferlog
            self.event_log = xferlog.EventLog(log_dir)
            self.session_log = xferlog.SessionLog(log_dir)
        # the modem call: what was dialled and the modem's CONNECT line
        self.dialled = None
        self.connect_result = None
        self._modem_tail = b""

    def line_info(self):
        """The line parameters (connection type, baud, framing, flow, Telnet binary) plus the dialled
        number and the CONNECT result of a modem call."""
        conn = self.conn
        info = dict(conn.line_info()) if conn is not None and hasattr(conn, "line_info") else {}
        if self.dialled:
            info["number"] = self.dialled
        if self.connect_result:
            info["connect"] = self.connect_result
        return info

    def _watch_modem(self, data):
        """After a dial: the modem's CONNECT [speed][/protocol] line."""
        buf = self._modem_tail + data
        m = CONNECT.search(buf)
        if m:
            self.connect_result = m.group(0).decode("latin-1").strip()
            self._modem_tail = b""
            self.set_message(self.connect_result)
            return
        self._modem_tail = buf[-60:]

    # ---- the line
    def _reply(self, data):
        self.send(data)

    def send(self, data):
        """Keys and strings to the line. While the line holds our output (our XON/XOFF paused by XOFF, DSR
        low under DSR/DTR) they wait in order in a thread of their own, so the window never blocks and its
        XOFF override stays clickable."""
        conn = self.conn
        if conn is None or not data:
            return
        with self.wlock:
            if self.held_busy or would_hold(conn):
                self.held_out.append((conn, bytes(data)))
                if not self.held_busy:
                    self.held_busy = True
                    threading.Thread(target=self._send_held, name="retroterm-held", daemon=True).start()
            else:
                try:
                    conn.write(data)
                except (OSError, ConnectionError) as e:
                    self.set_message(f"send failed: {e}")
        if self.local_echo:
            self.emu.write(data)

    def _send_held(self):
        while True:
            with self.wlock:
                if not self.held_out:
                    self.held_busy = False
                    return
                conn, data = self.held_out.pop(0)
            try:
                if conn is self.conn:
                    conn.write(data)          # waits for XON / DSR
            except (OSError, ConnectionError, ValueError) as e:
                self.set_message(f"send failed: {e}")
                with self.wlock:
                    self.held_out.clear()

    def send_key(self, name):
        """A PC key by name (retroterm.keys); nothing is sent while a transfer runs. In DoorWay mode the
        extended keys go as NUL + scan code; otherwise Alt+key (alt-x) is ESC and the key, as a Meta key."""
        if self.busy:
            return
        if self.doorway:
            seq = doorway_key(name)
            if seq is not None:
                self.send(seq)
                return
        if name.startswith("alt-") and len(name) == 5:
            self.send(b"\x1b" + name[4:].encode("latin-1"))
            return
        self.send(key_bytes(name, self.emu, self.backspace, self.enter_crlf))

    def toggle_doorway(self):
        self.doorway = not self.doorway
        self.set_message("DoorWay mode " + ("on: extended keys as NUL + scan code, Alt+keys to the remote"
                                            if self.doorway else "off"))

    def send_text(self, text):
        """Typed characters: through the device codepage (letters it lacks get a close substitute)."""
        if self.busy:
            return
        self.send(self.cp.encode_lossy(text))

    def start(self):
        self.thread = threading.Thread(target=self._reader, name="retroterm-reader", daemon=True)
        self.thread.start()
        self.watch_flow()

    def watch_flow(self):
        """The flow-control state (self.flow.state, retroterm.flow) and the modem lines (self.lines), read
        ten times a second."""
        if self.flow_thread is None:
            self.flow_thread = threading.Thread(target=self._flow_loop, name="retroterm-flow", daemon=True)
            self.flow_thread.start()

    def _flow_loop(self):
        while not self.stopped:
            conn = self.conn
            try:
                self.flow.poll(conn)
            except Exception:              # noqa: BLE001 - a port gone away; the reader reports it
                pass
            try:
                fn = getattr(conn, "modem_lines", None) if conn is not None else None
                self.lines = fn() if fn is not None else None     # the modem lines as the port has them
            except Exception:              # noqa: BLE001
                self.lines = None
            time.sleep(0.1)

    def send_break(self, ms=250):
        """BREAK on the line: a serial port's break condition (RFC 2217 too), Telnet's IAC BRK, the DOSBox-X
        nullmodem's break bit."""
        conn = self.conn
        if conn is None:
            raise ValueError("not connected")
        fn = getattr(conn, "send_break", None)
        if fn is None:
            raise ValueError("this line has no BREAK")
        fn(ms)
        self.set_message("BREAK sent")

    def stop(self):
        self.stopped = True
        self.cancel.set()
        if self.thread:
            self.thread.join(3)
        self.close_capture()
        if self.conn is not None:
            try:
                self.conn.close()
            except OSError:
                pass

    def _reader(self):
        while not self.stopped:
            conn = self.conn
            try:
                self._reader_step()
            except Exception as e:          # noqa: BLE001 - the reader stays: Connect works again
                log.exception("terminal reader")
                self._line_lost(conn, e, close=True)
                time.sleep(0.05)

    def _reader_step(self):
        try:
            job = self.jobs.get_nowait()
        except queue.Empty:
            job = None
        if job is not None:
            if job.get("kind") == "host":
                self.run_host(job)
            else:
                self._run(job)
            return
        conn = self.conn
        if conn is None:
            time.sleep(0.05)
            return
        try:
            data = conn.read(4096, 0.05)
        except (OSError, ConnectionError) as e:
            self._line_lost(conn, e)
            return
        if data:
            self.feed(data)

    def _line_lost(self, conn, e, close=False):
        """The line failed: shown as disconnected with why (the message first: the core reads both); a line
        already replaced or hung up is no news. close: an unexpected error, the line is let go."""
        if conn is None or conn is not self.conn:
            return
        self.set_message(f"disconnected: {e}")
        self.conn = None
        if close:
            try:
                conn.close()
            except Exception:           # noqa: BLE001 - it failed already
                pass

    def feed(self, data):
        """Received bytes: capture, auto-start detection, the emulation."""
        if getattr(self.conn, "seven_bit", False):
            data = bytes(data).translate(STRIP7)      # a 7-bit line: bit 7 is parity, not a glyph
        if self.dialled and not self.connect_result:
            self._watch_modem(data)
        if self.capture:
            try:
                self.capture.write(data)
            except OSError:
                pass
        if self.auto_transfer and self.detector is not None:
            event, n = self.detector.feed(data)
            if event and event.split("-")[0] not in available_protocols():
                event, n = None, len(data)         # that protocol is not there: plain text
            if n:
                self.emu.write(data[:n])
            if event:
                self._auto(event, self.detector.first_bytes)
            return
        self.emu.write(data)

    # ---- transfers
    def _auto(self, event, first):
        why = transfer.line_check(event.split("-")[0], self.transfer_options())
        if why:
            self.send(ZABORT)
            self.set_message(why)
            return
        if event == "zmodem-receive":
            self._run({"direction": "receive", "protocol": "zmodem", "first": first, "auto": True})
        elif event == "kermit-receive":
            self._run({"direction": "receive", "protocol": "kermit", "first": first, "auto": True})
        elif event == "zmodem-send":
            paths = self.ask_files("The remote is waiting for files (ZMODEM upload): files to send")
            if paths:
                self._run({"direction": "send", "protocol": "zmodem", "paths": paths, "first": first,
                           "auto": True})
            else:
                self.send(ZABORT)
                self.set_message("upload refused")

    def ask_files(self, prompt):
        if self.ui is None:
            return None
        return self.ui.call(lambda: self.ui.ask_files(prompt))

    def download(self, protocol, dest=None, name=None, text=None):
        """Receive with a protocol (manual start), in the reader thread. text: binary / text / auto
        (default: the terminal's transfer_mode)."""
        job = {"direction": "receive", "protocol": protocol, "dest": dest, "name": name}
        if text:
            job["text"] = text
        self.jobs.put(job)

    def upload(self, protocol, paths, text=None):
        if protocol not in BATCH and len(paths) > 1:
            raise ValueError(f"{protocol} sends one file at a time")
        why = transfer.line_check(protocol, self.transfer_options()) if transfer is not None else None
        if why:
            raise ValueError(why)
        job = {"direction": "send", "protocol": protocol, "paths": list(paths)}
        if text:
            job["text"] = text
        self.jobs.put(job)

    def transferring(self):
        """A file transfer runs (its status panel shows): not a server waiting for commands, not a
        short server command."""
        b = self.busy
        return b is not None and not b.get("idle") and b.get("kind") != "remote"

    # ---- Kermit server mode
    def kermit_get(self, specs, dest=None, text=None):
        """GET from a remote Kermit server: the file specifications (its wildcards) into dest."""
        job = {"direction": "receive", "protocol": "kermit", "kind": "get", "specs": list(specs), "dest": dest}
        if text:
            job["text"] = text
        self.jobs.put(job)

    def kermit_command(self, command, args=""):
        """FINISH, BYE or a REMOTE command to a remote Kermit server; its reply is shown."""
        from .transfer.kermit import REMOTE_COMMANDS
        if command not in REMOTE_COMMANDS:
            raise ValueError("server commands: " + ", ".join(REMOTE_COMMANDS))
        self.jobs.put({"direction": "receive", "protocol": "kermit", "kind": "remote", "command": command,
                       "args": args})

    def kermit_serve(self, directory=None, text=None):
        """Be a Kermit server until the client's FINISH or BYE (BYE also hangs up), or Esc: files sent to
        us go into directory (default the download directory), GETs are served from there."""
        job = {"direction": "receive", "protocol": "kermit", "kind": "serve", "dest": directory}
        if text:
            job["text"] = text
        self.jobs.put(job)

    def _show_reply(self, title, text):
        if self.ui is not None and hasattr(self.ui, "show_text"):
            self.ui.call(lambda: self.ui.show_text(title, text))

    def _run_remote(self, job, conn, opts):
        """A server command: no status panel unless its reply is long (then it is a transfer)."""
        cmd, args = job["command"], job.get("args", "")
        what = ("REMOTE " if cmd not in ("finish", "bye") else "") + cmd.upper() + (" " + args if args else "")
        self.set_message(f"kermit: {what} ...")
        from .transfer.status import TransferStatus
        st = TransferStatus()        # the last transfer's status stays unless the reply carries files
        rep = transfer.kermit_remote(conn, cmd, args, progress=st.feed, options=opts,
                                     dest_dir=job.get("dest") or self.download_dir)
        self.reply = rep
        if rep.results:
            self.xstatus = st
            self.results = rep.results
            self.xstatus.finish(rep.results)
            self._log_transfer(job, rep.results, opts)
        if not rep.ok:
            self.set_message(f"kermit {what}: {rep.error}")
            return
        text = rep.text.replace("\r\n", "\n").rstrip("\n")
        if "\n" in text or len(text) > 60:
            self._show_reply(f"Kermit {what}", text)
        self.set_message(f"kermit {what}: " + (text.splitlines()[0] if text else "ok"))

    def _run_serve(self, job, conn, opts):
        """Our side as a Kermit server: a status and a log record per transaction."""
        from .transfer.status import TransferStatus
        dest = job.get("dest") or self.download_dir
        os.makedirs(dest, exist_ok=True)
        job["idle"] = True
        self.set_message(f"Kermit server on {dest}: waiting for commands (Esc ends it)")

        def notify(ev):
            kind = ev["event"]
            if kind == "start":
                self.xstatus = TransferStatus()
                self.progress = {}
                job.update(idle=False, direction=ev["direction"])
                self.on_transfer("start")
            elif kind == "end":
                res = ev["results"]
                self.results = res
                self.xstatus.finish(res)
                self._log_transfer(dict(job), res, opts)
                job["idle"] = True
                good = sum(1 for r in res if r.ok)
                self.set_message(f"Kermit server: {'received' if job['direction'] == 'receive' else 'sent'} "
                                 f"{good} of {len(res)} file(s); waiting for commands (Esc ends it)")
                self.on_transfer("end")
            elif kind == "command":
                self.set_message(f"Kermit server: {ev['text']}")
            elif kind == "error":
                self.set_message(f"Kermit server: refused: {ev['message']}")
            self.s.changed("status")
        how, res = transfer.kermit_serve(conn, dest, progress=self._progress, options=opts, notify=notify)
        self.serve_how, self.serve_results = how, res
        self.set_message(f"Kermit server ended ({how}): {sum(1 for r in res if r.ok)} file(s) transferred")
        return how, res

    # ---- host mode (retroterm/host.py)
    def host(self, directory=None, password=None, emulation=None, line=None, answer=None, calls=None):
        """Wait for calls and serve a menu to the caller (host mode) until Esc. line: a host.Line (default
        the current connection: a modem when `answer` is "ring" / "auto", else a direct cable)."""
        self.jobs.put({"kind": "host", "direction": "receive", "protocol": "host", "dest": directory,
                       "password": password, "emulation": emulation, "line": line, "answer": answer,
                       "calls": calls})

    def run_host(self, job):
        """Host mode in this thread: each transfer the caller asks for runs as a job of its own (status
        panel, transfer log record); what we send to the caller shows on our screen too."""
        from . import host
        line = job.get("line")
        if line is None:
            if self.conn is None:
                self.set_message("host mode needs a line (a port, or listen:PORT)")
                return
            answer = job.get("answer")
            line = host.ModemLine(self.conn, answer) if answer in ("ring", "auto") else host.DirectLine(self.conn)
        dest = os.path.abspath(os.path.expanduser(job.get("dest") or self.download_dir))
        os.makedirs(dest, exist_ok=True)
        self.cancel.clear()
        job["idle"] = True
        self.busy = job
        self.host_calls = []
        mirror = {"on": True}

        def transfer_job(sub):
            conn_before = self.conn
            self.conn = sub["conn"]
            mirror["on"] = False
            try:
                self._run({k: v for k, v in sub.items() if k != "conn"})
            finally:
                mirror["on"] = True
                self.conn = conn_before
                self.busy = job
                self.cancel.clear()
            return list(self.serve_results if sub.get("kind") == "serve" else self.results)

        def show(data):
            if mirror["on"]:
                self.emu.write(data)

        def note(text):
            self.set_message(text + "  [Esc ends host mode]")
            if self.session_log is not None:
                try:
                    self.session_log.write(text)
                except OSError:
                    pass

        def on_call(ch, ln):
            if ch is not None:
                self.conn = ch
                if getattr(ln, "connect", None):
                    self.connect_result = ln.connect
            elif not isinstance(ln, host.DirectLine):
                self.conn = getattr(ln, "conn", None)
                self.connect_result = None

        saved = self.conn
        try:
            self.host_calls = host.run_host(line, dest, self.cp, job.get("emulation") or self.emu.label,
                                            job.get("password"), transfer_job, self.cancel.is_set,
                                            job.get("calls"), note, show, on_call=on_call)
        except Exception as e:          # the terminal goes on
            log.exception("host")
            self.set_message(f"host mode failed: {e}")
        finally:
            self.busy = None
            if not isinstance(line, host.DirectLine):
                self.conn = saved if not isinstance(line, host.Listener) else None
            self.s.changed("status")
        n = sum(1 for how, _ in self.host_calls)
        files = sum(1 for _, res in self.host_calls for r in res if r.ok)
        self.set_message(f"host mode ended: {n} call(s), {files} file(s) transferred")

    def _progress(self, ev):
        self.progress = dict(ev)
        if self.xstatus is not None:
            self.xstatus.feed(ev)
        if self.session_log is not None:
            try:
                self.session_log.event(ev)
            except OSError:
                pass
        self.s.changed("status")

    def transfer_options(self, job=None):
        job = job or {}
        opts = transfer_options(self.conn, self.cp, job.get("text", self.transfer_mode), self.apply_mode,
                                self.apply_mtime, self.line_info(), cancel=self.cancel, filename=job.get("name"))
        opts.update(self.transfer_extra)
        if job.get("resume"):
            # crash recovery: on send ZMODEM ZCRESUM / Kermit disposition R, on receive continue a
            # shorter local file (ZMODEM; Kermit when the sender asks for it)
            opts.update(resume=True, exists="resume")
        return opts

    def _run(self, job):
        if transfer is None:
            self.set_message("file transfers need retroterm/transfer")
            return
        conn = self.conn
        if conn is None:
            self.set_message("not connected")
            return
        from .transfer.status import TransferStatus
        self.cancel.clear()
        self.progress = {}
        if job.get("kind") not in ("remote", "serve"):
            # a server command or a server waiting keep the last transfer's status: theirs come with files
            self.xstatus = TransferStatus()
        if job.get("kind") == "serve":
            job["idle"] = True                 # in command wait until a transaction starts
        self.busy = job
        self.watch_flow()
        hold0 = self.flow.total_hold()
        self.s.changed("status")
        self.on_transfer("start")
        opts = self.transfer_options(job)
        opts.update(job.get("options") or {})
        what = f"{job['protocol']} {'download' if job['direction'] == 'receive' else 'upload'}"
        leftover = b""
        res = None
        kind = job.get("kind")
        how = None
        try:
            if kind == "remote":
                self._run_remote(job, conn, opts)
                return
            if kind == "serve":
                how, res = self._run_serve(job, conn, opts)
                leftover = getattr(res, "leftover", b"")
                return
            if kind == "get":
                what = "kermit GET " + " ".join(job["specs"])
                dest = job.get("dest") or self.download_dir
                os.makedirs(dest, exist_ok=True)
                res = transfer.kermit_get(conn, job["specs"], dest, progress=self._progress, options=opts)
            elif job["direction"] == "receive":
                dest = job.get("dest") or self.download_dir
                os.makedirs(dest, exist_ok=True)
                res = transfer.receive(conn, dest, job["protocol"], progress=self._progress, options=opts,
                                       first_bytes=job.get("first", b""))
            else:
                res = transfer.send(conn, job["paths"], job["protocol"], progress=self._progress, options=opts,
                                    first_bytes=job.get("first", b""))
            self.results = res
            self.xstatus.flow_hold = round(self.flow.total_hold() - hold0, 2)    # TX held / stalled / paused
            self.xstatus.finish(res)
            self._log_transfer(job, res, opts)
            leftover = getattr(res, "leftover", b"")     # read past the session's end: the remote's text
            good = [r for r in res if r.ok]
            bad = [r for r in res if not r.ok]
            text = f"{what}: {len(good)} file(s) ok"
            if good:
                text += " (" + ", ".join(os.path.basename(r.path or r.name) for r in good[:3]) + \
                        (", ..." if len(good) > 3 else "") + ")"
            if bad:
                text += f", {len(bad)} failed: {bad[0].error or 'error'}"
            self.set_message(text)
        except Exception as e:            # a protocol error must not end the terminal
            log.exception("transfer")
            self.results = []
            self.set_message(f"{what} failed: {e}")
        finally:
            self.busy = None
            if self.detector is not None:
                self.detector.reset()
            if leftover:
                self.feed(leftover)
            if how == "bye":
                # BYE is a logout: the line goes (a modem hangs up)
                msg = self.message
                self.hangup()
                self.set_message(msg + "; BYE: line closed")
            self.s.changed("status")
            self.on_transfer("end")

    def _log_transfer(self, job, res, opts):
        conn = self.conn
        peer = conn.describe() if conn is not None else ""
        if self.session_log is not None:
            try:
                self.session_log.write("transfer with %s:\n%s" % (peer, self.xstatus.summary()))
            except OSError as e:
                log.warning("session log: %s", e)
        if self.event_log is not None:
            try:
                self.event_log.record(res, self.xstatus, job["protocol"], job["direction"], self.line_info(), peer,
                                      self.cp.name, self.session_log.name if self.session_log else "", opts)
            except OSError as e:
                log.warning("transfer log: %s", e)

    def cancel_transfer(self):
        if self.busy:
            self.cancel.set()

    # ---- commands
    def set_message(self, text):
        self.message = text
        log.info("%s", text)
        self.s.changed("status")

    def set_emulation(self, name):
        with self.s.lock:
            if not getattr(emulation.EMULATIONS.get(name.lower()), "setup_screen", None):
                emulation.plain_screen(self.s)       # leaving videotex / Tek: the 80x25 text screen again
            self.emu = emulation.make(name, self.s, self.cp, reply=self._reply, quirks=self.quirks)
            self.emu.bell = lambda: self.on_bell()
            self._emu_hooks()
            if not hasattr(self.emu, "setup_screen"):
                self.emu.x = min(self.s.cursor[1], self.s.cols - 1)
                self.emu.y = min(self.s.cursor[0], self.s.rows - 1)
            if self.ice:
                self.s.blink_enabled = False
        self.set_message(f"emulation {name}")

    def _emu_hooks(self):
        if hasattr(self.emu, "on_switch"):
            self.emu.on_switch = lambda name: self.set_message(f"auto detect: {name}")

    def set_codepage(self, name):
        cp = Codepage(name)
        self.cp = cp
        self.emu.set_codepage(cp)
        self.set_message(f"codepage {cp.name}")
        return cp

    def toggle_ice(self):
        self.ice = not self.ice
        self.s.blink_enabled = not self.ice
        self.s.changed("all")
        self.set_message("iCE colours " + ("on (bright backgrounds)" if self.ice else "off (blink)"))

    def open_capture(self, path):
        self.close_capture()
        path = os.path.abspath(os.path.expanduser(path))
        self.capture = open(path, "ab")
        self.capture_path = path
        self.set_message(f"capturing to {path}")

    def close_capture(self):
        if self.capture:
            self.capture.close()
            self.set_message(f"capture closed: {self.capture_path}")
        self.capture = None

    def hangup(self):
        conn = self.conn
        if conn is None:
            return
        self.dialled = self.connect_result = None
        if getattr(conn, "is_modem_line", False):
            conn.hangup()
            self.set_message("hung up (DTR dropped)")
        else:
            self.conn = None
            conn.close()
            self.set_message("disconnected")

    def dial_number(self, number, prefix="ATDT"):
        """Dial through a Hayes modem on the serial line; its answers (CONNECT, BUSY ...) show on screen."""
        if self.conn is None or not getattr(self.conn, "is_modem_line", False):
            raise ValueError("dialling a number needs a modem on a serial port (--port)")
        self.send(f"{prefix}{number}\r".encode("ascii"))
        self.dialled, self.connect_result, self._modem_tail = number, None, b""
        self.set_message(f"dialling {number}")

    def connect(self, conn):
        old, self.conn = self.conn, conn
        self.dialled = self.connect_result = None
        if old is not None and old is not conn:
            try:
                old.close()
            except OSError:
                pass
        self.set_message("connected")     # the line itself is in the status bar's line field

    def clear_screen(self):
        with self.s.lock:
            self.emu.erase_display(2)
            self.emu.x = self.emu.y = 0
            self.s.cursor = (0, 0)
        self.s.changed("all")

    def scroll_view(self, delta=None, to=None):
        n = to if to is not None else self.s.view_offset + (delta or 0)
        self.s.set_view_offset(n)

    # ---- status
    def status(self, width=80):
        """The one-line status; during a transfer its progress (with ETA and speeds) fitted to `width`."""
        if self.busy and (self.busy.get("idle") or self.busy.get("kind") == "remote"):
            tail = "  [Esc ends]" if self.busy.get("idle") else "  [Esc cancels]"
            return (f" {self.message}")[:max(0, width - len(tail))] + tail
        if self.busy:
            from .transfer.status import compact
            head = f" {self.busy['protocol']} {'recv' if self.busy['direction'] == 'receive' else 'send'} "
            tail = "  [Esc cancels]"
            line = head + compact(self.progress, max(40, width - len(head) - len(tail)))
            return line + tail if len(line) + len(tail) <= width else line
        conn = "offline"
        if self.conn is not None:
            try:
                conn = line_text(self.line_info())          # port · 19200 8N1 · RTS/CTS, as the GUIs show it
            except Exception:                              # noqa: BLE001 - a stand-in line without line_info
                conn = self.conn.describe()
            held = short_text(self.flow.state)
            if held not in ("", "flow ok", "no flow", "flow ?"):
                conn += " | " + held
        flags = []
        if self.capture:
            flags.append("CAP")
        if self.transfer_mode != "binary":
            flags.append("XFER " + self.transfer_mode.upper())
        if self.doorway:
            flags.append("DOORWAY")
        if self.s.view_offset:
            flags.append(f"SCROLLBACK -{self.s.view_offset}")
        emu = self.emu.label + ("52" if getattr(self.emu, "vt_level", 0) and self.emu.vt52 and self.emu.label != "vt52"
                                else "")
        return f" {conn} | {emu} | {self.cp.name}{' | ' + ' '.join(flags) if flags else ''} | {self.message}"
