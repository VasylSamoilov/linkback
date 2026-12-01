# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""Printers we offer the palmtop (LLRA 1180h/1183h).

The palmtop's LLRA1 hooks INT 17h, buffers up to 5Ah characters and sends them in 1180h requests. The stock
server opens LPTn raw and closes it after 0B4h ticks (about 10 s) without data, which ends a job; we do the
same, so each job becomes one file or one run of the command.

    --printer LPT1=FILE        append raw bytes to FILE
    --printer LPT1='|lp -o raw'   pipe each job to a command
    --printer LPT1=-           show on stdout (through the palmtop codepage)
Data is passed raw (printer escape codes intact), in the palmtop codepage.
"""
import logging
import subprocess
import sys
import threading

log = logging.getLogger("llra.printer")

IDLE_CLOSE = 0xB4 / 18.2


class PrinterSink:
    def __init__(self, spec, cp=None):
        self.spec, self.cp = spec, cp
        self.out = None
        self.proc = None
        self.timer = None
        self.lock = threading.Lock()
        self.jobs = 0

    def _open(self):
        if self.spec == "-":
            self.out = None
        elif self.spec.startswith("|"):
            self.proc = subprocess.Popen(self.spec[1:], shell=True, stdin=subprocess.PIPE)
            self.out = self.proc.stdin
        else:
            self.out = open(self.spec, "ab")
        self.jobs += 1
        log.info("print job %d to %s", self.jobs, self.spec)

    def __call__(self, data):
        with self.lock:
            if self.timer:
                self.timer.cancel()
            if self.out is None and self.proc is None and self.spec != "-":
                self._open()
            if self.spec == "-":
                text = self.cp.glyphs(data) if self.cp else data.decode("cp437", "replace")
                sys.stdout.write(text.replace("\r\n", "\n"))
                sys.stdout.flush()
            else:
                self.out.write(data)
                self.out.flush()
            self.timer = threading.Timer(IDLE_CLOSE, self.close)
            self.timer.daemon = True
            self.timer.start()

    def close(self):
        with self.lock:
            if self.out is not None:
                self.out.close()
                self.out = None
            if self.proc is not None:
                self.proc.wait(30)
                self.proc = None


def parse(specs, cp=None):
    """['LPT1=...'] -> {0: PrinterSink}"""
    out = {}
    for s in specs:
        name, _, target = s.partition("=")
        name = name.upper()
        if name not in ("LPT1", "LPT2", "LPT3") or not target:
            raise ValueError(f"--printer {s!r}: use LPT1=FILE, LPT1='|command' or LPT1=-")
        out[int(name[3]) - 1] = PrinterSink(target, cp)
    return out
