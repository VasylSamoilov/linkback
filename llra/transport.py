# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""Byte transports for the LLRA link: a real serial port, or a DOSBox-X nullmodem socket.

Both give: write(bytes), read_byte(timeout) -> int or None, send_break(), set_baud(n), close().
The parallel cable is a framed transport of its own (llra/parallel.py); open_transport picks it too.
"""
import select
import socket
import time


class SerialTransport:
    """A pyserial port (device path or pyserial URL), 8N1, no flow control, DTR and RTS on."""

    def __init__(self, device, baud=19200):
        import serial
        self.ser = serial.serial_for_url(device, baudrate=baud, bytesize=8, parity="N", stopbits=1,
                                         timeout=0, rtscts=False, xonxoff=False, dsrdtr=False)
        try:
            self.ser.dtr = True
            self.ser.rts = True
        except (OSError, ValueError, AttributeError):
            pass
        self.buf = bytearray()

    def write(self, data):
        self.ser.write(data)
        self.ser.flush()

    def read_byte(self, timeout):
        end = time.monotonic() + timeout
        while not self.buf:
            n = self.ser.in_waiting
            if n:
                self.buf += self.ser.read(n)
                break
            left = end - time.monotonic()
            if left <= 0:
                return None
            self.ser.timeout = min(left, 0.05)
            b = self.ser.read(1)
            self.ser.timeout = 0
            if b:
                self.buf += b
        return self.buf.pop(0)

    def drain(self):
        self.buf.clear()
        self.ser.reset_input_buffer()

    def send_break(self, duration=0.05):
        self.ser.send_break(duration)

    def set_baud(self, baud):
        self.ser.baudrate = baud

    def close(self):
        self.ser.close()


class DosboxTransport:
    """DOSBox-X serial 'nullmodem' in non-transparent mode over TCP.

    The stream escapes FF as FF FF; FF xx with xx != FF is a line-state byte: bit 0 RTS, bit 1 DTR,
    bit 2 BREAK. The emulated UART ignores the baud rate, so set_baud does nothing."""

    LINES = 0x03            # RTS and DTR on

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
        self.buf = bytearray()
        self.breaks = 0
        self._send(bytes([0xFF, self.LINES]))

    def _send(self, data):
        self.sock.setblocking(True)
        try:
            self.sock.sendall(data)
        finally:
            self.sock.setblocking(False)

    def write(self, data):
        self._send(bytes(data).replace(b"\xff", b"\xff\xff"))

    def _fill(self, timeout):
        r, _, _ = select.select([self.sock], [], [], max(timeout, 0))
        if not r:
            return False
        data = self.sock.recv(65536)
        if not data:
            raise ConnectionError("DOSBox closed the nullmodem connection")
        self.raw += data
        i = 0
        while i < len(self.raw):
            b = self.raw[i]
            if b != 0xFF:
                self.buf.append(b)
                i += 1
                continue
            if i + 1 >= len(self.raw):
                break
            nb = self.raw[i + 1]
            if nb == 0xFF:
                self.buf.append(0xFF)
            elif nb & 4:
                self.breaks += 1
            i += 2
        del self.raw[:i]
        return True

    def read_byte(self, timeout):
        end = time.monotonic() + timeout
        while not self.buf:
            left = end - time.monotonic()
            if left <= 0:
                return None
            self._fill(left)
        return self.buf.pop(0)

    def drain(self):
        while self._fill(0):
            pass
        self.buf.clear()

    def send_break(self, duration=0.05):
        self._send(bytes([0xFF, self.LINES | 4]))
        time.sleep(duration)
        self._send(bytes([0xFF, self.LINES]))

    def set_baud(self, baud):
        pass

    def close(self):
        self.sock.close()


def open_transport(spec, baud=19200):
    """'dosbox:HOST:PORT', a parallel port ('parport:/dev/parport0' on Linux, 'lpt:0x378' on Windows;
    llra/parallel.py) or a serial device / pyserial URL."""
    if spec.startswith(("parport:", "lpt:")):
        from .parallel import open_parallel
        return open_parallel(spec)
    if spec.startswith("dosbox:"):
        _, host, port = spec.split(":", 2)
        return DosboxTransport(host or "127.0.0.1", int(port))
    return SerialTransport(spec, baud)
