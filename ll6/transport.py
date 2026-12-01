# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""Byte transports for the LapLink 6 link: a real serial port (RTS/CTS on), or a DOSBox-X nullmodem socket.

Both give: write(bytes), read(timeout) -> bytes (b"" on timeout), set_carrier(bool), close().

The DOS host only runs its COM port as a modem (docs/protocols/laplink6-link.md §3): it starts the link while its DCD is
high. Through a null-modem cable the host's DCD is our DTR, so set_carrier() is DTR. Its CTS is our RTS and
must be high, or the host sends nothing.
"""
import select
import socket
import time


class SerialTransport:
    """A pyserial port (device path or pyserial URL), 8N1, hardware flow control, DTR and RTS on."""

    def __init__(self, device, baud=115200):
        import serial
        self.ser = serial.serial_for_url(device, baudrate=baud, bytesize=8, parity="N", stopbits=1,
                                         timeout=0, write_timeout=5, rtscts=True, xonxoff=False, dsrdtr=False)
        try:
            self.ser.dtr = True
            self.ser.rts = True
        except (OSError, ValueError, AttributeError):
            pass

    def write(self, data):
        import serial
        try:
            self.ser.write(data)
        except serial.SerialTimeoutException:
            raise ConnectionError("serial write blocked for 5 s: the host's RTS (our CTS) is low; is LOADRC "
                                  "running, and does the cable carry RTS/CTS?") from None

    def read(self, timeout):
        n = self.ser.in_waiting
        if n:
            return self.ser.read(n)
        self.ser.timeout = max(timeout, 0)
        b = self.ser.read(1)
        self.ser.timeout = 0
        if b and self.ser.in_waiting:
            b += self.ser.read(self.ser.in_waiting)
        return b

    def set_baud(self, rate):
        self.ser.baudrate = rate

    def set_carrier(self, on):
        try:
            self.ser.dtr = on
        except (OSError, ValueError, AttributeError):
            pass

    def close(self):
        self.ser.close()


class DosboxTransport:
    """DOSBox-X serial 'nullmodem' in non-transparent mode over TCP (directly or through a recording relay).

    The stream escapes FF as FF FF; FF xx with xx != FF is a line-state byte: bit 0 RTS, bit 1 DTR, bit 2 BREAK.
    The peer sees our RTS as its CTS and our DTR as its DSR. DOSBox-X presents DCD from the socket itself
    (high while connected when DOSBox is the nullmodem client), so set_carrier only changes DTR here."""

    def __init__(self, host, port, connect_timeout=30):
        end = time.monotonic() + connect_timeout
        while True:
            try:
                self.sock = socket.create_connection((host, port), timeout=5)
                break
            except OSError:
                if time.monotonic() > end:
                    raise
                time.sleep(0.5)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.sock.setblocking(False)
        self.raw = bytearray()
        self.lines = 0x03               # RTS and DTR on
        self.peer_lines = None          # the host's RTS/DTR as last reported
        self._send(bytes([0xFF, self.lines]))

    def _send(self, data):
        self.sock.setblocking(True)
        try:
            self.sock.sendall(data)
        finally:
            self.sock.setblocking(False)

    def write(self, data):
        self._send(bytes(data).replace(b"\xff", b"\xff\xff"))

    def read(self, timeout):
        r, _, _ = select.select([self.sock], [], [], max(timeout, 0))
        if not r:
            return b""
        data = self.sock.recv(65536)
        if not data:
            raise ConnectionError("DOSBox closed the nullmodem connection")
        self.raw += data
        out = bytearray()
        i = 0
        while i < len(self.raw):
            b = self.raw[i]
            if b != 0xFF:
                out.append(b)
                i += 1
                continue
            if i + 1 >= len(self.raw):
                break
            nb = self.raw[i + 1]
            if nb == 0xFF:
                out.append(0xFF)
            else:
                self.peer_lines = nb
            i += 2
        del self.raw[:i]
        return bytes(out)

    def set_carrier(self, on):
        self.lines = (self.lines | 0x02) if on else (self.lines & ~0x02)
        self._send(bytes([0xFF, self.lines]))

    def close(self):
        self.sock.close()


def open_transport(spec, baud=115200):
    """'dosbox:HOST:PORT' or a serial device / pyserial URL."""
    if spec.startswith("dosbox:"):
        _, host, port = spec.split(":", 2)
        return DosboxTransport(host or "127.0.0.1", int(port))
    return SerialTransport(spec, baud)
