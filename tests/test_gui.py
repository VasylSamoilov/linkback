# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright 2026 Vasyl Samoilov
"""retroterm's GUI without a display: the phonebook written back (its comment lines kept) and the
connection form's values to and from phonebook entries. The window itself is clicked through on a
private Xvfb (README, Tests)."""
import os
import tempfile
import unittest

from retroterm import phonebook
from retroterm.gui import entry_fields, fields_entry


class EntryLook(unittest.TestCase):
    def test_entry_look_reaches_the_view(self):
        """A phonebook entry's look= goes to a view that has looks (the GUI's set_look); one without (the
        term view) ignores it; the GUI's names are the looks dosscreen draws and the LCD."""
        from unittest import mock

        from dosscreen.vga import LOOKS as PC
        from retroterm.commands import Commands
        from retroterm.gui import LOOKS
        view = mock.Mock(spec=["term", "set_look", "codepage_changed"])
        Commands.apply_entry(view, {"look": "ega"})
        view.set_look.assert_called_once_with("ega")
        plain = mock.Mock(spec=["term", "codepage_changed"])
        Commands.apply_entry(plain, {"look": "ega"})
        self.assertEqual(dict(LOOKS), dict(PC, lcd="HP 200LX LCD"))


class PhonebookForm(unittest.TestCase):
    def test_save_keeps_comments(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "pb.txt")
            with open(path, "w") as f:
                f.write("# my notes\n\nOld | 555-1 | baud=2400\n")
            entries = phonebook.load(path) + [phonebook.Entry("BBS", "telnet:bbs.example.org:23",
                                                              {"emulation": "ansi"})]
            phonebook.save(entries, path)
            with open(path) as f:
                text = f.read()
            self.assertTrue(text.startswith("# my notes\n\n"))
            back = phonebook.load(path)
            self.assertEqual([(e.name, e.target, e.options) for e in back],
                             [("Old", "555-1", {"baud": "2400"}), ("BBS", "telnet:bbs.example.org:23",
                                                                  {"emulation": "ansi"})])

    def test_fields_round_trip(self):
        for e in (phonebook.Entry("P", "/dev/ttyUSB0", {"baud": "9600", "framing": "7E1", "flow": "rtscts",
                                                         "codepage": "cp866"}),
                  phonebook.Entry("M", "555-0123", {"baud": "2400", "framing": "8N1", "flow": "none"}),
                  phonebook.Entry("T", "telnet:bbs.example.org:2323", {}),
                  phonebook.Entry("S", "socket://localhost:7000", {}),
                  phonebook.Entry("D", "dosbox:127.0.0.1:7101", {"parity": "even"}),
                  phonebook.Entry("X", "exec:sh -c 'echo hi'", {})):
            v = entry_fields(e)
            back = fields_entry(v, e.options)
            self.assertEqual(back.target, e.target, v)
            self.assertEqual(back.name, e.name)
            for k in ("codepage", "parity"):
                self.assertEqual(back.options.get(k), e.options.get(k), (e, back))
            if v["type"] in ("serial", "modem"):
                self.assertEqual((back.options["baud"], back.options["framing"], back.options["flow"]),
                                 (e.options["baud"], e.options["framing"], e.options["flow"]))
        self.assertEqual(entry_fields(phonebook.Entry("M", "555-0123", {}))["type"], "modem")
        e = phonebook.Entry("D", "dosbox:127.0.0.1:7101", {"flow": "xonxoff"})     # software XON/XOFF kept
        self.assertEqual(fields_entry(entry_fields(e), e.options).options.get("flow"), "xonxoff")

    def test_status_texts(self):
        from retroterm.flow import FlowMonitor
        from retroterm.gui import status_texts

        class Ser:
            cts, dsr, out_waiting = False, True, 120

        class Line:
            def flow_probe(self):
                return {"flow": "rtscts+xonxoff", "ser": Ser(), "soft": "driver"}
        clock = iter([10.0, 11.5]).__next__
        m = FlowMonitor(clock=clock)
        m.poll(Line())
        st = m.poll(Line())
        info = {"type": "serial", "target": "/dev/ttyS0", "baud": 19200, "data_bits": 8, "parity": "none",
                "stop_bits": 1, "flow": "rtscts+xonxoff", "number": "5550123"}
        self.assertEqual(status_texts(info, st),
                         ("●  /dev/ttyS0 · 19200 8N1 · RTS/CTS+XON/XOFF · ☎ 5550123",
                          "TX held (CTS low) 1.5 s"))
        self.assertEqual(st["text"], "TX held (CTS low) 1.5 s; XON/XOFF ok")     # the web pages' full text
        self.assertEqual(status_texts({}, {}, online=False), ("○  Offline", ""))


if __name__ == "__main__":
    unittest.main()
