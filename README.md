# c64-re-toolkit

Tools for taking Commodore 64 games apart: read and change G64 disk images, disassemble code and run single routines
without an emulator, search a whole disk, draw the screen from memory and read its text; and, with the VICE emulator, run a
game frame by frame, replay inputs exactly, watch which instructions use an address, record every frame, map a game
automatically, and let a bot play only as a person could.

**Who it is for:** anyone who reverse-engineers a C64 game and wants small tools that can be scripted from Python and that
say plainly what they cannot do; and anyone who lets a program play a C64 game and wants to show, with a record that
others can check, that it played through the keyboard, the joystick and the screen alone.

**What it needs:** Python 3.10 or later, and nothing else for the tools that need no emulator. It was written for 3.10 and
tested on Python 3.12.3 only, on Linux only. Six of the sixteen tools need the VICE emulator with the vice-mcp add-on, and
two more use it for part of their work; making videos needs ffmpeg 5.1 or later. Nothing of these is included here; see
[Getting VICE](#getting-vice) and [THIRD-PARTY.md](THIRD-PARTY.md).

**Licence:** MIT, see [LICENSE](LICENSE). The repository holds no game data: every example and test uses made-up data that
is built here.

## Quick start

None of this needs an emulator. Run it in this folder: it makes a small made-up disk, lists it, takes a file out, searches
the disk for a word, and reads a sector that has a fault on purpose.

```
$ python3 -m c64re.testdisk example.g64
$ python3 -m c64re.g64 dir example.g64
  0 "example disk" ex 2a
  1     4 blocks  prg   "hello" starts at 17/0
  2     1 block   seq   "notes" starts at 17/13
659 blocks free
$ python3 -m c64re.g64 extract example.g64 hello hello.prg
hello.prg: 782 bytes
$ python3 -m c64re.disksearch text example.g64 notes
not searched: track 5 sector 3: bad checksum: $55 on the disk, $00 from the data
17/13+$0a "notes"  ascii/petscii/screen: NOTES
18/1+$25  ascii/petscii/screen: NOTES
2 places with this text
$ python3 -m c64re.g64 sector example.g64 5 3
error: track 5 sector 3: bad checksum: $55 on the disk, $00 from the data
```

Every tool is a module, run as `python3 -m c64re.NAME`; `--help` describes each. There is no installation: the commands run
from this folder as they are. To import `c64re` from your own scripts in other folders, install it into your Python with
`pip install -e .` in this folder, or put this folder on `PYTHONPATH`.

## The tools

| Tool | What it does | What it cannot do | Needs |
|---|---|---|---|
| [`c64re.g64`](docs/offline-tools.md#disk-images-c64reg64) | Reads G64 disk images, checks every sector, extracts files, replaces sectors | D64, NIB; copy protection in the raw track; whole files or the directory | – |
| [`c64re.testdisk`](docs/offline-tools.md#made-up-test-disks-c64retestdisk) | Makes made-up G64 disks with files and known faults, for tests and examples | Copy protection; see its section | – |
| [`c64re.opcodes`](docs/offline-tools.md#opcode-table-c64reopcodes) | The 151 official opcodes of the 6502 | The unofficial ones | – |
| [`c64re.cpu`](docs/offline-tools.md#simulator-for-single-routines-c64recpu) | Runs one routine in a simulated 6502, with hooks and a cycle count | Chips, ROMs, interrupts, unofficial opcodes | – |
| [`c64re.disasm`](docs/offline-tools.md#disassembler-and-tracer-c64redisasm) | Follows code, prints listings, finds who uses an address, shows self-modifying code | See code reached only through pointers, tables or interrupts | – |
| [`c64re.disksearch`](docs/offline-tools.md#disk-search-c64redisksearch) | Finds text and uses of an address on a whole disk, maps what is explained | Read a game's own file system; search for any pattern of bytes | – |
| [`c64re.emulator`](docs/emulator.md#emulator-control-c64reemulator) | Starts private VICE emulators and drives them: frames, breakpoints, keys, memory, snapshots | Sound; go on after a lost answer | VICE with vice-mcp |
| [`c64re.inputs`](docs/emulator-tools.md#input-scripts-c64reinputs) | Plays keys, joysticks and disks at exact frames, and checks that two runs are the same | Compare the drive's memory | VICE with vice-mcp |
| [`c64re.monitor`](docs/emulator-tools.md#plain-vice-client-c64remonitor) | Memory, registers, breakpoints and exact frames with an ordinary VICE | Protect VICE's monitor, which has no password | an ordinary VICE |
| [`c64re.watch`](docs/emulator-tools.md#memory-watcher-c64rewatch) | Names the instructions that use an address, logs loads, finds counters | Be sure of every value; it marks what it is not sure of | VICE with vice-mcp |
| [`c64re.pictures`](docs/pictures-and-text.md#picture-decoder-c64repictures) | Draws the screen from memory and the registers, splits and sprites included; raw bytes as sprites, characters, bitmaps | Changes within a line, such as FLI or open side borders; it names the lines it cannot draw exactly | – (VICE for `capture`) |
| [`c64re.screentext`](docs/pictures-and-text.md#text-reader-c64rescreentext) | Reads text from screens of characters, bitmaps and pictures with any font | Letters wider than 8 pixels, text under sprites; it never guesses a cell | – (VICE to wait for a still screen) |
| [`c64re.recording`](docs/bots-and-proof.md#verified-recording-c64rerecording) | Records every frame of a replay, makes a lossless video, verifies and compares recordings | Sound; what happens within a frame | VICE with vice-mcp; ffmpeg for the video |
| [`c64re.clues`](docs/bots-and-proof.md#clue-order-check-c64reclues) | Shows that each clue a bot used was on the screen before the step | Know what a bot understood | – |
| [`c64re.fairplay`](docs/bots-and-proof.md#fair-play-guard-c64refairplay) | Lets a bot play only through what a person could do and see, logs every look, keeps a referee apart | Stop a bot that attacks the computer itself: it is a referee, not a sandbox | VICE with vice-mcp |
| [`c64re.explore`](docs/explore.md#state-explorer-c64reexplore) | Tries every action from every state on several emulators, from a plug-in that describes the game | Explore without a plug-in | VICE with vice-mcp |

Each tool's section says what goes in, what comes out, gives an example, and lists everything the tool cannot do:

- [docs/offline-tools.md](docs/offline-tools.md): disk images, test disks, opcodes, the simulator, the disassembler and the
  disk search, which need no emulator.
- [docs/emulator.md](docs/emulator.md): getting the emulator, and driving it.
- [docs/emulator-tools.md](docs/emulator-tools.md): input scripts, the client for an ordinary VICE, and the memory watcher.
- [docs/pictures-and-text.md](docs/pictures-and-text.md): the picture decoder and the text reader.
- [docs/bots-and-proof.md](docs/bots-and-proof.md): verified recordings, the clue-order check and the fair-play guard.
- [docs/explore.md](docs/explore.md): the state explorer.

The commands in these files are run from this folder, and each file makes the made-up files that its examples need.

## Getting VICE

The tools marked "VICE with vice-mcp" need [vice-mcp](https://github.com/barryw/vice-mcp), version v3.14.0: a build of the
VICE 3.10 emulator by another author, with a control server added, which you get as one download (or build from its
source). It is not an add-on to a VICE you already have. [Getting the emulator](docs/emulator.md#getting-the-emulator)
says where to get it, what your system must have for it, and how to write the config file that the tools read.
`c64re.monitor` works with an ordinary VICE instead, which you start yourself or let it start.

The C64's own ROMs come inside the VICE download; none is included here. Disk images must be G64. A D64 image can be turned
into a G64 with VICE's own `c1541`, as [the section on disk images](docs/offline-tools.md#from-a-d64-to-a-g64) shows.

## What runs on your computer

Nothing here runs anything by surprise, but some files and options make other programs run. Treat them like scripts:

- **The config file of the emulator** names the program to start and extra arguments for it, and with `speed_up` a library
  that is loaded into that program. Only that the program is a file is checked. A config file from someone else can run
  anything.
- **A plug-in of `c64re.explore`** is a Python file, and is run as code. **The bot of `c64re.fairplay`** is any command you
  give, and runs as your user.
- **A store of `c64re.explore` from someone else** runs nothing by its own word: `run` uses the config file and the plug-in
  that you name, not those that the store names, and only a plug-in with the sha256 that the store was begun with. A store
  with links, with tables or names of snapshots that the explorer does not write, or with a SQLite journal is refused. Its
  snapshots are loaded into the emulator as they are, though, and what it says about the game is only its maker's word:
  `check` plays its paths from power-on.
- **The emulator** listens on `127.0.0.1` only, on a free port from the config's range (6600 to 6699 unless it says
  otherwise). The password that it takes commands with is on its command line, where other users of the computer can see
  it; it keeps out mistakes, not attacks. An ordinary VICE's binary monitor has no password at all.
- **The tests** start a stand-in for the emulator that listens on `127.0.0.1`, on the first free port from 6700 to 6799.
  With `C64RE_VICE` set and a C compiler present, they compile `c64re/shorttick.c` and load it into the emulator.

Everything else runs no program but the emulator, its virtual screen (Xvfb), ffmpeg and Python itself. It reads the
files that you name and those that they name in turn, as a config file, a game file, a clues file or a store does. It
writes the files and folders that you name, and private temporary folders that it removes again. An existing file is not
overwritten unless you ask; two commands go on in a folder that is there: `explore run` in its store, and `recording
video`, which adds the video to the recording.

## Running the tests

```
python3 -m unittest
```

runs every test that needs no emulator: 514 of the 568, in about 13 minutes. The other 54 need a program and are skipped
unless its path is given:

```
C64RE_VICE=/path/to/vice-mcp/bin/x64sc C64RE_C1541=/path/to/vice-mcp/bin/c1541 C64RE_PLAIN_VICE=/path/to/plain/bin/x64sc python3 -m unittest
```

With all three, all 568 ran and passed, in about 19 minutes. Both counts and times are of one run each, with Python 3.12.3
on Linux, VICE 3.10 with vice-mcp v3.14.0, its `c1541`, and an ordinary VICE 3.10 without a window.

`C64RE_VICE` is VICE with the add-on, `C64RE_C1541` the disk tool of VICE, `C64RE_PLAIN_VICE` an ordinary VICE (add
`C64RE_PLAIN_DISPLAY=none` if it has no window). `C64RE_CASES=7500` makes the comparisons with VICE of the picture decoder,
the memory watcher and the simulator `c64re.cpu` five times as long. The tests of the recording also use ffmpeg and ffprobe if they
are found. Run one test run at a time: two runs on one computer share the ports above.

## Never tested

- A real C64, a real 1541 drive, tapes, cartridges, or any other hardware.
- Any commercial game: everything was tested on made-up programs, disks and pictures only.
- Other versions of VICE than 3.10; other versions of vice-mcp than v3.14.0, ready to use for Linux on x86-64; vice-mcp
  built from source as [Getting the emulator](docs/emulator.md#getting-the-emulator) describes; its headless builds.
- macOS and Windows: only Linux (Ubuntu 24.04). The speed-up is for Linux with glibc only.
- Python 3.10 and 3.11: only 3.12.3. ffmpeg other than 6.1.
- Disk formats other than G64; drives other than the 1541; PAL-N and the old NTSC chip with 64 cycles a line.
- The advice to run a bot as another user, in `c64re.fairplay`.
