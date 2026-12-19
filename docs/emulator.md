# Emulator control

How to get the emulator that most of the other tools need, and how to drive it. Run the commands from the repository's
folder.

## Emulator control: `c64re.emulator`

Starts private copies of the VICE emulator and drives them from Python: run exactly so many frames, stop at an address or
when memory changes, press keys, look at memory and the screen, and save the whole machine. Later tools build on it.

**In:** a config file, and a disk image or a snapshot.
**Out:** whatever you ask for: memory, registers, what ended a run, a picture of the screen, a snapshot with a note about how
it was made.

### Getting the emulator

You need [vice-mcp](https://github.com/barryw/vice-mcp), version **v3.14.0**: the VICE 3.10 emulator as built by another
author, with a control server added to it, which the tools here speak to. You get it as one download, which holds the
whole emulator and the C64's ROMs; it is not an add-on to a VICE that you have already. An ordinary VICE does not work;
[`c64re.monitor`](emulator-tools.md#plain-vice-client-c64remonitor) is for that one. Nothing of either is included here.
Only the ready-to-use build below was tested, on Linux (Ubuntu 24.04, x86-64).

- **Ready to use:** get `v3.14.0-linux-x86_64-gui.zip` from the
  [release v3.14.0](https://github.com/barryw/vice-mcp/releases/tag/v3.14.0). GitHub gives its sha256 as
  `92e8f498a1ee6c25e5b33ab6d7ea0cfdeebbf2a20410f25851f17558a1ec211e`. Unpack it anywhere. The program is `bin/x64sc` in it,
  and VICE's own files are in `share/vice` beside `bin`; keep the two together. It uses the system's libraries: among
  others GTK 3, GLEW, libmicrohttpd, libcurl, PulseAudio, ALSA, PortAudio, JACK, libpcap, libusb, libieee1284, FLAC,
  mpg123 and LAME. If it does not start, `ldd bin/x64sc` shows which are missing.
- **Built by yourself (not tried here):** the section "Building from Source" of the add-on's README lists what must be
  installed. Then:

  ```
  git clone --branch v3.14.0 --depth 1 https://github.com/barryw/vice-mcp
  cd vice-mcp/vice
  ./autogen.sh
  mkdir build && cd build
  ../configure --enable-mcp-server --enable-gtk3ui --prefix="$HOME/vice-mcp"
  make && make install
  ```

- **An invisible screen:** this build opens a window. So that you do not see it, install the program `Xvfb` (the package
  `xvfb` on Debian and Ubuntu). The release also has "headless" builds, which need none; then write `display = none` in the
  config file. They were not tried here.
- **A config file:** copy [examples/emulator.ini](../examples/emulator.ini) and write the path of `x64sc` in it.
- **Optional, the speed-up:** `cc -O2 -fPIC -shared -o shorttick.so c64re/shorttick.c -ldl`, and `speed_up = shorttick.so` in
  the config file. Without it, every command waits about a sixtieth of a second for the emulator. It makes no difference to
  the emulated machine. It is a library that the emulator loads (`LD_PRELOAD`, so Linux with glibc only), and it makes every
  sleep of exactly 16,666 microseconds in the emulator one of 200,000 nanoseconds, or of the number in the environment
  variable `C64RE_TICK_NS`. An emulator that stands still then wakes 5,000 times a second instead of 60, which costs some
  processor time. Measured on one computer:

  | | without | with |
  |---|---|---|
  | run one frame | 53 ms | 3 ms |
  | run one frame and read all memory | 87 ms | 5 ms |
  | read the registers | 17 ms | 0.3 ms |
  | run 1000 frames at once | 2.3 s | 1.8 s |

### Using it

From the command line, the options are carried out in the order in which you give them: `--load FILE` a snapshot,
`--frames N`, `--until ADDRESS` (at most `--most` frames, by default 1000), `--type TEXT`, `--show FIRST-LAST` (from the
memory that `--bank` names, by default `cpu`), `--picture FILE` and `--save FILE`. `--disk FILE` puts a disk in drive 8.
An example with the made-up disk of `c64re.testdisk`:

```
$ python3 -m c64re.testdisk example.g64
$ python3 -m c64re.emulator emulator.ini --disk example.g64 --frames 150 --type 'LOAD"$",8\n' --frames 250 \
>     --type 'LIST\n' --frames 30 --picture directory.png --save directory.vsf
150 frames, ended by: frames, at $e5cd
250 frames, ended by: frames, at $e5d4
30 frames, ended by: frames, at $e5d4
directory.png: the screen at frame 520
directory.vsf: snapshot at frame 520
pc=e5d4 a=00 x=00 y=0a sp=f2 n=0 v=0 d=0 i=0 z=1 c=0
$ python3 -m c64re.emulator emulator.ini --load directory.vsf --until ea31
directory.vsf: frame 520, changed by hand: no
0 frames, ended by: address, at $ea31
pc=ea31 a=00 x=ec y=0a sp=ec n=0 v=0 d=0 i=1 z=1 c=0
```

In Python:

```python
from c64re.emulator import Config, Emulator

with Emulator(Config.load("emulator.ini"), disk="example.g64") as emulator:     # stopped at power-on
    emulator.run(150)                           # frames; a C64 needs about 150 to start
    ended = emulator.run_to(0xEA31, frames=10)  # until the program gets there, but at most 10 frames
    ended.reason                                # "address", "frames", "breakpoint" or "time"

    number = emulator.breakpoint(0x0400, 0x07E7, on="write")    # on="run", "read", "write" or several
    emulator.run(60)                            # ended by "breakpoint": something wrote to the screen
    emulator.registers()                        # just after the instruction that did it
    emulator.remove_breakpoint(number)

    emulator.type("PRINT 1+2\n")
    emulator.tap("F1")                          # or press() and release()
    emulator.joystick("up", "fire", port=2)     # held until the next call; joystick() lets go
    emulator.read(0x0400, 40)                   # what the program would read there now
    emulator.read(0xD000, 16, bank="ram")       # the RAM under the chips; also "rom" and "io"
    emulator.memory()                           # all 64 KB of RAM
    emulator.write(0xD020, b"\x02")             # changes memory by hand
    emulator.set_registers(pc=0xC000, a=1)
    emulator.cycles()                           # processor cycles since power-on

    emulator.attach("example.g64")              # another disk; the emulator works on a copy
    emulator.detach(save="played.g64")          # keeps what was written to that copy
    emulator.picture("screen.png")              # kind="bmp": VICE's BMP, its colours in the order of the colour numbers
    emulator.save("here.vsf", "before the door")
    emulator.load("here.vsf")
```

Use several emulators at once by making several, for example one in each thread. Each takes a free port by itself.

**What it promises**

- Every run repeats exactly. Two runs from power-on with the same disk and the same input have the same memory, registers,
  cycles and pictures after the same number of frames, in NTSC and in PAL, also while a disk loads, and at full speed as at
  real speed. The list `SETTINGS` in `c64re/vice.py` has the settings that this needs, each with its reason.
- Your own VICE settings and your disk images are never touched. Each emulator has its own port, settings, folder, invisible
  screen and copies of the disks.
- Nothing of the processes started here is left when your program ends, also after an error, Ctrl-C or `kill -9`, and
  also when a forked copy of your program lives on. Only what was started here is stopped. If `program` in the config is a
  script that starts the emulator, the keeper can stop only the script.
- A command never reaches another emulator by accident. Each one takes commands only with a password of its own, so another
  program on the same port is noticed.
- Every run says what ended it. A command is sent once and never repeated. If there is no answer, you get an error that says
  so, and that emulator takes no more commands, because nobody knows what state it is in.
- A run or a step begins with the instruction where the machine stands, whatever stopped it there. A breakpoint on that
  instruction counts only when the program gets there again. VICE itself sometimes stops there at once, and a step of one
  instruction sometimes runs nothing, depending on how the machine stopped; so that instruction is run alone first, without
  those breakpoints, and a step that ran nothing is made again.
- `write(..., "ram")` reaches the RAM, and `"io"` the chips, also when a program has made bits of the memory switch inputs at
  `$0000`. `$0000` and `$0001` are as they were afterwards.
- The note beside a snapshot (`here.vsf.json`) lists the last 1000 steps that led to it, says whether memory or registers were
  changed by hand, also before an earlier snapshot that it was made from, and recognises its snapshot by a checksum.

**What it cannot do**

- Work with an ordinary VICE, or under Windows. macOS was not tried, and the speed-up is for Linux only. Only v3.14.0 of
  the add-on was tested; another version may lack a command, which the start then names.
- Keep others on your computer out. The password shows in the list of processes; it prevents accidents, not attacks.
- Start in the middle of a game, unless you have a snapshot. There is no shortcut for loading: the drive is emulated fully.
- See the memory or the processor of the drive.
- Show the last value of some registers of the chips: `read` gives 0 for `$d41b`, for example, although a program gets the
  right value. Writes go to `$0000` and `$0001` as from a program; the RAM under these two cannot be written.
- Emulate a write-protected disk. The copy can always be written to. VICE takes an image file without write permission for a
  protected disk, and the drive then runs a few cycles differently. Remember this when you compare with another tool.
- Load every snapshot in the same way: one without a note tells nothing about its model, its frames, or keys that were held.
  The note restores held keys and joysticks, which VICE itself forgets.
- Continue after a lost answer. Start a new emulator, from a snapshot if you have one.
- Record sound. `c64re.recording` records the pictures.

`c64re.vice` is the part below, which starts the emulator and sends commands. With `Emulator.command()` you can use any other
command of the add-on. `c64re/keeper.py` is the small process that stops the emulator.

### Testing without the emulator

`tests/fakevice.py` stands in for the emulator in the tests: it answers the same commands, with `c64re.cpu` as its processor.
`Emulator(fakevice.config())` starts it, and `fakevice.config("hang:vice_memory_write")` one with a fault. To run the tests
with the real emulator too:

```
C64RE_VICE=/path/to/bin/x64sc python3 -m unittest
```

`tests/fakemonitor.py` does the same for an ordinary VICE and its binary monitor. `C64RE_PLAIN_VICE` gives the path of a real
one, and `C64RE_PLAIN_DISPLAY=none` says that it has no window.
