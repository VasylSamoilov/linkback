# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""File transfers over a terminal line: XMODEM, XMODEM-CRC, XMODEM-1K, YMODEM, YMODEM-G, ZMODEM, Kermit
and ASCII upload, in pure Python (Linux, Windows, macOS).

The caller provides a Channel:
    read(n, timeout) -> bytes    up to n bytes, b"" on timeout
    write(data) -> None
    flush_input() -> None

    send(channel, paths, protocol, progress=None, options=None) -> list[Result]
    receive(channel, dest_dir, protocol, progress=None, options=None, first_bytes=b"") -> list[Result]

Both return a Results (a list of Result) whose .leftover holds the bytes read past the end of the
session (for example the remote shell's output right after ZMODEM's ZFIN): show them on the screen.

protocol: "xmodem", "xmodem-crc", "xmodem-1k", "xmodem-1k-g", "ymodem", "ymodem-g", "zmodem", "kermit",
"ascii", "ascii-raw" (the file's bytes as they are: no line-ending translation, no pacing), "sealink"
(System Enhancement Associates' sliding-window XMODEM with block 0, batch).
progress(event): a dict with file, bytes, total, cps, errors, state (and protocol, direction, message),
and kind ("progress", "file", "done", "negotiated", "peer", "quirk", "info", "error", "refused") with the
session so far: avg_cps, eta, batch_bytes/batch_total, files_done/files_total, efficiency, stats,
negotiated, peer, quirks, info, line (see common.Progress). status.TransferStatus renders them.

Options (all optional; see each protocol module for the rest):
    cancel        threading.Event (or a callable returning true): abort cleanly, the protocol's cancel
                  sequence is sent; the results then have ok=False
    codepage      codec name, callable bytes->str, or (decode, encode) pair for file names (default latin-1)
    exists        receive: "rename" (default: name.1.ext ...), "overwrite", "skip"; ZMODEM also
                  "resume" (crash recovery: continue a shorter local file). A Kermit sender's RESEND
                  (disposition R) is honoured whatever the policy (binary files)
    resume        send: ask for crash recovery (ZMODEM ZCRESUM, Kermit disposition R: the receiver
                  says how much it has)
    filename      XMODEM receive: the local file name (XMODEM carries none), default "xmodem.bin"
    timeout, retries, char_timeout, start_timeout   protocol timers (seconds) and retry counts
    progress_interval   least seconds between progress calls (default 0.1; state changes always)
    text          "binary" (default: byte-exact), "text" (convert: CR LF <-> LF and the remote codepage
                  <-> UTF-8; Kermit sends type "AMJ", ZMODEM sets ZCNL; XMODEM/YMODEM drop the ^Z
                  padding), "auto" (receive: convert only what the sender marks as text, Kermit type A or
                  ZMODEM ZCNL; send: binary)
    text_codepage the remote's codepage for file contents: an llra.codepage.Codepage (encode_lossy is
                  used on upload), a codec name or a (decode, encode) pair; default `codepage`
    apply_mtime   set the announced modification time on received files (default True)
    apply_mode    set the announced Unix permission bits (mode & 0o777) on received files (default False)
    line          the line parameters (Connection.line_info()): shown in the status, used for the
                  efficiency against the baud rate and for the 7-bit check
    parity, seven_bit   the line's parity and whether it drops bit 7 (default from `line`): on a 7-bit
                  line Kermit asks for 8th-bit prefixing and strips bit 7, X/Y/ZMODEM refuse to start

Detector watches the terminal stream for auto-start (see Detector).

Kermit server mode: kermit_get(channel, specs, dest_dir, ...) and kermit_remote(channel, command,
args, ...) talk to a remote server (GET; FINISH, BYE, REMOTE commands); kermit_serve(channel,
directory, ...) makes our side one until the client's FINISH or BYE. SEND to a server is send().
"""
import os

from .common import (PARITIES, Cancelled, ProtocolError, Result, Port, Progress, add_parity, get_cancel_check,
                     line_parity, parity_table, safe_name, seven_bit)
from .detect import Detector

PROTOCOLS = ("xmodem", "xmodem-crc", "xmodem-1k", "xmodem-1k-g", "ymodem", "ymodem-g", "zmodem", "kermit",
             "ascii", "ascii-raw", "sealink", "xmodem-relaxed")
XMODEM_FAMILY = ("xmodem", "xmodem-crc", "xmodem-1k", "xmodem-1k-g", "ymodem", "ymodem-g")

__all__ = ["send", "receive", "kermit_get", "kermit_remote", "kermit_serve", "Detector", "Result", "Results",
           "Cancelled", "ProtocolError", "PROTOCOLS", "safe_name"]


def _module(protocol):
    if protocol in XMODEM_FAMILY:
        from . import xmodem
        return xmodem
    if protocol == "zmodem":
        from . import zmodem
        return zmodem
    if protocol == "kermit":
        from . import kermit
        return kermit
    if protocol in ("ascii", "ascii-raw"):
        from . import ascii as m
        return m
    if protocol == "sealink":
        from . import sealink
        return sealink
    raise ValueError("unknown protocol %r (one of %s)" % (protocol, ", ".join(PROTOCOLS)))


EIGHT_BIT_ONLY = XMODEM_FAMILY + ("zmodem", "sealink", "xmodem-relaxed")


def line_check(protocol, options):
    """None if the protocol can run on this line, else why not. X/Y/ZMODEM need all 8 bits: on a 7-bit
    line (7 data bits with parity, or parity done in software) they cannot work. ZMODEM's escape-all
    (ESCCTL) escapes control characters only, its escapes keep bit 7, so it does not help either."""
    protocol = protocol.lower()
    if protocol in EIGHT_BIT_ONLY and seven_bit(options):
        par = line_parity(options)
        return ("%s needs an 8-bit clean line, and this line carries 7 data bits (parity %s): use Kermit "
                "(8th-bit prefixing) or set the line to 8N1 (8 data bits with parity, e.g. 8E1, is fine)"
                % (protocol.upper(), par))
    return None


# XON/XOFF during a transfer. The binary protocols send DC1 / DC3 (11h 13h, 91h 93h) as data, so a line's
# XON/XOFF would eat them or stop on them: for these the line's XON/XOFF is suspended for the transfer and
# restored after it (also on cancel or error); RTS/CTS stays on. The source is Qmodem 4.6 Test Drive's
# manual (QMODEMTD.DOC, "Alt-N/M/T/X Xon/Xoff Flow Control"): "The XON/XOFF software flow control is not
# used during Binary file transfer protocols". Procomm PLUS for Windows' help says of RAW
# ASCII "no translation, filtering or software flow control". ZMODEM keeps XON/XOFF: it always ZDLE-escapes 11h 13h 91h 93h (zmodem.Escaper, as
# lrzsz's sz/rz: "normally XON, XOFF, DLE, CR-@-CR, and Ctrl-X are escaped"); Kermit's control
# prefixing does the same; ASCII text is what XON/XOFF pacing is for.
SUSPEND_XONXOFF = XMODEM_FAMILY + ("sealink", "ascii-raw")


class _FlowSuspended:
    def __init__(self, channel, protocol, prog):
        self.channel, self.protocol, self.prog, self.done = channel, protocol, prog, False

    def __enter__(self):
        fn = getattr(self.channel, "flow_suspend", None)
        if self.protocol in SUSPEND_XONXOFF and fn is not None:
            try:
                self.done = bool(fn(True))
            except (OSError, ValueError):
                self.done = False
            if self.done:
                self.prog.quirk("XON/XOFF suspended for the transfer")
        return self

    def __exit__(self, *exc):
        if self.done:
            try:
                self.channel.flow_suspend(False)
            except (OSError, ValueError):
                pass
        return False


def _refuse(channel, protocol, direction, progress, options, why, paths=()):
    prog = Progress(progress, protocol, direction, line=options.get("line"))
    prog.emit("refused", force=True, kind="refused", message=why)
    if protocol in EIGHT_BIT_ONLY:
        try:
            channel.write(b"\x18" * 8 + b"\x08" * 8)    # a remote sz/rz waiting for us gives up at once
        except Exception:
            pass
    if direction == "send":
        return Results([Result(os.path.basename(p), p, 0, False, why) for p in paths])
    return Results([Result("", "", 0, False, why)])


def _alias(protocol, options):
    """xmodem-relaxed (Qmodem's "Xmodem Relaxed": XMODEM with longer timeouts, for slow or busy hosts):
    XMODEM-CRC with every timer three times as long (the factor is ours, not Qmodem's own values). -> (protocol, options, the label for the progress events)."""
    if protocol == "xmodem-relaxed":
        o = dict(options)
        for key, default in (("timeout", 10.0), ("char_timeout", 1.0), ("start_timeout", 60.0),
                             ("start_interval", 3.0)):
            o[key] = float(o.get(key, default)) * 3
        return "xmodem-crc", o, protocol
    return protocol, options, protocol


def send(channel, paths, protocol, progress=None, options=None, first_bytes=b""):
    """Send files; returns one Result per path. first_bytes: what the terminal already read from the
    line (for example the remote's ZRINIT that Detector reported)."""
    options = dict(options or {})
    protocol, options, label = _alias(protocol.lower(), options)
    mod = _module(protocol)
    paths = [str(p) for p in paths]
    why = line_check(protocol, options)
    if why:
        return _refuse(channel, protocol, "send", progress, options, why, paths)
    port = Port(channel, first_bytes, get_cancel_check(options))
    if seven_bit(options):
        port.set_strip()
    prog = Progress(progress, label, "send", options.get("progress_interval", 0.1), options.get("line"))
    with _FlowSuspended(channel, protocol, prog):
        return Results(mod.send(port, paths, protocol, prog, options), port.take(port.available()))


def receive(channel, dest_dir, protocol, progress=None, options=None, first_bytes=b""):
    """Receive files into dest_dir; returns one Result per file. first_bytes: bytes the terminal already
    read that belong to the transfer (Detector's data[consumed:])."""
    options = dict(options or {})
    protocol, options, label = _alias(protocol.lower(), options)
    mod = _module(protocol)
    why = line_check(protocol, options)
    if why:
        return _refuse(channel, protocol, "receive", progress, options, why)
    port = Port(channel, first_bytes, get_cancel_check(options))
    if seven_bit(options) and not protocol.startswith("ascii"):
        port.set_strip()
    prog = Progress(progress, label, "receive", options.get("progress_interval", 0.1), options.get("line"))
    with _FlowSuspended(channel, protocol, prog):
        return Results(mod.receive(port, str(dest_dir), protocol, prog, options), port.take(port.available()))


def _kermit_port(channel, options, first_bytes=b""):
    port = Port(channel, first_bytes, get_cancel_check(options))
    if seven_bit(options):
        port.set_strip()
    return port


def kermit_get(channel, specs, dest_dir, progress=None, options=None, first_bytes=b""):
    """We as the client of a remote Kermit server: GET each file specification (the server's wildcards)
    into dest_dir. -> Results (a spec the server refused: a failed Result named after it)."""
    from . import kermit
    options = dict(options or {})
    if isinstance(specs, str):
        specs = [specs]
    port = _kermit_port(channel, options, first_bytes)
    prog = Progress(progress, "kermit", "receive", options.get("progress_interval", 0.1), options.get("line"))
    return Results(kermit.get(port, list(specs), str(dest_dir), prog, options), port.take(port.available()))


def kermit_remote(channel, command, args="", progress=None, options=None, dest_dir="."):
    """FINISH, BYE or a REMOTE command to a remote Kermit server (kermit.REMOTE_COMMANDS: finish, bye,
    dir, cd, pwd, space, delete, type, help, who, host). -> kermit.Reply (ok, text, error, results)."""
    from . import kermit
    options = dict(options or {})
    port = _kermit_port(channel, options)
    prog = Progress(progress, "kermit", "receive", options.get("progress_interval", 0.1), options.get("line"))
    return kermit.remote(port, command, args, prog, options, str(dest_dir))


def kermit_serve(channel, directory, progress=None, options=None, notify=None, first_bytes=b""):
    """Our side as a Kermit server on `directory` until the client's FINISH or BYE (see kermit.Server):
    -> (how: "finish" / "bye" / "closed" / "cancelled", Results of every transaction)."""
    from . import kermit
    options = dict(options or {})
    port = _kermit_port(channel, options, first_bytes)
    how, res = kermit.serve(port, str(directory), progress, options, notify)
    return how, Results(res, port.take(port.available()))


class Results(list):
    """The list of Result, plus .leftover: bytes read from the line after the end of the session (the
    remote shell's output after "sz", for example). The terminal shows them; b"" when there are none."""

    def __init__(self, results, leftover=b""):
        super().__init__(results)
        self.leftover = bytes(leftover)
