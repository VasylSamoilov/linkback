# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""A serial port's modem-control lines as the port has them: RTS and DTR read back from the port (not
only what we asked for), CTS DSR DCD RI as the other end drives them.

    read_lines(ser) -> {"rts", "dtr", "cts", "dsr", "cd", "ri": bool (a line not known is left out),
                        "set": ["rts", "dtr"] the outputs shown as set, not read back}

Linux, macOS, BSD: one TIOCMGET ioctl on the port's fd. Windows: IOCTL_SERIAL_GET_DTRRTS for the
outputs, GetCommModemStatus for the inputs. RFC 2217: the server's NOTIFY-MODEMSTATE for the inputs,
SET-CONTROL requests for DTR and RTS. Where the port cannot say (a pty, a driver that refuses the call,
a server that does not answer a request) the outputs are what we set, listed in "set".
"""
import struct
import sys
import time

LINES = ("rts", "dtr", "cts", "dsr", "cd", "ri")
OUTPUTS = ("rts", "dtr")

# TIOCM bits: the same values on Linux, macOS and the BSDs; the termios module's own where it has them
TIOCM_FALLBACK = {"DTR": 0x002, "RTS": 0x004, "CTS": 0x020, "CAR": 0x040, "RNG": 0x080, "DSR": 0x100}
TIOCM_NAMES = {"rts": "RTS", "dtr": "DTR", "cts": "CTS", "dsr": "DSR", "cd": "CAR", "ri": "RNG"}
# TIOCMGET where termios lacks it: Linux asm-generic/ioctls.h 0x5415; macOS and BSD sys/ttycom.h
# _IOR('t', 106, int) = 0x4004746a
TIOCMGET_FALLBACK = 0x5415 if sys.platform.startswith("linux") else 0x4004746a

# Windows (Windows SDK headers ntddser.h and devioctl.h; learn.microsoft.com "IOCTL_SERIAL_GET_DTRRTS" and
# "GetCommModemStatus function (winbase.h)"): IOCTL_SERIAL_GET_DTRRTS = CTL_CODE(FILE_DEVICE_SERIAL_PORT
# 0x1b, 30, METHOD_BUFFERED 0, FILE_ANY_ACCESS 0) = (0x1b << 16) | (30 << 2); its ULONG holds
# SERIAL_DTR_STATE 0x1 | SERIAL_RTS_STATE 0x2
IOCTL_SERIAL_GET_DTRRTS = 0x001B0078
SERIAL_DTR_STATE, SERIAL_RTS_STATE = 0x1, 0x2
MS_CTS_ON, MS_DSR_ON, MS_RING_ON, MS_RLSD_ON = 0x10, 0x20, 0x40, 0x80
ERROR_IO_PENDING = 997       # winerror.h
_kernel32 = None             # loaded once (the poll runs ten times a second)

# RFC 2217 (COM-PORT-OPTION 44): section 3 SET-CONTROL (client 5, server 105) values 7 "Request DTR Signal
# State", 10 "Request RTS Signal State"; 8/9 DTR on/off, 11/12 RTS on/off ("each command ... is
# acknowledged with a confirmation of the command and the actual value set"); section 4 NOTIFY-MODEMSTATE
# (server 107) bits 16 CTS, 32 DSR, 64 RI, 128 Receive Line Signal Detect (DCD)
RFC2217_REQUEST = {"dtr": 7, "rts": 10}
RFC2217_ANSWER = {8: ("dtr", True), 9: ("dtr", False), 11: ("rts", True), 12: ("rts", False)}
RFC2217_MODEMSTATE = {"cts": 16, "dsr": 32, "ri": 64, "cd": 128}
RFC2217_ASK_EVERY = 1.0      # seconds between requests (the poll runs ten times a second)
RFC2217_GIVE_UP = 3          # requests without an answer: the server does not answer that one


def read_lines(ser, kernel32=None):
    """The port's lines (see the module). kernel32: a stand-in for Windows' (tests)."""
    try:
        import serial.rfc2217 as rfc2217
    except ImportError:
        rfc2217 = None
    if rfc2217 is not None and isinstance(ser, rfc2217.Serial):
        return _rfc2217(ser)
    if getattr(ser, "_port_handle", None) is not None and (kernel32 is not None or sys.platform == "win32"):
        try:
            return _windows(ser._port_handle, kernel32)
        except OSError:
            return _as_set(ser)
    fd = getattr(ser, "fd", None)
    if isinstance(fd, int) and fd >= 0:
        try:
            return _posix(fd)
        except OSError:
            return _as_set(ser)
    return _as_set(ser)


def _as_set(ser):
    """RTS and DTR as we set them; the inputs where pyserial can read them."""
    out = {"set": list(OUTPUTS)}
    for k in LINES:
        try:
            out[k] = bool(getattr(ser, k))
        except Exception:              # noqa: BLE001 - not readable here (a pty, a closed port)
            pass
    return out


def tiocm_bit(name):
    import termios
    return getattr(termios, "TIOCM_" + name, TIOCM_FALLBACK[name])


def _posix(fd):
    import fcntl
    import termios
    req = getattr(termios, "TIOCMGET", TIOCMGET_FALLBACK)
    bits = struct.unpack("i", fcntl.ioctl(fd, req, struct.pack("i", 0)))[0]
    out = {k: bool(bits & tiocm_bit(TIOCM_NAMES[k])) for k in LINES}
    out["set"] = []
    return out


def _windows(handle, kernel32=None):
    global _kernel32
    import ctypes
    if kernel32 is None:
        if _kernel32 is None:
            _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            _kernel32.CreateEventW.restype = ctypes.c_void_p      # a HANDLE: 64 bits on 64-bit Windows
        k32 = _kernel32
    else:
        k32 = kernel32
    handle = ctypes.c_void_p(handle)

    class OVERLAPPED(ctypes.Structure):
        _fields_ = [("Internal", ctypes.c_void_p), ("InternalHigh", ctypes.c_void_p),
                    ("Offset", ctypes.c_uint32), ("OffsetHigh", ctypes.c_uint32), ("hEvent", ctypes.c_void_p)]

    def last_error():
        return ctypes.get_last_error() if hasattr(ctypes, "get_last_error") and kernel32 is None \
            else k32.GetLastError()
    stat = ctypes.c_uint32(0)                          # DWORD / ULONG: 32 bits on Windows
    if not k32.GetCommModemStatus(handle, ctypes.byref(stat)):
        raise OSError("GetCommModemStatus failed (%d)" % last_error())
    # pyserial opens the port overlapped: the request needs an OVERLAPPED and may complete later
    dtrrts, got = ctypes.c_uint32(0), ctypes.c_uint32(0)
    ov = OVERLAPPED()
    ov.hEvent = k32.CreateEventW(None, True, False, None)
    try:
        if not k32.DeviceIoControl(handle, IOCTL_SERIAL_GET_DTRRTS, None, 0, ctypes.byref(dtrrts),
                                   ctypes.sizeof(dtrrts), ctypes.byref(got), ctypes.byref(ov)):
            err = last_error()
            if err != ERROR_IO_PENDING or not k32.GetOverlappedResult(handle, ctypes.byref(ov), ctypes.byref(got),
                                                                       True):
                raise OSError("IOCTL_SERIAL_GET_DTRRTS refused (%d)" % err)
    finally:
        if ov.hEvent:
            k32.CloseHandle(ctypes.c_void_p(ov.hEvent))
    s, d = stat.value, dtrrts.value
    return {"rts": bool(d & SERIAL_RTS_STATE), "dtr": bool(d & SERIAL_DTR_STATE), "cts": bool(s & MS_CTS_ON),
            "dsr": bool(s & MS_DSR_ON), "ri": bool(s & MS_RING_ON), "cd": bool(s & MS_RLSD_ON), "set": []}


class Rfc2217Watch:
    """DTR and RTS read back over RFC 2217: SET-CONTROL requests (no waiting: the answer comes through
    pyserial's reader), and NOTIFY-MODEMSTATE polls for the inputs, at most once a second. Hooked on the
    client object's subnegotiation handler (pyserial itself unchanged): an answer to our request is
    taken, not handed on, so it cannot be mistaken for the answer to a SET-CONTROL pyserial waits for."""

    def __init__(self, ser):
        self.ser = ser
        self.state, self.read = {}, set()
        self.waiting, self.unanswered = {}, {k: 0 for k in OUTPUTS}
        self.last = 0.0
        handler = ser._telnet_process_subnegotiation

        def hook(sub):
            if self._answer(bytes(sub)):
                return
            handler(sub)
        ser._telnet_process_subnegotiation = hook

    def _answer(self, sub):
        import serial.rfc2217 as rfc2217
        if sub[0:1] != rfc2217.COM_PORT_OPTION or sub[1:2] != rfc2217.SERVER_SET_CONTROL or len(sub) < 3:
            return False
        name, on = RFC2217_ANSWER.get(sub[2], (None, None))
        if name is None:
            return False
        self.state[name] = on
        if self.waiting.pop(name, None) is None:
            return False                  # the answer to pyserial's own SET-CONTROL
        self.read.add(name)
        self.unanswered[name] = 0
        item = self.ser._rfc2217_options["control"]
        # pyserial waiting for the same value: hand it on too (it is the same news)
        return not (item.state is rfc2217.REQUESTED and item.value == sub[2:3])

    def poll(self):
        import serial.rfc2217 as rfc2217
        now = time.monotonic()
        if now - self.last >= RFC2217_ASK_EVERY:
            self.last = now
            for name in OUTPUTS:
                if name in self.waiting:
                    self.waiting.pop(name)
                    self.unanswered[name] += 1
                    if self.unanswered[name] >= RFC2217_GIVE_UP:
                        self.read.discard(name)
                if self.unanswered[name] < RFC2217_GIVE_UP:
                    self.waiting[name] = now
                    self.ser.rfc2217_send_subnegotiation(rfc2217.SET_CONTROL, bytes([RFC2217_REQUEST[name]]))
            self.ser.rfc2217_send_subnegotiation(rfc2217.NOTIFY_MODEMSTATE)    # as pyserial's poll_modem


def _rfc2217(ser):
    watch = getattr(ser, "_retroterm_lines", None)
    if watch is None:
        watch = ser._retroterm_lines = Rfc2217Watch(ser)
    watch.poll()
    out = {"set": [k for k in OUTPUTS if k not in watch.read]}
    for k in OUTPUTS:
        out[k] = watch.state[k] if k in watch.read else bool(getattr(ser, k))
    ms = ser._modemstate
    if ms is not None:
        out.update({k: bool(ms & bit) for k, bit in RFC2217_MODEMSTATE.items()})
    return out
