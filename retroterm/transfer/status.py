# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""The transfer status: progress events folded into one picture, rendered as plain text lines. The GUI
window, the term view's overlay, the CLI summary and the transfer logs all show these lines.

    st = TransferStatus()
    transfer.receive(ch, dest, "zmodem", progress=st.feed)
    st.finish(results)
    print(st.summary())
"""
import os
import time

ORDER = ("start", "check", "block_size", "window", "streaming", "long_packets", "eighth_bit", "repeat",
         "attributes", "escape_all", "escape_all_rx", "peer_headers", "conversion", "resume", "buffer",
         "ours_zrinit")
LABELS = {"start": "start", "check": "check", "block_size": "block", "window": "window", "streaming": "flow",
          "long_packets": "long packets", "eighth_bit": "8th bit", "repeat": "repeat counts",
          "attributes": "attributes", "escape_all": "escape all (we send)", "escape_all_rx": "escape all (to us)",
          "peer_headers": "peer headers", "conversion": "conversion", "resume": "resume", "buffer": "our buffer",
          "ours_zrinit": "our ZRINIT"}
STAT_LABELS = (("naks", "NAKs"), ("crc", "CRC/check errors"), ("timeouts", "timeouts"), ("retries", "retries"),
               ("zrpos", "ZRPOS"), ("znak", "ZNAK"), ("resends", "resends"), ("sync", "sync"), ("other", "other"))
INFO_ORDER = ("size", "mtime", "mode", "type", "system", "system_name", "conversion", "management", "transport",
              "extended", "serial", "files_left", "bytes_left", "date", "protection", "generic", "size_k")


def human(n):
    if n is None:
        return "?"
    return "{:,}".format(int(n))


def duration(s):
    if s is None:
        return "?"
    s = int(round(s))
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    return "%d:%02d:%02d" % (h, m, s) if h else "%d:%02d" % (m, s)


def bar(done, total, width=24):
    if not total:
        return "[" + ("#" * width if done else "-" * width) + "]"
    k = max(0, min(width, int(width * done / total)))
    return "[" + "#" * k + "-" * (width - k) + "]"


def batch_cps(e):
    """The batch's average: all bytes over the whole elapsed time (negotiation included)."""
    if e.get("batch_cps") is not None:
        return e["batch_cps"]
    el, bb = e.get("elapsed"), e.get("batch_bytes")
    return int(bb / el) if el and bb else 0


def batch_eta(e):
    if e.get("batch_eta") is not None:
        return e["batch_eta"]
    bt, cps = e.get("batch_total"), batch_cps(e)
    return max(0, bt - (e.get("batch_bytes") or 0)) / cps if bt and cps else None


def compact(e, width=None):
    """A progress event as one short line, for a status bar or the CLI: name, bytes, %, current and
    file average cps, the file's ETA; with a batch also the file count, the batch average and its ETA.
    Parts are dropped from the right end of the optional ones to fit `width`."""
    name = os.path.basename(e.get("file") or "") or "..."
    b, t = e.get("bytes", 0), e.get("total")
    head = "%s %s%s" % (name, human(b), "/" + human(t) if t else "")
    if t:
        head += " %d%%" % (b * 100 // t)
    parts = [head, "%s cps (avg %s)" % (human(e.get("cps", 0)), human(e.get("avg_cps", 0))),
             "ETA %s" % duration(e.get("eta"))]
    opt = ["errors %d" % e["errors"]] if e.get("errors") else []
    if (e.get("files_total") or 0) > 1 or e.get("batch_total"):
        n = e.get("files_total")
        opt.append("file %d%s" % (min(e.get("files_done", 0) + 1, n or 1 << 30), "/%d" % n if n else ""))
        opt.append("batch avg %s cps" % human(batch_cps(e)))
        if e.get("batch_total"):
            opt.append("batch ETA %s" % duration(batch_eta(e)))
    line = "  ".join(parts + opt)
    while width and opt and len(line) > width:
        opt.pop()
        line = "  ".join(parts + opt)
    if width and len(line) > width:
        # still too long: the gaps narrowed, then the name shortened (its end kept: the extension)
        line = " ".join(parts)
        over = len(line) - width
        if over > 0 and len(name) > 8:
            keep = max(8, len(name) - over - 1)
            line = line.replace(name, "…" + name[len(name) - keep + 1:], 1)
    return line


def fmt_value(v):
    if isinstance(v, bool):
        return "yes" if v else "no"
    if isinstance(v, (list, tuple)):
        return ", ".join(str(x) for x in v) or "none"
    if isinstance(v, dict):
        return " ".join("%s %s" % (k, fmt_value(x)) for k, x in v.items() if x is not None)
    return str(v)


def fmt_info(info):
    parts = []
    for k in INFO_ORDER:
        if k not in info:
            continue
        v = info[k]
        if k == "mtime":
            v = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(v))
        elif k == "mode":
            v = "%o" % v
        elif k == "system":
            v = "%s (%s)" % (v, info.get("system_name", "?"))
        elif k in ("system_name", "date", "size_k"):
            continue
        parts.append("%s %s" % (k.replace("_", " "), v))
    return ", ".join(parts)


def fmt_line(line):
    """The line parameters (Connection.line_info()) as one text."""
    if not line:
        return ""
    from ..flow import line_text
    out = [line_text(line)]
    if line.get("number"):
        out.append("dialled " + line["number"])
    if line.get("connect"):
        out.append(line["connect"])
    return " · ".join(out)


class TransferStatus:
    def __init__(self):
        self.last = {}
        self.files = []          # [{name, total, bytes, done, info}]
        self.messages = []       # recent error messages
        self.results = None
        self.refused = None
        self.flow_hold = None    # seconds TX was held (CTS / DSR), stalled or paused by XOFF (retroterm.flow)
        self.started = time.time()
        self.ended = None

    def feed(self, ev):
        self.last = ev
        kind = ev.get("kind")
        if kind == "file" and (not self.files or self.files[-1]["name"] != ev.get("file")):
            self.files.append({"name": ev.get("file"), "total": ev.get("total"), "bytes": 0, "done": False,
                               "info": {}})
        if self.files:
            f = self.files[-1]
            f["bytes"] = ev.get("bytes", 0) - (ev.get("offset") or 0)
            f["total"] = ev.get("total", f["total"])
            f["info"] = ev.get("info") or f["info"]
            if kind == "done" or (kind == "progress" and not f["done"]) or "cps" not in f:
                # this file's own figures (the log keeps them next to the whole transfer's)
                f["cps"], f["elapsed"] = ev.get("avg_cps"), ev.get("file_elapsed")
            if kind == "done":
                f["done"] = True
        if kind == "error" and ev.get("message"):
            self.messages = (self.messages + [ev["message"]])[-5:]
        if kind == "refused":
            self.refused = ev.get("message")

    def finish(self, results):
        self.results = list(results)
        self.ended = time.time()

    # ---- rendering
    def headline(self):
        e = self.last
        proto = (e.get("protocol") or "?").upper()
        way = {"send": "upload", "receive": "download"}.get(e.get("direction"), "")
        n = e.get("files_total")
        idx = len(self.files)
        files = " file %d%s" % (idx, "/%d" % n if n else "") if idx else ""
        return "%s %s%s  %s" % (proto, way, files, e.get("file") or "")

    def progress_lines(self, width=24):
        e = self.last
        out = []
        b, t = e.get("bytes", 0), e.get("total")
        pct = " %3d%%" % (b * 100 // t) if t else ""
        out.append("file  %s%s  %s%s bytes  ETA %s" % (bar(b, t, width), pct, human(b),
                                                       " / " + human(t) if t is not None else "",
                                                       duration(e.get("eta"))))
        bb, bt = e.get("batch_bytes", 0), e.get("batch_total")
        batch = e.get("files_total", 0) and e.get("files_total") > 1 or bt
        if batch:
            bpct = " %3d%%" % (bb * 100 // bt) if bt else ""
            out.append("batch %s%s  %s%s bytes  files %d%s  ETA %s" % (
                bar(bb, bt, width), bpct, human(bb), " / " + human(bt) if bt else "", e.get("files_done", 0),
                "/%d" % e["files_total"] if e.get("files_total") else "", duration(batch_eta(e))))
        sp = "speed %s cps now, file average %s cps in %s" % (human(e.get("cps", 0)), human(e.get("avg_cps", 0)),
                                                             duration(e.get("file_elapsed")))
        if e.get("efficiency") is not None:
            sp += " (%d%% of the line's %s baud)" % (round(e["efficiency"] * 100), e["line"].get("baud"))
        out.append(sp)
        out.append("      batch average %s cps over the whole %s (negotiation included)" % (
            human(batch_cps(e)), duration(e.get("elapsed"))))
        return out

    def detail_lines(self):
        e = self.last
        out = []
        line = fmt_line(e.get("line"))
        if line:
            out.append("Line:      " + line)
        neg = e.get("negotiated") or {}
        keys = [k for k in ORDER if k in neg] + [k for k in neg if k not in ORDER and k not in
                                                 ("detection", "recovery", "ours")]
        if keys:
            out.append("Variant:   " + "; ".join("%s %s" % (LABELS.get(k, k.replace("_", " ")), fmt_value(neg[k]))
                                                for k in keys))
        if neg.get("detection"):
            out.append("Errors are caught by %s; corrected by %s." % (neg["detection"],
                                                                       neg.get("recovery", "?")))
        peer = e.get("peer") or {}
        if "zrinit" in peer:
            out.append("Peer:      ZRINIT %s; buffer %s" % (peer.get("zrinit_text") or fmt_value(peer["zrinit"]),
                                                          peer.get("buffer") or "0 (full streaming)"))
        if "zsinit" in peer:
            out.append("Peer:      ZSINIT %s, Attn %s" % (fmt_value(peer["zsinit"]), peer.get("attn")))
        if "send_init" in peer:
            out.append("Peer:      Send-Init " + fmt_value(peer["send_init"]))
        if "ours" in neg:
            out.append("Ours:      Send-Init " + fmt_value(neg["ours"]))
        if "header" in peer:
            out.append("Peer:      " + peer["header"])
        info = e.get("info") or {}
        if info:
            out.append("Announced: " + fmt_info(info))
        st = e.get("stats") or {}
        nerr = e.get("errors", 0)
        blocks = max(1, e.get("blocks", 0))
        kb = max(1.0, (e.get("batch_bytes") or 0) / 1024.0)
        counts = ", ".join("%s %d" % (lab, st[k]) for k, lab in STAT_LABELS if st.get(k))
        out.append("Errors:    %d%s; %s bytes resent; %.3f per block, %.3f per KB" % (
            nerr, " (" + counts + ")" if counts else "", human(st.get("bytes_resent", 0)), nerr / blocks, nerr / kb))
        if self.messages:
            out.append("Last:      " + "; ".join(self.messages[-3:]))
        for q in e.get("quirks") or []:
            out.append("Quirk:     " + q)
        if self.flow_hold:
            out.append("Flow:      held, stalled or paused %.1f s in all" % self.flow_hold)
        if self.refused:
            out.append("Refused:   " + self.refused)
        return out

    def file_speeds(self, results):
        """[(cps, elapsed) or (None, None)] for each Result: that file's own average and time."""
        pool = list(self.files)
        out = []
        for r in results:
            f = next((x for x in pool if x["name"] == r.name), None)
            if f is not None:
                pool.remove(f)
            out.append((f.get("cps"), f.get("elapsed")) if f is not None else (None, None))
        return out

    def result_lines(self):
        out = []
        speeds = self.file_speeds(self.results or [])
        for r, (cps, el) in zip(self.results or [], speeds):
            what = "ok" if r.ok else "FAILED: " + (r.error or "error")
            extra = []
            if r.offset:
                extra.append("resumed at %s" % human(r.offset))
            if r.text:
                extra.append("text converted")
            if r.applied.get("mode") is not None:
                extra.append("mode %o applied" % r.applied["mode"])
            elif r.mode is not None and r.announced.get("mode") is not None:
                extra.append("mode %o not applied" % r.mode)
            if r.ok and cps is not None:
                extra.append("%s cps file average in %s" % (human(cps), duration(el)))
            out.append("  %s  %s bytes  %s%s  %s" % (r.name or "?", human(r.bytes), what,
                                                     " (" + ", ".join(extra) + ")" if extra else "", r.path))
        return out

    def lines(self, width=24):
        if not self.last:
            return ["(no transfer yet)"]
        out = [self.headline()] + ["  " + x for x in self.progress_lines(width)] + self.detail_lines()
        if self.results is not None:
            ok = sum(1 for r in self.results if r.ok)
            out.append("Result:    %d of %d file(s) ok; %s bytes in %s, %s cps transfer average (whole time)"
                       % (ok, len(self.results), human(self.last.get("batch_bytes", 0)),
                          duration(self.last.get("elapsed")), human(batch_cps(self.last))))
            out += self.result_lines()
        return out

    def summary(self):
        return "\n".join(self.lines())
