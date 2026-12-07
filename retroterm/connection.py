# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""Lines to talk over. Every connection is a transfer Channel (read(n, timeout) -> bytes, b"" on timeout;
write(data); flush_input()) plus close() and hangup().

    /dev/ttyUSB0, COM1           a serial port (pyserial): baud, framing 8N1/7E1/..., flow (retroterm.flow.FLOWS:
                                 none rtscts dsrdtr xonxoff rtscts+xonxoff dsrdtr+xonxoff)
    rfc2217://host:port, socket://host:port, loop://   pyserial URLs
    telnet:HOST[:PORT], telnet://HOST[:PORT], HOST:PORT   Telnet (retroterm/telnet.py), port 23 by default
    dosbox:HOST:PORT             a DOSBox-X serial nullmodem port (llra.transport.DosboxTransport)
    exec:COMMAND                 a local program in a pty (a shell, ssh, a test BBS)

XON/XOFF on a line without a UART (exec, Telnet, DOSBox, socket://, loop://) is ours: SoftFlowConnection.
Every line can suspend its XON/XOFF for a binary transfer (flow_suspend(True), see transfer.send).
"""
import os
import re
import select
import shlex
import signal
import socket
import threading
import time

from .flow import XOFF, XON, flow_label, flow_parts, parse_flow

FRAMING = re.compile(r"^([5-8])([NEOMS])([12]|1\.5)$", re.I)
SLICE = 0.05        # the longest a read waits inside its lock: close() from another thread waits no longer
CLOSE_WAIT = 1.0    # how long close() waits for a write held by flow control (after cancelling it)


def _slice(timeout, end):
    """The wait for one step of a read: the whole timeout when short, else up to SLICE of what is left."""
    if timeout <= SLICE:
        return max(0.0, timeout)
    return max(0.0, min(end - time.monotonic(), SLICE))


def _locked_close(rlock, wlock, close):
    """close() once a running read has returned (reads wait at most SLICE) and a running write has (it
    was cancelled; CLOSE_WAIT at most, then the write fails on the closed line)."""
    with rlock:
        got = wlock.acquire(timeout=CLOSE_WAIT)
        try:
            close()
        finally:
            if got:
                wlock.release()


PARITY_LETTER = {"N": "none", "E": "even", "O": "odd", "M": "mark", "S": "space"}
LETTER = {v: k for k, v in PARITY_LETTER.items()}


class Connection:
    name = "?"
    is_modem_line = False
    kind = "?"
    target = ""

    def line_info(self):
        """The line parameters for the status and the transfer log: type (serial, rfc2217, socket,
        loop, telnet, dosbox, exec), target, and where they apply baud, data_bits, parity, stop_bits,
        flow, soft_parity, telnet_binary."""
        return {"type": self.kind, "target": self.target}

    @property
    def seven_bit(self):
        return (self.line_info().get("data_bits") or 8) < 8

    def read(self, n, timeout):
        raise NotImplementedError

    def write(self, data):
        raise NotImplementedError

    def flush_input(self):
        while self.read(65536, 0):
            pass

    def hangup(self):
        self.close()

    def close(self):
        pass

    def describe(self):
        return self.name

    def flow_probe(self):
        """For retroterm.flow.FlowMonitor: the flow control and what can be read of its state."""
        return {"flow": self.line_info().get("flow") or "none", "ser": None, "soft": None}

    def flow_suspend(self, on):
        """Suspend (True) or restore (False) XON/XOFF for a transfer; -> whether there was one."""
        return False


class SerialConnection(Connection):
    is_modem_line = True

    def __init__(self, device, baud=19200, framing="8N1", flow="none"):
        import serial
        m = FRAMING.match(framing)
        if not m:
            raise ValueError(f"framing {framing!r}: give e.g. 8N1, 7E1")
        flow = parse_flow(flow)
        bits, parity, stop = int(m.group(1)), m.group(2).upper(), float(m.group(3))
        # another thread may close the port (hang up, reconnect, session close) or change its settings
        # while the reader reads: lock = reads and settings, wlock = writes; closed = close() has begun
        self.lock, self.wlock, self.closed = threading.Lock(), threading.Lock(), False
        self.uart = not device.startswith(("socket://", "loop://"))     # else XON/XOFF is ours (open_connection)
        hw, soft = flow_parts(flow) if self.uart else (None, False)
        if hw and soft and device.startswith("rfc2217://"):
            raise ValueError("an RFC 2217 port takes one flow control, %s or XON/XOFF, not both (pyserial's "
                             "rfc2217 client refuses them together)" % flow_label(hw))
        self.ser = serial.serial_for_url(device, baudrate=baud, bytesize=bits, parity=parity,
                                         stopbits=stop if stop != 1.5 else serial.STOPBITS_ONE_POINT_FIVE,
                                         timeout=0, rtscts=hw == "rtscts", xonxoff=soft, dsrdtr=hw == "dsrdtr")
        try:
            self.ser.dtr = True
            self.ser.rts = True
        except (OSError, ValueError, AttributeError):
            pass
        self.name = f"{device} {baud} {framing.upper()}" + (f" {flow}" if flow != "none" else "")
        self.is_modem_line = not device.startswith(("socket://", "rfc2217://", "loop://"))
        self.kind = device.split("://", 1)[0] if "://" in device else "serial"
        self.target = device
        self.bits, self.parity, self.stop, self.flow = bits, PARITY_LETTER[parity], stop, flow
        self.writing = 0              # bytes in a write() still running (the flow monitor's "data to send")
        self.suspended = False

    def line_info(self):
        return {"type": self.kind, "target": self.target, "baud": self.ser.baudrate, "data_bits": self.bits,
                "parity": self.parity, "stop_bits": self.stop, "flow": self.flow}

    def flow_probe(self):
        hw, soft = flow_parts(self.flow)
        return {"flow": self.flow if self.uart else "none", "ser": self.ser,
                "soft": "driver" if soft and self.uart else None, "suspended": self.suspended,
                "writing": self.writing}

    def flow_suspend(self, on):
        if not (self.uart and flow_parts(self.flow)[1]):
            return False
        with self.lock:
            self.ser.xonxoff = not on
        self.suspended = bool(on)
        return True

    def _closed_error(self, e):
        """pyserial failing because the port was closed under it (its fd None: TypeError, AttributeError;
        PortNotOpenError) -> ConnectionError("line closed"); any other failure stays as it is."""
        if self.closed or not getattr(self.ser, "is_open", False):
            return ConnectionError("line closed")
        return None

    def read(self, n, timeout):
        import serial
        end = time.monotonic() + max(0.0, timeout)
        while True:
            with self.lock:
                if self.closed:
                    raise ConnectionError("line closed")
                try:
                    t = _slice(timeout, end)
                    if self.ser.timeout != t:
                        self.ser.timeout = t
                    first = self.ser.read(1)
                    if first:
                        more = self.ser.in_waiting
                        return first + (self.ser.read(min(more, n - 1)) if more and n > 1 else b"")
                except (TypeError, AttributeError, ValueError, serial.SerialException) as e:
                    raise self._closed_error(e) or e
            if time.monotonic() >= end:
                return b""

    def write(self, data):
        import serial
        with self.wlock:
            if self.closed:
                raise ConnectionError("line closed")
            self.writing = len(data)
            try:
                if os.name == "posix" and self.uart and flow_parts(self.flow)[0] == "dsrdtr":
                    self._write_dsr(bytes(data))
                else:
                    self.ser.write(data)
            except (TypeError, AttributeError, ValueError, serial.SerialException) as e:
                raise self._closed_error(e) or e
            finally:
                self.writing = 0
            if self.closed:
                raise ConnectionError("line closed")     # cancelled by close(): not all of it was sent

    def _write_dsr(self, data):
        """DSR/DTR: termios has none, pyserial on Linux only keeps DTR; we send while DSR is high, in
        small pieces so a drop holds the rest (the driver's queue may still empty what it has)."""
        view = memoryview(data)
        while view:
            while flow_parts(self.flow)[0] == "dsrdtr" and not self.ser.dsr:     # flow changed live: no wait
                if self.closed:
                    raise ConnectionError("line closed")
                time.sleep(0.01)
            k = self.ser.write(view[:16]) or 0
            view = view[k:]
            self.writing = len(view)

    def flush_input(self):
        import serial
        with self.lock:
            try:
                self.ser.reset_input_buffer()
            except (TypeError, AttributeError, ValueError, serial.SerialException) as e:
                raise self._closed_error(e) or e

    def hangup(self):
        """Drop DTR for a second: a modem set to &D2 hangs up."""
        try:
            self.ser.dtr = False
            time.sleep(1.0)
            self.ser.dtr = True
        except (OSError, ValueError, AttributeError, TypeError):
            pass

    def modem_lines(self):
        """The modem-control lines as the port has them (retroterm.modemlines.read_lines); None on a line
        without them (socket://) or a closed one."""
        from .modemlines import read_lines
        if self.closed or self.kind not in ("serial", "rfc2217", "loop"):
            return None
        if self.kind == "rfc2217":
            return read_lines(self.ser)       # over the network, answers come later: not under the read lock
        # under the write lock (close() takes it too): the read lock is the reader's nearly all the time;
        # a write held by flow control keeps the last reading
        if not self.wlock.acquire(timeout=0.02):
            return getattr(self, "_lines", None)
        try:
            self._lines = None if self.closed else read_lines(self.ser)
            return self._lines
        finally:
            self.wlock.release()

    def send_break(self, ms=250):
        """BREAK for ms milliseconds: the port's break condition on, then off (RFC 2217: SET-CONTROL
        BREAK on/off); nothing else is sent meanwhile."""
        import serial
        if self.kind not in ("serial", "rfc2217"):
            raise ValueError("this line (%s) has no BREAK" % self.kind)
        if not self.wlock.acquire(timeout=CLOSE_WAIT):
            raise ValueError("BREAK not sent: a write is held (flow control)")
        try:
            if self.closed:
                raise ConnectionError("line closed")
            try:
                self.ser.break_condition = True
                try:
                    time.sleep(ms / 1000.0)
                finally:
                    self.ser.break_condition = False
            except (TypeError, AttributeError, ValueError, serial.SerialException) as e:
                raise self._closed_error(e) or e
        finally:
            self.wlock.release()

    def set_baud(self, baud):
        with self.lock:
            self.ser.baudrate = baud

    def reconfigure(self, baud=None, framing=None, flow=None):
        """New line parameters on the open port (pyserial applies them at once; DTR stays up, so a
        modem call is kept). Everything is checked before anything is applied (ValueError). A flow
        control switched off is off at once: the driver's RTS/CTS and XON/XOFF (output held by them goes
        on), our DSR/DTR wait, a transfer's XON/XOFF suspension."""
        m = FRAMING.match(framing) if framing else None
        if framing and not m:
            raise ValueError(f"framing {framing!r}: give e.g. 8N1, 7E1")
        flow = parse_flow(flow) if flow else None
        if flow and self.target.startswith("rfc2217://") and all(flow_parts(flow)):
            raise ValueError("an RFC 2217 port takes one flow control, %s or XON/XOFF, not both (pyserial's "
                             "rfc2217 client refuses them together)" % flow_label(flow_parts(flow)[0]))
        with self.lock:
            if self.closed:
                raise ConnectionError("line closed")
            saved = self.ser.get_settings()
            ours = self.bits, self.parity, self.stop, self.flow, self.suspended
            try:
                self._reconfigure(baud, m, flow)
            except Exception as e:
                self.bits, self.parity, self.stop, self.flow, self.suspended = ours
                try:
                    self.ser.apply_settings(saved)      # the port refused one: all as they were
                except Exception:                   # noqa: BLE001 - the first error is the news
                    pass
                if isinstance(e, (OSError, ValueError, ConnectionError)):
                    raise
                raise OSError("the port refused the settings: %s" % e) from e     # termios.error

    def _reconfigure(self, baud, m, flow):
        import serial
        if baud:
            self.ser.baudrate = int(baud)
        if m:
            bits, parity, stop = int(m.group(1)), m.group(2).upper(), float(m.group(3))
            self.ser.bytesize, self.ser.parity = bits, parity
            self.ser.stopbits = stop if stop != 1.5 else serial.STOPBITS_ONE_POINT_FIVE
            self.bits, self.parity, self.stop = bits, PARITY_LETTER[parity], stop
        if flow:
            hw, soft = flow_parts(flow) if self.uart else (None, False)
            suspended = self.suspended and soft
            self.ser.rtscts, self.ser.xonxoff, self.ser.dsrdtr = hw == "rtscts", soft and not suspended, \
                hw == "dsrdtr"
            self.flow, self.suspended = flow, bool(suspended)
        self.name = "%s %d %d%s%g" % (self.target, self.ser.baudrate, self.bits, LETTER[self.parity], self.stop) + \
            (f" {self.flow}" if self.flow != "none" else "")

    def close(self):
        self.closed = True
        try:
            getattr(self.ser, "cancel_write", lambda: None)()     # a write held by flow control returns
        except (OSError, TypeError, AttributeError, ValueError):
            pass
        _locked_close(self.lock, self.wlock, self.ser.close)


class DosboxConnection(Connection):
    """A DOSBox-X nullmodem socket, through llra's transport (FF escaping, line-state bytes)."""

    def __init__(self, host, port):
        from llra.transport import DosboxTransport
        self.lock, self.wlock, self.closed = threading.Lock(), threading.Lock(), False   # as SerialConnection
        self.tp = DosboxTransport(host or "127.0.0.1", int(port))
        self.name = f"dosbox {host}:{port}"
        self.kind, self.target = "dosbox", f"{host}:{port}"

    def read(self, n, timeout):
        tp = self.tp
        end = time.monotonic() + max(0.0, timeout)
        while True:
            with self.lock:
                if self.closed:
                    raise ConnectionError("line closed")
                try:
                    if not tp.buf:
                        tp._fill(_slice(timeout, end))
                        while tp._fill(0) and len(tp.buf) < n:
                            pass
                except (OSError, ValueError) as e:      # select on a closed socket: ValueError
                    if self.closed:
                        raise ConnectionError("line closed") from e
                    raise
                if tp.buf:
                    out = bytes(tp.buf[:n])
                    del tp.buf[:n]
                    return out
            if time.monotonic() >= end:
                return b""

    def write(self, data):
        with self.wlock:
            if self.closed:
                raise ConnectionError("line closed")
            try:
                self.tp.write(data)
            except (OSError, ValueError) as e:
                if self.closed:
                    raise ConnectionError("line closed") from e
                raise

    def flush_input(self):
        with self.lock:
            if self.closed:
                raise ConnectionError("line closed")
            self.tp.drain()

    def send_break(self, ms=250):
        """BREAK as the nullmodem's line-state byte (bit 2), held ms milliseconds."""
        if not self.wlock.acquire(timeout=CLOSE_WAIT):
            raise ValueError("BREAK not sent: a write is held")
        try:
            if self.closed:
                raise ConnectionError("line closed")
            self.tp.send_break(ms / 1000.0)
        finally:
            self.wlock.release()

    def close(self):
        self.closed = True
        try:
            self.tp.sock.shutdown(socket.SHUT_RDWR)      # a send waiting for the peer returns
        except (OSError, ValueError):
            pass
        _locked_close(self.lock, self.wlock, self.tp.close)


class ExecConnection(Connection):
    """A local program on a pty (raw: no echo, no line discipline changes to the bytes)."""

    def __init__(self, command, env=None, size=(80, 25)):
        import fcntl
        import pty
        import struct
        import termios
        argv = shlex.split(command) if isinstance(command, str) else list(command)
        pid, fd = pty.fork()
        if pid == 0:
            for k, v in (env or {}).items():
                os.environ[k] = v
            os.environ["COLUMNS"], os.environ["LINES"] = str(size[0]), str(size[1])
            try:
                os.execvp(argv[0], argv)
            finally:
                os._exit(127)
        self.pid, self.fd = pid, fd
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", size[1], size[0], 0, 0))
        self.name = f"exec {argv[0]}"
        self.kind, self.target = "exec", " ".join(argv)
        self.closed = False               # the program ended
        self.shut = False                 # close() has begun (from any thread)
        self.lock = threading.Lock()      # writes
        self.rlock = threading.Lock()     # reads: close() waits for a running one (SLICE at most)

    def read(self, n, timeout):
        end = time.monotonic() + max(0.0, timeout)
        while True:
            with self.rlock:
                if self.shut:
                    raise ConnectionError("line closed")
                if self.closed:
                    raise ConnectionError("the program ended")
                r, _, _ = select.select([self.fd], [], [], _slice(timeout, end))
                if r:
                    try:
                        data = os.read(self.fd, n)
                    except OSError:
                        data = b""
                    if not data:
                        self.closed = True
                        raise ConnectionError("line closed" if self.shut else "the program ended")
                    return data
            if time.monotonic() >= end:
                return b""

    def write(self, data):
        with self.lock:
            view = memoryview(bytes(data))
            while view:
                if self.shut:
                    raise ConnectionError("line closed")
                try:
                    k = os.write(self.fd, view)
                except BlockingIOError:
                    select.select([], [self.fd], [], SLICE)
                    continue
                except OSError as e:
                    if self.shut:
                        raise ConnectionError("line closed") from e
                    raise
                view = view[k:]

    def _close_fd(self):
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None

    def close(self):
        self.shut = True
        if self.pid:
            try:
                os.kill(self.pid, signal.SIGHUP)
            except ProcessLookupError:
                pass
            try:
                for _ in range(20):
                    if os.waitpid(self.pid, os.WNOHANG)[0]:
                        break
                    time.sleep(0.05)
                else:
                    os.kill(self.pid, signal.SIGKILL)
                    os.waitpid(self.pid, 0)
            except (ChildProcessError, ProcessLookupError):
                pass
            self.pid = None
        _locked_close(self.rlock, self.lock, self._close_fd)     # once, and not under a running read


class ParityConnection(Connection):
    """Parity in software over a line that has none of its own (a pty, Telnet, DOSBox, socket://):
    bit 7 of what we send is the parity bit, bit 7 of what arrives is dropped. The line is then a
    7-bit one, as a 7E1 serial port."""

    def __init__(self, conn, parity):
        from .transfer.common import ParityChannel
        self.conn = conn
        self.ch = ParityChannel(conn, parity)
        self.parity = parity
        self.name = f"{conn.describe()} parity {parity} (software)"
        self.is_modem_line = conn.is_modem_line

    def read(self, n, timeout):
        return self.ch.read(n, timeout)

    def write(self, data):
        self.ch.write(data)

    def flush_input(self):
        self.conn.flush_input()

    def hangup(self):
        self.conn.hangup()

    def close(self):
        self.conn.close()

    @property
    def parity_errors(self):
        return self.ch.parity_errors

    def line_info(self):
        info = dict(self.conn.line_info())
        info.update(data_bits=7, parity=self.parity, soft_parity=True)
        info.setdefault("stop_bits", 1)
        return info

    def flow_probe(self):
        return self.conn.flow_probe() if hasattr(self.conn, "flow_probe") else Connection.flow_probe(self)

    def flow_suspend(self, on):
        return self.conn.flow_suspend(on) if hasattr(self.conn, "flow_suspend") else False

    def __getattr__(self, name):
        return getattr(self.conn, name)


class SoftFlowConnection(Connection):
    """XON/XOFF done by us, on a line without a UART of its own (a pty, Telnet, DOSBox, socket://): DC3
    (13h) received pauses what we send until DC1 (11h); both are taken out of what arrives, as a
    driver's IXON does. While a write waits it reads the line itself (the reader may be the same
    thread), keeping the data for read(). flow_suspend(True) passes everything as it is (a binary
    transfer); override() resumes without DC1 (as Qmodem's "^Q-Override and Continue")."""

    def __init__(self, conn, flow="xonxoff"):
        self.conn = conn
        self.flow = parse_flow(flow)
        self.name = conn.describe() + " xon/xoff (software)"
        self.is_modem_line = getattr(conn, "is_modem_line", False)
        self.paused, self.paused_since, self.suspended = False, None, False
        self.writing = 0
        self.rx = bytearray()
        self.lock = threading.Lock()

    def _filter(self, data):
        if self.suspended or not data or (XON not in data and XOFF not in data):
            return data
        out = bytearray()
        for c in data:
            if c == XOFF:
                if not self.paused:
                    self.paused, self.paused_since = True, time.monotonic()
            elif c == XON:
                self.paused, self.paused_since = False, None
            else:
                out.append(c)
        return bytes(out)

    def read(self, n, timeout):
        with self.lock:
            if self.rx:
                out = bytes(self.rx[:n])
                del self.rx[:n]
                return out
        end = time.monotonic() + max(0.0, timeout)
        while True:
            with self.lock:
                data = self._filter(self.conn.read(n, max(0.0, min(end - time.monotonic(), 0.05))))
            if data or time.monotonic() >= end:
                return data

    def write(self, data):
        view = memoryview(bytes(data))
        while view:
            while self.paused and not self.suspended:
                self.writing = len(view)
                with self.lock:
                    self.rx += self._filter(self.conn.read(4096, 0.05))
            self.writing = len(view)
            self.conn.write(view[:64])
            view = view[64:]
        self.writing = 0

    def override(self):
        self.paused, self.paused_since = False, None

    def flush_input(self):
        self.rx.clear()
        self.conn.flush_input()

    def hangup(self):
        self.conn.hangup()

    def close(self):
        self.paused = False
        self.conn.close()

    def line_info(self):
        info = dict(self.conn.line_info())
        info.update(flow=self.flow, soft_flow=True)
        return info

    @property
    def seven_bit(self):
        return bool(getattr(self.conn, "seven_bit", False))

    def flow_probe(self):
        return {"flow": "xonxoff", "ser": None, "soft": "ours", "paused": self.paused,     # no RTS/CTS lines here
                "paused_since": self.paused_since, "suspended": self.suspended, "writing": self.writing}

    def flow_suspend(self, on):
        self.suspended = bool(on)
        if on:
            self.override()
        return True

    def __getattr__(self, name):
        return getattr(self.conn, name)


HOSTPORT = re.compile(r"^(\[[^\]]+\]|[A-Za-z0-9.\-]+):(\d+)$")


def framing_with_parity(framing, parity):
    """8N1 + parity "even" -> 7E1 (parity on a serial port: 7 data bits, as old devices use it);
    a framing that already names a parity keeps its data bits."""
    m = FRAMING.match(framing)
    if not m:
        raise ValueError(f"framing {framing!r}: give e.g. 8N1, 7E1")
    if parity is None:
        return framing.upper()
    if parity not in LETTER:
        raise ValueError("parity: none, even, odd, mark or space")
    bits = m.group(1)
    if parity != "none" and m.group(2).upper() == "N" and bits == "8":
        bits = "7"
    if parity == "none" and m.group(2).upper() != "N" and bits == "7":
        bits = "8"
    return f"{bits}{LETTER[parity]}{m.group(3)}"


def open_connection(spec, baud=19200, framing="8N1", flow="none", term_type="ANSI", size=(80, 25), env=None,
                    parity=None):
    """parity (none even odd mark space) overrides the framing's parity letter. On a serial port and
    rfc2217:// the port does it (with 7 data bits unless the framing says 8, e.g. 8E1); on any other
    line it is done in software (ParityConnection)."""
    framing = framing_with_parity(framing, parity)
    par = PARITY_LETTER[FRAMING.match(framing).group(2).upper()]
    conn = None
    if spec.startswith("exec:"):
        conn = ExecConnection(spec[5:], env=env, size=size)
    elif spec.startswith("dosbox:"):
        _, host, port = spec.split(":", 2)
        conn = DosboxConnection(host, port)
    elif spec.startswith(("telnet:", "telnet://")) or (HOSTPORT.match(spec) and not spec.upper().startswith("COM")):
        from .telnet import TelnetConnection
        rest = spec.split("://", 1)[1] if "://" in spec else spec[7:] if spec.startswith("telnet:") else spec
        host, _, port = rest.rpartition(":") if HOSTPORT.match(rest) else (rest, "", "23")
        conn = TelnetConnection(host.strip("[]"), int(port or 23), term_type=term_type, size=size)
    elif spec.startswith(("socket://", "loop://")):
        conn = SerialConnection(spec, baud, "8N1", flow)    # pyserial ignores the framing there
    else:
        return SerialConnection(spec, baud, framing, flow)
    if par != "none":
        conn = ParityConnection(conn, par)
    if flow_parts(flow)[1]:
        conn = SoftFlowConnection(conn, flow)    # no UART here: XON/XOFF is ours (outside the parity layer)
    return conn
