# Input scripts, the plain VICE client and the memory watcher

Tools that run a game in the emulator: replay inputs exactly, drive an ordinary VICE, and watch memory. See
[emulator.md](emulator.md) for the emulator itself. Run the commands from the repository's folder.

## Input scripts: `c64re.inputs`

Plays keys, joystick movements and changes of disks at exact frames, from a text file, and checks that a replay is the same
every time. So you can repeat an experiment, or begin again where something interesting happens.

**In:** the config file of the emulator (see `c64re.emulator`), a script, and the disks or the snapshot that it names.
**Out:** for `play`, a picture, a snapshot and the checksums of the last frame; for `check`, whether the runs were the same, or
the first frame where they were not.

| Command | What it does |
|---|---|
| `play CONFIG SCRIPT` | Plays it once; `--picture FILE` and `--save FILE` keep what there is at the end |
| `check CONFIG SCRIPT` | Plays it twice, or `--runs` times, each time in a new emulator, and compares after every 60 frames, or `--every` so many |

Both need `--disk NAME=FILE` for each disk in the script, and `--snapshot FILE` if it starts from one.

[examples/inputs.txt](../examples/inputs.txt) is a script. It lists the directory of the made-up disk of `c64re.testdisk`. A part
of it:

```
c64re-inputs 1
model ntsc                          # or pal
start power-on                      # or: start snapshot, and its sha256
disk example f341a04561d14cf62b124c81516eab5d606df07391669a97de47d28689a0423b
0 insert example                    # into drive 8; "0 insert example 9" would be drive 9
150 press L
153 release L
...
520 end
```

The other events are `joystick 2 up fire`, which holds until the next such line, `joystick 2`, which lets go, and `eject`.
Frames count from the start of the script. What is written for a frame happens before that frame runs.

```
$ python3 -m c64re.testdisk example.g64
$ python3 -m c64re.inputs check emulator.ini examples/inputs.txt --disk example=example.g64
2 runs of 520 frames are the same
compared, at 10 frames: the 64 KB of RAM, the registers of the chips, with the colour RAM, the registers of the processor, the number of cycles, the picture, the disks as they are at the end
not compared: the memory and the processor of the drive, which the emulator does not show, so also whether that processor has jammed, the sound, and what happened between the frames that were compared
passed
sha256 of the memory: d3bdb4c248c753862ffb1b245e342fb17d7baccc14c078f01f56c4016c826ee3
sha256 of the picture: 6b9e538868c7da0ac470a6ccf165a79e9a9110fd4a7d5c1cefd784b9ce247ffd
```

It is easier to write a script in Python:

```python
from c64re.emulator import Config
from c64re.inputs import Replay, Script, check

script = Script()                               # Script("pal"), or Script(snapshot="here.vsf")
script.disk("example", "example.g64")           # a name, and the sha256 of this file
script.insert(0, "example")
frame = script.type(150, 'LOAD"$",8\n')         # returns the frame after the last key
frame = script.tap(frame + 250, "F1", hold=5)
script.joystick(frame, "up", "fire")
script.end(frame + 60)
script.save("my.txt")

config, disks = Config.load("emulator.ini"), {"example": "example.g64"}
with Replay(config, Script.load("my.txt"), disks) as replay:
    replay.play(every=60, look=lambda replay: print(replay.frame, replay.emulator.registers()))
    replay.emulator.picture("end.png")          # replay.emulator is that of c64re.emulator

result = check(config, script, disks, runs=3)   # or a list with a config for each run
result.passed, result.difference, result.errors
print(result)
```

**What it promises**

- A disk or a snapshot that is not the one that the script was made with is refused, before anything starts. `--other-files`
  plays with it all the same.
- Anything that ends a run early is an error that says where: a breakpoint, the time limit, an emulator that ended. A check
  with such a run has failed, and the exit status is 1.
- A check also fails if the processor has jammed, on one of the opcodes that halt it, such as `$02`. It names the run and the
  frame, after a closer look like that for a difference. A processor that stands on such an opcode at a frame that is compared
  counts as jammed, because nothing else can come next.
- With a disk or snapshot that is not the right one, or a run that ended early, the error at the end gives that reason.
- If two runs differ, it plays them again and compares every frame, to name the first one that differs, and what differs there.
  If the difference does not show up there again, it says so.

**What it cannot do**

- Compare the memory and the processor of the drive, which the emulator does not show, or the sound. So a jam of the drive's
  processor is not noticed either. Differences between two compared frames that are gone at the next one are not noticed;
  `--every 1` compares every frame, which is slow.
- Notice a jam in code that runs in the registers of the chips, at `$d000-$dfff`, where reading by hand can give another value
  than the processor got. `play` does not look for jams at all; it plays to the end, and you can look at the picture.
- Show anything about another computer or another version of the emulator. Compare the checksums that `play` prints for that.
  The one of the picture is that of the PNG file, which can also change with the version of VICE.
- Press a key in the middle of a frame, or record what you press yourself while you play.
- Give the same result with another config: `arguments` there can change the machine. The model always comes from the script.

## Plain VICE client: `c64re.monitor`

Drives an ordinary VICE, without any add-on, through the binary monitor that VICE has itself. The easy way to start: look into
a VICE that is already running, or start a private one.

**In:** the port of a VICE that you started with `-binarymonitor`, or a config file like that of `c64re.emulator`.
**Out:** memory, registers, and what ended a run.

Tested with VICE 3.10 only, under Linux. Start your own VICE with the monitor switched on:

```
x64sc -binarymonitor -binarymonitoraddress ip4://127.0.0.1:6502
```

```
$ python3 -m c64re.monitor --until ea31 --show 00a0-00a2
0 frames, ended by: address, at $ea31
00a0: 00 00 2d                                         ..-
pc=ea31 a=00 x=ed y=0a sp=ed n=0 v=0 d=0 i=1 z=1 c=0
```

`$00a0-$00a2` is the clock of the KERNAL, so its value depends on how long your VICE has run.

With `--config FILE` it starts a private emulator instead, after a reset, and ends it afterwards. `--disk FILE` gives that one a
copy of a disk. `--frames` runs a number of frames first; with `--until ADDRESS` it is the most that may run, by default
1000. `--save FILE` saves all 64 KB of RAM, for `c64re.disasm` for example; `--port` is that of your VICE, by default 6502.

```python
from c64re.monitor import Config, Monitor

with Monitor(6502) as monitor:                  # yours: it goes on when you are done
    monitor.registers()
    monitor.read(0x0400, 40)                    # banks as in c64re.emulator: cpu, ram, rom, io
    monitor.write(0xD020, b"\x02")

with Monitor.start(Config("/usr/bin/x64sc"), disk="example.g64") as monitor:    # a private one
    monitor.run(150)                            # frames
    monitor.type('LOAD"*",8,1\n')               # into the keyboard buffer of the KERNAL
    ended = monitor.run_to(0xEA31, frames=10)   # ended.reason: "address", "frames", "breakpoint" or "time"
    number = monitor.breakpoint(0x0400, 0x07E7, on="write")     # or with a condition="(A == $05) && (RL < $80)"
    monitor.resume(seconds=5)                   # until a breakpoint, without counting frames
    monitor.step(10)
    monitor.set_registers(pc=0xC000, a=1)
    monitor.reset()
```

**Compared with `c64re.emulator`**

- **It can run an exact number of frames**, although VICE's monitor knows no frames. It stops at the line of the picture where
  VICE ends a frame. In the tests it stopped at the same instruction as `c64re.emulator` after every frame, with the same memory
  and chips, in NTSC and in PAL. This works for the usual PAL and NTSC models only; for others, `run` refuses.
- **It cannot press keys or move a joystick.** `type` works only while a program reads the keyboard through the KERNAL, as BASIC
  does. So input scripts (`c64re.inputs`) and the memory watcher do not work with it.
- It cannot change disks, save snapshots or pictures, or count cycles. VICE's monitor has commands for some of this; they are
  left out here, to keep this small.
- A private one stands after the first instruction of the reset, not before it.

**What it promises**

- A private emulator has the same settings, private folder and copies of disks as one of `c64re.emulator`, and nothing of it is
  left when your program ends. It makes sure that the answers come from the emulator that it started.
- A command is sent once. If there is no answer, you get an error that says so, and the connection takes no more commands.
- An emulator that you started yourself is never ended, and the breakpoints that were made here are removed from it, also
  after Ctrl-C or a lost answer: then through a new connection. If even that does not work, a warning says that some may be
  left.
- As in `c64re.emulator`, a run, `resume()` or a step begins with the instruction where the machine stands, and a breakpoint
  on it counts only when the program gets there again.

**What it cannot do**

- Protect the monitor. VICE has no password for it: any program on your computer can connect while nobody else is connected.
- Stop your own VICE at an exact moment when it connects. VICE takes a command only at the end of a frame, and which one that
  is depends on the time. From then on it stands still, until you let it run.
- Check a condition. VICE misunderstands `A == $05 && RL < $80` without an error; write each comparison in parentheses.

## Memory watcher: `c64re.watch`

Answers "what changes this value?" It runs a game and names every instruction that reads or writes an address. It also lists
every file that is loaded, and finds bytes that change steadily, such as a counter of frames.

**In:** the config file of the emulator (see `c64re.emulator`), an input script or a number of frames, and disks or a snapshot.
**Out:** a list of instructions, of loads or of addresses.

| Command | What it does |
|---|---|
| `uses CONFIG ADDRESS...` | Lists the instructions that use an address or a range `FIRST-LAST`; `--on read` or `--on write` for one of the two |
| `loads CONFIG` | Lists every file that the KERNAL loads, and with `--loaders FILE` what the game's own loaders load |
| `changes CONFIG` | Lists the bytes that change by 1 in every frame, or `--by` so much `--every` so many frames |

Each needs `--script FILE` for a script of `c64re.inputs`, with `--disk NAME=FILE` for its disks, or else `--frames N`, with
`--disk FILE` for drive 8. `--snapshot FILE` starts from a snapshot. `--from FRAME` begins to watch later.

An example, with the made-up disk of `c64re.testdisk` from above, whose directory the example script loads to `$0801`.
Some lines are left out here:

```
$ python3 -m c64re.watch uses emulator.ini 00c6 0801-0803 --script examples/inputs.txt --disk example=example.g64
read  $a53e (BASIC)  lda ($22),y; 1 time; frame 312; $0802
write $a550 (BASIC)  sta ($22),y; 1 time; frame 312; $0801; values $1f
...
read  $e5cd (KERNAL)  lda $c6; 337350 times; frames 125-519; $00c6
write $eb40 (KERNAL)  stx $c6; 15 times; frames 150-484; $00c6; values $01
write $f51c (KERNAL)  sta ($ae),y; 3 times; frames 295-296; $0801-$0803; values $01 $00
...
25 instructions in 520 frames
"times" counts the bytes read or written: one JSR writes 2. (?) marks what may be wrong, ? a value that is not known.
$ python3 -m c64re.watch loads emulator.ini --script examples/inputs.txt --disk example=example.g64
KERNAL: "$", device 8, secondary 0, start $0801, after $087f; from $e175 (KERNAL); frames 205-311
1 load in 520 frames
$ python3 -m c64re.watch changes emulator.ini --frames 220 --from 200
$00a2  from $50 to $64
1 byte changed by 1 in every 1 frame, in 20 frames
```

Each line of `uses` says: what it did, the address of the instruction, the ROM if it is in one, the instruction, how often, the
first and the last frame, which of the addresses, and the values that it wrote. "How often" counts bytes: a `JSR` writes two
bytes to the stack, so it counts 2 times for one call, and `LDA ($fb),y` reads `$fb` and `$fc`. `uses` says so at the end.
Measured on one computer: 222,000 uses in one second of the C64 took 4.8 seconds.

Most games have a loader of their own. [examples/loaders.ini](../examples/loaders.ini) shows how to describe one: where it starts
and ends, and which registers and bytes say what it loads, and where to. You find those with `c64re.disasm`.

In Python:

```python
from c64re.emulator import Config
from c64re.inputs import Replay, Script
from c64re.watch import SteadyChanges, Watch, matching, read_loaders, steady

config, script = Config.load("emulator.ini"), Script.load("examples/inputs.txt")
with Replay(config, script, {"example": "example.g64"}) as replay:
    replay.play_to(150)                             # this part is not watched
    watch = Watch(replay.emulator)                  # or that of any Emulator
    watch.add(0x0400, 0x07E7, on="write")
    watch.add(0x00C6)                               # reading and writing
    watch.add_loads(read_loaders("examples/loaders.ini"))
    replay.play(run=watch.run)                      # without a script: watch.run(600)
    for use in watch.uses():                        # before the emulator is stopped
        use.address, use.text, use.count, use.first, use.values, use.certain
    watch.loads

with Replay(config, script, {"example": "example.g64"}) as replay:
    memories = []
    replay.play(every=10, look=lambda replay: memories.append(replay.emulator.memory()))
matching(memories, steady(by=-1))                       # went down by 1 every time
matching(memories, lambda values: values[0] == 5 and values[-1] == 4)       # any test of your own

changes = SteadyChanges(by=1, every=1)                  # the same as steady(), without keeping 64 KB a sample
with Replay(config, script, {"example": "example.g64"}) as replay:
    replay.play(every=1, look=lambda replay: changes.add(replay.emulator.memory()))
changes.found()
```

**How sure it is**

What a line shows without the mark `(?)` was right in every test. What the tool cannot be sure of is `(?)`, or `?` for a value.

- The address of the instruction comes from the emulated processor itself, not from a guess, so it is right after jumps, in
  front of interrupts and in code that changes itself. In the tests, what it found was compared with the hooks of `c64re.cpu`
  for random code made of all official opcodes, and every use was the same.
- The processor itself uses the stack when it takes an interrupt. Such uses are listed as "interrupt", not under the
  instruction before it.
- VICE shows an instruction as it is in memory just after it ran. So the tool follows every write to the memory that it
  watches, also if you only asked for reading, and knows the ROMs and the memory switch at `$0000` and `$0001`. From that it
  finds out what the instruction was before. If it cannot, or if that is not what VICE shows, because the instruction overwrote
  itself or switched other memory to its place for example, the line has the mark `(?)`, and `certain` is False. Its text, and
  which memory it ran in or used, may then be wrong; its addresses are still right. If a program changes the address in an
  instruction, it is one line with the number of its other forms.
- `INC` and the like on an address under a ROM read the ROM and write the RAM below; the value shown is the one written.
- After a change of the memory switch that it cannot follow, such as `ROL $01`, every use whose memory depends on the switch
  has the mark, until the program writes a known value to `$0001` again. A change by hand, such as `emulator.write(1, ...)`, is
  seen.
- VICE logs the last instruction before a stop only when the machine goes on. If you change memory or registers by hand in
  between, that instruction gets the mark, and its values are `?`.
- It was tested on 3,292 pieces of random code, with and without `exact`, and with interrupts: pointers, shifts, changes of
  `$0000` and `$0001`, addresses under the ROMs, code that changes itself, and changes by hand. What it showed was compared with
  what another emulator did, step by step. No line without the mark was wrong. A small version of this test is in
  `tests/test_watch.py`. In this code, which does many such things on purpose, 21% of the values written were `?`, and 6%
  of the uses were in a line with the mark. In the KERNAL and BASIC of the example above there are none.
- If VICE's log of its monitor has a line in a form that the tool does not read, as another version of VICE might write
  it, the tool stops with an error that shows the line, rather than leave the use out without a word.
- `changes` keeps a few numbers for each address, not every frame, so a long run needs no more memory than a short one;
  `matching()` in Python keeps every sample that you give it.
- Watching does not change what the program does. In the tests, memory, chips, registers, the number of cycles and the picture
  were the same with and without it, with interrupts and while files were loaded.

**What it cannot do**

- Show every value. What most instructions write is known from the registers, and what `INC` and the like write, from the value
  before it. Sometimes that is not enough, for `ROL`, `BRK`, unofficial opcodes, interrupts, and instructions with the mark;
  then it shows `?`, also for an `INC` that comes next, until the program writes or loads the byte in another way. With
  `--exact`, or `exact=True`, the machine stops at each write to look, which takes about 5 milliseconds each time. What `INC`
  and the like write to a chip, or to `$0000` and `$0001`, stays unknown even so.
- See code being fetched, which is not a use here, or the extra reads and writes that a real 6502 makes in spare cycles.
- Be sure of code that runs in the registers of the chips: it always has the mark.
- Be sure of unofficial opcodes. The table of opcodes does not say what they use, so every use by an instruction that is an
  unofficial opcode, when it ran or afterwards, has the mark. An instruction that may have been overwritten through a pointer
  where writes are not followed has it too, if the overwritten byte can be what it shows now: by `STA`, `SAX`, `SHA`, or an
  unofficial opcode that reads, changes and writes back. Code in a ROM cannot have been overwritten.
- Find what did not run. `c64re.disasm` finds instructions that could use an address; this tool finds those that did.
- See the very last instruction before the end, or what cartridges put into memory. It knows only the RAM, the ROMs and the
  chips of the C64 itself.
- Know that something is a loader. It logs the KERNAL's routine at `$ffd5`, and what you describe in the file. A fast loader that
  replaces the KERNAL's part is seen only if it is called through `$ffd5`. For the tape, the start address is not known.
- Go on after `Emulator.type()`, `tap()` or `load()`, which do not run through the watch. Use an input script for keys, and load
  a snapshot before you begin to watch.
- Work with an ordinary VICE.
