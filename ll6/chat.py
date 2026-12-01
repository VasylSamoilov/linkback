# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""LapLink for Windows chat (service type 1; docs/protocols/laplink-windows.md §7).

One message (a line typed and sent with Enter) = 02h (offset of the text) + kind + text in the Windows ANSI
codepage. Kinds: D = whole message, A/B/C = first/middle/last part of a long one. Both 6.0 and 7.5 receivers
mishandle B and C parts, so this side sends only D messages of at most 0BFCh text bytes (longer text is
split into several D messages).

LapLink for Windows 6.0b (observed on Windows 95) puts the sender's name line in front of every message and
ends it with CR LF:  02 'D' "---------- WIN95 ----------\\r\\n" "Second line\\r\\n"  ("---------- " and
" ----------" around the computer name). Its chat window shows a message in that form as it shows its own lines; a
message without the name line lost its first character there ("ABC" showed as "BC"). So toward a 6.0 peer
this side sends the same form (encode(..., name=...)), and the receiver takes the name line off.
"""
WHOLE, FIRST, MIDDLE, LAST = b"D", b"A", b"B", b"C"
MAX_TEXT = 0x0BFC
RULE = "-" * 10


def encode(text, codepage="cp1252", name=None):
    """Text -> list of chat messages (D only). name: our machine name for the 6.0 name line (None: text
    only, as 7.5 sends it)."""
    head = tail = b""
    if name is not None:            # every part gets the name line (a bare part would lose a character)
        head = ("%s %s %s\r\n" % (RULE, name, RULE)).encode(codepage, "replace")
        tail = b"\r\n"
    b = text.encode(codepage, "replace")
    n = MAX_TEXT - len(head) - len(tail)
    parts = [b[i:i + n] for i in range(0, len(b), n)] or [b""]
    return [b"\x02" + WHOLE + head + p + tail for p in parts]


def split_name(text):
    """'---------- NAME ----------\\r\\ntext\\r\\n' -> (NAME, 'text'); other text -> (None, text)."""
    if text.startswith(RULE + " "):
        head, sep, rest = text.partition("\r\n")
        if sep and head.endswith(" " + RULE):
            name = head[len(RULE) + 1:-len(RULE) - 1]
            return name, rest[:-2] if rest.endswith("\r\n") else rest
    return None, text


class Receiver:
    """Reassembles received messages: feed(msg) -> completed text (name line taken off) or None; the
    sender's name from the last name line is in .name."""

    def __init__(self, codepage="cp1252"):
        self.codepage = codepage
        self.parts = []
        self.name = None

    def _done(self, b):
        name, text = split_name(b.decode(self.codepage, "replace"))
        if name is not None:
            self.name = name
        return text

    def feed(self, msg):
        if len(msg) < 2:
            return None
        off, kind = msg[0], msg[1:2]
        text = msg[off:] if off >= 2 else msg[2:]
        text = text.split(b"\0")[0]
        if kind == WHOLE:
            self.parts = []
            return self._done(text)
        if kind == FIRST:
            self.parts = [text]
            return None
        self.parts.append(text)
        if kind == LAST:
            t, self.parts = b"".join(self.parts), []
            return self._done(t)
        return None
