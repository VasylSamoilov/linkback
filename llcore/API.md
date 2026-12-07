# llcore API

The core (`python3 -m llcore serve`, http://127.0.0.1:7471 by default) runs every task and keeps every
status and event; clients only stream and show. JSON over HTTP for actions, one websocket per client for
the stream. All paths below are under the core's URL.

## Access

Every `/api/...` request needs a token, also on localhost:

- `Authorization: Bearer llc_<id>.<secret>`, or
- the HttpOnly cookie `llcore_<port>` a web login sets. With the cookie, requests that change something and
  the websocket must come from the core's own page (`Origin` equal to `http://<Host>`), else 403.

Tokens: the owner token is made at the first start in `<state>/owner-token` (0600). The core stores only
salted SHA-256 hashes (`<state>/tokens.json`, 0600). `python3 -m llcore login` makes a CLI token from the
owner token and stores it in `~/.config/linkback/core.json` (0600, `$LLCORE_CONFIG`); `login --url URL
--token T` stores a token made on another machine; `login --web` prints and opens a one-time link.

| Request | What |
|---|---|
| `GET /api/auth/state` | no token needed: `{logged_in, how, token}` |
| `POST /api/auth/cookie {token}` | no token needed: the login page; sets the cookie to that token |
| `POST /api/auth/web-code` | `{code, url, expires_in}`: a one-time link, 120 s, one use |
| `GET /login/<code>` | exchanges the code for a new web token in the cookie, 303 to `/` (`?next=/path`, local only) |
| `POST /api/auth/logout` | clears the cookie; a web token is revoked |
| `GET /api/whoami` | `{token, peer}` |
| `GET /api/tokens` | `{tokens: [{id, name, kind, created, expires, last_used, last_from, by}]}` |
| `POST /api/tokens {name, expires?}` | `{token, record}`; the token is shown this once. expires: `30d`, `12h`, `90m`, seconds |
| `DELETE /api/tokens/<id or name>` | revokes it; its websockets are closed at once: `{revoked, closed}` |
| `DELETE /api/tokens?all=1` | every token but the one asking |

Errors are `{"error": text}` with 400 (bad request), 401 (no or bad token), 403 (another site), 404, 409
(not possible now: not connected, the link is gone, the peer refused), 413, 500.

## Tasks

A task is a LapLink session or a terminal. It has an `id`, a `kind` (`laplink`, `terminal`), a `state`
(`connecting`, `connected`, `busy`, `offline`, `disconnected`, `error`, `failed`, `closed`, `interrupted` =
the core stopped while it ran), a `text` (why), `params` (never a password), and kind-specific fields. It
runs whether or not a client is attached. `<state>/tasks.json` keeps the list across restarts.

| Request | What |
|---|---|
| `GET /api/tasks[?all=1]` | the tasks (all=1: the ended ones too) |
| `POST /api/tasks {type, ...}` | starts one: `{task}` (see below) |
| `GET /api/tasks/<id>` | `{task}` |
| `DELETE /api/tasks/<id>[?forget=1]` | closes it (forget: off the tab list) |
| `GET /api/tasks/<id>/screen` | the whole screen (as in the stream) |
| `POST /api/tasks/<id>/<action> {...}` | `{result}` |

Actions on a link wait for it (a listing queues behind the file being copied): `wait` (seconds, default 20,
at most 120). If it is not done by then the answer is `{result: {op, pending: true}}` and the result comes
later as an `op` message on the websocket.

### LapLink (`type: laplink`)

Start: `kind` (`llra`, `ll6`, `winpeer`, `tcport`, `zaurus`), `port` (a serial port, `dosbox:HOST:PORT`,
`parport:/dev/parport0`, `lpt:0x378`), `speed`, `codepage` (remote names), `password`, `user`, `name` (ours),
`compress`, `timeout`; `serve: [[letter, folder]]`, `printers: [[lpt 0-2, target]]`, `read_only` (LLRA
server mode: the palmtop gets our folders and printers while connected); `role: serve` with `tcport`: our
folders for Total Commander as Client; `short` (tcport: 8.3 names); `look` (`ll6`: `vga`, `vga-cp` or `ega`,
the look the pages draw the DOS screen in; `""` each page's own); `wake` and `names_only` (`zaurus`: the wake
sequence first; `names_only` has no effect now: listings never read sizes).

`zaurus` (Sharp Zaurus PC Link, a serial port at 9600 8O1): drives `S1` (root `S1:\`) and `S2` (the memory
card, listed when there is one), with free space; no folders, no rename (`mkdir` and `rename` fail with a
message); a listing has the names only, `size` null where not known: the `sizes` action reads them (a request
a file) and our own copies learn them, kept for the session; no dates or attributes. While busy the task's
`text` says what the link does (`listing S1:`, `reading sizes 37/166 NAME`, `copying NAME 3/12 KB`,
`deleting NAME`); every PC Link command goes out as a `request` event (`op` the command, `path` the drive
and name, `status` the result and the time it took).

Task fields: `peer`, `line` (the link's own text, `115200 baud`), `line_info` (as a terminal's `line`: LLRA
`flow none` + `wiring "3-wire, no handshake lines"`; LapLink 6 `flow rtscts` + `wiring "DTR→DCD (the host
starts on carrier)"`; the Windows peer `flow rtscts`; the Zaurus `9600, parity odd, flow none` + the same
wiring as LLRA; tcport and the LLRA cable `type parallel, mode 4-bit`), `line_text`, `flow` (the flow state as
for terminals: RTS/CTS links show "TX held (CTS low)"),
`caps` (`attrib`, `free`, `resume`, `md5`, `print`, `chat`, `compress_live`,
`cancel_mid_file`, `sizes`), `files` (false for the remote screen and serving), `compress`, `codepages`, `error`,
`transfers` (the last few: id, title, state, total, done, speed, eta, ratio, file, file_no, files, failed,
elapsed, steps).

| Action | Arguments | Result |
|---|---|---|
| `drives` | | `[{letter, root, free, total, label, text}]` |
| `list` | `path` | `{path, parent, free, items: [{name, size, dir, attr, attr_text, mtime}]}` |
| `mkdir` | `path` (the folder), `name` | `{name}` (8.3 on DOS sides) |
| `rename` | `path`, `name` | |
| `delete` | `items: [{path, dir}]` | `{errors}` (folders with their contents) |
| `attrib` | `items: [{path, attr}]`, `attr` (bits R 1, H 2, S 4, A 20h) | LLRA |
| `copy` | `direction` (`get`: remote to this computer, `put`), `sources` (paths on the source side), `target` (folder on the other), `policy` (`ask` default, `overwrite`, `older` (overwrite when the source is newer by more than 2 s, else skip; skip when a date is not known), `skip`, `rename`, `resume`), `move` | `{transfer}`, or `{prompt}` (the first file that exists) when policy is ask |
| `cancel` | `transfer` (or all) | `{cancelled}` |
| `print` | `path` (a file here), `lpt` 1-3 | `{transfer}` (LLRA) |
| `sizes` | `paths` (files on the Zaurus) | `{transfer}` titled `Sizes`: one step a file, `cancel` stops it between files |
| `codepage` | `name` | the remote names are read anew |
| `compress` | `on` | Windows peer: LZS on or off |
| `md5` | `path`, `local?` | `{md5, local, same}` (Total Commander 11) |
| `chat` | `text` | Windows peer |
| `keys` | `keys: [names or {char, scan, ext, shift}]`, `text`, `literal` | LapLink 6: `enter esc tab backspace up down left right home end pgup pgdn ins del f1-f12 ctrl-alt-del ctrl-break ctrl-esc alt-tab alt prtsc`, `ctrl-X`, `alt-X`, `shift-fN` |
| `repaint` | | LapLink 6 |
| `look` | `look` (`vga`, `vga-cp`, `ega`, `""`) | LapLink 6: `{look}`, stored in the task's `params` for every page |
| `close` | | |

### Terminal (`type: terminal`)

Start: `target` (anything retroterm's `--port` takes: `/dev/ttyUSB0`, `telnet:HOST:PORT`, `dosbox:HOST:PORT`,
`socket://`, `rfc2217://`, `exec:COMMAND`), `baud`, `framing`, `parity`, `flow`, `emulation`, `codepage`,
`download_dir`, `auto` (auto ZMODEM/Kermit), `scrollback`, `ice`, `echo`, `transfer_mode`, `apply_mode`,
`apply_mtime`, `backspace`, `crlf`, `init` (modem), `dial` + `prefix`, `entry` (a phonebook name),
`term_type`, `prompt_timeout` (seconds for "which files?", default 120), `look` (`vga`, `vga-cp`, `ega`,
`lcd`, `lcd:80x25`, `lcd:64x18`, `lcd:40x16`: the look the pages draw it in, also a phonebook entry's
`look=`; `""` each page's own). No target: an offline terminal (host mode can listen).

Task fields: `emulation`, `codepage`, `ice`, `echo`, `doorway`, `capture`, `message`, `busy` (the running
transfer, host mode or server), `line` (type, baud, framing, flow, number, CONNECT), `line_text` (the line
as every interface shows it: `/dev/ttyUSB0 · 19200 8N1 · RTS/CTS+XON/XOFF`), `flow` (below), `lights`, `auto`,
`transfer_mode`, `download_dir`. `flow` is one of `none rtscts dsrdtr xonxoff rtscts+xonxoff dsrdtr+xonxoff`
(`RTS/CTS+XON/XOFF` is accepted too); XON/XOFF on a line without a UART is the core's own.

The flow state (`flow` in the task and in `line` messages; null without a line): `flow`, `hw` (`rtscts`,
`dsrdtr` or null), `hw_ok` (CTS / DSR high; null unknown), `soft` (`driver`: the serial driver's XON/XOFF,
`ours`, or null), `pending` (bytes in the driver's output queue, null when it cannot say), `held` (our output
held by CTS / DSR low), `stalled` (the driver's XON/XOFF and the queue not draining for 0.5 s: inferred),
`paused` (our XON/XOFF got DC3), `suspended` (XON/XOFF off for a binary transfer), `hold_total` (seconds),
`text` ("TX held (CTS low) 2.4 s; XON/XOFF ok"). Holds of a second or more are `flow` events:
`{what: tx-held|tx-stalled|xoff, state: start, since}` and `{what, state: end, duration}`.

| Action | Arguments |
|---|---|
| `keys` | `keys: [up down left right home end pgup pgdn ins del f1-f12 bs enter tab backtab esc alt-X ...]`, `text` (encoded to the codepage), `bytes` (base64) |
| `emulation`, `codepage` | `name` |
| `look` | `look` (as at the start): stored in the task's `params`, every page follows it |
| `ice`, `echo`, `doorway`, `auto` | `on` |
| `capture` | `on`, `path?` (default `<state>/captures/`) |
| `scroll` | `delta` or `to` (0 = live) |
| `clear`, `hangup`, `cancel` | |
| `dial` | `number`, `prefix?` |
| `connect` | `target`, `baud`, `framing`, `flow`, `parity`, `init`, `dial`: a new line |
| `line` | `baud`, `framing`, `parity`, `flow` (any of them): new settings on the connected serial port at once (the port stays open, DTR up; a flow control switched off releases output it held) -> `{line, line_text}` as the port has them now; a `line-settings` event; 409 when not connected, on a line that cannot change live (Telnet, exec, DOSBox, socket://) and for both flow controls on rfc2217:// |
| `lines` | `rts`, `dtr` (serial lines); `resume: true` sends on after DC3 without DC1 (our XON/XOFF only); -> the lights as read back |
| `break` | `ms` (10-5000, default 250): BREAK on a serial port (RFC 2217: SET-CONTROL BREAK on/off), Telnet's IAC BRK, the DOSBox-X nullmodem's break bit; a `break` event; 409 on other lines |
| `upload` | `protocol`, `files` (names uploaded to `/api/uploads/<task>/` or absolute paths), `text?` |
| `download` | `protocol`, `dest?`, `name?` (XMODEM/ASCII), `text?` |
| `kermit` | `command`: `get` (`specs`), `serve` (`dest`), `finish`, `bye`, or a REMOTE command (`dir`, `cd`, `type`, ...) with `args` |
| `host` | `directory`, `password`, `emulation`, `answer` (`ring`/`auto` on a modem), `listen` (port), `bind` |
| `text` | `scrollback?`: `{lines}` the screen as Unicode |

## Prompts

Questions a task asks are pending events any client answers; nobody answering means the default at the
deadline. `GET /api/prompts`, `POST /api/prompts/<id> {answer}`. A prompt may carry `labels` (`{option:
button text}`) and `info` (what it is about). Kinds: `choice` (`options`) and `files` (retroterm's auto-upload
when the remote runs `rz`: upload the files first with `PUT /api/uploads/<task>/<name>`, answer their names;
`null` refuses, the default).

A LapLink copy with policy `ask` plans first, then asks about each file that exists, one prompt at a time
(`choice`; `info: {name, target, keep_both (the new name "keep both" gives), n, of, source: {size, mtime},
existing: {size, mtime}, newer}`, `mtime` a timestamp or null; `size` null when the name is an earlier file
of the same copy). Options: `overwrite`, `skip`, `rename` (keep both), `resume` (tcport) for this file;
`overwrite-all`, `older-all` (overwrite older only), `skip-all`, `rename-all`, `resume-all` for this file and
every one after it in this copy, which are then not asked about; `cancel` (no copy). Each answer is stored as
a `copy-choice` event. The copy starts when every file is settled. The default (nobody answers before the
deadline) is `skip-all`; a task closed meanwhile copies nothing.

## This computer

| Request | What |
|---|---|
| `GET /api/local/list?path=` | `{path, parent, free, sep, drives, items}` (default the home folder) |
| `POST /api/local/mkdir {path, name}`, `/rename {path, name}`, `/delete {paths}` | |
| `GET /api/local/file?path=` | the file (download) |
| `PUT /api/local/file?path=FOLDER&name=NAME[&overwrite=1]` | the body is the file |
| `PUT /api/uploads/<task>/<name>`, `GET /api/uploads/<task>` | files staged for a terminal's uploads |
| `GET /api/ports` | serial and parallel ports, DOSBox-X nullmodem ports, terminal line forms |
| `GET /api/codepages[?kind=]` | codepages (for a LapLink kind, or all in groups) |
| `GET /api/font?look=vga&cp=&h=16` / `?look=lcd&cp=&mode=80x25` | 256 glyphs (hex rows) the canvas draws with; the PC looks `vga` (the open set's 9-dot fonts), `vga-cp` (8-dot glyphs, the MS-DOS font where this copy has it, with the VGA's 9th column) and `ega` (8-dot), `h` 8, 14 or 16: `w` (9, 9, 8), `cell: [width at 80 columns, h]` (EGA mode 7's cells are 9 wide: the page adds the VGA's 9th column), `font` (the source); LCD: the glyphs dosscreen's Rasterizer draws (by Unicode from the palmtop fonts where the codepage has none) and the mode's geometry `cols, rows, cw, h, width, height` (640 x 200, 198 or 192), `cursor`, `colours`, `pixel: [1, 1]` (square: the panel's pixel aspect is not known) |
| `GET /api/info` | the core: folders, kinds, speeds, emulations, protocols |

## Transfer log and phonebook

retroterm's transfer log (`transfers.jsonl` in `$RETROTERM_LOG_DIR` or `~/.local/share/retroterm`); LapLink
copies are written to it too (protocol `LLRA`, `LapLink for Windows`, `Total Commander`).

Each entry has `line` (LapLink copies: the link's `line_info` plus `link`), `line_text` and `flow_hold`
(seconds our output was held, stalled or paused during the transfer); the statistics sum `flow_hold` per
group and group by `flow` too (`rtscts+xonxoff` is a group of its own).
`GET /api/xferlog?limit=&peer=&protocol=&direction=&since=` (newest first), `GET /api/xferlog/stats?by=
peer,protocol&peer=&since=`, `POST /api/xferlog/<n>/(apply-mode|date|convert|undo)` (`{arrival}`,
`{to, codepage}`). `GET /api/phonebook`, `PUT /api/phonebook {entries: [{name, target, options}]}`.

## Events

`GET /api/events?task=&kind=a,b&since=SEQ&before=SEQ&limit=` (oldest first). Every event:
`{seq, ts, kind, task, ...}`, stored in `<state>/events.jsonl`. Kinds:

- `core` (started, stopped), `task` (new), `state` (`state`, `text`), `message` (terminal status line),
  `error`, `auth` (logins, tokens), `local` (this computer's files), `staged`, `phonebook`, `xferlog`;
- `transfer` (a copy queued), `progress` (twice a second at most: a copy's `transfer, done, total, speed,
  eta, ratio, file, file_no, files`, or a terminal transfer's `protocol, direction, file, bytes, total,
  cps, eta, files_total, batch_bytes, batch_total, text`), `transfer-start`, `transfer-end` (a copy:
  `state, ok, files, skipped, bytes, elapsed, ratio, errors`; a terminal: `protocol, direction, auto,
  results: [{name, path, size, bytes, ok, error}], summary`), `cancel`, `done` (a link action's result);
- `request` (LLRA server mode or tcport serving, the Zaurus's PC Link commands: `op, path, status`), `chat`
  (`who, text, mine`), `text` (a Kermit server's long reply), `capture`, `host`;
- `prompt` (`prompt: {id, kind, text, options, default, deadline, labels?, info?}`), `prompt-answered`
  (`prompt, answer, by, timed_out`), `copy-choice` (a copy's answer for a file that exists: `choice, file,
  files` (how many it settled: 1, or this one and the rest for an "-all" answer), `skipped, title`).

## The websocket

`GET /api/ws` (upgrade; token as above; `?events=N` recent events in the snapshot, default 200). First
message:

    {"type": "snapshot", "seq", "time", "tasks": [task + "screen_state" for tasks with a screen],
     "events": [...], "prompts": [...], "core": {...}}

then live:

- `{"type": "event", "event": {...}}`: each stored event as it happens;
- `{"type": "task", "task": {...}}`, `{"type": "task-removed", "task": id}`;
- `{"type": "screen", "task", ...}`: `full: true` with `cols, rows, mode, graphics, w, h, cursor [row, col],
  cv (visible), shape [first, last line], blink (attribute bit 7 blinks), palette, view (scrollback offset),
  scrollback, chars, attrs (base64, a byte per cell), px (graphics: a byte per pixel), gpal (graphics: the
  colour of each pixel value as dosscreen draws it), ext (videotex extras on: then mosaic and dh, a byte per
  cell each)`; else changes: `rows: [[row, chars, attrs (, mosaic, dh)]]`, `band: [y0, y1, pixels]`, `cursor`, `cv`, `shape`, `scrollback`;
- `{"type": "line", "task", "lights": {rx, tx, rts, dtr, cts, dsr, cd, ri, set}, "rx", "tx", "flow"}` (byte
  counts; `flow` the flow state, sent on every change and while a hold lasts). The modem lines are read
  from the port: TIOCMGET (Linux, macOS, BSD), IOCTL_SERIAL_GET_DTRRTS and GetCommModemStatus (Windows),
  NOTIFY-MODEMSTATE and SET-CONTROL requests (RFC 2217); a line the port cannot read is left out, and `set`
  lists RTS / DTR shown as we set them because the port cannot read them back (a pty, a refusing driver,
  an RFC 2217 server that does not answer the request);
- `{"type": "op", "task", "op", "action", "ok", "result" | "error"}`;
- `{"type": "bell", "task"}`.

A client sends nothing but `{"type": "ping"}` (answered with `pong`); actions go to the REST API. A client
that falls behind is dropped; it reconnects and gets a new snapshot.
