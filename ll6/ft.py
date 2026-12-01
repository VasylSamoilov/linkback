# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""File transfer with a LapLink for Windows peer (service type 2; docs/protocols/laplink-windows.md §6).

    ft = FileTransfer(peer.connect_service(SVC_FT))
    ft.volumes(); ft.listdir("C:\\DOS"); ft.get("C:\\AUTOEXEC.BAT", "autoexec.bat"); ft.put("x.txt", "C:\\TEMP")

Tested against a LapLink for Windows 6.0b host on Windows 95 in an emulator, over ll6/cable.py: volumes,
listdir, mkdir, rename, delete (a file, a directory with its contents), get (539 B and 77190 B,
byte-identical with the host's files), put, get of single files and of several (*.*),
compressed and plain, byte-identical, and a second connection afterwards.

This side speaks the 6.0 format (packet version 0100h): 8.3 names in the host's codepage, DOS dates in local
time. Compressed copies (compress=True) use framing A, one LZS stream per block (ll6/wincomp.py): the
version 0100h keeps a 6.0b host from using its framing B; GET sets compressAvailable and the buffer size
27E8h in record 1 (the source compresses only then); PUT sets copy option 40h in its records (the target
makes its decompressor only then: a compressed block without it would crash the host), and a block that
does not shrink goes stored, with the rest of that file, as the host does.

Copy flow (6.0 format; header TYPE 1, first item a copy record whose TYPE word says what it is):
  GET (op 0Bh CopyRemote, the peer is the source):
    NEW  [rec 1][filter][u16 last=1][TdmPath dir][TdmName name]...
    per file:  peer: CONTINUE [rec 2] (file header)  ->  we: CONTINUE [rec 2, status 2] (go on)
               peer: CONTINUE [rec 4][block] ... until the block with eof=1  ->  we: CONTINUE [rec 5]
    peer: DONE
  PUT (op 0Ch CopySlave, the peer is the target):
    NEW [rec 1]  ->  peer: 0Bh [rec 1]
    per file:  we: CONTINUE [rec 2] (file, full target path)  ->  peer: 0Bh [rec 2, status 2]
               we: CONTINUE [rec 4][block] ... last block eof=1  ->  peer: 0Bh [rec 5]
    we: DONE
"""
import fnmatch
import logging
import os
import struct
import time

from llra.files import local_name_check
from . import ftpacket as fp
from . import wincomp
from .ftpacket import Packet

log = logging.getLogger("ll6.ft")

# copy record TYPEs
REC_REQUEST, REC_WRITEPREP, REC_NODATA, REC_BLOCK, REC_CLOSED = 1, 2, 3, 4, 5
# copy status codes
ST_NONE, ST_ERROR, ST_NEWFILE, ST_FILEDONE, ST_PROGRESS, ST_EXCEPTION = 0, 1, 2, 3, 4, 5
CMD_SLAVE = 0x0B                    # the target's replies in a CopySlave operation (commandSlave)
OPT_COMPRESSION, OPT_FORCE = 0x40, 0x100
BLOCK_MAX = 0x27A4                  # data bytes of a block after the record item
BUFSIZE = 0x27E8


class FtError(Exception):
    pass


class CopyRecord:
    """TdmCopyPacket on the wire: 14h head, 24h status, and for TYPE 1..3 a 5Ah block and two TdmPaths."""

    def __init__(self, type_=REC_REQUEST):
        self.type = type_
        self.ndirs = 0
        self.isdir = 0
        self.options = 0
        self.src_free = self.dst_free = 0xFFFFFFFF
        self.w12 = 0
        self.status = bytearray(0x24)
        self.bufsize = BUFSIZE
        self.file = fp.FileEntry("", 0, 0, 0)
        self.p_client = self.p_slave = 0
        self.driver = 0
        self.dirattrs = bytes(0x30)
        self.src = (0, "")
        self.dst = (0, "")
        self.rest = b""

    # status fields
    def _sw(self, off, v=None, fmt="<H"):
        if v is None:
            return struct.unpack_from(fmt, self.status, off)[0]
        struct.pack_into(fmt, self.status, off, v)

    code = property(lambda s: s._sw(0), lambda s, v: s._sw(0, v))
    exception = property(lambda s: s._sw(2), lambda s, v: s._sw(2, v))
    file_size = property(lambda s: s._sw(8, None, "<I"), lambda s, v: s._sw(8, v, "<I"))
    compress_available = property(lambda s: s._sw(0x1C), lambda s, v: s._sw(0x1C, v))
    compress_on = property(lambda s: s._sw(0x1E), lambda s, v: s._sw(0x1E, v))

    def encode(self, codepage="cp437"):
        b = struct.pack("<HHHIIIH", self.type, self.ndirs, self.isdir, self.options, self.src_free,
                        self.dst_free, self.w12) + bytes(self.status)
        if self.type in (1, 2, 3):
            name = self.file.name.encode(codepage)[:15]
            img = struct.pack("<HII", self.file.attr, self.file.dostime, self.file.size) + bytes(4) + \
                name + bytes(16 - len(name))
            b += struct.pack("<H", self.bufsize) + img + struct.pack("<IIH", self.p_client, self.p_slave,
                                                                      self.driver) + self.dirattrs
            b += fp.path_obj(*self.src, codepage=codepage) + fp.path_obj(*self.dst, codepage=codepage)
        return b

    @classmethod
    def decode(cls, b, codepage="cp437"):
        r = cls()
        (r.type, r.ndirs, r.isdir, r.options, r.src_free, r.dst_free, r.w12) = struct.unpack_from("<HHHIIIH", b)
        r.status = bytearray(b[0x14:0x38])
        if r.type in (1, 2, 3) and len(b) >= 0x92:
            r.bufsize = struct.unpack_from("<H", b, 0x38)[0]
            attr, t, size = struct.unpack_from("<HII", b, 0x3A)
            name = fp.cstr(b[0x48:0x58]).decode(codepage, "replace")
            r.file = fp.FileEntry(name, size, attr, t)
            r.p_client, r.p_slave, r.driver = struct.unpack_from("<IIH", b, 0x58)
            r.dirattrs = bytes(b[0x62:0x92])
            i = 0x92
            e = b.index(b"\0", i + 2)
            r.src = fp.parse_path(b[i:e + 1], codepage)
            i = e + 1
            e = b.index(b"\0", i + 2)
            r.dst = fp.parse_path(b[i:e + 1], codepage)
            r.rest = bytes(b[e + 1:])
        return r

    def copy(self, type_):
        r = CopyRecord.decode(self.encode())
        r.type = type_
        return r

    def __repr__(self):
        s = "<rec %d status %d exc %d size %d opts %X" % (self.type, self.code, self.exception, self.file_size,
                                                          self.options)
        if self.type in (1, 2, 3):
            s += " file %s %d attr %X src %s:%s dst %s:%s" % (self.file.name, self.file.size, self.file.attr,
                                                               self.src[0], self.src[1], self.dst[0], self.dst[1])
        return s + ">"


def block_item(data, eof, compressed=False):
    """The file block item: [u16 compressed][u16 length][u16 eof] + data (compressed: framing A block data
    from wincomp.compress_block)."""
    return struct.pack("<HHH", 1 if compressed else 0, len(data), 1 if eof else 0) + data


def parse_block(b):
    """-> (data, eof, compressed). Compressed blocks (flag 1) carry [u16 1][u16 original][u16 RLE length] +
    LZS (framing A)."""
    comp, n, eof = struct.unpack_from("<HHH", b)
    data = bytes(b[6:6 + n])
    if comp:
        data = wincomp.decompress_block(data)
    return data, bool(eof), bool(comp)


def dos_match(pattern, name):
    """DOS wildcards, case-insensitive: "*.*" and "*" match every name, "*.TXT" the .TXT files."""
    pattern, name = pattern.upper(), name.upper()
    if pattern in ("*", "*.*"):
        return True
    if "." not in name:
        name += "."
    if "." not in pattern:
        pattern += "."
    return fnmatch.fnmatchcase(name, pattern)


class FileTransfer:
    def __init__(self, conn, codepage="cp437", timeout=30, compress=True):
        self.c = conn
        self.cp = codepage
        self.timeout = timeout
        self.compress = compress
        self.log = []               # (direction, Packet) for diagnostics
        # file blocks of the copies: compressed / stored, and their data bytes on the wire and decoded
        self.stats = {"blocks_compressed": 0, "blocks_stored": 0, "wire_bytes": 0, "file_bytes": 0}

    def _count(self, item, nfile):
        comp, n = struct.unpack_from("<HH", item)
        self.stats["blocks_compressed" if comp else "blocks_stored"] += 1
        self.stats["wire_bytes"] += n
        self.stats["file_bytes"] += nfile

    # ---- packets
    def send(self, p):
        self.log.append((">", p))
        log.debug("> %r", p)
        self.c.write(p.encode())

    def recv(self, timeout=None):
        d = self.c.read(self.timeout if timeout is None else timeout)
        if d is None:
            raise FtError("no answer from the peer (connection %s)" % self.c.state)
        p = Packet.decode(d)
        self.log.append(("<", p))
        log.debug("< %r", p)
        return p

    def path(self, p):
        """TdmPath as the 6.0b client sends it: drive word 0 and the full path, drive letter included."""
        return fp.path_obj(0, fp.norm_path(p), self.cp)

    def _error(self, p):
        paths = [fp.parse_path(i, self.cp) for i in p.items if len(i) >= 3]
        self.done()                                 # give up
        return FtError("%s failed: error %04X/%04X %s" % (
            fp.OP_NAMES.get(self.op, self.op), p.error, p.ext, " ".join("%s%s" % x for x in paths)))

    def done(self):
        """End of an operation: the client answers the server's DONE (or an error) with a bare DONE (TdmClientRep
        endOperation; the 6.0b client's has OP 1)."""
        self.send(Packet(fp.DONE, 1))

    def simple(self, op, items):
        """NEW request; collect reply packets until DONE; a CONTINUE from the server means more packets follow
        without an answer (ListDir). Returns the packets."""
        self.op = op
        self.send(Packet(fp.NEW, op, 0, items))
        out = []
        while True:
            p = self.recv()
            if p.cmd == fp.OPERROR:
                raise self._error(p)
            out.append(p)
            if p.cmd == fp.DONE:
                self.done()
                return out
            if p.cmd != fp.CONTINUE:
                raise FtError("unexpected %r" % p)

    # ---- operations
    def volumes(self, mask=0):
        """[u32 mask of existing drives] then one TdmVolumeInfo per item (mask 0 = all drives)."""
        out = []
        for p in self.simple(fp.OP_VOLUMES, [struct.pack("<I", mask)]):
            for it in p.items:
                if len(it) == 0x20:
                    out.append(fp.Volume(it, self.cp))
        return out

    def listdir(self, path, request_id=0x0105CDFF):
        """One directory. Request as the 6.0b client sends it: [u32 id][TdmPath][5 words: recurse 0, 0,
        mark expandable 1, path walk 0, echo id 1][TdmFileFilter: attr 0, no dates, 1, pattern ""].
        Reply: [id][TdmVolumeInfo][u16][one TdmFile record per item]... The server lists everything
        (*.*, attr 37h) whatever the filter says."""
        opts = struct.pack("<5H", 0, 0, 1, 0, 1)
        filt = struct.pack("<HIIH", 0, 0, 0, 1) + b"\0"
        items = [struct.pack("<I", request_id), self.path(path), opts, filt]
        out = []
        self.volume = None
        self.volumes_seen = []
        for k, pk in enumerate(self.simple(fp.OP_LISTDIR, items)):
            its = list(pk.items)
            if k == 0:
                # first packet: [id][TdmVolumeInfo of the listed drive][u16 n][n more TdmVolumeInfo]
                if its and len(its[0]) == 4:
                    its.pop(0)
                if its and len(its[0]) == 0x20:
                    self.volume = fp.Volume(its.pop(0), self.cp)
                if its and len(its[0]) == 2:
                    n = struct.unpack("<H", its.pop(0))[0]
                    self.volumes_seen = [fp.Volume(v, self.cp) for v in its[:n]]
                    del its[:n]
            for it in its:
                out += fp.FileEntry.decode_many(it, self.cp)
        return out

    def mkdir(self, path):
        self.simple(fp.OP_MKDIR, [self.path(path)])

    def rename(self, old, new):
        """new: a full path, or a name in old's directory."""
        old = fp.norm_path(old)
        if "\\" not in new and ":" not in new:
            new = old.rsplit("\\", 1)[0] + "\\" + new
        self.simple(fp.OP_RENAME, [self.path(old), self.path(new)])

    def delete(self, path, options=0):
        """Delete a file or (recursively, no flag needed) a directory. Items: [u16 TdmDeleteOptions]
        [TdmFileFilter][u16 last = 1][TdmPath base dir][TdmName]. Reply: DONE [u16 files, u16 dirs, u16, u16,
        u32 free bytes]."""
        p = fp.norm_path(path)
        base, name = p.rsplit("\\", 1)
        if len(base) == 2:
            base += "\\"
        filt = struct.pack("<HIIH", 0, 0, 0, 1) + b"\0"
        r = self.simple(fp.OP_DELETE, [struct.pack("<H", options), filt, struct.pack("<H", 1), self.path(base),
                                       name.encode(self.cp) + b"\0"])
        for pk in r:
            for it in pk.items:
                if len(it) == 12:
                    return struct.unpack("<HHHHI", it)
        return None

    def get(self, remote, local=None, progress=None):
        """Copy remote file(s) to the local directory or file name. Wildcards in the name are matched here
        against a listing (DOS rules: "*.*" is every file), as the host takes the iterator's names
        literally; the matching files go in one copy request. Returns [(name, bytes)]."""
        p = fp.norm_path(remote)
        base, name = p.rsplit("\\", 1)
        if len(base) == 2:
            base += "\\"
        names = [name]
        if "*" in name or "?" in name:
            names = [e.name for e in self.listdir(base) if not e.is_dir and dos_match(name, e.name)]
            if not names:
                return []
        got = []
        while names:
            part, size = [], 0
            while names and size < 0x2000:
                size += len(names[0]) + 3
                part.append(names.pop(0))
            got += self._get(base, part, local, progress, len(got))
        return got

    def _get(self, base, names, local, progress, index):
        self.op = fp.OP_COPYREMOTE
        rec = CopyRecord(REC_REQUEST)
        rec.dst = (0, base)
        if self.compress:
            # the source compresses when compressAvailable and the buffer size (27E8h) are set
            # (ServerOpCopyRemote::initCopy, 6.0b 16:1497); 40h as a 6.0 guest sets it
            rec.options |= OPT_COMPRESSION
            rec.compress_available = 1
        filt = struct.pack("<HIIH", 0, 0, 0, 1) + b"\0"
        self.send(Packet(fp.NEW, fp.OP_COPYREMOTE, 1, [rec.encode(self.cp), filt, struct.pack("<H", 1),
                                                       self.path(base)] +
                         [n.encode(self.cp) + b"\0" for n in names]))
        got, cur, buf = [], None, bytearray()
        while True:
            pk = self.recv()
            if pk.cmd == fp.OPERROR:
                raise self._error(pk)
            if pk.cmd == fp.DONE:
                self.done()
                return got
            if not pk.items:
                raise FtError("unexpected %r" % pk)
            r = CopyRecord.decode(pk.items[0], self.cp)
            if r.type == REC_WRITEPREP:
                cur, buf = r, bytearray()
                ans = r.copy(REC_WRITEPREP)
                ans.code = ST_NEWFILE
                self.send(Packet(fp.CONTINUE, fp.OP_COPYREMOTE, 1, [ans.encode(self.cp)]))
            elif r.type == REC_BLOCK:
                data, eof, _ = parse_block(pk.items[1])
                self._count(pk.items[1], len(data))
                buf += data
                if progress:
                    progress(cur.file.name, len(buf), cur.file.size)
                if eof:
                    self._store(cur, bytes(buf), local, len(got))
                    got.append((cur.file.name, bytes(buf)))
                    self.send(Packet(fp.CONTINUE, fp.OP_COPYREMOTE, 1, [CopyRecord(REC_CLOSED).encode(self.cp)]))
            elif r.type == REC_NODATA:
                self._store(cur, b"", local, len(got))
                got.append((cur.file.name, b""))
                self.send(Packet(fp.CONTINUE, fp.OP_COPYREMOTE, 1, [CopyRecord(REC_CLOSED).encode(self.cp)]))
            else:
                log.warning("copy record %r ignored", r)

    def _store(self, rec, data, local, index):
        if local is None:
            return
        if os.path.isdir(local):
            try:
                path = os.path.join(local, local_name_check(rec.file.name))
            except ValueError as e:
                raise FtError(str(e)) from None
        else:
            path = local
        with open(path, "wb") as f:
            f.write(data)
        if rec.file.dostime:
            t = time.mktime(fp.from_dos_datetime(rec.file.dostime) + (0, 0, -1))
            os.utime(path, (t, t))

    def put(self, local, remote_dir, name=None, data=None, mtime=None, force=False, progress=None):
        """Copy a local file (or `data`) into remote_dir as the 8.3 `name`."""
        if data is None:
            with open(local, "rb") as f:
                data = f.read()
            mtime = os.path.getmtime(local) if mtime is None else mtime
        name = (name or os.path.basename(local)).upper()
        d = fp.norm_path(remote_dir)
        self.op = fp.OP_COPYSLAVE
        rec = CopyRecord(REC_REQUEST)
        # 40h: the target makes its decompressor only with it (a compressed block without it crashes it)
        rec.options = (OPT_FORCE if force else 0) | (OPT_COMPRESSION if self.compress else 0)
        rec.compress_available = 1 if self.compress else 0
        self.send(Packet(fp.NEW, fp.OP_COPYSLAVE, 1, [rec.encode(self.cp)]))
        r = self._slave_reply(REC_REQUEST)
        log.info("target's record 1: %r compressAvailable %d", r, r.compress_available)
        compress = self.compress
        prep = CopyRecord(REC_WRITEPREP)
        prep.options = rec.options
        dt = fp.dos_datetime(time.localtime(mtime if mtime is not None else time.time()))
        prep.file = fp.FileEntry(name, len(data), fp.ATTR_ARCHIVE, dt)
        prep.code = ST_NEWFILE
        prep.compress_available = rec.compress_available
        prep.file_size = len(data)
        prep.dst = (1, d.rstrip("\\") + "\\" + name)
        prep.src = (1, d.rstrip("\\") + "\\" + name)
        self.send(Packet(fp.CONTINUE, fp.OP_COPYSLAVE, 1, [prep.encode(self.cp)]))
        r = self._slave_reply(REC_WRITEPREP)
        if r.code != ST_NEWFILE:
            self.done()
            raise FtError("the peer declined %s: status %d exception %d" % (name, r.code, r.exception))
        off = 0
        while True:
            chunk = data[off:off + BLOCK_MAX]
            off += len(chunk)
            eof = off >= len(data)
            b = CopyRecord(REC_BLOCK)
            b.options = rec.options
            b.code = ST_FILEDONE if eof else ST_PROGRESS
            z = wincomp.compress_block(chunk) if compress and chunk else None
            if compress and chunk and z is None:
                compress = False            # as the host: stored from the first block that does not shrink
            b.compress_available = rec.compress_available
            b.compress_on = 1 if z is not None else 0
            item = block_item(z, eof, True) if z is not None else block_item(chunk, eof)
            self._count(item, len(chunk))
            self.send(Packet(fp.CONTINUE, fp.OP_COPYSLAVE, 1, [b.encode(self.cp), item]))
            if progress:
                progress(name, off, len(data))
            if eof:
                break
        r = self._slave_reply(REC_CLOSED)
        self.send(Packet(fp.DONE, fp.OP_COPYSLAVE))
        return r

    def _slave_reply(self, want):
        while True:
            pk = self.recv()
            if pk.cmd == fp.OPERROR:
                raise self._error(pk)
            if pk.cmd == fp.DONE:
                raise FtError("the peer ended the copy: %r" % pk)
            if pk.items:
                r = CopyRecord.decode(pk.items[0], self.cp)
                if r.type == want:
                    return r
                log.info("copy record %r while waiting for %d", r, want)
