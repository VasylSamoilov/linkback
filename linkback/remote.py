# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""The two sides the Files window shows, as file systems with one small interface (no Tk here):

    LocalFS      this computer
    LlraFS       a palmtop or DOS PC running LapLink Remote Access 2.11 (llra)
    WinPeerFS    a LapLink for Windows 6.0 peer (ll6.winpeer, ll6.ft), with its chat
    TcFS         a PC running Total Commander's port connection as Server (tcport)
    ZaurusFS     a Sharp Zaurus ZR-5000/5800 in PC Link mode (pclink)
and the two connections that are not file browsers:
    Ll6Screen    the console of a PC running LapLink 6's DOS remote-control host (ll6.client)
    TcServe      our folders served to Total Commander (TC is the client; tcport.server)

Everything that touches a link is called from one thread only (linkback.tasks.Worker). Paths on the remote
side are DOS paths ("C:\\DIR\\NAME"). The open_* functions below are the one seam where tests (and a
GUI run without hardware) put their own lines in.
"""
import collections
import datetime
import os
import shutil
import time

from llra.__main__ import dos_names, fmt_attr, join as dos_join
from llra.codepage import Codepage, STANDARD, list_codepages
from llra.files import A_ARCH, A_DIR, A_HIDDEN, A_LABEL, A_RDONLY, A_SYSTEM, local_name_check

KINDS = {"llra": "HP 200LX / DOS PC (LapLink Remote Access 2.11)",
         "ll6": "LapLink 6 DOS host (remote control)",
         "winpeer": "LapLink for Windows 6.0 peer",
         "tcport": "Total Commander port connection",
         "zaurus": "Sharp Zaurus PC Link (ZR-5000/5800)"}
SHORT = {"llra": "LLRA", "ll6": "LapLink 6 DOS", "winpeer": "LapLink for Windows", "tcport": "Total Commander",
         "zaurus": "Zaurus"}
DEFAULT_CP = {"llra": "cp437", "ll6": "cp437", "winpeer": "cp437", "tcport": "cp1252", "zaurus": "cp437"}
SPEEDS = {"llra": ("115200", "57600", "38400", "19200"), "ll6": ("115200", "57600", "38400", "19200", "9600"),
          "winpeer": ("115200", "57600", "38400", "19200", "9600"), "tcport": (), "zaurus": ()}


class Cancelled(Exception):
    pass


def codepages(kind):
    """Codepages the user can choose for the remote names of a kind (the Windows peer takes Python codecs
    only; the others also the palmtop's own sets and the other maps in fonts/)."""
    if kind == "winpeer":
        return list(STANDARD)
    out = []
    for names in list_codepages().values():
        out += [n for n in names if n not in out]
    return out


class Params:
    """What the Connect dialog chose. serve: [(letter, folder)], printers: [(lpt index, target)]. wake and
    names_only: the Zaurus (the wake sequence first; names_only has no effect now: listings never read
    sizes, Read sizes does)."""
    FIELDS = dict(kind="llra", port="", speed="115200", codepage="cp437", password="", user="", name="LINUX",
                  compress=True, timeout=60.0, serve=(), printers=(), read_only=False, role="client",
                  short=False, resume=False, wake=False, names_only=False)

    def __init__(self, **kw):
        for k, v in self.FIELDS.items():
            setattr(self, k, kw.pop(k, v))
        if kw:
            raise TypeError("unknown parameters %s" % sorted(kw))

    def as_dict(self, secret=False):
        d = {k: getattr(self, k) for k in self.FIELDS}
        d["serve"], d["printers"] = [list(x) for x in self.serve], [list(x) for x in self.printers]
        if not secret:
            d.pop("password")
        return d


class Item:
    """One directory entry. size: None when not known (a Zaurus listing); mtime: a datetime or None."""
    __slots__ = ("name", "size", "mtime", "attr")

    def __init__(self, name, size=0, mtime=None, attr=0):
        self.name, self.size, self.mtime, self.attr = name, size, mtime, attr

    @property
    def is_dir(self):
        return bool(self.attr & A_DIR)

    @property
    def attr_text(self):
        return fmt_attr(self.attr)[1:]          # R H S A, "-" where not set

    def __repr__(self):
        return "Item(%r, %r, %#x)" % (self.name, self.size, self.attr)


class Drive:
    def __init__(self, letter, free=None, total=None, label=""):
        self.letter, self.free, self.total, self.label = letter.rstrip(":\\").upper(), free, total, label

    @property
    def root(self):
        return self.letter + ":\\"

    def text(self):
        s = self.letter + ":"
        if self.label:
            s += " " + self.label
        if self.free is not None:
            s += "  " + human(self.free) + " free"
        return s


def human(n):
    if n is None:
        return ""
    for unit in ("bytes", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return "%d %s" % (n, unit) if unit == "bytes" else "%.1f %s" % (n, unit)
        n /= 1024.0


def count_io(obj, counts, reads=("read_byte", "read"), writes=("write",)):
    """Count the bytes through a transport for the TX / RX lights: counts[0] in, counts[1] out."""
    for name in reads:
        fn = getattr(obj, name, None)
        if fn is not None:
            def read(*a, _fn=fn, **kw):
                d = _fn(*a, **kw)
                if isinstance(d, int):
                    counts[0] += 1
                elif d:
                    counts[0] += len(d)
                return d
            setattr(obj, name, read)
    for name in writes:
        fn = getattr(obj, name, None)
        if fn is not None:
            def write(data, *a, _fn=fn, **kw):
                counts[1] += len(data)
                return _fn(data, *a, **kw)
            setattr(obj, name, write)
    return obj


# ---- the seam: lines and peers (tests and the GUI click-through replace these)
def open_llra_transport(spec):
    from llra.transport import open_transport
    return open_transport(spec)


def open_parallel(spec):
    from llra.parport import open_port
    return open_port(spec)


def open_pclink_port(spec):
    from pclink.link import SerialPort
    return SerialPort(spec)


def make_winpeer(p):
    from ll6.winpeer import WinPeer
    return WinPeer(p.port, p.user, p.password, p.name, int(p.speed or 115200))


def make_ll6_client(p, screen):
    from ll6.client import Client
    return Client(p.port, p.user, p.password, p.name, int(p.speed or 115200), sink=screen)


# ---- the file systems
class FS:
    kind = "local"
    sep = "\\"
    caps = frozenset()              # attrib, free, resume, md5, print, chat, compress_live, cancel_mid_file
    is_files = True

    def __init__(self):
        self.counts = [0, 0]
        self.events = collections.deque(maxlen=2000)    # server requests, chat lines: drained by the UI
        self.peer = ""
        self.line = ""

    def open(self):
        return self

    def close(self):
        pass

    def idle(self):
        """Called by the owner thread when it has nothing to do; returns after at most about 0.1 s."""
        time.sleep(0.05)

    @property
    def compress(self):
        return None                 # None: the protocol has no compression; else on / off

    def wire_bytes(self):
        """(file bytes, line bytes) so far, for the compression ratio of a copy; None when unknown."""
        return None

    # paths
    def join(self, d, name):
        return dos_join(d, name)

    def parent(self, path):
        p = path.rstrip("\\")
        if len(p) <= 2:
            return None
        head = p.rsplit("\\", 1)[0]
        return head + "\\" if len(head) == 2 else head

    def basename(self, path):
        return path.rstrip("\\").rsplit("\\", 1)[-1]

    def home(self):
        d = self.drives()
        return d[0].root if d else "C:\\"

    def drives(self):
        return []

    def free(self, path):
        return None

    def remove(self, path, is_dir):
        """A file, or a directory with everything in it."""
        if is_dir:
            for it in self.listdir(path):
                self.remove(self.join(path, it.name), it.is_dir)
            self.rmdir(path)
        else:
            self.delete(path)

    # names going from one side to the other
    def local_name(self, name):
        """A name from this side as a name on this computer."""
        return local_name_check(name)

    def names_for(self, names):
        """{local name: name to create here} for local names copied to this side."""
        return {n: n for n in names}

    def unique(self, name, taken):
        """A free name for "rename" when name exists: NAME~2.EXT style on DOS sides."""
        taken = {t.upper() for t in taken}
        stem, dot, ext = name.rpartition(".") if "." in name.strip(".") else (name, "", "")
        for n in range(2, 1000):
            cand = "%s~%d%s%s" % (stem[:8 - len(str(n)) - 1], n, dot, ext[:3])
            if cand.upper() not in taken:
                return cand
        raise ValueError("%s: no free name" % name)


class LocalFS(FS):
    kind = "local"
    sep = os.sep
    caps = frozenset({"free"})

    def __init__(self):
        super().__init__()
        self.peer = "This computer"

    def join(self, d, name):
        return os.path.join(d, name)

    def parent(self, path):
        p = os.path.dirname(os.path.abspath(path).rstrip(os.sep) or os.sep)
        return None if os.path.abspath(path) == p else p

    def basename(self, path):
        return os.path.basename(path.rstrip(os.sep)) or path

    def home(self):
        return os.path.expanduser("~")

    def drives(self):
        if os.name == "nt":
            return [Drive(c) for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ" if os.path.exists(c + ":\\")]
        return []

    def free(self, path):
        try:
            return shutil.disk_usage(path).free
        except OSError:
            return None

    @staticmethod
    def item(path, name):
        st = os.stat(path)
        a = A_DIR if os.path.isdir(path) else A_ARCH
        if not os.access(path, os.W_OK):
            a |= A_RDONLY
        if name.startswith("."):
            a |= A_HIDDEN
        return Item(name, 0 if a & A_DIR else st.st_size, datetime.datetime.fromtimestamp(st.st_mtime), a)

    def listdir(self, path):
        out = []
        with os.scandir(path) as it:
            for e in it:
                try:
                    out.append(self.item(e.path, e.name))
                except OSError:
                    pass                # a dangling link
        return out

    def stat(self, path):
        return self.item(path, os.path.basename(path)) if os.path.lexists(path) else None

    def mkdir(self, path):
        os.mkdir(path)

    def rmdir(self, path):
        os.rmdir(path)

    def delete(self, path):
        os.remove(path)

    def remove(self, path, is_dir):
        if is_dir and not os.path.islink(path):
            shutil.rmtree(path)
        else:
            os.remove(path)

    def rename(self, path, new):
        local_name_check(new)
        dst = os.path.join(os.path.dirname(path), new)
        if os.path.lexists(dst) and os.path.normcase(dst) != os.path.normcase(path):
            raise FileExistsError("%s: already exists" % new)
        os.rename(path, dst)

    def unique(self, name, taken):
        taken = set(taken)
        stem, ext = os.path.splitext(name)
        for n in range(2, 10000):
            cand = "%s (%d)%s" % (stem, n, ext)
            if cand not in taken:
                return cand
        raise ValueError("%s: no free name" % name)


class RemoteFS(FS):
    """Common to the peers: the line counted, the codepage of the names."""

    def __init__(self, params):
        super().__init__()
        self.p = params
        self.cp = Codepage(params.codepage)

    def set_codepage(self, name):
        self.cp = Codepage(name)
        self.p.codepage = name

    # what each link really uses on the wire (retroterm.flow.line_text shows it)
    FLOW = {"llra": "none", "ll6": "rtscts", "winpeer": "rtscts", "zaurus": "none"}
    WIRING = {"llra": "3-wire, no handshake lines", "ll6": "DTR→DCD (the host starts on carrier)",
              "zaurus": "3-wire, no handshake lines"}

    def line_info(self):
        """The line in Connection.line_info()'s terms: LLRA 3-wire with no flow control; LapLink 6 RTS/CTS
        with our DTR as the host's DCD, the Windows peer RTS/CTS; tcport and the LLRA parallel cable the
        4-bit LapLink cable (handshaked per nibble)."""
        p, kind = self.p, self.kind
        port = p.port or ""
        link = getattr(self, "link", None)
        if kind in ("tcport", "tcport-serve") or port.startswith(("parport:", "lpt:")) or \
                getattr(link, "parallel", False):
            return {"type": "parallel", "target": port, "mode": "4-bit"}
        baud = getattr(link, "baud", None) if kind == "llra" else None
        baud = baud or (int(p.speed) if str(p.speed or "").isdigit() else None)
        if port.startswith("dosbox:"):
            return {"type": "dosbox", "target": port[7:], "baud": baud, "flow": "none"}
        info = {"type": port.split("://", 1)[0] if "://" in port else "serial", "target": port, "baud": baud,
                "data_bits": 8, "parity": "none", "stop_bits": 1, "flow": self.FLOW.get(kind, "none")}
        if kind in self.WIRING:
            info["wiring"] = self.WIRING[kind]
        return info

    def transport(self):
        """The byte transport under the link (it may have a pyserial .ser), or None."""
        for obj, attr in ((self, "tp"), (getattr(self, "wp", None), "t"), (getattr(self, "client", None), "t")):
            t = getattr(obj, attr, None) if obj is not None else None
            if t is not None:
                return t
        return None

    def flow_probe(self):
        info = self.line_info()
        return {"flow": info.get("flow") or "none", "ser": getattr(self.transport(), "ser", None), "soft": None}


class LlraFS(RemoteFS):
    kind = "llra"
    caps = frozenset({"attrib", "free", "print"})

    def open(self):
        from llra.files import Palmtop
        from llra.link import Link
        from llra.session import Session
        p = self.p
        self.server = make_server(self, p) if (p.serve or p.printers) else None
        self.tp = count_io(open_llra_transport(p.port), self.counts)
        try:
            self.link = Link(self.tp, max_baud=int(p.speed or 115200))
            self.s = Session(self.link, p.name or "LINUX", password=p.password, server=self.server,
                             compress=p.compress)
            self.s.connect(p.timeout)
            self.s.start_background()
        except BaseException:
            self.close()
            raise
        self.pt = Palmtop(self.s, self.cp)
        self.peer = self.s.peer_name or "LLRA"
        self.line = self.link.line
        return self

    def set_codepage(self, name):
        super().set_codepage(name)
        self.pt.cp = self.cp

    def close(self):
        s = getattr(self, "s", None)
        try:
            if s is not None and s.out_peer is not None and not s.closed:
                s.close()
        except Exception:               # noqa: BLE001 - a dead link must not keep the port open
            pass
        if s is not None:
            s.closed = True
            bg = getattr(s, "_bg", None)
            if bg:
                bg.join(2)
        srv = getattr(self, "server", None)
        if srv is not None:
            srv.close_all()
            for sink in srv.printers.values():
                sink.close()
        tp = getattr(self, "tp", None)
        if tp is not None:
            tp.close()
            self.tp = None

    def idle(self):
        if self.s.closed:
            from llra.session import SessionError
            raise SessionError("the connection was closed")
        time.sleep(0.05)

    @property
    def compress(self):
        return bool(self.s.compress_active)

    def wire_bytes(self):
        return None

    def drives(self):
        from llra.files import DosError
        end = time.monotonic() + 12
        while self.s.peer_drives is None and not self.s.closed and time.monotonic() < end:
            time.sleep(0.1)             # its session hello (the drive list) may come after the connect
        out = []
        for letter in sorted(self.pt.drives):
            try:
                free, total = self.pt.diskfree(letter)
            except DosError:
                free = total = None
            out.append(Drive(letter, free, total))
        return out

    def free(self, path):
        from llra.files import DosError
        try:
            return self.pt.diskfree(path[0])[0]
        except DosError:
            return None

    def listdir(self, path):
        return [Item(e.name, e.size, e.mtime, e.attr) for e in self.pt.listdir(path) if not e.attr & A_LABEL]

    def mkdir(self, path):
        self.pt.mkdir(path)

    def rmdir(self, path):
        self.pt.rmdir(path)

    def delete(self, path):
        self.pt.delete(path)

    def rename(self, path, new):
        self.pt.rename(path, self.join(self.parent(path) or path[:3], new))

    def set_attr(self, path, attr):
        self.pt.setattr(path, attr & (A_RDONLY | A_HIDDEN | A_SYSTEM | A_ARCH))

    def local_name(self, name):
        local_name_check(name)
        return name.lower()             # DOS names, upper case, as lower-case Linux names (llra --case lower)

    def names_for(self, names):
        return {v: k for k, v in dos_names(names, self.cp).items()}

    def get(self, remote, local, progress, cancel, resume=False):
        def step(done, total):
            if cancel.is_set():
                raise Cancelled()
            progress(done, total)
        return self.pt.get(remote, local, step)

    def put(self, local, remote, progress, cancel, resume=False):
        def step(done, total):
            progress(done, total)
            if cancel.is_set():
                raise Cancelled()
        try:
            return self.pt.put(local, remote, step)
        except Cancelled:
            try:
                self.pt.delete(remote)      # no half file left on the palmtop
            except Exception:           # noqa: BLE001
                pass
            raise

    def print_file(self, data, lpt, progress, cancel):
        """Send raw bytes to the palmtop's LPTn (0..2), in pieces so the copy can show and stop."""
        piece = 0x5A * 16
        for i in range(0, len(data), piece):
            if cancel.is_set():
                raise Cancelled()
            self.pt.print_data(data[i:i + piece], lpt)
            progress(min(i + piece, len(data)), len(data))
        return len(data)


OPS = {0x1101: "rmdir", 0x1103: "mkdir", 0x1105: "chdir", 0x1106: "close", 0x1107: "commit", 0x1108: "read",
       0x1109: "write", 0x110a: "lock", 0x110c: "disk space", 0x110e: "set attributes", 0x110f: "get attributes",
       0x1111: "rename", 0x1113: "delete", 0x1116: "open", 0x1117: "create", 0x112e: "open (extended)",
       0x111b: "find first", 0x111c: "find next", 0x1121: "seek", 0x1184: "open files", 0x1190: "suspend",
       0x1001: "beep", 0x1182: "drive info", 0x1180: "print", 0x1183: "printer status"}
QUIET = {0x1108, 0x1109, 0x111c, 0x1184, 0x1002, 0x1009}      # many per file: counted, not listed one by one


def make_server(fs, p):
    """llra's FolderServer for the palmtop, telling fs.events what the palmtop asks for."""
    from llra.printer import PrinterSink
    from llra.server import FolderServer

    class Logged(FolderServer):
        def handle(self, body, data):
            reply, rdata = super().handle(body, data)
            op = (0x1000 if len(body) > 1 and body[1] == 0x10 else 0x1100) | (body[0] if body else 0)
            if op not in QUIET:
                path = ""
                for off in (4, 2, 3):
                    raw = bytes(body[off:]).split(b"\0", 1)[0]
                    if len(raw) >= 2 and raw[1:2] == b":":
                        path = self.cp.decode(raw)
                        break
                st = int.from_bytes(reply[:2], "little") if len(reply) >= 2 else 0
                fs.events.append({"kind": "request", "time": time.time(), "op": OPS.get(op, "%04X" % op),
                                  "path": path, "status": "ok" if st == 0 or op in (0x111b,) else "%04X" % st})
            return reply, rdata

    srv = Logged({k: os.path.expanduser(v) for k, v in p.serve}, read_only=p.read_only, cp=Codepage(p.codepage))

    class Sink(PrinterSink):
        def __call__(self, data):
            super().__call__(data)
            fs.events.append({"kind": "request", "time": time.time(), "op": "print", "status": "ok",
                              "path": "LPT%d: %d bytes to %s" % (self.lpt + 1, len(data), self.spec)})
    for lpt, target in p.printers:
        sink = Sink(target, srv.cp)
        sink.lpt = int(lpt)
        srv.printers[int(lpt)] = sink
    return srv


class WinPeerFS(RemoteFS):
    kind = "winpeer"
    caps = frozenset({"free", "chat", "compress_live"})

    def open(self):
        from ll6 import ft as ftmod
        from ll6.winpeer import SVC_FT
        self.wp = make_winpeer(self.p)
        try:
            self.wp.open(self.p.timeout)
            if getattr(self.wp, "t", None) is not None:
                count_io(self.wp.t, self.counts, reads=("read",))
            self.ft = ftmod.FileTransfer(self.wp.connect_service(SVC_FT), self.p.codepage,
                                         compress=self.p.compress)
        except BaseException:
            self.close()
            raise
        self.chat = self.chat_rx = None
        self.peer = self.wp.host_name or "Windows peer"
        self.line = "%s baud" % self.p.speed
        return self

    def set_codepage(self, name):
        super().set_codepage(name)
        self.ft.cp = name

    def close(self):
        wp = getattr(self, "wp", None)
        if wp is not None:
            try:
                wp.close()
            except Exception:           # noqa: BLE001
                pass

    def idle(self):
        self.wp.sess.poll(0.05)
        self._chat_rx()

    @property
    def compress(self):
        return bool(self.ft.compress)

    def set_compress(self, on):
        self.ft.compress = bool(on)

    def wire_bytes(self):
        s = self.ft.stats
        return s["file_bytes"], s["wire_bytes"]

    def drives(self):
        return [Drive(v.letter, v.n2, v.n1, v.label.strip()) for v in self.ft.volumes()]

    def free(self, path):
        for d in self.drives():
            if d.letter == path[:1].upper():
                return d.free
        return None

    def listdir(self, path):
        out = []
        for e in self.ft.listdir(path):
            if e.name in (".", ".."):
                continue
            try:
                mtime = datetime.datetime(*e.mtime)
            except (TypeError, ValueError):
                mtime = None
            out.append(Item(e.name, e.size, mtime, e.attr))
        return out

    def mkdir(self, path):
        self.ft.mkdir(path)

    def remove(self, path, is_dir):
        self.ft.delete(path)            # a directory goes with its contents

    def rename(self, path, new):
        self.ft.rename(path, new)

    def local_name(self, name):
        local_name_check(name)
        return name.lower()

    def names_for(self, names):
        return {v: k for k, v in dos_names(names, self.cp).items()}

    def get(self, remote, local, progress, cancel, resume=False):
        # the peer streams a whole file once asked: a cancel takes effect after it
        got = self.ft.get(remote, local, lambda n, done, total: progress(done, total))
        return sum(len(d) for _, d in got)

    def put(self, local, remote, progress, cancel, resume=False):
        d, name = remote.rsplit("\\", 1)
        self.ft.put(local, d + "\\" if len(d) == 2 else d, name=name, force=True,
                    progress=lambda n, done, total: progress(done, total))
        return os.path.getsize(local)

    # chat (service 1)
    def chat_send(self, text):
        from ll6 import chat
        self._chat_open()
        name = self.wp.machine if self.wp.product and self.wp.product[1] < 7 else None
        for m in chat.encode(text, "cp1252", name):
            self.chat.write(m)
        self.chat.flush()

    def _chat_open(self):
        if self.chat is None:
            from ll6 import chat
            from ll6.winpeer import SVC_CHAT
            self.chat = self.wp.connect_service(SVC_CHAT)
            self.chat_rx = chat.Receiver("cp1252")

    def _chat_rx(self):
        if self.chat is None:
            return
        while self.chat.rx:
            t = self.chat_rx.feed(self.chat.rx.pop(0))
            if t is not None:
                self.events.append({"kind": "chat", "time": time.time(), "who": self.chat_rx.name or self.peer,
                                    "text": t})


class TcFS(RemoteFS):
    kind = "tcport"
    caps = frozenset({"resume", "md5", "cancel_mid_file"})

    def open(self):
        from tcport.cable import CableLink
        from tcport.protocol import Client
        self.port = open_parallel(self.p.port)
        try:
            self.link = CableLink(self.port)
            count_link(self.link, self.counts)
            self.c = Client(self.link, self.cp)
            reply = self.c.connect(self.p.timeout, short=self.p.short)
        except BaseException:
            self.close()
            raise
        self.peer = "Other PC" + (" (UTF-8 names)" if self.c.utf8 else "")
        self.line = "parallel 4-bit"
        self.reply = reply
        return self

    def set_codepage(self, name):
        from tcport.protocol import Utf8Names
        super().set_codepage(name)
        self.c.base_cp = self.cp
        self.c.ch.cp = Utf8Names(self.cp) if self.c.utf8 else self.cp

    def close(self):
        link = getattr(self, "link", None)
        if link is not None:
            link.close()
        elif getattr(self, "port", None) is not None:
            self.port.close()

    def drives(self):
        return [Drive(d) for d in self.c.drives()]

    def listdir(self, path):
        return [Item(e.name, e.size, e.mtime, e.attr) for e in self.c.listdir(path)
                if e.name not in (".", "..")]

    def mkdir(self, path):
        self.c.mkdir(path)

    def rmdir(self, path):
        self.c.rmdir(path)

    def delete(self, path):
        self.c.delete(path)

    def rename(self, path, new):
        self.c.rename(path, self.join(self.parent(path) or path[:3], new))

    def md5(self, path):
        return self.c.md5(path)

    def local_name(self, name):
        local_name_check(name)
        return name.lower() if self.c.short else name

    def names_for(self, names):
        return {v: k for k, v in dos_names(names, self.cp).items()} if self.c.short else super().names_for(names)

    def unique(self, name, taken):
        return super().unique(name, taken) if self.c.short else LocalFS.unique(self, name, taken)

    def _step(self, progress, cancel):
        def step(done, total):
            progress(done, total)
            return not cancel.is_set()      # False: the stream stops at the next block
        return step

    def get(self, remote, local, progress, cancel, resume=False):
        from tcport.protocol import TcError
        try:
            return self.c.get(remote, local, self._step(progress, cancel), resume=resume)
        except TcError as e:
            if cancel.is_set():
                if not resume:
                    try:
                        os.remove(local)
                    except OSError:
                        pass
                raise Cancelled() from None
            raise e

    def put(self, local, remote, progress, cancel, resume=False):
        from tcport.protocol import TcError
        try:
            return self.c.put(local, remote, self._step(progress, cancel), resume=resume)
        except TcError as e:
            if cancel.is_set():
                raise Cancelled() from None
            raise e


class ZaurusFS(RemoteFS):
    """A Sharp Zaurus in PC Link mode (pclink). Drives S1: (the unit) and S2: (the memory card, when the
    status shows one); paths are "S1:\\NAME" here and "S1:NAME" on the wire. The Zaurus keeps its files
    flat: no folders, and PC Link has no rename. A listing has names only: a size is None (not known) until
    read_size (pclink's size probe, one request a file: the "sizes" step of a transfer) or our own copy
    learns it; sizes are kept for the session and updated by our own copies and deletes (in PC Link mode
    only the PC changes files). doing: what the link does now, for the status line. Every command and its
    result goes to events as a "request"."""
    kind = "zaurus"
    caps = frozenset({"free", "cancel_mid_file", "sizes"})
    timing = None                       # pclink.link.Timing (tests: shorter waits)
    doing = ""

    def open(self):
        from pclink.client import Client
        from pclink.link import Link
        self.sizes = {}
        self.opened = False
        self.tp = count_io(open_pclink_port(self.p.port), self.counts, reads=("read",), writes=("write",))
        try:
            self.link = Link(self.tp, self.timing)
            self.c = Client(self.link, self.cp)
            self.c.on_command = self._command
            self.c.open(self.p.password, bool(self.p.wake), self.p.timeout)
        except BaseException:
            self.close()
            raise
        self.opened = True
        self.peer = "Zaurus" + (" (unlocked)" if self.c.locked else "")
        self.line = "9600 8O1"
        return self

    def close(self):
        c = getattr(self, "c", None)
        if c is not None and getattr(self, "opened", False):
            self.opened = False
            try:
                c.close()               # ZRSYST QUIT: the Zaurus leaves PC Link mode
            except Exception:           # noqa: BLE001 - a dead link must not keep the port open
                pass
        tp = getattr(self, "tp", None)
        if tp is not None:
            tp.close()
            self.tp = None

    def set_codepage(self, name):
        super().set_codepage(name)
        self.c.cp = self.cp

    def line_info(self):
        info = super().line_info()
        if "data_bits" in info:
            info.update(baud=9600, parity="odd")
        return info

    def _command(self, command, result, seconds):
        """The command log: "FILE RECEIVE 0200" "S1:NAME" "OK, 1234 bytes, 2.1 s"."""
        op, sep, path = command.partition(" S1:") if " S1:" in command else command.partition(" S2:")
        self.events.append({"kind": "request", "time": time.time(), "op": op,
                            "path": sep.strip() + path if sep else "", "status": "%s, %.1f s" % (result, seconds)})

    def _doing(self, text, fn, *a):
        self.doing = text
        try:
            return fn(*a)
        finally:
            self.doing = ""

    # paths: "S1:\\NAME"
    @staticmethod
    def split(path):
        from pclink.client import ZaurusError
        d, sep, rest = path.partition(":")
        if not sep or not d:
            raise ValueError("%s: not a Zaurus path (S1:\\NAME)" % path)
        name = rest.lstrip("\\/")
        if "\\" in name or "/" in name:
            raise ZaurusError("%s: the Zaurus has no folders" % path)
        return d.upper() + ":", name

    def parent(self, path):
        p = path.rstrip("\\")
        return None if p.endswith(":") else p.partition(":")[0] + ":\\"

    def home(self):
        return "S1:\\"

    def drives(self):
        from pclink.client import ZaurusError
        out = []
        for d in ("S1:", "S2:"):
            try:
                st = self.c.status(d)
            except ZaurusError:
                if d == "S1:":
                    out.append(Drive(d))
                continue
            if d == "S2:" and st.empty:
                continue                # no card
            out.append(Drive(d, st.free))
        return out

    def free(self, path):
        from pclink.client import ZaurusError
        try:
            return self.c.status(self.split(path)[0]).free
        except ZaurusError:
            return None

    def listdir(self, path):
        """The names at once (FILE DIR); sizes as far as known, else None (read_size)."""
        drive, name = self.split(path)
        if name:
            raise NotADirectoryError("%s: the Zaurus has no folders" % path)
        names = self._doing("listing %s" % drive, self.c.dir, drive)
        here = {(drive, n.upper()) for n in names}
        for k in [k for k in self.sizes if k[0] == drive and k not in here]:
            del self.sizes[k]
        return [Item(n, self.sizes.get((drive, n.upper())), None, 0) for n in names]

    def read_size(self, path):
        """One file's size by pclink's size probe (kept for the session)."""
        drive, name = self.split(path)
        size = self.sizes[(drive, name.upper())] = self._doing("reading the size of %s" % name, self.c.size,
                                                                name, drive)
        return size

    def mkdir(self, path):
        from pclink.client import ZaurusError
        raise ZaurusError("the Zaurus has no folders")

    def rmdir(self, path):
        self.mkdir(path)

    def rename(self, path, new):
        from pclink.client import ZaurusError
        raise ZaurusError("PC Link cannot rename a file (copy it and delete the old one)")

    def delete(self, path):
        drive, name = self.split(path)
        self.sizes.pop((drive, name.upper()), None)
        self._doing("deleting %s" % name, self.c.delete, name, drive)

    def remove(self, path, is_dir):
        if is_dir:
            self.mkdir(path)
        self.delete(path)

    def local_name(self, name):
        local_name_check(name)
        return name.lower()             # upper-case names as lower-case Linux names, as for LLRA

    def names_for(self, names):
        return {v: k for k, v in dos_names(names, self.cp).items()}

    def _step(self, progress, cancel, drive, name, learn=True):
        def step(done, total):
            if learn:
                self.sizes[(drive, name.upper())] = total   # a get knows it from the first block
            self.doing = "copying %s %d/%d KB" % (name, done // 1024, (total + 1023) // 1024)
            progress(done, total)
            return not cancel.is_set()  # False: the copy stops at the next block
        return step

    def get(self, remote, local, progress, cancel, resume=False):
        from pclink.link import Aborted
        drive, name = self.split(remote)
        try:
            with open(local, "wb") as f:
                n = self._doing("copying %s" % name, self.c.get, name, f, drive,
                                self._step(progress, cancel, drive, name))
        except BaseException as e:
            try:
                os.remove(local)        # no resume on this link: a part of a file is no use
            except OSError:
                pass
            if isinstance(e, Aborted):
                raise Cancelled() from None
            raise
        self.sizes[(drive, name.upper())] = n
        return n

    def put(self, local, remote, progress, cancel, resume=False):
        from pclink.link import Aborted
        drive, name = self.split(remote)
        with open(local, "rb") as f:
            data = f.read()
        self.sizes.pop((drive, name.upper()), None)
        try:
            n = self._doing("copying %s" % name, self.c.put, name, data, drive,
                            self._step(progress, cancel, drive, name, learn=False))
        except Aborted:
            raise Cancelled() from None
        self.sizes[(drive, name.upper())] = n
        return n


def count_link(link, counts):
    """The TX / RX lights on the parallel cable: frame data both ways."""
    send, receive = link.send, link.receive

    def counted_send(seq, data=b"", *a, **kw):
        counts[1] += len(data) + 4
        return send(seq, data, *a, **kw)

    def counted_receive(*a, **kw):
        r = receive(*a, **kw)
        try:
            counts[0] += len(r[2] or b"") + 4
        except (TypeError, IndexError):
            pass
        return r
    link.send, link.receive = counted_send, counted_receive


class Ll6Screen(RemoteFS):
    """LapLink 6's DOS host: its screen in self.screen, keys with send_key (any thread)."""
    kind = "ll6"
    is_files = False

    def open(self):
        from dosscreen.model import Screen
        self.screen = Screen()
        self.client = make_ll6_client(self.p, self.screen)
        self.client.codepage = self.p.codepage
        try:
            self.client.connect(self.p.timeout)
        except BaseException:
            self.close()
            raise
        if getattr(self.client, "t", None) is not None:
            count_io(self.client.t, self.counts, reads=("read",))
        self.peer = self.client.host_name or "DOS host"
        self.line = "%s baud" % self.p.speed
        return self

    def idle(self):
        self.client.poll(0.05)

    def send_key(self, char, scan, down=True, extended=False, shift_state=0):
        self.client.send_key(char, scan, down, extended, shift_state)

    def repaint(self):
        self.client.repaint()

    def close(self):
        c = getattr(self, "client", None)
        if c is not None:
            c.close()


class TcServe(RemoteFS):
    """Our folders as drives for Total Commander (it connects as Client); requests go to events."""
    kind = "tcport-serve"
    is_files = False

    def open(self):
        from tcport.cable import CableLink
        from tcport.server import FolderServer
        self.port = open_parallel(self.p.port)
        try:
            self.link = CableLink(self.port)
            count_link(self.link, self.counts)
            drives = {k.upper(): os.path.expanduser(v) for k, v in self.p.serve}
            self.srv = FolderServer(self.link, drives, self.cp, read_only=self.p.read_only)
        except BaseException:
            self.close()
            raise
        self.srv.on_event = lambda text: self.events.append({"kind": "request", "time": time.time(),
                                                             "op": text.split(" ", 1)[0], "path": text,
                                                             "status": ""})
        self.peer = "Total Commander (client)"
        self.line = "parallel 4-bit"
        return self

    def idle(self):
        self.srv.serve(until=0.2)

    def close(self):
        srv = getattr(self, "srv", None)
        if srv is not None:
            srv.stop()
        link = getattr(self, "link", None)
        if link is not None:
            link.close()
        elif getattr(self, "port", None) is not None:
            self.port.close()


def make_fs(params):
    if params.kind == "tcport" and params.role == "serve":
        return TcServe(params)
    return {"llra": LlraFS, "winpeer": WinPeerFS, "tcport": TcFS, "ll6": Ll6Screen,
            "zaurus": ZaurusFS}[params.kind](params)
