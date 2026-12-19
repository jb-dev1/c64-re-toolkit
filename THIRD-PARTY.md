# Third-party software

This repository contains no code from other projects, neither as source nor as a program. Everything below is run as a
separate program, if you have it and give its path, or, for Python, runs this code.

| Software | Needed for | Licence | Included here? |
|---|---|---|---|
| [Python](https://www.python.org/) 3.10 or later, with its standard library | Everything | PSF License Version 2 | No |
| [VICE](https://vice-emu.sourceforge.io/) 3.10, the emulator, in the build of vice-mcp, which has a control server built in | `c64re.emulator` and the tools that use it: `inputs`, `watch`, `recording`, `fairplay`, `explore`, and `pictures capture` | GNU GPL, version 2 or later | No; it runs as a separate program, if you give its path |
| [vice-mcp](https://github.com/barryw/vice-mcp) v3.14.0, VICE with a control server that lets programs drive it, from another author, as one download | the same | GNU GPL, version 2 or later, as VICE | No; the same |
| An ordinary VICE 3.10 | `c64re.monitor` | GNU GPL, version 2 or later | No; the same, or you start it yourself |
| `c1541`, the disk tool of VICE | Optional: a test that compares `c64re.g64` with it | GNU GPL, version 2 or later | No; the test runs it, if you give its path |
| [FFmpeg](https://ffmpeg.org/) 5.1 or later: `ffmpeg`, and `ffprobe` for one test | Optional: the lossless video of `c64re.recording`, and checking it | GNU LGPL, version 2.1 or later; GNU GPL, version 2 or later, for builds with GPL parts, such as Debian's and Ubuntu's | No; it is run as a separate program if it is found. Without it there is no video, and everything else works |
| Xvfb, the invisible screen of [X.Org](https://www.x.org/) | Optional: `c64re.emulator`, if the emulator has a window and you do not want to see it | MIT and similar | No; it runs as a separate program |
| A C compiler, such as [GCC](https://gcc.gnu.org/) | Optional: to build the speed-up of `c64re.emulator` | GNU GPL, version 3 or later, for GCC | No |
| [Graphviz](https://graphviz.org/), the program `dot` | Optional: to draw the graph that `c64re.explore graph --dot` writes, as `docs/explore.md` shows | Eclipse Public License 1.0 | No; the toolkit never runs it |

**None of these licences limits publishing this repository under the MIT licence.** The GPL of VICE and
the add-on has conditions for those who pass on these programs or something made from their code. This repository does
neither: our code starts the emulator as a separate program and talks to it over a connection on the same computer.
`c64re.monitor` speaks the protocol that the manual of VICE describes, and contains nothing from VICE's source. FFmpeg's
licences concern passing on FFmpeg; `c64re.recording` only runs it and sends it pictures.

Where the licences were read:

- VICE 3.10: in its source, as released (`vice-3.10.tar.gz`), the file `COPYING` is the GNU GPL, version 2, and the notices
  in `README` and in the source files, such as `src/main.c`, say "either version 2 of the License, or (at your option) any
  later version". The same holds for `c1541`, which is part of that source.
- vice-mcp v3.14.0: the ready-to-use release (`v3.14.0-linux-x86_64-gui.zip`) holds the programs and VICE's data, but no
  licence file. Its source at the tag v3.14.0, read on 2026-12-16, says in its README that the add-on has the same licence as
  VICE, and its source files carry the same notice, with "or (at your option) any later version". GitHub shows no licence
  for that repository, because the text is not in its top folder but in `vice/COPYING`.
- FFmpeg: the file `copyright` of the Debian package (`/usr/share/doc/ffmpeg/copyright` on Debian and Ubuntu) names
  LGPL 2.1 or later for most files, GPL 2 or later for some, and others under similar free licences; it says that the
  packages are never combined with non-free libraries. The `ffmpeg` of Ubuntu that the tests used was built with
  `--enable-gpl`, so that build as a whole is under the GPL, version 2 or later.
- Graphviz: the file `copyright` of its Debian package names the Eclipse Public License 1.0 for the program, with MIT and
  zlib-style licences for some parts.

Things to know, although they do not concern publishing:

- VICE comes with the ROMs of the C64 and the 1541 drive, whose copyright belongs to Commodore and its successors, as its own
  README says. Nothing from them is in this repository. Several tools read the character ROM or the palette from your own
  VICE folder or from a file that you name; the tests use made-up ones, or read them from the running emulator.
- A snapshot, a memory image, a recording, a video, a store of `c64re.explore` or a run of `c64re.fairplay` may contain parts
  of the game that you work on. Do not publish those unless you may.
- `c64re.explore` keeps its store in SQLite, through the module `sqlite3` of Python's standard library; SQLite itself is in
  the public domain.
- `c64re/shorttick.c` is our own. It contains nothing from VICE; it only changes the length of one sleep.

The tests check the simulator against facts about the 6502 from two web pages, which `tests/published.py` names. The cycle
counts are written down there in our own form, and the decimal-mode arithmetic follows the steps of the second page, which
is named there.
