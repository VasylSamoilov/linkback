# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""A LapLink for Windows peer: link, connection manager, and connections to its services
(docs/protocols/laplink-windows.md §3).

    p = WinPeer("dosbox:127.0.0.1:7120").open()
    print(p.product, p.host_name, p.services)       # {1: chat id, 2: file transfer id, 4: ..., 5: 0}
    ft = p.connect_service(SVC_FT)                  # a session.Connection
    ...
    p.close()

Service types: 1 Chat, 2 File Transfer, 3 Remote Access, 4 Remote Control, 5 the connection manager.
The connect data is the 6.0 security header (3Eh bytes: machine, user, password, service type, zeros) toward
a 6.0 peer, padded to 40h toward a 7.5 peer (the CM's `00` answer tells them apart: version byte 01 / 07).
"""
import logging
import time

from .cable import CableLink
from .link import Link
from .session import CM_ID, Session, SessionError, connect_data
from .transport import open_transport

log = logging.getLogger("ll6.winpeer")

SVC_CHAT, SVC_FT, SVC_RA, SVC_RC, SVC_CM, SVC_SERVICES = 1, 2, 3, 4, 5, 6
SVC_NAMES = {1: "Chat", 2: "File Transfer", 3: "Remote Access", 4: "Remote Control", 5: "Modem", 6: "Services",
             7: "All Services", 8: "Transition"}
REASONS = {2: "Private System", 3: "Unknown User", 4: "Bad Password", 5: "Service Denied", 6: "Invalid Service",
           7: "Service In Use"}


class WinPeer:
    def __init__(self, port, user="", password="", machine="LINUX", baud=115200, cable=True):
        self.port, self.baud = port, baud
        self.cable = cable
        self.settle = 0.5           # extra quiet time after the cable link counts as up (it waits 1.2 s itself)
        self.user, self.password, self.machine = user, password, machine
        self.t = self.link = self.sess = None
        self.product = None         # CM `00` answer: (platform, version); (1, 1) = Windows 6.0, (1, 7) = 7.5
        self.host_name = None
        self.services = {}          # service type -> connection id

    def connect_data(self, service):
        cd = connect_data(self.machine, self.user.upper(), self.password.upper(), service)
        if self.product and self.product[1] >= 7:
            cd += bytes(2)          # 7.5: 40h-byte header
        return cd

    def open(self, timeout=60):
        self.t = open_transport(self.port, self.baud)
        # a Windows host's COM port set up as Cable (Type=Serial) runs the cable link; as a modem, the AAh one
        self.link = CableLink(self.t) if self.cable else Link(self.t)
        self.link.wait_up(timeout)
        self.sess = Session(self.link)
        stop = time.monotonic() + self.settle
        while time.monotonic() < stop:
            self.sess.poll(0.05)
        end = time.monotonic() + timeout
        while True:
            try:
                self.query()
                break
            except SessionError as e:
                if time.monotonic() > end:
                    raise
                log.info("%s; again", e)
        return self

    def query(self, timeout=35):
        """CM requests 00 (product), 01 (name), 03 (services) on connection id 0."""
        cm = self.sess.connect(CM_ID, self.connect_data(SVC_SERVICES), timeout=timeout)
        try:
            cm.write(b"\x00")
            r = cm.read(10)
            if r and r[0] == 0x04 and len(r) >= 3:
                self.product = (r[1], r[2])
            cm.write(b"\x01")
            r = cm.read(10)
            if r and r[0] == 0x05:
                self.host_name = r[1:].split(b"\0")[0].decode("cp1252", "replace")
            cm.write(b"\x03\x0a\x00\x07")
            r = cm.read(10)
        finally:
            cm.close()
        if not r or r[0] != 0x07:
            raise SessionError("no service list from the connection manager: %r" % r)
        n = r[3]
        self.services = {r[0x1A + 2 * i]: r[0x1B + 2 * i] for i in range(n) if 0x1B + 2 * i < len(r)}
        log.info("peer %r product %s services %s", self.host_name, self.product, self.services)
        return self.services

    def connect_service(self, service, timeout=20):
        if service not in self.services:
            raise SessionError("the peer offers no %s service (services %s)" % (
                SVC_NAMES.get(service, service), self.services))
        try:
            return self.sess.connect(self.services[service], self.connect_data(service), timeout=timeout)
        except SessionError as e:
            c = self.sess.conns.get(self.sess.next_id - 1)
            reason = c.reason if c is not None else None
            if reason is not None and (reason >> 8) == 1 and (reason & 0xFF) in REASONS:
                raise SessionError("%s refused: %s" % (SVC_NAMES[service], REASONS[reason & 0xFF])) from None
            raise e

    def close(self):
        """Disconnect the open service connections (14h, wait 55h), send what is queued, close the port.
        The cable link has no disconnect frame: the host notices the end when its A0s stay unanswered (and a
        later client's link request starts a new link)."""
        if self.sess:
            for c in list(self.sess.conns.values()):
                if c.state == "open":
                    try:
                        c.close()
                    except Exception as e:      # a dead link must not keep the port open
                        log.info("closing connection %d: %s", c.local, e)
        if self.link is not None and hasattr(self.link, "drain"):
            try:
                self.link.drain()
            except Exception as e:
                log.info("link drain: %s", e)
        if self.t:
            try:
                self.t.set_carrier(False)
            except OSError:
                pass
            self.t.close()
            self.t = None
