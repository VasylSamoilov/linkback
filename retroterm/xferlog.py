# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""The transfer event log: one JSON line per file per transfer, in LOG_DIR/transfers.jsonl
(~/.local/share/retroterm by default, --log-dir or $RETROTERM_LOG_DIR), plus a plain-text log per
terminal session in LOG_DIR/sessions/.

A file entry ("type": "file") holds: id, transfer (the transfer it was part of), time, session, peer
(the connection), line (type, baud, data bits, parity, stop bits, flow, dialled number, CONNECT
result, Telnet binary), protocol, direction, negotiated (the variant), peer_info (what the other side
announced), quirks, stats and errors, avg_cps, efficiency, elapsed, the file: name, path, size,
bytes, ok, error, offset, text, codepage, and announced (everything the sender said about the file:
type text/binary, Unix mode, date, system id, ...) and applied (what was done at receive time).

Actions on an entry are records of their own ("type": "action"), appended, never rewritten:
    apply-mode N        set the received Unix permission bits (& 0o777)
    date N              set the announced date; date N --arrival: the time it arrived
    convert N           text: CR LF -> LF and the recorded remote codepage -> UTF-8 (--to remote: back;
                        --codepage: another one). The original is kept in LOG_DIR/backups/
    undo N              undo the last action on entry N (the backup is copied back, the mode or
                        date set back); recorded too ("type": "undo")
All of them are non-destructive: what they change can be put back with undo.

    python3 -m retroterm log [list|show N|apply-mode N|date N [--arrival]|convert N [--to local|remote]
                             [--codepage CP]|undo N|stats [--peer X] [--since DATE] [--by KEYS]]
"""
import argparse
import datetime
import json
import os
import shutil
import sys
import threading
import time

DEFAULT_DIR = os.path.expanduser("~/.local/share/retroterm")


def log_dir(given=None):
    return os.path.abspath(os.path.expanduser(given or os.environ.get("RETROTERM_LOG_DIR") or DEFAULT_DIR))


def _iso(t=None):
    return datetime.datetime.fromtimestamp(time.time() if t is None else t).isoformat(timespec="seconds")


def _jsonable(v):
    if isinstance(v, dict):
        return {str(k): _jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple, set)):
        return [_jsonable(x) for x in v]
    if isinstance(v, (bytes, bytearray)):
        return bytes(v).decode("latin-1")
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    return str(v)


def transfer_speed(ev, line=None):
    """The whole transfer's average cps (all files' bytes over the time from start to end, the
    negotiation included) and its efficiency against the line's baud rate; not the last file's."""
    from .transfer.common import bits_per_char
    el, nb = ev.get("elapsed"), ev.get("batch_bytes")
    if not el or nb is None:
        return ev.get("avg_cps"), ev.get("efficiency")
    cps = nb / el
    line = line or ev.get("line") or {}
    bpc = bits_per_char(line)
    eff = cps * bpc / float(line["baud"]) if line.get("baud") and bpc else None
    return int(cps), eff


class EventLog:
    def __init__(self, directory=None):
        self.dir = log_dir(directory)
        self.path = os.path.join(self.dir, "transfers.jsonl")
        self.backups = os.path.join(self.dir, "backups")
        self.lock = threading.Lock()

    # ---- the file
    def records(self):
        if not os.path.isfile(self.path):
            return []
        out = []
        with open(self.path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue            # a torn last line (killed while writing): skipped
        return out

    def append(self, recs):
        with self.lock:
            os.makedirs(self.dir, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as f:
                for r in recs:
                    f.write(json.dumps(_jsonable(r), ensure_ascii=False) + "\n")

    def _next_id(self, recs):
        return max([r.get("id", 0) for r in recs] + [0]) + 1

    # ---- writing transfers
    def record(self, results, status=None, protocol="", direction="", line=None, peer="", codepage="",
               session="", options=None):
        """One entry per Result of a transfer; -> the entries written."""
        ev = (status.last if status is not None else {}) or {}
        cps, eff = transfer_speed(ev, line)
        speeds = status.file_speeds(results) if status is not None else [(None, None)] * len(results)
        recs = self.records()
        nid = self._next_id(recs)
        transfer = max([r.get("transfer", 0) for r in recs] + [0]) + 1
        now = time.time()
        out = []
        for i, r in enumerate(results):
            out.append({
                "type": "file", "id": nid + i, "transfer": transfer, "time": _iso(now), "ts": now,
                "session": session, "peer": peer, "line": line or ev.get("line") or {},
                "protocol": protocol or ev.get("protocol", ""), "direction": direction or ev.get("direction", ""),
                "negotiated": {k: v for k, v in (ev.get("negotiated") or {}).items()},
                "peer_info": ev.get("peer") or {}, "quirks": ev.get("quirks") or [],
                "stats": ev.get("stats") or {}, "errors": ev.get("errors", 0), "blocks": ev.get("blocks", 0),
                # avg_cps, efficiency, elapsed: the whole transfer (all files, negotiation included);
                # file_cps, file_elapsed: this file alone (from its start to its end)
                "avg_cps": cps, "efficiency": eff, "elapsed": ev.get("elapsed"),
                # flow_hold: seconds the line held or stalled our output, or paused it by XOFF (the transfer)
                "flow_hold": getattr(status, "flow_hold", None),
                "batch_bytes": ev.get("batch_bytes"), "file_cps": speeds[i][0], "file_elapsed": speeds[i][1],
                "name": r.name, "path": r.path, "size": r.size, "bytes": r.bytes, "ok": r.ok, "error": r.error,
                "offset": r.offset, "text": r.text, "local_size": r.local_size, "mode": r.mode, "mtime": r.mtime,
                "codepage": codepage, "announced": r.announced, "applied": r.applied,
                "options": {k: v for k, v in (options or {}).items()
                            if k in ("text", "apply_mode", "apply_mtime", "exists")},
            })
        self.append(out)
        return out

    # ---- reading, with the actions folded in
    def entries(self):
        recs = self.records()
        files = {r["id"]: dict(r, actions=[]) for r in recs if r.get("type") == "file"}
        actions = {}
        for r in recs:
            if r.get("type") == "action" and r.get("entry") in files:
                a = dict(r, undone=False)
                actions[r["id"]] = a
                files[r["entry"]]["actions"].append(a)
            elif r.get("type") == "undo" and r.get("action") in actions:
                actions[r["action"]]["undone"] = True
        return [files[k] for k in sorted(files)]

    def get(self, n):
        for e in self.entries():
            if e["id"] == n:
                return e
        raise KeyError("no log entry %d" % n)

    # ---- actions
    def _action(self, entry, action, before, after, backup=None, **extra):
        recs = self.records()
        rec = {"type": "action", "id": self._next_id(recs), "entry": entry["id"], "time": _iso(),
               "action": action, "path": entry["path"], "before": before, "after": after, "backup": backup}
        rec.update(extra)
        self.append([rec])
        return rec

    @staticmethod
    def _need_file(e):
        if not e.get("path") or not os.path.isfile(e["path"]):
            raise ValueError("entry %d: the file %s is not there" % (e["id"], e.get("path") or "(none)"))

    def apply_mode(self, n):
        e = self.get(n)
        self._need_file(e)
        mode = (e.get("announced") or {}).get("mode", e.get("mode"))
        if not mode:
            raise ValueError("entry %d: the sender announced no mode bits" % n)
        old = os.stat(e["path"]).st_mode & 0o7777
        new = mode & 0o777
        os.chmod(e["path"], new)
        return self._action(e, "apply-mode", {"mode": old}, {"mode": new})

    def set_date(self, n, arrival=False):
        e = self.get(n)
        self._need_file(e)
        if arrival:
            t = e.get("ts")
        else:
            t = (e.get("announced") or {}).get("mtime", e.get("mtime"))
        if t is None:
            raise ValueError("entry %d: the sender announced no date" % n)
        st = os.stat(e["path"])
        os.utime(e["path"], (st.st_atime, t))
        return self._action(e, "date", {"mtime": st.st_mtime}, {"mtime": t}, which="arrival" if arrival else "announced")

    def convert(self, n, to="local", codepage=None):
        """Text conversion of a received file, in place; the original goes to the backup folder."""
        from llra.codepage import Codepage
        from .transfer.common import text_to_local, text_to_remote
        e = self.get(n)
        self._need_file(e)
        cp = Codepage(codepage or e.get("codepage") or "cp437")
        with open(e["path"], "rb") as f:
            data = f.read()
        out = text_to_local(data, cp.decode) if to == "local" else text_to_remote(data, cp.encode_lossy)
        os.makedirs(self.backups, exist_ok=True)
        recs = self.records()
        backup = os.path.join(self.backups, "%d-%d-%s" % (e["id"], self._next_id(recs), os.path.basename(e["path"])))
        shutil.copy2(e["path"], backup)
        st = os.stat(e["path"])
        tmp = e["path"] + ".retroterm-tmp"
        with open(tmp, "wb") as f:
            f.write(out)
        os.utime(tmp, (st.st_atime, st.st_mtime))
        os.chmod(tmp, st.st_mode & 0o7777)
        os.replace(tmp, e["path"])
        return self._action(e, "convert", {"size": len(data)}, {"size": len(out)}, backup=backup, to=to,
                            codepage=cp.name)

    def undo(self, n):
        e = self.get(n)
        live = [a for a in e["actions"] if not a["undone"]]
        if not live:
            raise ValueError("entry %d: nothing to undo" % n)
        a = live[-1]
        path = a["path"]
        if a["action"] == "apply-mode":
            os.chmod(path, a["before"]["mode"])
        elif a["action"] == "date":
            st = os.stat(path)
            os.utime(path, (st.st_atime, a["before"]["mtime"]))
        elif a["action"] == "convert":
            if not a.get("backup") or not os.path.isfile(a["backup"]):
                raise ValueError("entry %d: the backup %s is gone" % (n, a.get("backup")))
            shutil.copy2(a["backup"], path)
        recs = self.records()
        rec = {"type": "undo", "id": self._next_id(recs), "entry": n, "action": a["id"], "time": _iso(),
               "what": a["action"]}
        self.append([rec])
        return rec

    def suggestions(self, e):
        """What an entry offers: the actions that make sense for it."""
        out = []
        ann = e.get("announced") or {}
        if not e.get("ok") or e.get("direction") != "receive" or not e.get("path"):
            return out
        if ann.get("mode") and "mode" not in (e.get("applied") or {}):
            out.append("apply-mode")
        if ann.get("mtime") is not None:
            out.append("date")
        out.append("date --arrival")
        t = ann.get("text") or str(ann.get("type", "")).startswith(("text", "A"))
        if t and not e.get("text"):
            out.insert(0, "convert (the sender marked it as text)")
        else:
            out.append("convert")
        if any(not a["undone"] for a in e.get("actions", [])):
            out.append("undo")
        return out

    # ---- statistics
    def stats(self, peer=None, since=None, by=("peer", "protocol"), where=None):
        return aggregate(self.entries(), peer=peer, since=since, by=by, where=where)


GROUP_KEYS = ("peer", "protocol", "direction", "type", "baud", "flow", "parity", "framing", "connect", "number",
              "telnet_binary")


def group_value(e, key):
    line = e.get("line") or {}
    if key == "peer":
        return e.get("peer") or line.get("target") or "?"
    if key == "type":
        return line.get("type", "?")
    if key in ("baud", "flow", "parity", "connect", "number", "telnet_binary"):
        v = line.get(key)
        return "-" if v is None else str(v)
    if key == "framing":
        if not line.get("data_bits"):
            return "-"
        return "%s%s%s" % (line["data_bits"], (line.get("parity") or "none")[0].upper(),
                           "%g" % (line.get("stop_bits") or 1))
    return str(e.get(key, "?"))


def _since(s):
    if s is None:
        return None
    if isinstance(s, (int, float)):
        return float(s)
    return datetime.datetime.fromisoformat(s).timestamp()


def aggregate(entries, peer=None, since=None, by=("peer", "protocol"), where=None):
    """Statistics per group (by: GROUP_KEYS): transfers, files, bytes each way, ok/failed, average and
    best cps and line efficiency, error rates, the variants and quirks seen most, last seen.
    where: {key: value} filters on the same keys."""
    t0 = _since(since)
    groups = {}
    for e in entries:
        if peer and peer.lower() not in group_value(e, "peer").lower():
            continue
        if t0 is not None and e.get("ts", 0) < t0:
            continue
        if where and any(group_value(e, k) != str(v) for k, v in where.items()):
            continue
        key = tuple(group_value(e, k) for k in by)
        g = groups.setdefault(key, {"group": dict(zip(by, key)), "transfers": set(), "files": 0, "bytes_in": 0,
                                    "bytes_out": 0, "ok": 0, "failed": 0, "cps": [], "eff": [], "errors": 0,
                                    "kb": 0.0, "retries": 0, "crc": 0, "timeouts": 0, "naks": 0, "zrpos": 0,
                                    "variants": {}, "quirks": {}, "last": 0, "_seen": set()})
        g["files"] += 1
        g["transfers"].add(e.get("transfer"))
        n = e.get("bytes") or 0
        g["bytes_in" if e.get("direction") == "receive" else "bytes_out"] += n
        g["ok" if e.get("ok") else "failed"] += 1
        g["last"] = max(g["last"], e.get("ts", 0))
        # per-transfer numbers count once per transfer, not once per file
        if e.get("transfer") not in g["_seen"]:
            g["_seen"].add(e.get("transfer"))
            if e.get("avg_cps"):
                g["cps"].append(e["avg_cps"])
            if e.get("efficiency") is not None:
                g["eff"].append(e["efficiency"])
            st = e.get("stats") or {}
            g["flow_hold"] = g.get("flow_hold", 0.0) + (e.get("flow_hold") or 0.0)
            g["errors"] += e.get("errors") or 0
            for k in ("retries", "crc", "timeouts", "naks", "zrpos"):
                g[k] += st.get(k, 0)
            neg = e.get("negotiated") or {}
            v = ", ".join(str(neg[k]) for k in ("check", "block_size") if k in neg)
            if v:
                g["variants"][v] = g["variants"].get(v, 0) + 1
            for q in e.get("quirks") or []:
                g["quirks"][q] = g["quirks"].get(q, 0) + 1
        g["kb"] += n / 1024.0
    rows = []
    for key in sorted(groups):
        g = groups[key]
        rows.append({
            "group": g["group"], "transfers": len(g["transfers"]), "files": g["files"], "bytes_in": g["bytes_in"],
            "bytes_out": g["bytes_out"], "ok": g["ok"], "failed": g["failed"],
            "avg_cps": sum(g["cps"]) / len(g["cps"]) if g["cps"] else None, "best_cps": max(g["cps"], default=None),
            "avg_efficiency": sum(g["eff"]) / len(g["eff"]) if g["eff"] else None,
            "best_efficiency": max(g["eff"], default=None), "errors": g["errors"],
            "errors_per_kb": g["errors"] / g["kb"] if g["kb"] else 0.0,
            "retries": g["retries"], "crc": g["crc"], "timeouts": g["timeouts"], "naks": g["naks"],
            "zrpos": g["zrpos"], "flow_hold": round(g.get("flow_hold", 0.0), 2),
            "variants": sorted(g["variants"].items(), key=lambda kv: -kv[1])[:3],
            "quirks": sorted(g["quirks"].items(), key=lambda kv: -kv[1])[:3],
            "last_seen": _iso(g["last"]) if g["last"] else None})
    return rows


# ---- text rendering (CLI, term view, GUI)

def fmt_entry_line(e):
    flag = "ok " if e.get("ok") else "ERR"
    way = "<-" if e.get("direction") == "receive" else "->"
    acts = sum(1 for a in e.get("actions", []) if not a["undone"])
    cps = e.get("file_cps") if e.get("file_cps") is not None else e.get("avg_cps")
    return "%4d %s %s %s %-8s %10s %9s  %s%s" % (e["id"], e.get("time", "")[:16].replace("T", " "), flag, way,
                                                e.get("protocol", ""), "{:,}".format(e.get("bytes") or 0),
                                                "{:,} cps".format(int(cps)) if cps else "",
                                                e.get("name") or "?", "  [%d action(s)]" % acts if acts else "")


def fmt_entry(e, log=None):
    from .transfer.status import LABELS, duration, fmt_info, fmt_line, fmt_value
    out = ["Entry %d (transfer %s, %s)" % (e["id"], e.get("transfer"), e.get("time")),
           "  %s %s %s" % (e.get("protocol", "").upper(), "download" if e.get("direction") == "receive" else "upload",
                           "ok" if e.get("ok") else "FAILED: " + (e.get("error") or "?")),
           "  file      %s -> %s" % (e.get("name"), e.get("path")),
           "  bytes     {:,}{}".format(e.get("bytes") or 0, " (size %s)" % "{:,}".format(e["size"])
                                       if e.get("size") is not None else "")]
    if e.get("offset"):
        out.append("  resumed   at {:,}".format(e["offset"]))
    out.append("  line      " + (fmt_line(e.get("line")) or e.get("peer") or "?"))
    if e.get("flow_hold"):
        out.append("  flow      output held, stalled or paused %.1f s" % e["flow_hold"])
    if e.get("avg_cps") or e.get("elapsed"):
        eff = ", %d%% of the line" % round(e["efficiency"] * 100) if e.get("efficiency") is not None else ""
        out.append("  speed     {:,} cps transfer average (whole time: {:,} bytes in {}, negotiation included{})"
                   .format(int(e.get("avg_cps") or 0), e.get("batch_bytes") or 0, duration(e.get("elapsed")), eff))
    if e.get("file_cps") is not None:
        out.append("            {:,} cps file average ({} for this file)".format(int(e["file_cps"]),
                                                                           duration(e.get("file_elapsed"))))
    neg = e.get("negotiated") or {}
    if neg:
        out.append("  variant   " + "; ".join("%s %s" % (LABELS.get(k, k.replace("_", " ")), fmt_value(v))
                                              for k, v in neg.items() if k not in ("ours", "detection", "recovery")))
        if neg.get("detection"):
            out.append("  errors caught by %s; corrected by %s" % (neg["detection"], neg.get("recovery", "?")))
    if e.get("peer_info"):
        out.append("  peer      " + "; ".join("%s %s" % (k, fmt_value(v)) for k, v in e["peer_info"].items()))
    ann = e.get("announced") or {}
    if ann:
        out.append("  announced " + (fmt_info(ann) or fmt_value({k: v for k, v in ann.items() if k != "attributes"})))
    applied = dict(e.get("applied") or {})
    if "mtime" in applied:
        applied["mtime"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(applied["mtime"]))
    if "mode" in applied:
        applied["mode"] = "%o" % applied["mode"]
    out.append("  applied   " + (fmt_value(applied) or "nothing") +
               ("; codepage %s" % e["codepage"] if e.get("codepage") else ""))
    st = e.get("stats") or {}
    out.append("  errors    %d (%s)" % (e.get("errors") or 0, ", ".join("%s %d" % (k, v) for k, v in st.items() if v)
                                       or "none"))
    for q in e.get("quirks") or []:
        out.append("  quirk     " + q)
    for a in e.get("actions", []):
        out.append("  action %d %s %s: %s -> %s%s" % (a["id"], a["time"], a["action"], fmt_value(a.get("before")),
                                                      fmt_value(a.get("after")), " (undone)" if a["undone"] else ""))
    if log is not None:
        sug = log.suggestions(e)
        if sug:
            out.append("  actions:  " + ", ".join(sug))
    return "\n".join(out)


def fmt_stats(rows):
    if not rows:
        return "no transfers logged"
    out = []
    for r in rows:
        g = ", ".join("%s %s" % (k, v) for k, v in r["group"].items())
        out.append(g)
        out.append("  transfers %d, files %d (%d ok, %d failed), bytes in {:,}, out {:,}".format(r["bytes_in"], r["bytes_out"])
                   % (r["transfers"], r["files"], r["ok"], r["failed"]))
        if r["avg_cps"] is not None:
            eff = ""
            if r["avg_efficiency"] is not None:
                eff = ", efficiency %d%% average, %d%% best" % (round(r["avg_efficiency"] * 100),
                                                               round(r["best_efficiency"] * 100))
            out.append("  speed {:,} cps average, {:,} best (each transfer's whole-time average){}".format(
                int(r["avg_cps"]), int(r["best_cps"]), eff))
        out.append("  errors %d (%.3f per KB): retries %d, CRC %d, timeouts %d, NAKs %d, ZRPOS %d"
                   % (r["errors"], r["errors_per_kb"], r["retries"], r["crc"], r["timeouts"], r["naks"], r["zrpos"]))
        if r["variants"]:
            out.append("  variants " + "; ".join("%s (%d)" % kv for kv in r["variants"]))
        if r["quirks"]:
            out.append("  quirks   " + "; ".join("%s (%d)" % kv for kv in r["quirks"]))
        if r.get("flow_hold"):
            out.append("  flow     output held, stalled or paused %.1f s in all" % r["flow_hold"])
        out.append("  last seen %s" % r["last_seen"])
    return "\n".join(out)


# ---- the session log (plain text)

class SessionLog:
    """LOG_DIR/sessions/session-YYYYmmdd-HHMMSS.log: each transfer's status summary, quirks and errors
    as they happen. Created at the first write."""

    def __init__(self, directory=None):
        self.dir = os.path.join(log_dir(directory), "sessions")
        self.started = time.time()
        self.name = "session-" + time.strftime("%Y%m%d-%H%M%S", time.localtime(self.started))
        self.path = os.path.join(self.dir, self.name + ".log")
        self.lock = threading.Lock()

    def write(self, text):
        with self.lock:
            os.makedirs(self.dir, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as f:
                f.write("%s %s\n" % (time.strftime("%H:%M:%S"), text))

    def event(self, ev):
        """Progress events worth a line: quirks, errors, refusals, files done."""
        k = ev.get("kind")
        if k == "quirk":
            self.write("quirk: " + ev.get("quirk", ""))
        elif k == "error":
            self.write("error: %s (%s)" % (ev.get("message", ""), ev.get("file")))
        elif k == "refused":
            self.write("refused: " + ev.get("message", ""))
        elif k == "file":
            self.write("%s %s %s" % (ev.get("protocol"), ev.get("direction"), ev.get("file")))


# ---- CLI: python3 -m retroterm log ...

def main(argv=None):
    ap = argparse.ArgumentParser(prog="retroterm log", description="the transfer event log: list, show, act on "
                                 "entries (non-destructive, undoable), statistics")
    ap.add_argument("--log-dir", help="the log folder (default $RETROTERM_LOG_DIR or ~/.local/share/retroterm)")
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("list", help="the entries, newest last")
    p.add_argument("-n", type=int, default=40, help="how many (default 40)")
    p = sub.add_parser("show", help="one entry in full, with the actions it offers")
    p.add_argument("n", type=int)
    p = sub.add_parser("apply-mode", help="set the received Unix mode bits")
    p.add_argument("n", type=int)
    p = sub.add_parser("date", help="set the announced date (--arrival: the time it arrived)")
    p.add_argument("n", type=int)
    p.add_argument("--arrival", action="store_true")
    p = sub.add_parser("convert", help="text conversion in place, the original kept as a backup")
    p.add_argument("n", type=int)
    p.add_argument("--to", choices=["local", "remote"], default="local",
                   help="local: CR LF -> LF and the codepage -> UTF-8 (default); remote: back")
    p.add_argument("--codepage", help="the remote codepage (default: the one recorded in the entry)")
    p = sub.add_parser("undo", help="undo the last action on an entry")
    p.add_argument("n", type=int)
    p = sub.add_parser("stats", help="statistics per peer and protocol (or --by)")
    p.add_argument("--peer", help="only peers whose name contains this")
    p.add_argument("--since", help="only from this date (YYYY-MM-DD[THH:MM])")
    p.add_argument("--by", default="peer,protocol", help="group by: " + ",".join(GROUP_KEYS))
    p.add_argument("--where", action="append", default=[], metavar="KEY=VALUE", help="filter, e.g. baud=2400")
    p.add_argument("--json", action="store_true", help="the rows as JSON")
    a = ap.parse_args(argv)
    log = EventLog(a.log_dir)
    try:
        if a.cmd in (None, "list"):
            es = log.entries()
            for e in es[-(getattr(a, "n", 40) or 40):]:
                print(fmt_entry_line(e))
            if not es:
                print("no transfers logged in " + log.path)
        elif a.cmd == "show":
            print(fmt_entry(log.get(a.n), log))
        elif a.cmd == "apply-mode":
            r = log.apply_mode(a.n)
            print("entry %d: mode %o -> %o (action %d)" % (a.n, r["before"]["mode"], r["after"]["mode"], r["id"]))
        elif a.cmd == "date":
            r = log.set_date(a.n, a.arrival)
            print("entry %d: date %s -> %s (action %d)" % (a.n, _iso(r["before"]["mtime"]), _iso(r["after"]["mtime"]),
                                                           r["id"]))
        elif a.cmd == "convert":
            r = log.convert(a.n, a.to, a.codepage)
            print("entry %d: converted to %s (%s), %d -> %d bytes; original in %s (action %d)"
                  % (a.n, a.to, r["codepage"], r["before"]["size"], r["after"]["size"], r["backup"], r["id"]))
        elif a.cmd == "undo":
            r = log.undo(a.n)
            print("entry %d: %s undone" % (a.n, r["what"]))
        elif a.cmd == "stats":
            by = tuple(k for k in a.by.split(",") if k)
            bad = [k for k in by if k not in GROUP_KEYS]
            if bad:
                ap.error("--by: unknown key %s (one of %s)" % (bad[0], ", ".join(GROUP_KEYS)))
            where = dict(w.split("=", 1) for w in a.where)
            rows = log.stats(a.peer, a.since, by, where)
            print(json.dumps(rows, indent=1) if a.json else fmt_stats(rows))
    except (KeyError, ValueError, OSError) as e:
        print("retroterm log: %s" % (e.args[0] if isinstance(e, KeyError) else e), file=sys.stderr)
        return 1
    return 0
