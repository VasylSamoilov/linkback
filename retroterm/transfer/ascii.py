# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""ASCII upload with pacing, and a plain capture as its receive side.

Upload options:
    eol          line ending sent: "cr" (default, what a terminal's Enter key sends), "lf", "crlf",
                 "keep" (the file's bytes as they are)
    char_delay   seconds after each character (default 0)
    line_delay   seconds after each line (default 0)
    wait_char    a byte (or str) to wait for after each line, e.g. the remote prompt, at most
                 wait_timeout seconds (default 5); the echo is not otherwise read
    echo_wait    after each character wait for its echo, at most echo_timeout seconds (default 1)
                 (Windows Terminal's "Character at a Time: wait for character echo")
    strip_eof    drop a trailing ^Z (default True)
    text         "text": the file is UTF-8 and is sent in the remote's codepage (text_codepage /
                 codepage; characters it lacks get close substitutes); default bytes as they are
Capture (receive) options: filename (default "capture.txt"), idle_timeout seconds without data that
end it (default 10); a cancel ends it too, and the capture is kept (ok=True). text "text": stored as
UTF-8 with LF lines.
"""
import os
import time

from .common import Cancelled, Result, dest_path, finish_file, open_dest, should_convert, text_codecs, text_mode


def _sleep(port, seconds):
    end = time.monotonic() + seconds
    while True:
        port.check_cancel()
        left = end - time.monotonic()
        if left <= 0:
            return
        time.sleep(min(left, 0.1))


def _lines(data, keep):
    """Split into (text, had_newline) lines; CR LF, LF and a lone CR end a line."""
    if keep:
        return [(data, False)]
    out = []
    i = 0
    n = len(data)
    while i < n:
        j = i
        while j < n and data[j] not in (0x0a, 0x0d):
            j += 1
        if j >= n:
            out.append((data[i:], False))
            break
        k = j + 1
        if data[j] == 0x0d and k < n and data[k] == 0x0a:
            k += 1
        out.append((data[i:j], True))
        i = k
    return out


RAW_CHUNK = 1024


def send_raw(port, paths, prog):
    """Raw ASCII, after PROCOMM PLUS for Windows' "RAW ASCII" next to "ASCII" in its protocol list
    : the file goes out as it is, with no line-ending translation and no pacing. That RAW ASCII
    skips Procomm's ASCII settings (CR/LF translation, character and line pacing) is how its name
    reads, not verified (an assumption). Here also no codepage
    conversion and the trailing ^Z is kept: every byte of the file is sent once, in 1 KB writes."""
    results = []
    for path in paths:
        name = os.path.basename(path)
        with open(path, "rb") as f:
            data = f.read()
        res = Result(name, path, 0, False, size=len(data))
        results.append(res)
        prog.set_negotiated(eol="as in the file (raw)", char_delay=0, line_delay=0, wait_char=None,
                            detection="none (raw bytes)", recovery="none")
        prog.new_file(name, len(data))
        try:
            for i in range(0, len(data), RAW_CHUNK):
                port.check_cancel()
                port.write(data[i:i + RAW_CHUNK])
                res.bytes = min(len(data), i + RAW_CHUNK)
                prog.advance(res.bytes)
            res.ok = True
            prog.file_done()
        except Cancelled as e:
            res.error = str(e)
            for p in paths[len(results):]:
                results.append(Result(os.path.basename(p), p, 0, False, "not sent"))
            break
    return results


def send(port, paths, protocol, prog, options):
    if protocol == "ascii-raw":
        return send_raw(port, paths, prog)
    o = options
    eol = {"cr": b"\r", "lf": b"\n", "crlf": b"\r\n", "keep": b""}[o.get("eol", "cr")]
    keep = o.get("eol", "cr") == "keep"
    cdelay = float(o.get("char_delay", 0))
    ldelay = float(o.get("line_delay", 0))
    wait = o.get("wait_char")
    if isinstance(wait, str):
        wait = wait.encode("latin-1")
    if isinstance(wait, int):
        wait = bytes([wait])
    wtimeout = float(o.get("wait_timeout", 5))
    echo_wait = bool(o.get("echo_wait", False))
    etimeout = float(o.get("echo_timeout", 1.0))
    results = []
    for path in paths:
        name = os.path.basename(path)
        with open(path, "rb") as f:
            data = f.read()
        text = text_mode(o) == "text"
        if text:
            # UTF-8 in the remote's codepage (lossy: close substitutes), the lines as `eol` says
            data = text_codecs(o)[1](data.decode("utf-8", "replace"))
        if o.get("strip_eof", True) and data.endswith(b"\x1a"):
            data = data[:-1]
        res = Result(name, path, 0, False, size=len(data), text=text)
        prog.set_negotiated(eol=o.get("eol", "cr"), char_delay=cdelay, line_delay=ldelay,
                            wait_char=wait.decode("latin-1") if wait else None,
                            detection="none (plain text)", recovery="none")
        results.append(res)
        prog.new_file(name, len(data))
        sent = 0
        try:
            for text, nl in _lines(data, keep):
                line = text + (eol if nl else b"")
                if echo_wait:
                    for i in range(len(line)):
                        port.write(line[i:i + 1])
                        end = time.monotonic() + etimeout
                        echoed = False
                        while time.monotonic() < end:
                            c = port.getc(max(0.0, end - time.monotonic()))
                            if c == line[i]:
                                echoed = True
                                break
                            if c < 0:
                                break
                        if not echoed:
                            prog.error("no echo", "timeouts")
                        if cdelay > 0:
                            _sleep(port, cdelay)
                elif cdelay > 0:
                    for i in range(len(line)):
                        port.write(line[i:i + 1])
                        _sleep(port, cdelay)
                else:
                    port.write(line)
                sent += len(text) + (1 if nl else 0)
                res.bytes = min(sent, len(data))
                prog.advance(res.bytes)
                if nl and wait:
                    end = time.monotonic() + wtimeout
                    while time.monotonic() < end:
                        c = port.getc(max(0.0, end - time.monotonic()))
                        if c < 0 or bytes([c]) == wait:
                            break
                if nl and ldelay > 0:
                    _sleep(port, ldelay)
            res.bytes = len(data)
            res.ok = True
            prog.file_done()
        except Cancelled as e:
            res.error = str(e)
            for p in paths[len(results):]:
                results.append(Result(os.path.basename(p), p, 0, False, "not sent"))
            break
    return results


def receive(port, dest_dir, protocol, prog, options):
    name = options.get("filename", "capture.txt")
    path = dest_path(dest_dir, name, options.get("exists", "rename"), "capture.txt")
    if path is None:
        return [Result(name, "", 0, False, "file exists")]
    idle = float(options.get("idle_timeout", 10))
    text = should_convert(options, False)
    res = Result(os.path.basename(path), path, 0, False, text=text)
    prog.new_file(res.name)
    prog.set_negotiated(idle_timeout=idle, detection="none (plain capture)", recovery="none")
    with open_dest(path, "wb", text, options) as f:
        try:
            while True:
                if not port.buf and not port._pull(65536, idle):
                    break
                d = port.take(len(port.buf))
                f.write(d)
                res.bytes += len(d)
                prog.advance(res.bytes)
        except Cancelled:
            pass
    res.ok = True
    finish_file(res, options)
    prog.file_done()
    return [res]
