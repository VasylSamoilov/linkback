# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""The client through SerialTransport (pyserial on a pty) against our server stack on the pty master."""
import io
import os
import select
import shutil
import tempfile
import threading
import time
import tty
import unittest

from llra.files import Palmtop
from llra.link import Link
from llra.server import FolderServer
from llra.session import Session
from llra.transport import SerialTransport


class FdTransport:
    def __init__(self, fd):
        self.fd = fd
        self.buf = bytearray()

    def write(self, data):
        os.write(self.fd, data)

    def read_byte(self, timeout):
        end = time.monotonic() + timeout
        while not self.buf:
            left = end - time.monotonic()
            if left <= 0:
                return None
            r, _, _ = select.select([self.fd], [], [], left)
            if r:
                self.buf += os.read(self.fd, 4096)
        return self.buf.pop(0)

    def drain(self):
        self.buf.clear()

    def send_break(self, duration=0.0):
        pass

    def set_baud(self, baud):
        pass

    def close(self):
        os.close(self.fd)


class Pty(unittest.TestCase):
    def test_serial_transport(self):
        master, slave = os.openpty()
        tty.setraw(master)
        name = os.ttyname(slave)
        folder = tempfile.mkdtemp(prefix="llra-pty-")
        try:
            payload = os.urandom(9000)
            with open(os.path.join(folder, "f.bin"), "wb") as f:
                f.write(payload)
            b = Session(Link(FdTransport(master)), "SERVER", server=FolderServer({"E": folder}))
            tb = threading.Thread(target=lambda: (b.connect(40), b.start_background()), daemon=True)
            tb.start()
            tp = SerialTransport(name, 19200)
            a = Session(Link(tp), "CLIENT")
            a.connect(40)
            end = time.monotonic() + 40
            while tb.is_alive() and time.monotonic() < end:     # keep A answering while B finishes
                a.serve()
                a.pump(0.1)
            self.assertEqual(a.link.baud, 115200)
            self.assertEqual(tp.ser.baudrate, 115200)          # set_baud reached the port
            out = io.BytesIO()
            Palmtop(a).read_file("E:\\F.BIN", out)
            self.assertEqual(out.getvalue(), payload)
            a.close()
            b.closed = True
            tp.close()
        finally:
            os.close(slave)
            shutil.rmtree(folder)


if __name__ == "__main__":
    unittest.main()
