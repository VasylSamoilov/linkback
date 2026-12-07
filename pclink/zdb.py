# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""The Zaurus ZR-5000/5800 database files as FILE RECEIVE gives them (docs/protocols/zaurus-pclink.md, section
11): the .BOX header, its field table, its records with their values by field code, the dates, the PC-FILES
records of MAILFILE.BOX, the FILER folder rows and the .FDX names, and the IDX stream that ZRDA SEND takes
for one PC-FILES record. Pure functions on bytes, no I/O.

Offset 0 is the file's first byte (FF), as FILE RECEIVE gives it after its "NAME SSSSSS" header.
"""
import csv
import io

BOX_MAGIC = b"\xff\x00\x10\x03"

# per-application files and their application ids (the word at 0x13)
APPS = {"SCHEDULE.BOX": (0x01, "Schedule"), "ANN1.BOX": (0x02, "Anniversary 1"),
        "ANN2.BOX": (0x02, "Anniversary 2"), "BIRTHDAY.BOX": (0x03, "Birthday"), "TODO.BOX": (0x04, "To Do"),
        "TEL1.BOX": (0x06, "Tel 1"), "TEL2.BOX": (0x06, "Tel 2"), "TEL3.BOX": (0x06, "Tel 3"),
        "USER1.BOX": (0x07, "User 1"), "USER2.BOX": (0x07, "User 2"), "USER3.BOX": (0x07, "User 3"),
        "NOTE.BOX": (0x08, "Note"), "INK.BOX": (0x09, "Ink"), "OUTLINE.BOX": (0x0A, "Outline"),
        "FILER.BOX": (0x0B, "Filer"), "SPST.BOX": (0x0C, "SPST"), "SCRAP.BOX": (0x20, "SCRAP")}
PCFILES = "MAILFILE.BOX"

# FILER: the letter of each application in the .FDX names, and its flag column in FILER.BOX
FDX_APPS = ("SCHEDULE", "BIRTHDAY", "ANN1", "ANN2", "TODO", "TEL1", "TEL2", "TEL3", "USER1", "USER2", "USER3",
            "INK", "NOTE", "OUTLINE")
FDX_FLAGS = ("FSCH", "FBIR", "FAN1", "FAN2", "FTOD", "FTL1", "FTL2", "FTL3", "FUS1", "FUS2", "FUS3", "FINK",
             "FNOT", "FOUT")
FILER_STEM = b"FILER1"

# dates (5 bytes): the codes whose layout is known
FULL_DATES = {"TIM1", "TIM2", "ALRM", "DATE", "HIST", "TIMN", "FLTM"}
MAX_RECORDS = 6000
MAX_FIELDS = 0x20

TEXT, IMAGE, INK, DATE, FLAG, ANNUAL, PCID, BINARY, NUMBER, LINK = 1, 2, 3, 4, 6, 7, 8, 9, 0x0A, 0x0C


class ZdbError(ValueError):
    pass


def u16(b, o):
    return b[o] | b[o + 1] << 8


def u24(b, o):
    return b[o] | b[o + 1] << 8 | b[o + 2] << 16


class Field:
    __slots__ = ("code", "type", "title")

    def __init__(self, code, type_, title):
        self.code, self.type, self.title = code, type_, title     # code: str, title: bytes

    def __repr__(self):
        return "Field(%r, %02X, %r)" % (self.code, self.type, self.title)


class Record:
    __slots__ = ("id", "values", "box")

    def __init__(self, id_, values, box):
        self.id, self.values, self.box = id_, values, box

    def get(self, code, default=b""):
        i = self.box.index.get(code)
        return self.values[i] if i is not None and i < len(self.values) else default

    def __repr__(self):
        return "Record(%d, %d values)" % (self.id, len(self.values))


class Box:
    """app_id, fields [Field], records [Record], index {code: position}, end (the offset after the 00 00 that
    ends the records, None when the file ends there or has none), truncated (None, or why the records stop
    early: only with partial=True)."""

    def __init__(self):
        self.app_id, self.fields, self.records, self.index = 0, [], [], {}
        self.table_end = self.end = None
        self.index_at = None
        self.truncated = None

    def record(self, id_):
        return next((r for r in self.records if r.id == id_), None)


def parse_box(data, partial=False):
    """A .BOX image -> Box. partial: a file cut short or damaged (e.g. a stopped copy) gives the records
    before the first bad one and box.truncated, instead of ZdbError."""
    data = bytes(data)
    if len(data) < 0x16 or data[:3] != BOX_MAGIC[:3] or data[3] != 0x03:
        raise ZdbError("not a Zaurus .BOX file (header %s)" % data[:4].hex(" "))
    box = Box()
    box.table_end = u24(data, 4) + 4
    box.index_at = u24(data, 0x0A) + 4
    box.app_id = u16(data, 0x13)
    o = 0x16
    for i in range(data[0x15]):
        if o + 7 > len(data):
            raise ZdbError("field table cut short at field %d" % (i + 1))
        n = u16(data, o)
        if n < 5 or o + 2 + n > len(data):
            raise ZdbError("field %d: bad length %d" % (i + 1, n))
        f = Field(data[o + 3:o + 7].decode("latin-1"), data[o + 2], data[o + 7:o + 2 + n])
        box.index.setdefault(f.code, len(box.fields))
        box.fields.append(f)
        o += 2 + n
    if o != box.table_end:
        raise ZdbError("field table ends at %#x, the header says %#x" % (o, box.table_end))
    if box.index_at == box.table_end:   # the "no records" mark: what follows is the empty index
        return box
    while True:
        if o + 2 > len(data):
            if o == len(data) and not box.records:
                return box              # a file that ends at its field table: no records, no index
            return _cut(box, partial, "the records end without 00 00")
        rid = u16(data, o)
        if rid == 0:
            box.end = o + 2
            return box
        if o + 4 > len(data):
            return _cut(box, partial, "record %d cut short" % rid)
        n = u16(data, o + 2)
        body = data[o + 4:o + 4 + n]
        if len(body) < n:
            return _cut(box, partial, "record %d cut short (%d of %d bytes)" % (rid, len(body), n))
        try:
            box_values = _fields(body, rid)
        except ZdbError as e:
            return _cut(box, partial, str(e))
        if rid < 0xFF00:
            if len(box.records) >= MAX_RECORDS:
                raise ZdbError("more than %d records" % MAX_RECORDS)
            box_values += [b""] * (len(box.fields) - len(box_values))
            box.records.append(Record(rid, box_values, box))
        o += 4 + n


def _cut(box, partial, why):
    if not partial:
        raise ZdbError(why)
    box.truncated = why
    return box


def _fields(body, rid):
    """A record's body (after id and length): 01, the count, the values with their length prefixes."""
    if len(body) < 2 or body[0] != 0x01:
        raise ZdbError("record %d: no 01 mark" % rid)
    n = body[1]
    if n > MAX_FIELDS:
        raise ZdbError("record %d: %d fields" % (rid, n))
    out, o = [], 2
    for k in range(n):
        if o >= len(body):
            raise ZdbError("record %d: field %d past the record's length" % (rid, k + 1))
        b = body[o]
        if b < 0x80:
            ln, o = b, o + 1
        else:
            if o + 1 >= len(body):
                raise ZdbError("record %d: field %d past the record's length" % (rid, k + 1))
            ln, o = (b & 0x7F) << 8 | body[o + 1], o + 2
        if o + ln > len(body):
            raise ZdbError("record %d: field %d past the record's length" % (rid, k + 1))
        out.append(body[o:o + ln])
        o += ln
    if o != len(body):
        raise ZdbError("record %d: the length is %d, the fields take %d" % (rid, len(body), o))
    return out


# ---- values
def date_parts(b):
    """5 date bytes -> (year, month, day, hour, minute), None where not set."""
    if len(b) != 5:
        return None
    v = int.from_bytes(b, "little")
    year, month, day = v >> 28 & 0xFF, v >> 24 & 0x0F, v >> 19 & 0x1F
    hour, minute = v >> 14 & 0x1F, v >> 8 & 0x3F
    return (None if year == 0xFF else 1900 + year, None if month >= 13 else month, day or None,
            None if hour == 0x1F else hour, None if hour == 0x1F else minute)


def iso_date(parts):
    """(year, month, day, hour, minute) as ISO 8601: 2026-12-07, 2026-12-07T09:30, --12-07 without a year;
    "" when nothing is set."""
    if parts is None:
        return None
    y, m, d, hh, mm = parts
    if y is None and m is None and d is None:
        date = ""
    elif y is not None and m is not None and d is not None:
        date = "%04d-%02d-%02d" % (y, m, d)
    else:
        date = "%s-%s-%s" % ("%04d" % y if y is not None else "-", "%02d" % m if m is not None else "-",
                             "%02d" % d if d is not None else "-")
    if hh is None:
        return date
    return "%sT%02d:%02d" % (date, hh, mm)


def value_text(field, value, decode):
    """One value as CSV text: text decoded (decode(bytes) -> str; 1F is the Zaurus line break), dates as ISO,
    the annual rule as MM/W/D, anything else as hex."""
    if not value:
        return ""
    if field.code in FULL_DATES:
        s = iso_date(date_parts(value))
        if s is not None:
            return s
    elif field.code == "ANN1" and len(value) == 5:
        m, d = value[3] & 0x0F, value[2] >> 3
        return "--%s-%s" % ("%02d" % m if m < 13 else "-", "%02d" % d if d else "-")
    elif field.code == "ANN2" and field.type == ANNUAL and len(value) >= 2:
        return "%02d/%d/%d" % (value[1] & 0x0F, value[0] >> 4 & 7, value[0] & 7)
    elif field.type == TEXT:
        return decode(value).replace("\x1f", "\n")
    return value.hex().upper()


def to_csv(box, decode):
    """The records as CSV text: a title row (the field table's titles), then one row a record."""
    out = io.StringIO()
    w = csv.writer(out, lineterminator="\r\n")
    w.writerow([decode(f.title) or f.code for f in box.fields])
    for r in box.records:
        w.writerow([value_text(f, r.values[i] if i < len(r.values) else b"", decode)
                    for i, f in enumerate(box.fields)])
    return out.getvalue()


def app_name(file_name):
    """The application a .BOX belongs to by its file name, else the stem."""
    a = APPS.get(file_name.upper())
    return a[1] if a else file_name.rpartition(".")[0] or file_name


# ---- PC-FILES (MAILFILE.BOX)
class PcFile:
    """One PC-FILES entry: title (bytes, FLDT), size (LDSZ), date (FLTM parts), data, ids (its records),
    error (None, or why its data cannot be trusted: then it is listed but not copied)."""
    __slots__ = ("id", "title", "size", "date", "data", "ids", "error")

    def __init__(self, id_, title, size, date, data, ids, error=None):
        self.id, self.title, self.size, self.date, self.data, self.ids = id_, title, size, date, data, ids
        self.error = error

    def __repr__(self):
        return "PcFile(%d, %r, %d%s)" % (self.id, self.title, self.size, ", %r" % self.error if self.error else "")


def link_id(b):
    return u16(b, 0) if len(b) >= 2 else 0


def pc_files(box):
    """The PC-FILES entries of a parsed MAILFILE.BOX: a record not reached through another record's LDNX
    starts an entry; its data is the LDDB of the records along LDNX up to 0. An entry whose data is not the
    size LDSZ says, or whose chain loops or points at a missing record, gets an error (each entry on its own:
    one bad entry does not hide the others); so does a record only reached in a loop."""
    by_id = {r.id: r for r in box.records}
    nexts = {link_id(r.get("LDNX")) for r in box.records} - {0}
    out = []

    def entry(r):
        data, ids, cur, error = bytearray(), [], r, None
        while cur is not None:
            if cur.id in ids:
                error = "record %d: the LDNX chain loops" % r.id
                break
            ids.append(cur.id)
            data += cur.get("LDDB")
            nx = link_id(cur.get("LDNX"))
            cur = by_id.get(nx) if nx else None
            if nx and cur is None:
                error = "record %d: LDNX points at record %d, which is not there" % (r.id, nx)
        sz = r.get("LDSZ")
        size = int.from_bytes(sz, "little") if sz else len(data)
        if size != len(data) and error is None:
            error = "record %d: %d data bytes, LDSZ says %d" % (r.id, len(data), size)
        return PcFile(r.id, r.get("FLDT"), size, date_parts(r.get("FLTM")), bytes(data), ids, error)
    for r in box.records:
        if r.id not in nexts:
            out.append(entry(r))
    seen = {i for f in out for i in f.ids}
    for r in box.records:
        if r.id not in seen:
            f = entry(r)
            f.error = "record %d: only reached in a loop of LDNX links" % r.id
            out.append(f)
            seen.update(f.ids)
    return out


ALPHA = "012345ABCDEFGHIJKLMNOPQRSTUVWXYZ6789:;abcdefghijklmnopqrstuvwxyz"


def enc34(data):
    """The PC-FILES data field of an IDX stream: 3 bytes as 4 characters (the low 6 bits of each, then the
    top 2 bits of the three); a tail of 1 or 2 bytes as 2 or 3 characters."""
    out, i, n = [], 0, len(data)
    while i + 3 <= n:
        a, b, c = data[i:i + 3]
        out += [a & 63, b & 63, c & 63, (a >> 6) << 4 | (b >> 6) << 2 | (c >> 6)]
        i += 3
    r = data[i:]
    if len(r) == 1:
        out += [r[0] & 63, (r[0] >> 6) << 4]
    elif len(r) == 2:
        out += [r[0] & 63, r[1] & 63, (r[0] >> 6) << 4 | (r[1] >> 6) << 2]
    return "".join(ALPHA[v] for v in out)


def dec34(s):
    v = [ALPHA.index(ch) for ch in s]
    out, i = bytearray(), 0
    while i + 4 <= len(v):
        a, b, c, t = v[i:i + 4]
        out += bytes((a | (t >> 4 & 3) << 6, b | (t >> 2 & 3) << 6, c | (t & 3) << 6))
        i += 4
    r = v[i:]
    if len(r) == 2:
        out.append(r[0] | (r[1] >> 4 & 3) << 6)
    elif len(r) == 3:
        out += bytes((r[0] | (r[2] >> 4 & 3) << 6, r[1] | (r[2] >> 2 & 3) << 6))
    return bytes(out)


PC_CODES = ("SCRT", "HIST", "PCID", "FLAT", "FLTM", "FLTP", "FLDT", "FLDD", "LDSZ", "LDDB")
PC_TITLES = ("ATTRIBUTE", "", "PCID", "DATA-ATTR", "ATTACH-DATE", "ATTACH-TYPE", "ATTACH-TITLE", "DESCRIPTION",
             "ATTACH-SIZE", "ATTACH-DATA")


def pcfiles_idx(title, data, today, drive="S1:"):
    """The IDX stream ZRDA SEND takes for one PC-FILES record (the form a ZR-5800 accepted): title (bytes, in
    the Zaurus character set), data (bytes), today "YYYYMMDD". Ends with 1A."""
    def q(v):
        return b'"' + v.replace(b'"', b'""') + b'"'
    sz = "%08x" % len(data)
    vals = {"SCRT": b" ", "HIST": b"0", "PCID": b"", "FLAT": b"01", "FLTM": today.encode("ascii") + b" " * 6,
            "FLTP": b"BINARY", "FLDT": title, "FLDD": title,
            "LDSZ": (sz[6:8] + sz[4:6] + sz[2:4] + sz[0:2]).encode("ascii"), "LDDB": enc34(data).encode("ascii")}
    lines = [b",".join([q(b"I")] + [q(c.encode("ascii")) for c in PC_CODES]),
             b",".join([q(b"F"), q(drive.encode("ascii") + b"MAILFILE.BOX")]),
             b",".join([q(b"T")] + [q(t.encode("ascii")) for t in PC_TITLES]),
             b",".join([q(b"D")] + [q(vals[c]) for c in PC_CODES])]
    return b"\r\n".join(lines) + b"\r\n\x1a"


# ---- FILER.BOX and the .FDX names
def fdx_name(stem, row, app):
    """The .FDX file of a FILER folder for one application: stem (bytes, FNAM; FILER1 when empty), the byte
    0x80 + row (the folder's position in FILER.BOX, from 0), the application's letter (A..N), ".FDX"."""
    if not 0 <= row < 0x80:
        raise ValueError("row %d" % row)
    return (stem.rstrip(b"\x00") or FILER_STEM) + bytes((0x80 + row, ord("A") + FDX_APPS.index(app))) + b".FDX"


def filer_rows(box):
    """FILER.BOX's folders in file order: [(row, record id, title bytes FOLD, stem bytes FNAM, {app: raw
    flag value})]."""
    return [(row, r.id, r.get("FOLD"), r.get("FNAM"), {a: r.get(f) for a, f in zip(FDX_APPS, FDX_FLAGS)})
            for row, r in enumerate(box.records)]
