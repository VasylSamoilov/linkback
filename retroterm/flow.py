# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""Flow control: the choices, the line text every interface shows, and the live flow state.

Choices (hardware and software can be on together, as pyserial allows rtscts / dsrdtr with xonxoff):
    none  rtscts  dsrdtr  xonxoff  rtscts+xonxoff  dsrdtr+xonxoff
On a serial port the driver does RTS/CTS and XON/XOFF. DSR/DTR: pyserial on Linux only leaves DTR as it
is (termios has no DSR/DTR flow), so SerialConnection holds its writes while DSR is low itself. On a
line without a UART (a pty, Telnet, DOSBox, socket://) XON/XOFF is ours (connection.SoftFlowConnection).

line_text(info) -> "/dev/ttyUSB0 · 19200 8N1 · RTS/CTS" from a line_info() dict (retroterm's
Connection.line_info(), linkback.remote's FS.line_info()); non-serial lines show their transport instead.

FlowMonitor.poll(conn) reads what the line can tell: "TX held" while CTS (DSR) is low and there is data
to send; "TX stalled (XOFF?)" when the driver does XON/XOFF and its output queue (TIOCOUTQ) does not
drain for STALL seconds (inferred: the driver does not say it got XOFF); "XOFF received" when the
XON/XOFF is ours and saw DC3. Holds are counted (total_hold) and, when they last HOLD_EVENT seconds or
more, recorded as events (start and end with the duration). status_text(state) is the text the status
bars show.
"""
import collections
import time

FLOWS = ("none", "rtscts", "dsrdtr", "xonxoff", "rtscts+xonxoff", "dsrdtr+xonxoff")
FLOW_LABELS = {"none": "no flow", "rtscts": "RTS/CTS", "dsrdtr": "DSR/DTR", "xonxoff": "XON/XOFF",
               "rtscts+xonxoff": "RTS/CTS+XON/XOFF", "dsrdtr+xonxoff": "DSR/DTR+XON/XOFF"}
XON, XOFF = 0x11, 0x13
_HW = {"rtscts": "rtscts", "ctsrts": "rtscts", "hardware": "rtscts", "dsrdtr": "dsrdtr", "dtrdsr": "dsrdtr"}
_SW = ("xonxoff", "software")


def parse_flow(value):
    """'RTS/CTS+XON/XOFF', 'rtscts,xonxoff', 'none' ... -> one of FLOWS."""
    s = str(value or "none").lower().replace("/", "").replace(" ", "").replace("-", "").replace(",", "+")
    hw = soft = None
    for p in s.split("+"):
        if p in ("", "none", "noflow"):
            continue
        if p in _HW and hw in (None, _HW[p]):
            hw = _HW[p]
        elif p in _SW:
            soft = True
        else:
            raise ValueError("flow %r: one of %s" % (value, ", ".join(FLOWS)))
    return "+".join(x for x in (hw, "xonxoff" if soft else None) if x) or "none"


def flow_parts(flow):
    """-> (hardware: None, 'rtscts' or 'dsrdtr'; software XON/XOFF: bool)."""
    f = parse_flow(flow)
    return (f.split("+")[0] if f.split("+")[0] in ("rtscts", "dsrdtr") else None), "xonxoff" in f


def flow_label(flow):
    return FLOW_LABELS[parse_flow(flow)]


SERIAL_TYPES = ("serial", "rfc2217")
TRANSPORT = {"socket": "TCP socket", "loop": "loopback", "exec": "pty", "dosbox": "DOSBox nullmodem"}


def framing_text(info):
    if not info.get("data_bits"):
        return ""
    return "%d%s%g" % (info["data_bits"], (info.get("parity") or "none")[0].upper(), info.get("stop_bits") or 1)


def line_text(info):
    """The line in one text: target · speed and framing (or the transport) · flow control."""
    if not info:
        return "no line"
    t = info.get("type") or "line"
    parts = [str(info.get("target") or info.get("port") or t)]
    if t in SERIAL_TYPES:
        parts.append(" ".join(x for x in (str(info.get("baud") or ""), framing_text(info)) if x) or "serial")
    elif t == "parallel":
        parts.append("parallel " + (info.get("mode") or "4-bit"))
    elif t == "telnet":
        b = info.get("telnet_binary")
        parts.append("Telnet" + ("" if b is None else " binary" if b else " 7-bit"))
    else:
        tr = TRANSPORT.get(t, t)
        if t == "dosbox" and info.get("baud"):
            tr += " %s baud" % info["baud"]        # the speed the link set; DOSBox does not pace to it
        parts.append(tr)
    if info.get("soft_parity"):
        parts[-1] += " " + framing_text(info) + " (parity in software)"
    if t != "parallel":
        hw, soft = flow_parts(info.get("flow"))
        txt = flow_label(info.get("flow"))
        if hw and t not in SERIAL_TYPES:
            txt = txt.replace(FLOW_LABELS[hw], FLOW_LABELS[hw] + " (no such lines here)")
        if soft and info.get("soft_flow"):
            txt += " (software)"
        parts.append(txt)
    if info.get("wiring"):
        parts.append(info["wiring"])
    return " · ".join(parts)


def _since(text, t0, now):
    return "%s %.1f s" % (text, max(0.0, now - t0)) if t0 is not None else text


def status_text(state):
    """The flow-control state (FlowMonitor.poll) in words: hardware first, then software."""
    if not state:
        return ""
    now = state.get("now", 0.0)
    out = []
    hw = state.get("hw")
    if hw:
        line = "CTS" if hw == "rtscts" else "DSR"
        if state.get("held"):
            out.append(_since("TX held (%s low)" % line, state.get("held_since"), now))
        elif state.get("hw_ok") is False:
            out.append("%s low" % line)
        elif state.get("hw_ok") is None:
            out.append("%s unknown" % FLOW_LABELS[hw])
        else:
            out.append("%s ok" % FLOW_LABELS[hw])
    soft = state.get("soft")
    if soft:
        if state.get("suspended"):
            out.append("XON/XOFF suspended for the transfer")
        elif state.get("paused"):
            out.append(_since("XOFF received, paused", state.get("paused_since"), now))
        elif state.get("stalled"):
            out.append(_since("TX stalled (XOFF?)", state.get("stalled_since"), now))
        elif soft == "driver" and state.get("pending") is None:
            out.append("XON/XOFF (state unknown)")
        else:
            out.append("XON/XOFF ok")
    return "; ".join(out) or "no flow"


def short_text(state):
    """For a status bar with little room: only what holds the line ("TX held (CTS low) 2.5 s"), else
    "flow ok" (or "no flow"; "flow ?" when nothing can be read). The lights say which kind it is."""
    if not state:
        return ""
    full = status_text(state)
    if full == "no flow":
        return full
    busy = [p for p in full.split("; ") if p.startswith(("TX held", "TX stalled", "XOFF received", "XON/XOFF suspended",
                                                         "CTS low", "DSR low"))]
    if busy:
        return "; ".join(p.replace(" for the transfer", "").replace("XOFF received, paused", "XOFF: paused")
                         for p in busy)
    return "flow ?" if "unknown" in full else "flow ok"


def lights(state):
    """The two flow lights: hardware hold and software pause, each na / on / err / off."""
    if not state:
        return "na", "na"
    hw = "na" if not state.get("hw") else "err" if state.get("held") else "on"
    sw = ("na" if not state.get("soft") else "off" if state.get("suspended")
          else "err" if state.get("paused") or state.get("stalled") else "on")
    return hw, sw


LIGHT_TIPS = {"tx": "TX: data sent", "rx": "RX: data received",
              "rts": "RTS (request to send): ours, click to toggle",
              "dtr": "DTR (data terminal ready): ours, click to toggle",
              "cts": "CTS (clear to send): set by the other end", "dsr": "DSR (data set ready): set by the other end",
              "cd": "DCD (carrier detect): set by the other end", "ri": "RI (ring indicator): set by the other end",
              "hold": "HOLD: red while our output is held by the hardware flow control (CTS / DSR low)",
              "xoff": "XOFF: red while XON/XOFF holds our output (ours: click to send on without XON)"}


def light_tip(key, lines=None, flow="none", connected=True):
    """A light's tooltip: what it shows, whose line it is; RTS / DTR read back from the port or only as set
    (lines: retroterm.modemlines.read_lines)."""
    tip = LIGHT_TIPS[key]
    if key in ("rts", "dtr", "cts", "dsr", "cd", "ri"):
        if not connected or lines is None:
            return tip.split(":")[0] + ": not a serial line"
        if key == "rts" and flow_parts(flow)[0] == "rtscts":
            tip = "RTS (request to send): held by the RTS/CTS flow control"
        if key in ("rts", "dtr"):
            tip += "; as set, the port cannot read it back" if key in lines.get("set", ()) else \
                "; read back from the port"
        elif key not in lines:
            tip += "; the port cannot read it"
    return tip


def line_light(lines, key):
    """A modem line's light: on / off read from the port, set-on / set-off as we set it (the port cannot
    read it back), na no such line (lines: retroterm.modemlines.read_lines)."""
    if not lines or key not in lines:
        return "na"
    if key in lines.get("set", ()):
        return "set-on" if lines[key] else "set-off"
    return "on" if lines[key] else "off"


def would_hold(conn):
    """True when a write on this line would wait now: our XON/XOFF paused, or DSR low under our DSR/DTR
    (the driver's RTS/CTS and XON/XOFF hold in the kernel queue, a keystroke does not wait for them)."""
    try:
        p = probe(conn) or {}
        if p.get("soft") == "ours" and p.get("paused") and not p.get("suspended"):
            return True
        ser = p.get("ser")
        return flow_parts(p.get("flow"))[0] == "dsrdtr" and ser is not None and not ser.dsr
    except Exception:              # noqa: BLE001 - a line gone: the write reports it
        return False


def probe(conn):
    """What a line says about its flow control: {"flow", "ser" (pyserial object or None), "soft"
    ("driver", "ours" or None), "paused", "paused_since", "suspended", "writing"}."""
    if conn is None:
        return None
    fn = getattr(conn, "flow_probe", None)
    if fn is not None:
        return fn()
    try:
        flow = (conn.line_info() or {}).get("flow") or "none"
    except Exception:              # noqa: BLE001 - a line gone
        flow = "none"
    return {"flow": flow, "ser": None, "soft": None}


class FlowMonitor:
    STALL = 0.5             # output not draining this long while XON/XOFF is the driver's: "stalled"
    HOLD_EVENT = 1.0        # holds this long or longer become events (start, end); shorter ones only count

    def __init__(self, clock=time.monotonic, on_event=None):
        self.clock = clock
        self.on_event = on_event
        self.events = collections.deque(maxlen=200)
        self.total = 0.0                     # seconds held, stalled or paused, ended ones
        self.open = {}                       # condition -> [since, announced]
        self.pending_seen = (None, None, 0)   # (pending, tx count, when it last moved)
        self.state = {}

    def _cond(self, name, on, now, since=None):
        cur = self.open.get(name)
        if on and cur is None:
            self.open[name] = cur = [since if since is not None else now, False]
        if on and not cur[1] and now - cur[0] >= self.HOLD_EVENT:
            cur[1] = True
            self._event({"what": name, "state": "start", "since": cur[0]})
        if not on and cur is not None:
            del self.open[name]
            dur = now - cur[0]
            self.total += dur
            if cur[1]:
                self._event({"what": name, "state": "end", "duration": round(dur, 2)})
        return self.open[name][0] if name in self.open else None

    def _event(self, ev):
        self.events.append(ev)
        if self.on_event is not None:
            self.on_event(ev)

    def total_hold(self, now=None):
        now = self.clock() if now is None else now
        return self.total + sum(now - c[0] for c in list(self.open.values()))    # the poll thread changes it

    def poll(self, conn, tx=None, now=None):
        now = self.clock() if now is None else now
        p = probe(conn)
        if p is None:
            for k in list(self.open):
                self._cond(k, False, now)
            self.state = {}
            return self.state
        hw, soft_on = flow_parts(p.get("flow"))
        ser = p.get("ser")
        pending = hw_ok = None
        if ser is not None:
            try:
                pending = int(ser.out_waiting)
            except Exception:          # noqa: BLE001 - rfc2217 / socket URLs, a closed port
                pending = None
            if hw:
                try:
                    hw_ok = bool(ser.cts if hw == "rtscts" else ser.dsr)
                except Exception:      # noqa: BLE001
                    hw_ok = None
        busy = bool(pending) or bool(p.get("writing"))
        held = bool(hw) and hw_ok is False and busy
        soft = p.get("soft") if soft_on else None
        suspended = bool(p.get("suspended"))
        stalled = False
        if soft == "driver" and pending is not None and not suspended:
            last, last_tx, moved = self.pending_seen
            if not pending or last is None or pending < last or (tx is not None and tx != last_tx):
                moved = now
            self.pending_seen = (pending, tx, moved)
            stalled = bool(pending) and not held and now - moved >= self.STALL
        paused = soft == "ours" and bool(p.get("paused")) and not suspended
        st = {"now": now, "flow": parse_flow(p.get("flow")), "hw": hw, "hw_ok": hw_ok, "soft": soft,
              "pending": pending, "held": held, "stalled": stalled, "paused": paused, "suspended": suspended}
        st["held_since"] = self._cond("tx-held", held, now)
        st["stalled_since"] = self._cond("tx-stalled", stalled, now,
                                         self.pending_seen[2] if stalled else None)
        st["paused_since"] = self._cond("xoff", paused, now, p.get("paused_since") if paused else None)
        st["hold_total"] = round(self.total_hold(now), 2)
        st["text"] = status_text(st)
        self.state = st
        return st
