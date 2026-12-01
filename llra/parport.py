# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""Raw PC parallel port access: the three registers of a standard (SPP) port.

One small interface, used by the LapLink 4-BIT link (llra/parallel.py) and meant to carry other
parallel protocols later (LapLink for Windows' own cable modes; those would add bidirectional data via
data_dir and maybe ECP/EPP modes):

    claim(), release(), close()
    write_data(v)      base+0, D0..D7 (pins 2..9)
    read_data()        base+0 (the pin levels only when data_dir(True) and the port is bidirectional)
    read_status()      base+1, S3..S7 (pins 15, 13, 12, 10, 11; bit 7 reads pin 11 BUSY inverted)
    write_control(v)   base+2, C0..C3 (pins 1, 14, 16, 17; C0, C1, C3 inverted by the port), C4 IRQ enable
    data_dir(reverse)  data lines as outputs (False) or inputs (True)
    wait_status(mask, want, timeout, idle=False, differ=False) -> status or None
                       wait until status & mask == want (differ: != want). Real ports spin on
                       time.perf_counter (idle=True naps between reads); the fake cable blocks until the
                       peer writes.

Backends:
- PpdevPort: Linux ppdev, /dev/parportN (parport_pc on a motherboard, PCI or PCIe port).
- InpoutPort: Windows, inpout32.dll / inpoutx64.dll by port address (default 378h).
- FakeCable: two simulated ports joined by the LapLink cable, for tests.

UNTESTED ON HARDWARE: both real backends are written from the kernel header and the inpout API; no real
port has been driven by this code yet.
"""
import os
import platform
import struct
import sys
import threading
import time

IDLE_NAP = 0.0002       # seconds between status reads while idle; the protocol allows up to about 1 ms


class PortError(OSError):
    """The port cannot be opened or claimed; the message says what to do."""


class ParPort:
    idle_nap = IDLE_NAP

    def claim(self):
        pass

    def release(self):
        pass

    def close(self):
        pass

    def data_dir(self, reverse):
        pass

    def wait_status(self, mask, want, timeout, idle=False, differ=False):
        rs = self.read_status
        pc = time.perf_counter
        end = pc() + timeout
        if idle:
            nap = self.idle_nap
            while True:
                s = rs()
                if (s & mask == want) != differ:
                    return s
                if pc() >= end:
                    return None
                time.sleep(nap)
        while True:
            s = rs()
            if (s & mask == want) != differ:
                return s
            if pc() >= end:
                return None


# ---- Linux ppdev

def _ioc_layout():
    """(NONE, WRITE, READ, SIZEBITS) of the kernel's _IOC encoding for this CPU (asm-generic/ioctl.h and
    the arch overrides in arch/*/include/uapi/asm/ioctl.h)."""
    m = platform.machine().lower()
    if m.startswith(("mips", "ppc", "powerpc", "sparc", "alpha")):
        return 1, 4, 2, 13
    return 0, 1, 2, 14


def _ioc(direction, nr, size):
    """_IOC(dir, 'p', nr, size): nr bits 0..7, type bits 8..15, size from bit 16, dir above it."""
    sizebits = _ioc_layout()[3]
    return (direction << (16 + sizebits)) | (size << 16) | (ord("p") << 8) | nr


_NONE, _W, _R, _ = _ioc_layout()
# linux/ppdev.h. On x86-64 these equal the values a C program built against /usr/include/linux/ppdev.h
# prints (checked 2026-11-26; tests/test_parallel.py pins them).
PPSETMODE = _ioc(_W, 0x80, 4)       # int
PPRSTATUS = _ioc(_R, 0x81, 1)       # unsigned char
PPRCONTROL = _ioc(_R, 0x83, 1)
PPWCONTROL = _ioc(_W, 0x84, 1)
PPRDATA = _ioc(_R, 0x85, 1)
PPWDATA = _ioc(_W, 0x86, 1)
PPCLAIM = _ioc(_NONE, 0x8B, 0)
PPRELEASE = _ioc(_NONE, 0x8C, 0)
PPEXCL = _ioc(_NONE, 0x8F, 0)
PPDATADIR = _ioc(_W, 0x90, 4)       # int: 0 = outputs, else inputs
IEEE1284_MODE_COMPAT = 1 << 8       # linux/parport.h

_BYTES = [bytes([i]) for i in range(256)]


class PpdevPort(ParPort):
    """/dev/parportN through ppdev. Needs the ppdev module and write access (group lp on most systems).

    PPRCONTROL on parport_pc returns the driver's copy of the control register, not the pin levels
    (from the kernel source as recalled in the spec, not re-checked): fine for 4-BIT, which never reads
    the control lines."""

    def __init__(self, path):
        import fcntl
        self._ioctl = fcntl.ioctl
        self.path = path
        try:
            self.fd = os.open(path, os.O_RDWR)
        except FileNotFoundError:
            raise PortError(f"{path}: no such port. A real parallel port (motherboard, PCI or PCIe card) "
                            "with the parport_pc and ppdev modules loaded is needed (modprobe ppdev); USB "
                            "printer adapters do not give one") from None
        except PermissionError:
            raise PortError(f"{path}: permission denied (add yourself to the group that owns it, "
                            "usually lp, and log in again)") from None
        self._st = bytearray(1)
        self._claimed = False

    def _io(self, req, arg=0):
        return self._ioctl(self.fd, req, arg)

    def claim(self):
        if self._claimed:
            return
        try:
            self._io(PPEXCL)
            self._io(PPCLAIM)
        except OSError as e:
            raise PortError(f"{self.path}: cannot claim the port ({e.strerror}). Another driver holds it: "
                            "unload lp (rmmod lp) and stop CUPS from using it") from None
        self._claimed = True
        self._io(PPSETMODE, struct.pack("i", IEEE1284_MODE_COMPAT))
        self.data_dir(False)

    def release(self):
        if self._claimed:
            self._claimed = False
            self._io(PPRELEASE)

    def close(self):
        if self.fd is not None:
            try:
                self.release()
            finally:
                os.close(self.fd)
                self.fd = None

    def data_dir(self, reverse):
        self._io(PPDATADIR, struct.pack("i", 1 if reverse else 0))

    def write_data(self, v):
        self._ioctl(self.fd, PPWDATA, _BYTES[v & 0xFF])

    def read_data(self):
        b = bytearray(1)
        self._ioctl(self.fd, PPRDATA, b, True)
        return b[0]

    def read_status(self):
        b = self._st
        self._ioctl(self.fd, PPRSTATUS, b, True)
        return b[0]

    def write_control(self, v):
        self._ioctl(self.fd, PPWCONTROL, _BYTES[v & 0xFF])

    def read_control(self):
        b = bytearray(1)
        self._ioctl(self.fd, PPRCONTROL, b, True)
        return b[0]


# ---- Windows inpout32 / inpoutx64

INPOUT_HELP = ("Get InpOut32 by Highrez (inpout32.dll for 32-bit Python, inpoutx64.dll for 64-bit), e.g. from "
               "https://www.highrez.co.uk/downloads/inpout32/ ; put the DLL in the current folder, next to "
               "python.exe or in a folder on PATH, or set INPOUT_DLL to its full path; run once as "
               "administrator so it installs its driver")


def _inpout_candidates(names):
    """Full paths to try. Python 3.8+ ctypes no longer searches PATH or the current folder for a bare
    name, so we look there ourselves; the bare name last (python.exe's folder, System32)."""
    env = os.environ.get("INPOUT_DLL")
    if env:
        yield env
    dirs = [os.getcwd(), os.path.dirname(sys.executable), os.path.dirname(os.path.abspath(__file__))]
    dirs += [d for d in os.environ.get("PATH", "").split(os.pathsep) if d]
    for n in names:
        for d in dirs:
            p = os.path.join(d, n)
            if os.path.isfile(p):
                yield p
    yield from names


def _load_inpout():
    import ctypes
    names = ["inpoutx64.dll", "inpout32.dll"] if struct.calcsize("P") == 8 else ["inpout32.dll"]
    loader = getattr(ctypes, "WinDLL", None)
    if loader is None:
        raise PortError("lpt: ports need Windows with InpOut32; on Linux use parport:/dev/parportN")
    errors = []
    for n in _inpout_candidates(names):
        try:
            return loader(n)
        except OSError as e:
            errors.append(f"{n}: {e}")
    raise PortError("cannot load " + " / ".join(names) + f" ({'; '.join(errors)}). " + INPOUT_HELP)


class InpoutPort(ParPort):
    """Direct register access by I/O address through InpOut32. No arbitration: keep Windows' printer
    spooler off the port. The DLL loads lazily (only on Windows), dll= injects a stand-in for tests."""

    def __init__(self, base=0x378, dll=None):
        import ctypes
        self.base = base
        d = dll if dll is not None else _load_inpout()
        is_open = getattr(d, "IsInpOutDriverOpen", None)
        if is_open is not None and not is_open():
            raise PortError("the InpOut32 driver is not open (run once as administrator). " + INPOUT_HELP)
        if hasattr(d, "DlPortWritePortUchar") and hasattr(d, "DlPortReadPortUchar"):
            self._out, self._in = d.DlPortWritePortUchar, d.DlPortReadPortUchar
            arg, val = ctypes.c_ushort, ctypes.c_ubyte
        else:
            self._out, self._in = d.Out32, d.Inp32
            arg, val = ctypes.c_short, ctypes.c_short
        if dll is None:
            self._out.argtypes, self._out.restype = [arg, val], None
            self._in.argtypes, self._in.restype = [arg], val
        self._c5 = 0
        self._ctl = 0x04

    def data_dir(self, reverse):
        self._c5 = 0x20 if reverse else 0
        self.write_control(self._ctl)

    def write_data(self, v):
        self._out(self.base, v & 0xFF)

    def read_data(self):
        return self._in(self.base) & 0xFF

    def read_status(self):
        return self._in(self.base + 1) & 0xFF

    def write_control(self, v):
        self._ctl = v & 0xDF
        self._out(self.base + 2, self._ctl | self._c5)

    def read_control(self):
        return self._in(self.base + 2) & 0xFF


# ---- the simulated LapLink cable

class FakeCable:
    """Two ports joined like the LapLink cable (laplink-ra-parallel.md §2): D0..D3 -> peer S3..S6, D4 -> peer S7 (BUSY,
    read inverted). Status bits 0..2 read 1, as on many real ports, so a missing mask shows. Every data
    write is recorded in port.log when port.record is set."""

    def __init__(self, data=0xFF):
        self.cond = threading.Condition()
        self.a = FakePort(self, data)
        self.b = FakePort(self, data)
        self.a.peer, self.b.peer = self.b, self.a


class FakePort(ParPort):
    def __init__(self, cable, data):
        self.cable = cable
        self.data = data
        self.control = 0x0C
        self.peer = None
        self.record = False
        self.log = []
        self.claimed = False

    def claim(self):
        self.claimed = True

    def release(self):
        self.claimed = False

    def write_data(self, v):
        with self.cable.cond:
            self.data = v & 0xFF
            if self.record:
                self.log.append(self.data)
            self.cable.cond.notify_all()

    def read_data(self):
        return self.data

    def write_control(self, v):
        self.control = v & 0xFF

    def read_control(self):
        return self.control

    def read_status(self):
        d = self.peer.data
        return ((d & 0x0F) << 3) | (0 if d & 0x10 else 0x80) | 0x07

    def wait_status(self, mask, want, timeout, idle=False, differ=False):
        end = time.perf_counter() + timeout
        with self.cable.cond:
            while True:
                s = self.read_status()
                if (s & mask == want) != differ:
                    return s
                left = end - time.perf_counter()
                if left <= 0:
                    return None
                self.cable.cond.wait(left)


def open_port(spec):
    """'parport:/dev/parport0' (Linux ppdev) or 'lpt:0x378' (Windows InpOut32)."""
    kind, _, arg = spec.partition(":")
    if kind == "parport":
        if not sys.platform.startswith("linux"):
            raise PortError("parport: ports are Linux ppdev devices; on Windows use lpt:0x378")
        return PpdevPort(arg or "/dev/parport0")
    if kind == "lpt":
        try:
            base = int(arg, 16) if arg else 0x378
        except ValueError:
            raise PortError(f"lpt:{arg}: give the port address in hex, e.g. lpt:0x378") from None
        return InpoutPort(base)
    raise PortError(f"{spec}: not a parallel port (parport:/dev/parportN or lpt:0x378)")


def realtime_hints():
    """Ask for scheduling that keeps us on the CPU inside a frame. Best effort, never required: returns
    what was applied. Linux: SCHED_FIFO (for this thread and threads started after it) and mlockall.
    Windows: HIGH_PRIORITY_CLASS. Busy-polling never happens while idle (ParPort.idle_nap), so FIFO does
    not starve the machine between frames."""
    done = []
    if sys.platform.startswith("linux"):
        if hasattr(os, "sched_setscheduler") and hasattr(os, "SCHED_FIFO"):
            try:
                prio = min(10, os.sched_get_priority_max(os.SCHED_FIFO))
                os.sched_setscheduler(0, os.SCHED_FIFO, os.sched_param(prio))
                done.append(f"SCHED_FIFO {prio}")
            except OSError:
                pass
        try:
            import ctypes
            libc = ctypes.CDLL(None, use_errno=True)
            if libc.mlockall(1 | 2) == 0:          # MCL_CURRENT | MCL_FUTURE
                done.append("mlockall")
        except (OSError, AttributeError):
            pass
    elif sys.platform == "win32":
        try:
            import ctypes
            k32 = ctypes.windll.kernel32
            if k32.SetPriorityClass(k32.GetCurrentProcess(), 0x80):
                done.append("HIGH_PRIORITY_CLASS")
        except (OSError, AttributeError):
            pass
    return done
