# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""View and drive the DOS console of a PC running LapLink for Windows 6.00's DOS host (TBCOM0x, CMDOS, RCDOS).

    c = Client("/dev/ttyUSB0", user="GUEST", password="", sink=my_screen)
    c.connect()                 # modem answer, link, connection manager, remote control, hello
    c.run(5)                    # pump: screen updates go to the sink
    c.send_key(ord("a"), 0x1E)
    c.close()

Order of events (as observed with the original host, docs/protocols/laplink6-link.md §12):
1. the host resets "its modem" (+++, ATS0=0H, ATZ, ATE0Q0V1&C1&D2, ATS0=1); we answer OK to each line;
2. with its DCD high (our DTR) it sends C0 link requests; both sides exchange C0 and D0;
3. B0 connect to connection 0 (CMDOS), request 03 lists the services: service 04 = remote control and its
   connection id; close;
4. B0 connect to that id; RCDOS asks CMDOS to check the connect data (TSI.PWD must exist on the host);
5. 40 hello -> 41 reply, 47, palette, rows, cursor ...; 31 keys; 44 close.
"""
import collections
import logging
import time

from . import rc
from .keys import ALT, parse_keys
from .link import Link
from .session import CM_ID, Session, SessionError, connect_data
from .transport import open_transport

log = logging.getLogger("ll6.client")

SVC_RC = 0x04               # service number RCDOS registers with CMDOS
ACCESS_RC = 4               # connect data access type for remote control


class Client:
    def __init__(self, port, user="", password="", machine="LINUX", baud=115200, sink=None, access=ACCESS_RC,
                 tile_w=80, tile_h=32, interval=0):
        self.port = port
        self.user, self.password, self.machine = user, password, machine
        self.baud = baud
        self.sink = sink if sink is not None else rc.TextScreen()
        self.access = access
        self.hello_args = dict(tile_w=tile_w, tile_h=tile_h, interval=interval)
        self.t = self.link = self.sess = self.conn = None
        self.decoder = rc.Decoder(self.sink)
        self.services = {}
        self.host_name = None
        self.last_rx = 0.0
        self.raw = []               # every RC data message received, for diagnostics
        self.outq = collections.deque()     # key messages from send_key, sent by poll()

    # ---- setup
    def connect(self, timeout=60):
        self.t = open_transport(self.port, self.baud)
        self.link = Link(self.t)
        self.link.wait_up(timeout)
        self.sess = Session(self.link)
        cd = connect_data(self.machine, self.user, self.password, self.access)
        end = time.monotonic() + timeout
        first = time.monotonic()
        kicks = 0
        while True:
            # Right after a session RCDOS is not registered until it listens again (a few seconds).
            # If we joined a link an earlier viewer left running (link.resynced) and that viewer died
            # without closing, its connections still hold CMDOS's listener (no connect answered) or
            # RCDOS (not listed): send 14h disconnects to their host ids (Session.kick).
            stale = None
            try:
                self.services = self.query_services(cd, timeout=8 if self.link.resynced else 35)
                rcid = self.services.get(SVC_RC)
                if rcid is not None:
                    break
                if self.link.resynced and time.monotonic() - first > 8:
                    stale = "RCDOS still busy"
            except SessionError as e:
                if not self.link.resynced:
                    raise
                stale = str(e)
            if stale:
                kicks += 1
                if kicks > 2:
                    raise SessionError("%s: an earlier viewer's session is still open on the host and could not "
                                       "be closed; drop DTR (DCD) or reload LOADRC" % stale)
                log.warning("%s on the host's running link: closing the earlier viewer's sessions", stale)
                self.sess = Session(self.link)
                self.sess.kick()
                first = time.monotonic()
                continue
            if time.monotonic() > end:
                raise SessionError("the host lists no remote-control service (is RCDOS loaded?): %r"
                                   % self.services)
            log.info("no remote-control service listed yet: %r", self.services)
            stop = time.monotonic() + 1.0
            while time.monotonic() < stop:
                self.sess.poll(0.1)
        while True:
            try:
                self.conn = self.sess.connect(rcid, cd, timeout=10)
                break
            except SessionError as e:
                # RCDOS needs a moment to listen again after a previous session; a refusal is final
                if "refused" in str(e) or time.monotonic() > end:
                    raise
                log.info("%s; again", e)
        log.info("remote control connected (host id %d)", rcid)
        self._write(rc.hello(**self.hello_args))
        return self

    def query_services(self, cd, timeout=35):
        """Connection manager: 01 machine name, 03 registered services -> {service: connection id}."""
        cm = self.sess.connect(CM_ID, cd, timeout=timeout)
        try:
            cm.write(b"\x01")
            r = cm.read(10)
            if r and r[0] == 0x05:
                self.host_name = r[1:].split(b"\0")[0].decode("cp437", "replace")
            cm.write(b"\x03\x0a\x00\x07")
            r = cm.read(10)
        finally:
            cm.close()
        if not r or r[0] != 0x07:
            raise SessionError("no service list from the connection manager: %r" % r)
        n = r[3]
        return {r[0x1A + 2 * i]: r[0x1B + 2 * i] for i in range(n) if 0x1B + 2 * i < len(r)}

    def _write(self, msg):
        for u in rc.units(msg):
            self.conn.write(u)

    # ---- running
    def poll(self, timeout=0.05):
        """Send queued keys, read for up to timeout, feed the sink (from this thread)."""
        while self.outq:
            self._write(self.outq.popleft())
        self.sess.poll(timeout)
        got = False
        while self.conn.rx:
            d = self.conn.rx.pop(0)
            self.raw.append(d)
            self.decoder.feed_data(d)
            got = True
        if got:
            self.last_rx = time.monotonic()
        if self.conn.state != "open":
            raise SessionError("remote control connection %s" % self.conn.state)
        return got

    def run(self, seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.poll(0.05)

    def settle(self, quiet=1.5, limit=30):
        """Pump until nothing has arrived for `quiet` seconds (at most `limit`)."""
        end = time.monotonic() + limit
        start = time.monotonic()
        self.last_rx = max(self.last_rx, start)
        while time.monotonic() < end:
            self.poll(0.05)
            if time.monotonic() - self.last_rx > quiet and self.decoder.hello_reply is not None:
                return True
        return False

    # ---- keyboard
    def send_key(self, char: int, scan: int, down=True, extended=False, shift_state=0):
        """Queue a key event; it goes out on the next poll(). Safe to call from another thread (a GUI's key
        handler) while one thread runs poll()/run(): the link itself is single-threaded."""
        self.outq.append(rc.key_msg(char, scan, down, extended, shift_state))

    def type_keys(self, text, gap=0.05):
        """Type a string ({enter}, {f1}, {up} ... for named keys): key down and up for each."""
        for ch, scan, ext, sh in parse_keys(text):
            self.send_key(ch, scan, True, ext, sh & ALT)
            self.send_key(ch, scan, False, ext, sh & ALT)
            self.run(gap)

    def repaint(self):
        """Ask for a full repaint (46h; the host re-sends rows by slot reference, laplink6-remote-control.md §3)."""
        self._write(b"\x46")

    # ---- end
    def close(self):
        try:
            if self.conn and self.conn.state == "open":
                self._write(b"\x44")
                self.run(0.3)
                self.conn.close()
        except (SessionError, OSError, ConnectionError) as e:
            log.info("close: %s", e)
        if self.t:
            try:
                self.t.set_carrier(False)   # null-modem cable: the host's DCD drops and it closes its link
            except OSError:
                pass
            self.t.close()
