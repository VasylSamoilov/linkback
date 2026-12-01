# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""Two instances of our own stack over a socket pair: A is the client, B serves a folder.

This covers the link (hello, T/R, collisions), the session (adverts, both connects, 1181 both ways, ACKs)
and the file requests end to end, without DOSBox."""
import io
import os
import random
import select
import shutil
import socket
import tempfile
import threading
import time
import unittest

from llra.files import DosError, Palmtop
from llra.link import Link
from llra.server import FolderServer
from llra.session import Session


class PipeTransport:
    def __init__(self, sock):
        self.sock = sock
        self.buf = bytearray()

    def write(self, data):
        self.sock.sendall(data)

    def read_byte(self, timeout):
        end = time.monotonic() + timeout
        while not self.buf:
            left = end - time.monotonic()
            if left <= 0:
                return None
            r, _, _ = select.select([self.sock], [], [], left)
            if r:
                d = self.sock.recv(65536)
                if not d:
                    raise ConnectionError("closed")
                self.buf += d
        return self.buf.pop(0)

    def drain(self):
        self.buf.clear()

    def send_break(self, duration=0.0):
        pass

    def set_baud(self, baud):
        pass

    def close(self):
        self.sock.close()


class Loop(unittest.TestCase):
    def test_client_and_server(self):
        folder = tempfile.mkdtemp(prefix="llra-loop-")
        try:
            self._run(folder)
        finally:
            shutil.rmtree(folder)

    def _run(self, folder):
        data = bytes(random.Random(1).randrange(256) for _ in range(20_000))
        with open(os.path.join(folder, "data.bin"), "wb") as f:
            f.write(data)
        a_sock, b_sock = socket.socketpair()
        a = Session(Link(PipeTransport(a_sock)), "CLIENT")
        b = Session(Link(PipeTransport(b_sock)), "SERVER", server=FolderServer({"E": folder}))
        errors = []

        def run_b():
            try:
                b.connect(30)
                b.start_background()
            except Exception as e:      # noqa: BLE001 - reported to the test thread
                errors.append(e)
        tb = threading.Thread(target=run_b, daemon=True)
        tb.start()
        a.connect(30)
        end = time.monotonic() + 30
        while tb.is_alive() and time.monotonic() < end:     # keep A answering while B finishes
            a.serve()
            a.pump(0.1)
        self.assertFalse(errors, errors)
        self.assertEqual(a.peer_drives, {"E": "E:\\"})
        self.assertEqual(b.peer_drives, {})
        pt = Palmtop(a)
        self.assertEqual([e.name for e in pt.listdir("E:\\")], ["DATA.BIN"])
        out = io.BytesIO()
        pt.read_file("E:\\DATA.BIN", out)
        self.assertEqual(out.getvalue(), data)
        pt.mkdir("E:\\D")
        pt.write_file("E:\\D\\COPY.BIN", io.BytesIO(data[::-1]))
        self.assertEqual(open(os.path.join(folder, "d", "copy.bin"), "rb").read(), data[::-1])
        pt.rename("E:\\D\\COPY.BIN", "E:\\D\\MOVED.BIN")
        self.assertEqual(pt.getattr("E:\\D\\MOVED.BIN")[1], len(data))
        pt.delete("E:\\D\\*.*")
        pt.rmdir("E:\\D")
        with self.assertRaises(DosError):
            pt.getattr("E:\\D")
        free, total = pt.diskfree("E")
        self.assertGreater(total, 0)
        a.close()
        b.closed = True
        a_sock.close()
        b_sock.close()


class LoopFeatures(unittest.TestCase):
    """Compression both ways, a print job, and the cable password, between two of our stacks."""

    def pair(self, folder, **kw):
        a_sock, b_sock = socket.socketpair()
        a = Session(Link(PipeTransport(a_sock)), "CLIENT", compress=kw.get("a_compress", False),
                    password=kw.get("a_password", ""))
        srv = FolderServer({"E": folder})
        srv.printers = kw.get("printers", {})
        b = Session(Link(PipeTransport(b_sock)), "SERVER", server=srv, compress=kw.get("b_compress", False),
                    require_password=kw.get("b_require", ""))
        errors = []

        def run_b():
            try:
                b.connect(30)
                b.start_background()
            except Exception as e:      # noqa: BLE001
                errors.append(e)
        tb = threading.Thread(target=run_b, daemon=True)
        tb.start()
        a_err = None
        try:
            a.connect(30)
        except Exception as e:          # noqa: BLE001
            a_err = e
        end = time.monotonic() + 30
        while tb.is_alive() and time.monotonic() < end and not a.closed:
            try:
                a.serve()
                a.pump(0.1)
            except Exception:           # noqa: BLE001
                break
        return a, b, a_err, (a_sock, b_sock)

    def test_compression_and_printing(self):
        folder = tempfile.mkdtemp(prefix="llra-loopc-")
        try:
            text = b"The quick brown fox jumps over the lazy dog. " * 200       # compressible
            with open(os.path.join(folder, "t.txt"), "wb") as f:
                f.write(text)
            printed = []
            a, b, err, socks = self.pair(folder, a_compress=True, b_compress=True,
                                         printers={0: printed.append})
            self.assertIsNone(err)
            self.assertTrue(a.compress_active and b.compress_active)
            pt = Palmtop(a)
            out = io.BytesIO()
            pt.read_file("E:\\T.TXT", out)
            self.assertEqual(out.getvalue(), text)
            pt.write_file("E:\\BACK.TXT", io.BytesIO(text[::-1]))
            self.assertEqual(open(os.path.join(folder, "back.txt"), "rb").read(), text[::-1])
            job = b"\x1bE" + "Друк\r\n".encode("cp866") * 50 + b"\x0c"
            pt.print_data(job, 0)
            self.assertEqual(b"".join(printed), job)
            a.close()
            b.closed = True
            for s in socks:
                s.close()
        finally:
            shutil.rmtree(folder)

    def test_wrong_password(self):
        folder = tempfile.mkdtemp(prefix="llra-loopp-")
        try:
            a, b, err, socks = self.pair(folder, a_password="nope", b_require="Secret")
            self.assertIsNotNone(err)
            self.assertIn("password", str(err))
            b.closed = True
            for s in socks:
                s.close()
        finally:
            shutil.rmtree(folder)

    def test_right_password_any_case(self):
        folder = tempfile.mkdtemp(prefix="llra-loopq-")
        try:
            a, b, err, socks = self.pair(folder, a_password="secret", b_require="SeCrEt")
            self.assertIsNone(err)
            self.assertFalse(a.compress_active)
            a.close()
            b.closed = True
            for s in socks:
                s.close()
        finally:
            shutil.rmtree(folder)


if __name__ == "__main__":
    unittest.main()
