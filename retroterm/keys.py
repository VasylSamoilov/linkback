# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""PC keys -> the bytes an emulation sends for them. Key names: up down right left home end pgup pgdn ins
del f1..f12 bs enter tab backtab esc.

ANSI-BBS: as SyncTERM sends them. Checked against the text of SyncTERM's src/conio/cterm.adoc, section
"Sequences sent by SyncTERM" ("This is not part of CTerm, but are documented here for people who want to
maintain compatibility"), and the ansi_keys table in src/conio/cterm.c (gitlab.synchro.net main/sbbs,
master, read 2026-11-26): arrows ESC [ A B C D, Home ESC [ H, End ESC [ K, PgUp ESC [ V, PgDn ESC [ U,
Ins ESC [ @, Back Tab ESC [ Z, Delete 7Fh and Backspace 08h (DECBKM set, its default; reset: Backspace 7Fh, Delete ESC [ 3~),
F1-F12 ESC [ 11~ .. 15~, 17~ .. 21~, 23~, 24~ (Shift ;2, Alt ;3, Ctrl ;5 before the ~: not sent here).
What DOS-era terminals (Telix, Telemate, Qmodem, Procomm Plus ANSI-BBS) sent for these keys is not
in those sources (they name Telemate and Qmodem only for ANSI music); nothing here is taken from them.
VT100: arrows ESC [ A or ESC O A (DECCKM), F1-F4 = PF1-PF4 ESC O P..S; a VT100 has no editing keys, so
Home End PgUp PgDn Ins Del and F5-F12 are sent as a VT220 sends them (ESC [ 1~ 4~ 5~ 6~ 2~ 3~, 15~ ..).
Backspace is DEL (7Fh). VT52: ESC A..D, ESC P..S. TTY: the ANSI-BBS table.
"""

FKEYS = {f"f{i}": f"\x1b[{n}~" for i, n in zip(range(1, 13), (11, 12, 13, 14, 15, 17, 18, 19, 20, 21, 23, 24))}
ANSI_BBS = {"up": "\x1b[A", "down": "\x1b[B", "right": "\x1b[C", "left": "\x1b[D", "home": "\x1b[H",
            "end": "\x1b[K", "pgup": "\x1b[V", "pgdn": "\x1b[U", "ins": "\x1b[@", "del": "\x7f", "bs": "\x08",
            "tab": "\t", "backtab": "\x1b[Z", "esc": "\x1b", "enter": "\r", **FKEYS}
VT220_EDIT = {"home": "\x1b[1~", "end": "\x1b[4~", "pgup": "\x1b[5~", "pgdn": "\x1b[6~", "ins": "\x1b[2~",
              "del": "\x1b[3~"}
VT_F = {f"f{i}": f"\x1b[{n}~" for i, n in zip(range(5, 13), (15, 17, 18, 19, 20, 21, 23, 24))}


# VT220 / VT320 function keys F6-F20 (VT220 Programmer Reference Manual, "Function Keys": F6 CSI 17 ~ ..
# F20 CSI 34 ~; F15 is Help, F16 Do; F1-F5 are local keys on a VT220 and send nothing): the PC's F6-F12
# send F6-F12, f13..f20 (Shift+F3..F10 in the views, an assumption of ours: what MS-DOS Kermit maps
# there is not checked) F13-F20. PC F1-F4 stay PF1-PF4 as on the VT100.
VT220_F = {f"f{i}": f"\x1b[{n}~" for i, n in zip(range(6, 21), (17, 18, 19, 20, 21, 23, 24, 25, 26, 28, 29, 31,
                                                                32, 33, 34))}


# DoorWay mode (Qmodem's "DoorWay" keyboard mode, also Telix's; named after Marshall Dudley's DOORWAY
# door, which reads them so on the BBS side): a key whose BIOS code has no ASCII character is sent as
# NUL and its BIOS scan code (the second byte INT 16h returns; IBM PC/AT BIOS key codes as the IBM
# Technical Reference lists them): F1-F10 3Bh-44h, F11 85h, F12 86h, Shift+F1..F10 54h-5Dh, Ctrl+F1..F10
# 5Eh-67h, Alt+F1..F10 68h-71h, Home 47h, Up 48h, PgUp 49h, Left 4Bh, Right 4Dh, End 4Fh, Down 50h, PgDn
# 51h, Ins 52h, Del 53h, Shift+Tab 0Fh, Alt+letters their key's scan code (Alt+Q 10h .. Alt+M 32h),
# Alt+1..Alt+0 78h-81h, Alt+- 82h, Alt+= 83h. Keys with an ASCII code (Enter, Esc, Tab, Backspace,
# letters) stay as they are. Which keys Qmodem itself sends so is not checked (an assumption: all of
# these).
_ALT_ROWS = ((0x10, "qwertyuiop"), (0x1E, "asdfghjkl"), (0x2C, "zxcvbnm"))
DOORWAY = {"up": 0x48, "down": 0x50, "left": 0x4B, "right": 0x4D, "home": 0x47, "end": 0x4F, "pgup": 0x49,
           "pgdn": 0x51, "ins": 0x52, "del": 0x53, "backtab": 0x0F, "f11": 0x85, "f12": 0x86,
           **{f"f{i}": 0x3A + i for i in range(1, 11)}, **{f"shift-f{i}": 0x53 + i for i in range(1, 11)},
           **{f"ctrl-f{i}": 0x5D + i for i in range(1, 11)}, **{f"alt-f{i}": 0x67 + i for i in range(1, 11)},
           **{f"alt-{c}": base + k for base, row in _ALT_ROWS for k, c in enumerate(row)},
           **{f"alt-{d}": 0x78 + k for k, d in enumerate("1234567890")}, "alt--": 0x82, "alt-=": 0x83}


def doorway_key(name):
    """NUL + scan code for a key in DoorWay mode, or None (the key sends its usual bytes)."""
    code = DOORWAY.get(name)
    return None if code is None else bytes([0, code])


def key_bytes(name, emu, backspace=None, enter_crlf=False):
    """The bytes for a key in the emulation's current modes, or b"" if it sends nothing."""
    kind = getattr(emu, "name", "ansi")
    seq = None
    keymap = getattr(emu, "keymap", None)
    if keymap is not None:
        # a terminal with its own key table (H19, TVI, Wyse, ADM, videotex): a key it lacks sends nothing
        seq = keymap(name)
        if name == "bs" and backspace:
            seq = "\x08" if backspace == "bs" else "\x7f"
        if name == "enter" and enter_crlf:
            seq = "\r\n"
        return (seq or "").encode("latin-1")
    if getattr(emu, "vt_level", 0) >= 2 and not emu.vt52 and name in VT220_F:
        seq = VT220_F[name]
    elif getattr(emu, "vt_level", 0) >= 1 or kind == "vt100":
        if emu.vt52:
            seq = {"up": "\x1bA", "down": "\x1bB", "right": "\x1bC", "left": "\x1bD",
                   "f1": "\x1bP", "f2": "\x1bQ", "f3": "\x1bR", "f4": "\x1bS"}.get(name)
        elif name in ("up", "down", "right", "left"):
            seq = ("\x1bO" if emu.decckm else "\x1b[") + "ABCD"[("up", "down", "right", "left").index(name)]
        elif name in ("f1", "f2", "f3", "f4"):
            seq = "\x1bO" + "PQRS"[int(name[1]) - 1]
        if seq is None:
            seq = {**VT220_EDIT, **VT_F, "bs": "\x7f", "tab": "\t", "backtab": "\x1b[Z", "esc": "\x1b",
                   "enter": "\r"}.get(name)
    else:
        seq = ANSI_BBS.get(name)
    if name == "bs" and backspace:
        seq = "\x08" if backspace == "bs" else "\x7f"
    if name == "enter" and (enter_crlf or getattr(emu, "lnm", False)):
        seq = "\r\n"
    return (seq or "").encode("latin-1")
