# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""Telnet (RFC 854) to a BBS, as a transfer Channel: option negotiation below the Channel, so the
terminal and the file transfers see clean 8-bit data.

We ask for BINARY both ways (RFC 856) and SUPPRESS-GO-AHEAD, accept the server's ECHO, and answer
TERMINAL-TYPE (RFC 1091) with our emulation's name and NAWS (RFC 1073) with the screen size. Everything
else is refused. A reply is sent only when an option's state changes, so negotiation cannot loop.
Received: IAC IAC -> FF, commands removed, CR NUL -> CR while the server is not in binary mode.
Sent: FF doubled; CR -> CR NUL while we are not in binary mode.
"""
import select
import socket
import struct
import threading

IAC, DONT, DO, WONT, WILL, SB, SE, NOP, GA = 255, 254, 253, 252, 251, 250, 240, 241, 249
BRK = 243                                    # RFC 854: "NVT character BRK"
BINARY, ECHO, SGA, TTYPE, NAWS = 0, 1, 3, 24, 31
WE_ACCEPT = {BINARY, SGA, TTYPE, NAWS}       # options we agree to perform (DO x -> WILL x)
HE_ACCEPT = {BINARY, ECHO, SGA}              # options we let the server perform (WILL x -> DO x)


class TelnetConnection:
    is_modem_line = False
    we_accept, he_accept = WE_ACCEPT, HE_ACCEPT     # a server (retroterm.host) has its own

    def __init__(self, host, port=23, term_type="ANSI", size=(80, 25), timeout=20, sock=None):
        self.sock = sock or socket.create_connection((host, port), timeout=timeout)
        try:
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass                              # not TCP (a socket pair in the tests)
        self.sock.setblocking(False)
        self.name = f"telnet {host}:{port}"
        self.term_type, self.size = term_type, size
        self.us, self.him = set(), set()     # options enabled on our side / the server's side
        self.lock = threading.Lock()         # sending
        self.rlock = threading.Lock()        # reading: close() waits for a running read (SLICE at most)
        self.state, self.sb = 0, bytearray()
        self.cr = False
        self.closed = False                  # the connection ended
        self.shut = False                    # close() has begun (from any thread)
        self._send_cmd(WILL, BINARY)
        self._send_cmd(DO, BINARY)
        self._send_cmd(DO, SGA)
        self.asked = {(WILL, BINARY), (DO, BINARY), (DO, SGA)}

    def describe(self):
        return self.name

    @classmethod
    def server(cls, sock, peer):
        """The server side of an accepted connection (retroterm.host): we echo and suppress go-ahead
        (WILL ECHO, WILL SGA, as a BBS does, RFC 857/858), BINARY both ways; the client's TERMINAL-TYPE
        and NAWS are not asked for."""
        c = cls.__new__(cls)
        c.sock = sock
        sock.setblocking(False)
        c.name = "telnet client %s:%d" % peer[:2]
        c.term_type, c.size = "ANSI", (80, 25)
        c.us, c.him = set(), set()
        c.lock, c.rlock = threading.Lock(), threading.Lock()
        c.state, c.sb = 0, bytearray()
        c.cr = False
        c.closed = c.shut = False
        c.we_accept, c.he_accept = {BINARY, SGA, ECHO}, {BINARY, SGA}
        c.asked = set()
        for cmd, opt in ((WILL, ECHO), (WILL, SGA), (WILL, BINARY), (DO, BINARY), (DO, SGA)):
            c._send_cmd(cmd, opt)
            c.asked.add((cmd, opt))
        return c

    def line_info(self):
        """For the status and the transfer log: BINARY in both directions or not."""
        return {"type": "telnet", "target": self.name.split(" ", 1)[1],
                "telnet_binary": BINARY in self.us and BINARY in self.him}

    seven_bit = False

    # ---- sending
    def _raw(self, data):
        with self.lock:
            if self.shut:
                raise ConnectionError("line closed")
            try:
                self.sock.setblocking(True)
                try:
                    self.sock.sendall(data)
                finally:
                    self.sock.setblocking(False)
            except (OSError, ValueError) as e:
                if self.shut:
                    raise ConnectionError("line closed") from e
                raise

    def _send_cmd(self, cmd, opt):
        self._raw(bytes([IAC, cmd, opt]))

    def write(self, data):
        data = bytes(data).replace(b"\xff", b"\xff\xff")
        if BINARY not in self.us:
            data = data.replace(b"\r", b"\r\0").replace(b"\r\0\n", b"\r\n")
        self._raw(data)

    # ---- negotiation
    def _negotiate(self, cmd, opt):
        if cmd in (DO, DONT):
            want = cmd == DO and opt in self.we_accept
            asked = (WILL if want else WONT, opt) in self.asked
            self.asked.discard((WILL, opt))
            self.asked.discard((WONT, opt))
            if want != (opt in self.us):
                (self.us.add if want else self.us.discard)(opt)
                if not asked:
                    self._send_cmd(WILL if want else WONT, opt)
            elif cmd == DO and not want and not asked:
                self._send_cmd(WONT, opt)            # refused, and it was not on
            if want and opt == NAWS:
                self._send_naws()
        else:
            want = cmd == WILL and opt in self.he_accept
            asked = (DO if want else DONT, opt) in self.asked
            self.asked.discard((DO, opt))
            self.asked.discard((DONT, opt))
            if want != (opt in self.him):
                (self.him.add if want else self.him.discard)(opt)
                if not asked:
                    self._send_cmd(DO if want else DONT, opt)
            elif cmd == WILL and not want and not asked:
                self._send_cmd(DONT, opt)

    def _send_naws(self):
        w, h = self.size
        body = struct.pack(">HH", w, h).replace(b"\xff", b"\xff\xff")
        self._raw(bytes([IAC, SB, NAWS]) + body + bytes([IAC, SE]))

    def _subneg(self, data):
        if len(data) >= 2 and data[0] == TTYPE and data[1] == 1 and TTYPE in self.us:   # SEND
            self._raw(bytes([IAC, SB, TTYPE, 0]) + self.term_type.encode("ascii") + bytes([IAC, SE]))

    # ---- receiving
    def _parse(self, data):
        out = bytearray()
        for b in data:
            st = self.state
            if st == 0:
                if b == IAC:
                    self.state = 1
                elif self.cr and b == 0 and BINARY not in self.him:
                    pass                              # CR NUL -> CR
                else:
                    out.append(b)
                self.cr = b == 13
                continue
            if st == 1:
                if b == IAC:
                    out.append(IAC)
                    self.state = 0
                elif b in (DO, DONT, WILL, WONT):
                    self.cmd, self.state = b, 2
                elif b == SB:
                    self.sb, self.state = bytearray(), 3
                else:
                    self.state = 0                    # NOP, GA, AYT ...: ignored
            elif st == 2:
                self.state = 0
                self._negotiate(self.cmd, b)
            elif st == 3:
                if b == IAC:
                    self.state = 4
                else:
                    self.sb.append(b)
            elif st == 4:
                if b == SE:
                    self.state = 0
                    self._subneg(bytes(self.sb))
                else:
                    self.sb.append(b)                 # IAC IAC inside SB
                    self.state = 3
        return bytes(out)

    def read(self, n, timeout):
        import time
        from .connection import _slice
        end = time.monotonic() + max(0.0, timeout)
        while True:
            with self.rlock:
                if self.shut:
                    raise ConnectionError("line closed")
                if self.closed:
                    raise ConnectionError("the remote closed the connection")
                try:
                    r, _, _ = select.select([self.sock], [], [], _slice(timeout, end))
                    data = None
                    if r:
                        try:
                            data = self.sock.recv(min(max(n, 1), 65536))
                        except BlockingIOError:
                            pass
                except (OSError, ValueError) as e:     # select on a closed socket: ValueError
                    if self.shut:
                        raise ConnectionError("line closed") from e
                    raise
                if data == b"":
                    self.closed = True
                    raise ConnectionError("line closed" if self.shut else "the remote closed the connection")
                if data:
                    out = self._parse(data)
                    if out:
                        return out
            if time.monotonic() >= end:
                return b""

    def send_break(self, ms=250):
        """BREAK: the Telnet BRK command (IAC BRK); the server decides what it does and for how long."""
        self._raw(bytes([IAC, BRK]))

    def flush_input(self):
        try:
            while self.read(65536, 0):
                pass
        except ConnectionError:
            pass

    def hangup(self):
        self.close()

    def close(self):
        from .connection import _locked_close
        self.shut = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)      # a send waiting for the peer returns
        except (OSError, ValueError):
            pass

        def close_sock():
            try:
                self.sock.close()
            except OSError:
                pass
        _locked_close(self.rlock, self.lock, close_sock)
        self.closed = True
