# linkback

**A Cable to the Past.** Talk to old PCs and palmtops from a modern computer: copy files, see and type on
their screens, and use them as terminals, over the serial and parallel cables they were made for.

linkback is written in Python. It is compatible with:

- **LapLink Remote Access 2.11** (the HP 200LX palmtop, DOS): browse and copy files on the palmtop, serve
  local folders to it as drives, print from it, over the serial cable or the 4-bit parallel cable;
- **LapLink 6**'s DOS remote-control host (LapLink for Windows 6.0 on a DOS PC): see and type on its DOS
  screen, in a terminal or in a window with the real PC fonts;
- **LapLink for Windows 6.0 / 6.0b** (Windows "Cable" serial port): file transfer, compressed or plain,
  and chat;
- **Total Commander's "Port connection"** (direct parallel cable): browse and copy files on a PC that runs
  it, or serve folders to it;
- the **Sharp Zaurus ZR-5000 / ZR-5800 PC Link** (serial cable): list, copy and delete files on the
  organizer and see its free memory; its PC-FILES as files, and its databases (Schedule, To Do, Tel ...) as
  CSV;
- serial terminals, modems, BBSes and the palmtop's own Datacomm, with **retroterm**, a terminal program
  with XMODEM, YMODEM, ZMODEM, Kermit, SEAlink and ASCII transfers, a Kermit server, host mode, and ANSI,
  VT52/100/220/320, Heath-19, TeleVideo, Wyse, ADM, Prestel, Minitel and Tektronix 4010 emulations.

On top of the protocol code there are a **headless core** with a REST API and a **web interface**
(`llcore`), and **Tk windows**: the two-pane file window (`linkback`), the remote screen and the terminal.

It does not include, and does not need, any LapLink, Total Commander, Sharp or Microsoft program on the modern
side; the old machine runs its own original program. The bitmap fonts it ships for drawing the old
screens are listed with their origins in [NOTICE](NOTICE).

## Disclaimer

linkback is an independent personal project, made for preserving and recovering data from old hardware
and software. It is not affiliated with, endorsed by, or supported by Laplink Software, Ghisler Software,
HP, Sharp, Microsoft or any other company, and it contains none of their program code (the fonts it ships are
described in [NOTICE](NOTICE)). Compatibility comes from
observing how the original programs behave. LapLink, Total Commander, HP 200LX, Zaurus and the other product names
are trademarks of their owners and are used here only to say what linkback is compatible with.

It is not production-grade software: it is not meant for commercial use or for anything critical, and it
comes with no warranty (see the GPL). If it helps you get your files off an old machine, it has done its
job. Keep backups of the originals, and work on copies.

## Status

**Not yet tested on real hardware**, except the Zaurus PC Link. What has been tested:

| part | tested against |
|---|---|
| LapLink Remote Access 2.11, serial | our own server and client; the original program in DOSBox-X (nullmodem port) |
| LapLink Remote Access 2.11, parallel 4-BIT | our own peers and a scripted DOS-side peer on a simulated cable only |
| LapLink 6 DOS remote-control host | our own peers; the original host in DOSBox-X |
| LapLink for Windows 6.0b Cable link, file transfer, chat | our own peers; the original program on Windows 95 in an emulator |
| Total Commander port connection | our own client and server and a scripted peer on a simulated cable only |
| Sharp Zaurus PC Link | a simulated Zaurus; a ZR-5800 on a real serial cable (status, listing with and without sizes, get, put, delete, a stopped get, the size probe); the database files: synthetic files, a ZR-5800's own files read offline, and the PC-FILES record stream as a ZR-5800 accepted it (PC Files and Databases in the windows not yet on the device) |
| retroterm transfers | our own implementations, lrzsz (sz/rz/sx/rx/sb/rb) and C-Kermit, on pseudo-terminals |

Real serial ports should behave like the emulated ones; the parallel-cable modes most likely need timing
changes on real ports. Reports are welcome.

## Requirements

- Python 3 (developed on 3.13), on Linux; most parts also run on Windows.
- `pyserial` (3.x) for serial ports and pyserial URLs (`rfc2217://`, `socket://`).
- Optional: Tk (`python3-tk`) for the windows; `ppdev` (Linux) or InpOut32 (Windows) for parallel ports;
  `lrzsz`, `ckermit` and `node` only to run the tests that use them.

Install:

    git clone <this repository> linkback && cd linkback
    python3 -m pip install --user pyserial

There is nothing to build. Run the programs from the repository folder with `python3 -m <program>`.

## Connecting the old machine

- **Serial**: a null-modem cable (USB serial adapters work). LapLink 6's DOS host also needs RTS/CTS and
  DTR to DCD wired, as it runs its port as a modem; linkback answers its modem commands itself.
- **Parallel**: the classic LapLink 4-bit parallel cable, on a real parallel port (`parport:/dev/parport0`
  on Linux, `lpt:0x378` on Windows). USB printer adapters do not work.
- **Emulators**: every serial program also accepts `dosbox:HOST:PORT`, a DOSBox-X `nullmodem` port, so
  you can try everything with the original programs in an emulator first.

## Quick start

### HP 200LX: LapLink Remote Access (`llra`)

On the palmtop, run `D:\BIN\LLRAW` from the DOS prompt (wired COM1), or start the Server application
set to Wire. Then:

    python3 -m llra -p /dev/ttyUSB0 drives
    python3 -m llra -p /dev/ttyUSB0 ls 'C:\_DAT'
    python3 -m llra -p /dev/ttyUSB0 get -r 'C:\_DAT' backup/
    python3 -m llra -p /dev/ttyUSB0 put notes.txt 'C:\_DAT\NOTES.TXT'
    python3 -m llra -p /dev/ttyUSB0 --serve E=~/palm --printer LPT1='|lp -o raw' serve
    python3 -m llra -p parport:/dev/parport0 --realtime drives        (the parallel cable)

`python3 -m llra help` lists the commands (`drives ls cd pwd cat get put rm mkdir rmdir mv attrib df`);
several can be given in one call, separated by `\;`. `--codepage` sets the palmtop's character set for
file names and text (`--codepage list`): the standard DOS codepages, and the palmtop's own sets
`hp200lx-cp437`, `hp200lx-cm866` and the others. `--compress` offers LZS compression when the palmtop runs
its compression module.

### LapLink 6 DOS host: remote control (`ll6`)

On the DOS PC: `LOADRC` with LLW.INI's COM port set up as a modem (`Type=Modem`, `Enabled=Yes`,
`AutoAnswer=Yes`, `DOSModem=<port>`, `Baud=...`) and a `TSI.PWD` file. Then:

    python3 -m ll6 -p /dev/ttyUSB0 dump                       (the screen as text)
    python3 -m ll6 -p /dev/ttyUSB0 keys "dir{enter}" \; wait 1 \; dump
    python3 -m ll6 -p /dev/ttyUSB0 view gui                   (the screen in a window; type into it)
    python3 -m ll6 -p /dev/ttyUSB0 view term                  (in this terminal; "~." leaves)
    python3 -m ll6 -p /dev/ttyUSB0 --look ega view gui        (in one of the PC looks, see below)

### LapLink for Windows: file transfer and chat (`ll6`)

On the Windows PC: a COM port with `Type=Serial` ("Cable") and the port enabled. Then:

    python3 -m ll6 -p /dev/ttyUSB0 peer \; vols \; ls 'C:\'
    python3 -m ll6 -p /dev/ttyUSB0 get 'C:\AUTOEXEC.BAT' .
    python3 -m ll6 -p /dev/ttyUSB0 put report.txt 'C:\TEMP'
    python3 -m ll6 -p /dev/ttyUSB0 --listen 60 chat "hello"

### Total Commander: port connection (`tcport`)

In Total Commander: Net > Port connection, LPT, Server (or Client). Then:

    python3 -m tcport -p parport:/dev/parport0 --codepage cp1252 drives
    python3 -m tcport -p parport:/dev/parport0 --codepage cp1252 get 'C:\DATA\REPORT.TXT' .
    python3 -m tcport -p parport:/dev/parport0 serve D=~/share      (we are the server)

`python3 -m tcport -p PORT help` lists the commands. TC 6.58 names files in the PC's Windows ANSI
codepage (`--codepage cp1252`, `cp1251` ...); TC 11.x on NT also offers UTF-8.

### Sharp Zaurus ZR-5000 / ZR-5800: PC Link (`pclink`)

On the Zaurus: PC Link mode (the serial cable; 9600 baud, 8 data bits, odd parity, no flow control). Then:

    python3 -m pclink -p /dev/ttyUSB0 status
    python3 -m pclink -p /dev/ttyUSB0 dir                    (names and sizes)
    python3 -m pclink -p /dev/ttyUSB0 dir --names-only       (names only: one request)
    python3 -m pclink -p /dev/ttyUSB0 get MEMO.TXT .
    python3 -m pclink -p /dev/ttyUSB0 put memo.txt MEMO.TXT
    python3 -m pclink -p /dev/ttyUSB0 del MEMO.TXT
    python3 -m pclink -p /dev/ttyUSB0 --drive S2: dir \; size BIG.DAT
    python3 -m pclink -p /dev/ttyUSB0 pcfiles                (the PC-FILES entries)
    python3 -m pclink -p /dev/ttyUSB0 pcget HELLO.BIN .
    python3 -m pclink -p /dev/ttyUSB0 pcput hello.bin
    python3 -m pclink -p /dev/ttyUSB0 db                     (the databases and their records)
    python3 -m pclink -p /dev/ttyUSB0 dbcsv TEL1.BOX tel1.csv
    python3 -m pclink -p /dev/ttyUSB0 quit                   (ends PC Link mode on the Zaurus)

`python3 -m pclink help` lists the commands; several can be given in one call, separated by `\;`. The
drives are `S1:` (the unit) and `S2:` (the memory card); the Zaurus keeps its files flat, with no folders.
PC Link mode stays on after each call; only `quit` (and Disconnect in the windows and the core) ends it.
`--password` unlocks a locked Zaurus (ASCII only). `--wake` sends the wake sequence first; it is not
needed when the Zaurus is in PC Link mode already. The Zaurus lists names only, so `dir` asks for each
size by starting a copy and stopping it after the first block: a few seconds per larger file
(`--names-only` skips it). Ctrl-C stops a copy at the next block; a stopped `put` leaves no file on the
Zaurus. `--codepage` (default `zaurus`, the Zaurus's own character set) reads names and text. `-v` writes
every byte on the line to stderr.

`pcfiles`, `pcget NAME [LOCAL]` (the newest entry of that title) and `pcput LOCAL [NAME]` (adds an entry
with `ZRDA SEND`) work on the Zaurus's PC-FILES, read whole from MAILFILE.BOX. `db` lists the application
databases with their record counts; `dbcsv NAME.BOX [OUT.csv]` writes one as CSV (text decoded, dates in
ISO form, other values in hex). PC-FILES entries cannot be deleted or replaced yet. The file format is in
docs/protocols/zaurus-pclink.md, section 11.

In the window and the web pages S1: shows three folders. PC Files: the PC-FILES entries as files (listing
it reads MAILFILE.BOX; copy both ways, no delete). Databases: one read-only CSV per application; Read sizes
reads their .BOX files and shows the record counts. System files: the raw files, as `dir` lists them, for
backups. S2: lists its files raw. A raw listing has the names at once and an empty size; Read sizes (the
window's Commands menu, the Files page's toolbar) reads them one file at a time, with progress and Cancel.
The status line says what the link does (`listing S1:`, `reading MAILFILE.BOX 3/12 KB`, `reading sizes
37/166 NAME`, `copying NAME 3/12 KB`), and every PC Link command with its result and time is a request event (the window's Server mode
list, the web Events list). The connection's "names only" option has no effect now.

### The two-pane window (`linkback`)

    python3 -m linkback
    python3 -m linkback --kind llra -p /dev/ttyUSB0 --codepage hp200lx-cp437

Two panes, this computer and the peer (any of the five kinds above); drag files from one pane to the
other to copy them. LapLink 6's remote screen opens in a window of its own, with a Look picker (VGA,
VGA + DOS codepage or EGA) on its key bar that is remembered for the next time. Needs Tk.

### The terminal (`retroterm`)

    python3 -m retroterm /dev/ttyUSB0 --baud 19200 --codepage hp200lx-cp437     (the palmtop's Datacomm)
    python3 -m retroterm telnet:bbs.example.org:23 --view gui                    (a Telnet BBS, VGA look)
    python3 -m retroterm /dev/ttyS0 --baud 2400 --dial 5550123                   (a modem)
    python3 -m retroterm /dev/ttyUSB0 --view gui --look lcd                      (the palmtop's LCD look)
    python3 -m retroterm /dev/ttyS0 --send a.txt b.txt --protocol zmodem         (one-shot, no screen)
    python3 -m retroterm /dev/ttyS0 --server ~/palmtop                           (a Kermit server)
    python3 -m retroterm /dev/ttyS0 --host ~/files --answer ring                 (host mode: callers get a menu)
    python3 -m retroterm log                                                     (the transfer log)

ZMODEM downloads start by themselves. In the terminal view the command prefix is Ctrl-A (as in minicom;
`--escape` changes it): Ctrl-A then a letter runs a command, and Ctrl-A Z lists them. `--help` lists every
option and more examples.

`--view gui` draws the screen pixel for pixel in one of three PC looks or the palmtop's LCD (`--look`, or
View > Look, Settings, the look in the status bar, and a phonebook entry's `look=`):

- `vga` ("VGA", the default): the bare VGA, its ROM shapes: the open set's 9-dot fonts in 9-dot cells,
  720x400 for 25 rows;
- `vga-cp` ("VGA + DOS codepage"): what a VGA shows after DOS loads a codepage font: 8-dot glyphs (the
  MS-DOS font where you converted one, else the open set's 8-dot font) in 9-dot cells, the 9th column by
  the VGA's rule (C0h-DFh repeat the 8th, so line drawing joins; else blank);
- `ega` ("EGA"): the same 8-dot glyphs in 8-dot cells, 8x14 for 25 rows (640x350), 8x8 for 43; the
  cursor keeps its distance from the cell's bottom; mode 7 as an EGA on a monochrome monitor (9x14);
- `lcd`: the HP 200LX LCD with the palmtop's own fonts (`--lcd-mode 80x25|64x18|40x16`).

## The core and the web interface (`llcore`)

    python3 -m llcore serve                   (http://127.0.0.1:7471)
    python3 -m llcore login --web             (prints and opens a one-time login link)

The core runs every session (LapLink peers of all kinds and retroterm lines) as tasks and keeps their
state and events; the web interface and the CLI only show and control them. The web interface has a
two-pane file view, the remote screens drawn with the real PC fonts (a Look selector on Remote control and
Terminal: VGA, VGA + DOS codepage, EGA, and the palmtop's LCD for the terminal; the look is the session's,
so every page shows the one picked last), the terminal, connections, the transfer log and settings.

Access is by token only, also on localhost. At its first start the core writes an owner token to its
state folder (`~/.local/state/linkback/core/owner-token`, readable by you only). `login --web` turns it
into a one-time link for a browser (valid 2 minutes, one use); the browser then keeps its own token in a
cookie. `python3 -m llcore token create NAME --expires 30d` makes a token for another machine or a script,
`token list` and `token revoke NAME` manage them. The core listens on 127.0.0.1 unless you pass
`--bind`. See [llcore/API.md](llcore/API.md) for the REST API and the websocket stream.

## Fonts

The screens are drawn with real bitmap fonts (`fonts/`, see [fonts/README.md](fonts/README.md)):

- **Open VGA set** (`open-vga-*`): the IBM VGA/EGA text-mode fonts, re-encoded for every supported
  codepage, from [The Ultimate Oldschool PC Font Pack](https://int10h.org/oldschool-pc-fonts/) by VileR,
  licensed under CC BY-SA 4.0 (`fonts/LICENSE-oldschool-pc-font-pack.txt`). The VGA look always uses it,
  in 9-dot cells: the 9-dot fonts give IBM's 9-dot letter forms (M W m w Ж Ш ...), as a real VGA shows
  them in its 9-dot text modes. The VGA + DOS codepage and EGA looks use its 8-dot fonts.
- **HP 200LX fonts** (`rom-*`, `keybez-*`): the palmtop's own LCD fonts in its four sizes and the code
  pages of its ROM and its KEYBEZ keyboard kits, for the LCD look.
- **KEYRUS fonts** (`keyrus-*`): the fonts of the KEYRUS Cyrillic keyboard driver for DOS.
- **MS-DOS fonts** are not included, as they are not redistributable. If you have MS-DOS, convert its
  `EGA.CPI` and the VGA + DOS codepage and EGA looks use them instead of the open set for their codepages:

      python3 fonts/cpi.py /path/to/EGA.CPI            (writes fonts/msdos-cp<N>-8x<H>.json and .psf)

`fonts/openvga.py` rebuilds the open set from the font pack; `fonts/build.py` and `fonts/kits.py` rebuild
the palmtop sets from your own palmtop's ROM image and KEYBEZ kit files (steps in
[fonts/README.md](fonts/README.md)).

## Protocol documents

The protocols linkback speaks are described in [docs/protocols/](docs/protocols/README.md): LapLink
Remote Access 2.11 (serial and parallel), LapLink 6's link, session and remote-control layers, LapLink
for Windows' Cable link, file transfer, chat and compression, Total Commander's port connection, and
the Sharp Zaurus PC Link.

## Tests

    python3 -W ignore -m unittest discover -s tests

The tests need no hardware: the protocols run against our own peers over socket pairs, pseudo-terminals
and a simulated parallel cable, and against lrzsz, C-Kermit and node when they are installed (those tests
are skipped otherwise). A full run takes several minutes.

## Layout

| folder | what |
|---|---|
| `llra/` | LapLink Remote Access 2.11 client and server, serial and parallel; codepages |
| `ll6/` | LapLink 6 DOS remote control; LapLink for Windows Cable link, file transfer, chat |
| `tcport/` | Total Commander's port connection, client and server |
| `pclink/` | Sharp Zaurus ZR-5000 / ZR-5800 PC Link file copy |
| `linkback/` | the two-pane window and its session logic |
| `retroterm/` | the terminal, its emulations and file transfer protocols |
| `dosscreen/` | screen model and PC (VGA, VGA + DOS codepage, EGA) / LCD renderers |
| `llcore/` | the headless core, REST API, websocket and web interface |
| `fonts/` | bitmap fonts, codepage maps and the font converters |
| `docs/protocols/` | protocol documents |
| `tests/` | the test suite |

## Licence

linkback is free software under the GNU General Public License, version 2 or (at your option) any later
version ([LICENSE](LICENSE)). The fonts and the window theme have their own licences; see
[NOTICE](NOTICE).
