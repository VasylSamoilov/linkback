# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""LLRA session layer (docs/protocols/laplink-ra.md §5) and the control requests of §7.3/§7.4.

Slots, as a stock peer uses them: 0 adverts, 1 connect listener, 2 our EP01 listener (the palmtop's
connection to us lands here), 3 our connection to the palmtop's EP01 (our requests go out from here).
A frame's T channel is the receiver's slot; descriptor +9 is the sender's slot.
"""
import logging
import struct
import threading
import time

from .link import Link, LinkReset

log = logging.getLogger("llra.session")

S_ADVERT, S_CONNECT, S_LISTEN, S_CLIENT = 0, 1, 2, 3
ADVERT, CONNECT, ACCEPT, REJECT = 0x8002, 0x8003, 0x8004, 0x8005
VERSION = 0x0B02
ACK_TIMEOUT = 2.0           # P+6, about 36 ticks
ADVERT_EVERY = 5.0          # 5Bh ticks


def name21(s):
    return s.encode("latin-1")[:20].ljust(21, b"\0")


def asciiz(b):
    return b.split(b"\0", 1)[0].decode("latin-1")


class SessionError(Exception):
    pass


class Message:
    def __init__(self, slot, seq, src, body, total):
        self.slot, self.seq, self.src, self.body, self.total = slot, seq, src, body, total
        self.data = b""


class Session:
    def __init__(self, link: Link, name="LINUX", password="", server=None, compress=False,
                 require_password=""):
        self.link = link
        self.name = name
        self.password = password
        self.compress = compress            # offer LZS: bit 15 of our 1181 version word (§8)
        self.peer_compress = False
        self.compress_active = False
        self.peer_version = None
        self.bad_password = False
        self.require_password = require_password    # what the palmtop must send us, if set (CableSecurity)
        self.server = server                # serves our drives to the palmtop (llra/server.py), or None
        self.pending_accept = None
        self.peer_hello_answered = False
        self.last_request = 0.0
        self.lock = threading.RLock()
        self.ccn = 0
        self.acks = set()
        self.last_rx = {}                   # T channel -> (cc, h1) of the last frame, for duplicates
        self.partial = {}                   # our slot -> Message waiting for its data frame
        self.messages = []                  # complete messages on S_CLIENT (replies) or S_LISTEN
        self.peer_name = None
        self.peer_listener = None           # the palmtop's EP01 listener slot (its advert)
        self.out_peer = None                # palmtop slot of our connection (its 8004 desc+9)
        self.in_peer = None                 # palmtop slot of its connection to us (its 8003 caller)
        self.out_seq = {S_CLIENT: 1, S_LISTEN: 1}
        self.in_seq = {S_CLIENT: 1, S_LISTEN: 1}
        self.peer_drives = None             # from the palmtop's 1181: {letter: cwd}
        self.closed = False
        self.next_advert = 0
        self.busy = False                   # inside a reliable send: do not serve peer requests

    # ---- frames out
    def _cc(self, slot):
        self.ccn = (self.ccn + 1) & 0x0F
        return (self.ccn << 4) | slot

    def _desc(self, code, slot, body, total=0, chunk=0, cc=None):
        cc = self._cc(slot) if cc is None else cc
        d = struct.pack("<HBBBHHHB", chunk, cc, 0xFF, 0xFF, code, total, slot, len(body)) + body
        return d, cc

    def _send_ack(self, chan, cc, h1):
        self.link.send(0x10 | chan, 0x00, bytes([0, 0, cc, h1 & 0xBF, chan]))

    def _reliable(self, t, h1, data, key, timeout=30):
        """Send a frame that wants an ACK; resend every ACK_TIMEOUT until it comes."""
        end = time.monotonic() + timeout
        self.busy = True
        try:
            while time.monotonic() < end:
                sent = False
                for _ in range(40):
                    sent = self.link.send(t, h1, data, attempts=1, stop_on_rx=True)
                    self._drain_inbox()
                    if sent:
                        break
                if not sent:
                    raise SessionError("the palmtop stopped answering (no R)")
                due = time.monotonic() + ACK_TIMEOUT
                while time.monotonic() < due:
                    if key in self.acks:
                        self.acks.discard(key)
                        return
                    self.pump(min(0.2, due - time.monotonic()))
                log.info("no ACK for T=%02x h1=%02x, resending", t, h1)
            raise SessionError("no ACK from the palmtop")
        finally:
            self.busy = False

    def send_message(self, our_slot, peer_slot, code, body, data=b""):
        """A descriptor frame (+ one data frame). code = sequence number or 8002..8005."""
        if len(data) > 0x800:
            raise ValueError("data block over 800h")
        if code < 0x8000:
            code = self.out_seq[our_slot]
            self.out_seq[our_slot] = (code + 1) & 0x7FFF     # the receiver's wrap: 7FFFh -> 0
        d, cc = self._desc(code, our_slot, body, total=len(data), chunk=len(data))
        self._reliable(peer_slot, 0x40, d, (cc, 0x00, our_slot))
        if data:
            self._reliable(0x20 | peer_slot, 0x41, data, (0xFF, 0x01, our_slot))

    def advert(self):
        entry = b"EP01\0" + struct.pack("<H", S_LISTEN) + b"EP01".ljust(10, b"\0")
        body = (bytes([1]) + name21(self.name) + entry)[:0x26]
        d, _ = self._desc(ADVERT, S_ADVERT, body, cc=self._cc(S_ADVERT))
        self.link.send(0x00, 0x00, d)
        self.next_advert = time.monotonic() + ADVERT_EVERY

    # ---- frames in
    def pump(self, timeout=0.2):
        """Handle what arrives within timeout (one frame at most)."""
        if getattr(self, "close_at", None) and time.monotonic() >= self.close_at and not self.busy:
            self.close_at = None
            self._close()
            return
        if self.next_advert and time.monotonic() >= self.next_advert and not self.busy:
            self.advert()
        f = self.link.poll(timeout)
        if f is not None:
            self._handle(f)
        self._drain_inbox()

    def _drain_inbox(self):
        while self.link.inbox:
            self._handle(self.link.inbox.pop(0))

    def _handle(self, f):
        t, h1, data = f
        ftype, chan = t >> 4, t & 0x0F
        if ftype == 1:
            self._type1(chan, h1, data)
            return
        if ftype == 0:
            if len(data) < 12:
                return
            cc = data[2]
            if h1 & 0x40:
                self._send_ack(cc & 0x0F, cc, h1)
            # a retransmission resends the same frame object (as the palmtop does): same bytes. cc alone has
            # only a 4-bit counter, so it cannot tell a new frame from a resend
            if self.last_rx.get(t) == (h1, data):
                return                      # ACKed again, dropped
            self.last_rx[t] = (h1, data)
            self._descriptor(chan, data)
        elif ftype == 2:
            peer = self._peer_slot(chan)
            if h1 & 0x40 and peer is not None:
                self._send_ack(peer, 0xFF, h1)
            m = self.partial.pop(chan, None)
            if m is None:
                return                      # a resend after its message completed
            m.data = data
            self._deliver(m)

    def _peer_slot(self, our_slot):
        return {S_CLIENT: self.out_peer, S_LISTEN: self.in_peer}.get(our_slot)

    def _type1(self, chan, h1, data):
        if len(data) < 5:
            return
        if not h1 & 0x80:
            self.acks.add((data[2], data[3], data[4]))
            return
        code, cc = struct.unpack_from("<HB", data, 0)
        self._send_ack(cc & 0x0F, cc, h1)
        if code == 0xFFF4:
            log.info("palmtop closed the connection on slot %d", chan)
            self.closed = True
        elif code == 0x000A:
            log.debug("keepalive on slot %d", chan)
        else:
            log.info("session control %04x on slot %d", code, chan)

    def _descriptor(self, chan, d):
        chunk, cc, a3, a4, code, total, src, blen = struct.unpack_from("<HBBBHHHB", d, 0)
        body = d[12:12 + blen]
        if code == ADVERT:
            self.peer_name = asciiz(body[1:22])
            if body[22:26] == b"EP01":
                self.peer_listener = struct.unpack_from("<H", body, 27)[0]
            if not self.next_advert:
                self.advert()
            return
        if code == CONNECT:
            caller = struct.unpack_from("<H", body, 3)[0]
            if body[26:30] != b"EP01":
                self.send_message(S_LISTEN, caller, REJECT, b"")
                return
            self.in_peer = caller
            self.in_seq[S_LISTEN] = 1
            self.out_seq[S_LISTEN] = 1
            log.info("palmtop %r connected to our EP01 from slot %d", asciiz(body[5:26]), caller)
            self.pending_accept = caller
            return
        if code == ACCEPT:
            self.out_peer = src
            return
        if code == REJECT:
            raise SessionError("the palmtop refused the connection")
        if code >= 0x8000:
            return
        if code != self.in_seq.get(chan):
            log.info("message seq %d on slot %d, expected %s: dropped", code, chan, self.in_seq.get(chan))
            return
        self.in_seq[chan] = (code + 1) & 0x7FFF               # inc, then high byte & 7Fh
        m = Message(chan, code, src, body, total)
        if total:
            self.partial[chan] = m
        else:
            self._deliver(m)

    def _deliver(self, m):
        self.messages.append(m)

    # ---- serving the palmtop's connection to us
    def serve(self):
        """Answer what the palmtop asked on its connection to us (when not inside a send)."""
        if self.busy:
            return
        if self.pending_accept is not None:
            caller, self.pending_accept = self.pending_accept, None
            self.send_message(S_LISTEN, caller, ACCEPT, b"")
        for m in [m for m in self.messages if m.slot == S_LISTEN]:
            self.messages.remove(m)
            op = struct.unpack_from("<H", m.body, 0)[0] if len(m.body) >= 2 else 0
            data = b""
            if op == 0x1181:
                self._peer_hello(m)
                reply = struct.pack("<H", self._check_password(m.body))
            elif op == 0x1192:
                # LLRA4 loaded (+2 = 2) or unloaded (0) on the palmtop during the session; answer 0, never
                # the unknown-opcode echo
                if len(m.body) >= 4:
                    self.peer_compress = bool(struct.unpack_from("<H", m.body, 2)[0] & 2)
                self._update_compression()
                reply = struct.pack("<H", 0)
            elif op in (0x1001, 0x1002, 0x1009, 0x1190, 0x1191) and not self.server:
                reply = struct.pack("<H", 0)        # beep, query, UI data, suspend/resume: accepted
            elif self.server:
                reply, data = self.server.handle(m.body, m.data)
            else:
                reply = struct.pack("<H", 5)        # we offer no drives
            self.send_message(S_LISTEN, self.in_peer, 0, reply, data)
            if op == 0x1181:
                self.peer_hello_answered = True

    def _peer_hello(self, m):
        offered = [chr(0x41 + i) for i in range(26) if m.body[2 + i]]
        cwd = {}
        for s in m.data.split(b"\0"):
            if len(s) >= 2 and s[1:2] == b":":
                cwd[chr(s[0]).upper()] = s.decode("latin-1")
        self.peer_drives = {d: cwd.get(d, d + ":\\") for d in offered}
        log.info("palmtop offers drives %s", "".join(offered))
        if len(m.body) >= 0x2E:
            ver = struct.unpack_from("<H", m.body, 0x2C)[0]
            self.peer_version = ver & 0x7FFF        # 0B02h (2.11a/b) or 0A02h (2.11)
            self.peer_compress = bool(ver & 0x8000)
            self._update_compression()

    def _update_compression(self):
        """LZS only when both 1181 version words carry bit 15 (§8.2)."""
        self.compress_active = self.compress and self.peer_compress
        if self.server is not None:
            self.server.compress_active = self.compress_active
        if self.compress_active:
            log.info("LZS compression on")

    def _check_password(self, body):
        """As the palmtop's own server checks it: only when we require one; both upper-cased
        (CP437 rules), equal -> 0; wrong -> FF48h, empty -> FF49h."""
        if not self.require_password:
            return 0
        got = body[0x1C:0x2C].split(b"\0", 1)[0].decode("cp437").upper()
        if got == self.require_password.upper():
            return 0
        log.warning("the palmtop sent a wrong cable password; disconnecting in 3 s")
        self.bad_password = True
        self.close_at = time.monotonic() + 0x36 / 18.2     # the rejecting side drops after 36h ticks
        return 0xFF49 if not got else 0xFF48

    def wait(self, cond, timeout, what):
        end = time.monotonic() + timeout
        while not cond():
            if self.closed:
                raise SessionError("the connection was closed")
            if time.monotonic() > end:
                raise SessionError(f"timed out waiting for {what}")
            self.serve()
            self.pump(0.2)
        self.serve()

    # ---- the client side
    def connect(self, timeout=60):
        self.link.establish(timeout)
        self.advert()
        self.wait(lambda: self.peer_listener is not None, 20, "the palmtop's advert")
        body = (bytes([0]) + struct.pack("<HH", self.peer_listener, S_CLIENT) + name21(self.name)
                + b"EP01\0\0\0\0")
        self.send_message(S_CLIENT, S_CONNECT, CONNECT, body)
        self.wait(lambda: self.out_peer is not None, 15, "the palmtop's accept")
        # the palmtop connects back to our EP01 (observed); accept that before the session hello,
        # as the stock peers do (both connects complete before either 1181)
        try:
            self.wait(lambda: self.in_peer is not None and self.pending_accept is None,
                      10, "the palmtop's connect to us")
        except SessionError:
            log.warning("the palmtop did not connect back")
        offered = bytearray(26)
        data = b""
        for letter in (self.server.drives if self.server else ()):
            offered[ord(letter) - 0x41] = 1
            data += f"{letter}:\\".encode() + b"\0"
        pw = self.password.encode("latin-1")[:15].ljust(16, b"\0")
        hello = (struct.pack("<H", 0x1181) + bytes(offered) + pw
                 + struct.pack("<H", VERSION | (0x8000 if self.compress else 0)))
        # The palmtop ignores a 1181 (no reply at all) while its own last send is not complete. Its own
        # 1181 to us is such a send, so answer that one first, then send ours.
        try:
            self.wait(lambda: self.peer_hello_answered, 10, "the palmtop's session hello")
        except SessionError:
            log.warning("the palmtop sent no session hello (no drive list)")
        for attempt in range(3):
            try:
                st, _, _ = self.request(hello, data + b"\0", timeout=8)
                break
            except SessionError as e:
                if self.closed or attempt == 2:
                    raise
                log.info("no reply to our session hello (%s), sending it again", e)
        if st in (0xFF48, 0xFF49):
            raise SessionError("the palmtop refused the password (CableSecurity): use --password")
        if st:
            raise SessionError(f"session hello refused, status {st:04x}")
        return self

    def start_background(self):
        """Keep the session alive (ACKs, keepalives, the palmtop's requests to us) while the caller is
        idle, e.g. waiting for keyboard input. request() and close() take the same lock."""
        self._bg = threading.Thread(target=self._bg_loop, daemon=True)
        self._bg.start()

    def _bg_loop(self):
        while not self.closed:
            if time.monotonic() - self.last_request < 0.5:
                time.sleep(0.1)             # requests are flowing: they pump the link themselves
                continue
            if self.lock.acquire(timeout=0.2):
                try:
                    self.serve()
                    self.pump(0.1)
                except (SessionError, LinkReset, OSError, ConnectionError) as e:
                    log.warning("connection lost: %s", e)
                    self.closed = True
                except Exception:
                    # anything else would end this thread with the session still open: serve would wait
                    # for ever on a link nobody answers
                    log.exception("session stopped")
                    self.closed = True
                finally:
                    self.lock.release()
            time.sleep(0.01)

    def request(self, body, data=b"", timeout=40):
        self.last_request = time.monotonic()
        with self.lock:
            try:
                return self._request(body, data, timeout)
            finally:
                self.last_request = time.monotonic()

    def _request(self, body, data=b"", timeout=40):
        """One request on our connection; returns (status, reply body, reply data)."""
        if self.out_peer is None:
            raise SessionError("not connected")
        self.messages = [m for m in self.messages if m.slot != S_CLIENT]
        self.send_message(S_CLIENT, self.out_peer, 0, body, data)
        self.wait(lambda: any(m.slot == S_CLIENT for m in self.messages), timeout, "a reply")
        m = next(m for m in self.messages if m.slot == S_CLIENT)
        self.messages.remove(m)
        st = struct.unpack_from("<H", m.body, 0)[0] if len(m.body) >= 2 else 0xFFFF
        return st, m.body, m.data

    def close(self):
        with self.lock:
            self._close()
        bg = getattr(self, "_bg", None)
        if bg and bg is not threading.current_thread():
            bg.join(2)

    def _close(self):
        if self.closed:
            return
        for our, peer in ((S_CLIENT, self.out_peer), (S_LISTEN, self.in_peer)):
            if peer is None:
                continue
            cc = self._cc(our)
            try:
                self._reliable(0x10 | peer, 0xC1, struct.pack("<HBH", 0xFFF4, cc, 0), (cc, 0x81, our),
                               timeout=6)
            except (SessionError, LinkReset):
                pass
        self.closed = True
