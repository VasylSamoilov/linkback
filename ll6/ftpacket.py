# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""LapLink for Windows file-transfer packets (service type 2; docs/protocols/laplink-windows.md §6).

One packet = one 27h DATA message on the file-transfer connection, little-endian:

    +00 u16 header offset (4)   +02 u16 data offset (16h)
    +04 u16 COMMAND   +06 u16 OP   +08 u16 TYPE   +0A u16 version (0100h = 6.0 format)
    +0C u16 error (OP_STATUS)   +0E u16 extended error   +10 u16 total length   +12 u32 0
    +16 items: [u16 n][n bytes] ..., closed by u16 0

Objects in the 6.0 format (what a 6.0 peer writes, and what 7.5 writes for a peer at version 0100h):
TdmPath = u16 drive (1 = A: .. 26 = Z:, 0 = none) + path NUL; TdmFile = u16 attr, u16 flags, u32 DOS time
(low word) and date (high word), u32 size, 8.3 name NUL; TdmVolumeInfo = 20h bytes.
"""
import struct

# commands
NEW, CONTINUE, CANCEL, DONE = 1, 2, 3, 4
VIEW1, VIEW2, VIEW3, COMMERROR, OPERROR, OPCONFIRM, SLAVE = 5, 6, 7, 8, 9, 0x0A, 0x0B
# 0Bh = the target's answer in a PUT ("slave"); a peer answers any other id as unrecognized
CMD_NAMES = {1: "NEW", 2: "CONTINUE", 3: "CANCEL", 4: "DONE", 5: "VIEW5", 6: "VIEW6", 7: "VIEW7",
             8: "COMMERROR", 9: "OPERROR", 0x0A: "OPCONFIRM", 0x0B: "SLAVE"}
# operations
OP_DIRUPDATE, OP_VOLUMES, OP_MKDIR, OP_LISTDIR, OP_DELETE, OP_RENAME, OP_SIZE, OP_RUN = 2, 3, 4, 5, 6, 7, 8, 9
OP_COPYLOCAL, OP_COPYREMOTE, OP_COPYSLAVE = 0x0A, 0x0B, 0x0C
OP_NAMES = {2: "DirUpdate", 3: "VolumeList", 4: "MakeDir", 5: "ListDir", 6: "Delete", 7: "Rename",
            8: "ComputeSize", 9: "Run", 0x0A: "CopyLocal", 0x0B: "CopyRemote", 0x0C: "CopySlave"}
VERSION_60 = 0x0100                 # 6.00
VERSION_60B = 0x0101                # what 6.0b sends; a 7.5 peer answers both in the 6.0 format
# this side announces 6.00's version: a 6.0b source then compresses in framing A (one LZS stream per block)
# instead of its framing B (docs/protocols/laplink-windows-compression-60b.md)
VERSION = VERSION_60
HDR_OFF, DATA_OFF = 4, 0x16
CAPACITY = 0x27E8                   # data bytes a packet holds

ATTR_RO, ATTR_HIDDEN, ATTR_SYSTEM, ATTR_DIR, ATTR_ARCHIVE = 1, 2, 4, 0x10, 0x20
ALL_DRIVES = 0xFFFFFFFF


class Packet:
    def __init__(self, cmd, op, type_=0, items=(), version=VERSION, error=1, ext=0, extra=0):
        self.cmd, self.op, self.type, self.version = cmd, op, type_, version
        self.error, self.ext, self.extra = error, ext, extra
        self.items = [bytes(i) for i in items]
        self.total = None           # as received

    def encode(self):
        data = b"".join(struct.pack("<H", len(i)) + i for i in self.items) + b"\0\0"
        total = DATA_OFF + len(data)
        return struct.pack("<HHHHHHHHHI", HDR_OFF, DATA_OFF, self.cmd, self.op, self.type, self.version,
                           self.error, self.ext, total, self.extra) + data

    @classmethod
    def decode(cls, buf):
        if len(buf) < DATA_OFF:
            raise ValueError("short file-transfer packet (%d bytes)" % len(buf))
        hoff, doff = struct.unpack_from("<HH", buf, 0)
        cmd, op, type_, ver, err, ext, total = struct.unpack_from("<HHHHHHH", buf, hoff)
        extra = struct.unpack_from("<I", buf, hoff + 14)[0]
        p = cls(cmd, op, type_, (), ver, err, ext, extra)
        p.total = total
        end = min(len(buf), total) if total >= doff else len(buf)
        i = doff
        while i + 2 <= end:
            n = struct.unpack_from("<H", buf, i)[0]
            if n == 0:
                break
            p.items.append(bytes(buf[i + 2:i + 2 + n]))
            i += 2 + n
        return p

    def __repr__(self):
        return "<%s %s type %d ver %04X err %d/%d %s>" % (
            CMD_NAMES.get(self.cmd, self.cmd), OP_NAMES.get(self.op, self.op), self.type, self.version,
            self.error, self.ext, " ".join("[%d]%s" % (len(i), i[:24].hex()) for i in self.items))


# ---- objects
def cstr(b, off=0):
    e = b.find(b"\0", off)
    return b[off:] if e < 0 else b[off:e]


def path_obj(drive, path, codepage="cp437"):
    """TdmPath: drive letter or number, path without the drive ('\\DIR\\SUB')."""
    if isinstance(drive, str):
        drive = ord(drive.upper()) - 64 if drive else 0
    return struct.pack("<H", drive) + path.encode(codepage) + b"\0"


def parse_path(b, codepage="cp437"):
    d = struct.unpack_from("<H", b)[0]
    return (chr(64 + d) if d else ""), cstr(b, 2).decode(codepage, "replace")


def norm_path(p):
    """'c:/dos/' -> 'C:\\DOS' (a drive root keeps its backslash)."""
    p = p.replace("/", "\\")
    if len(p) >= 2 and p[1] == ":":
        p = p[0].upper() + p[1:]
        if len(p) == 2:
            p += "\\"
    if len(p) > 3 and p.endswith("\\"):
        p = p[:-1]
    return p


def split_path(p):
    """'C:\\DIR\\FILE' -> ('C', '\\DIR\\FILE'); no drive -> ('', p)."""
    p = p.replace("/", "\\")
    if len(p) >= 2 and p[1] == ":":
        rest = p[2:] or "\\"
        return p[0].upper(), rest if rest.startswith("\\") else "\\" + rest
    return "", p


def dos_datetime(t):
    """time.struct_time / (y, m, d, H, M, S) -> u32 DOS time (low) + date (high)."""
    y, mo, d, h, mi, s = t[:6]
    date = ((max(y, 1980) - 1980) << 9) | (mo << 5) | d
    tm = (h << 11) | (mi << 5) | (s // 2)
    return (date << 16) | tm


def from_dos_datetime(v):
    tm, date = v & 0xFFFF, v >> 16
    return (1980 + (date >> 9), (date >> 5) & 15, date & 31, tm >> 11, (tm >> 5) & 63, (tm & 31) * 2)


class FileEntry:
    """TdmFile, 6.0 format: u16 attr, u16 flags, u32 DOS time/date, u32 size, name NUL."""
    __slots__ = ("attr", "flags", "dostime", "size", "name")

    def __init__(self, name, size=0, attr=ATTR_ARCHIVE, dostime=0, flags=0):
        self.name, self.size, self.attr, self.dostime, self.flags = name, size, attr, dostime, flags

    @property
    def is_dir(self):
        return bool(self.attr & ATTR_DIR)

    @property
    def mtime(self):
        return from_dos_datetime(self.dostime)

    def encode(self, codepage="cp437"):
        return struct.pack("<HHII", self.attr, self.flags, self.dostime, self.size) + \
            self.name.encode(codepage) + b"\0"

    @classmethod
    def decode_many(cls, b, codepage="cp437"):
        """Consecutive records -> list."""
        out, i = [], 0
        while i + 12 < len(b) + 1 and i + 12 <= len(b):
            attr, flags, t, size = struct.unpack_from("<HHII", b, i)
            e = b.find(b"\0", i + 12)
            if e < 0:
                break
            out.append(cls(b[i + 12:e].decode(codepage, "replace"), size, attr, t, flags))
            i = e + 1
        return out

    def __repr__(self):
        y, mo, d, h, mi, s = self.mtime
        return "%-12s %s %10d %04d-%02d-%02d %02d:%02d attr %02X flags %X" % (
            self.name, "<DIR>" if self.is_dir else "     ", self.size, y, mo, d, h, mi, self.attr, self.flags)


class Volume:
    """TdmVolumeInfo (20h bytes)."""

    def __init__(self, b, codepage="cp437"):
        self.raw = bytes(b)
        self.drive = struct.unpack_from("<H", b)[0]
        self.n1, self.n2, self.n3 = struct.unpack_from("<III", b, 2)
        self.attr = struct.unpack_from("<H", b, 0x0E)[0]
        self.serial = struct.unpack_from("<I", b, 0x10)[0]
        self.label = cstr(b, 0x14)[:11].decode(codepage, "replace")

    @property
    def letter(self):
        return chr(64 + self.drive) if 0 < self.drive <= 26 else "?"

    def __repr__(self):
        return "%s: attr %04X %08X %08X %08X serial %08X label %r" % (
            self.letter, self.attr, self.n1, self.n2, self.n3, self.serial, self.label)
