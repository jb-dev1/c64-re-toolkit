# Tools that need no emulator

Disk images, made-up test disks, the opcode table, the simulator, the disassembler and the disk search. They need Python
and nothing else. Run the commands from the repository's folder.

## Disk images: `c64re.g64`

Reads, checks and changes single sectors of a G64 image, which holds the raw bits of the tracks of a 1541 disk.

**In:** a G64 file. It is never changed.
**Out:** a report, a directory, a sector, an extracted file, or a copy of the image with one sector replaced.

| Command | What it does |
|---|---|
| `summary IMAGE` | Lists every track and everything unusual: missing and double sectors, bad checksums, unreadable bytes, half tracks, tracks past 35, sectors labelled with another track's number, and more |
| `dir IMAGE` | Lists the directory; on a disk whose sector 18/1 does not look like one, it says so and lists nothing |
| `sector IMAGE TRACK SECTOR` | Shows a sector; `--out FILE` saves its 256 bytes, `--damaged` shows it even if it cannot be read cleanly; `--overwrite` |
| `extract IMAGE NAME OUT` | Extracts a file; with `--entry`, NAME is its number in the directory: `extract IMAGE 2 OUT --entry` |
| `replace IMAGE TRACK SECTOR DATA OUT` | Writes a copy of the image in which the sector holds the 256 bytes of the file `DATA` |

An example, on a made-up disk with one bad checksum:

```
$ python3 -m c64re.testdisk example.g64
$ python3 -m c64re.g64 dir example.g64
  0 "example disk" ex 2a
  1     4 blocks  prg   "hello" starts at 17/0
  2     1 block   seq   "notes" starts at 17/13
659 blocks free
$ python3 -m c64re.g64 sector example.g64 5 3
error: track 5 sector 3: bad checksum: $55 on the disk, $00 from the data
$ python3 -m c64re.g64 sector example.g64 17 13 --out sector.bin
$ python3 -m c64re.g64 replace example.g64 17 14 sector.bin changed.g64
changed.g64: track 17 sector 14 replaced and checked
```

The same from Python:

```python
from c64re.g64 import Disk

disk = Disk.open("example.g64")
data = bytearray(disk.read_sector(17, 13))      # raises SectorError if it cannot be read cleanly
data[2:9] = b"CHANGED"
disk.write_sector(17, 13, data)                 # in memory
disk.save("changed2.g64")                       # a new file, read back and checked
data, problems = disk.read_damaged(5, 3)        # whatever is there, with the reasons not to trust it
```

**What it promises**

- A sector that is missing, has a bad checksum or unreadable bytes, has another track's number, or exists twice with
  different contents is an error. You get damaged data only by asking for it, and then with the reasons.
- A write changes the 256 bytes of the sector and their checksum, and no other bit. Writing a sector's own contents back
  leaves the file identical. If a sector exists twice, both copies change.
- A sector that cannot be read cleanly is not replaced, unless you add `--force` (in Python: `force=True`).
- An existing file is not overwritten, unless you add `--overwrite`. The input file is never overwritten, even then, and
  also not through a link to it.
- The new file is read back. If anything but the changed sectors is different, it is removed and you get an error.

**What it cannot do**

- Copy protection that depends on the raw track: odd sync marks, timing, speed changes within a track, blocks in a format of
  their own, or bits that read differently each time. The summary shows some of this, but no command edits it. A program that
  checks such things may also notice a changed sector.
- Add a sector that is not there, or repair a sector's header.
- Change files as a whole, the directory, or the list of free blocks. It only replaces the contents of sectors.
- Read the files of a game that has its own file system. Only the ordinary directory and ordinary files are understood.
- Read D64, NIB or G71 images, or any other format. A D64 can be turned into a G64 first, as below.

### From a D64 to a G64

VICE's disk tool `c1541` can copy every sector of a D64 into a new G64. Give the new disk the name and ID that the
original has (`c1541 -attach game.d64 -dir` shows them), because a G64 also holds the ID in every sector's header:

```
args=(); for t in $(seq 1 35); do n=$((t<18?21:t<25?19:t<31?18:17)); for s in $(seq 0 $((n-1))); do
args+=(-bcopy $t $s $t $s 8 9); done; done
c1541 -attach game.d64 8 -format "game name,id" g64 game.g64 9 "${args[@]}"
```

This copies the 683 sectors of 35 tracks and nothing else: the error information of a D64, and any copy protection, are
lost. Tried with the `c1541` of VICE 3.10 on a disk that it made.

### Comparing with VICE

The tests can also compare the module with `c1541`, the disk tool of the VICE emulator:

```
C64RE_C1541=/path/to/c1541 python3 -m unittest
```

## Made-up test disks: `c64re.testdisk`

Makes G64 images for tests: good ones, and ones with a known fault.

**In:** sector contents and files, given in Python. **Out:** a G64 image.

```python
from c64re.testdisk import DiskMaker

maker = DiskMaker(title="my test", tracks=35)
maker.put(1, 0, bytes(range(256)))              # the contents of one sector
maker.add_file("hello", b"\x01\x08made-up program")
maker.bad_checksum(1, 5)                        # one of the faults
maker.save("test.g64")                          # or maker.image() for the bytes
```

The faults, with their arguments:

| Method | The fault |
|---|---|
| `remove(track, sector)` | The sector is missing |
| `double(track, sector, data=None)` | A second copy of the sector at the end of the track, with other contents if `data` is given |
| `bad_checksum(track, sector, header=False)` | A wrong checksum of the data, or of the header |
| `unreadable(track, sector, *positions)` | These bytes of the sector (0 to 255, or 256 for the checksum) cannot be decoded |
| `mislabel(track, sector, label)` | The header names track `label` |
| `all_sync(track)` | The whole track is one sync mark |
| `raw(track, data)` | Any bytes as the track |
| `rotate(track, bits)` | The start of the track moves by `bits`, so that another sector lies across its end |
| `set_length(track, length)` | The track has this many bytes |
| `long_gap(track, middle=None)` | All spare room after the last sector; with `middle`, so many bytes of it between the last header and its data |
| `link(track, sector, to_track, to_sector)` | A file or the directory points somewhere else |
| `add_track(track, fill=0, label=None)` | A half track such as `17.5`, or a track past 35 |

From the command line, `python3 -m c64re.testdisk OUT.g64` makes the example disk used above. Asked again for a file that is
that disk already, it says so and leaves it; any other file is never overwritten. It cannot make a disk with a real copy
protection.

## Opcode table: `c64re.opcodes`

The 151 official opcodes of the 6502 and 6510, which the tools below share. `python3 -m c64re.opcodes` prints the table.

**In:** an opcode. **Out:** its name, addressing mode, length, cycles, and what it does with its address.

```python
from c64re.opcodes import OPCODES

OPCODES[0xBD]               # Opcode(code=189, mnemonic='lda', mode='abx', length=3, cycles=4, page_cycle=True, use='read')
OPCODES.get(0xA7)           # None: an unofficial opcode
```

```
$ python3 -m c64re.opcodes
$00  brk imp  1 byte   7 cycles
$01  ora izx  2 bytes  6 cycles
...
$bd  lda abx  3 bytes  4+ cycles
...
```

`+` marks one more cycle when the indexed address is in another page.

**What it cannot do:** the other 105 values are the unofficial opcodes. The manufacturer never documented them, others
have, and some games and loaders use them. These tools do not handle them: they report each one as unofficial and do not
decode it.

## Simulator for single routines: `c64re.cpu`

Runs one routine of a game without an emulator, so that the game's own code can, for example, unpack its pictures for you.

**In:** one or more files, the address of the routine, and the registers.
**Out:** the registers, the cycles, which memory changed, and any memory you ask for, shown or saved.

Files are programs, whose first two bytes are the address they belong at, or plain bytes with the address added as
`FILE@ADDRESS`. All addresses and values on the command line are hexadecimal. This works the same in `c64re.disasm`.

An example: the made-up file `fill.bin` holds a routine that puts the value of A into six places on the screen.

```
$ python3 -c "open('fill.bin','wb').write(bytes.fromhex('a2059d0004ca10fa60'))"
$ python3 -m c64re.cpu fill.bin@c000 --call c000 --a 2a --show 0400-0407
fill.bin: $c000-$c008
done: 20 instructions, 67 cycles
a=2a x=ff y=00 sp=fd n=1 v=0 d=0 i=1 z=0 c=0
changed: $01fc-$01fd, $0400-$0405
0400: 2a 2a 2a 2a 2a 2a 00 00                          ******..
```

`--poke ADDRESS=BYTES` changes memory first, `--save FIRST-LAST --out FILE` writes memory to a new file, `--until ADDRESS`
stops at an address instead of at the routine's return, and `--limit` changes how many instructions it may run (by default
5,000,000).

In Python you can also watch and replace what the routine reads and writes, and stand in for routines that are not there:

```python
from c64re.cpu import Cpu
from c64re.memory import Memory

memory = Memory()
memory.load_file("fill.bin", 0xC000)
cpu = Cpu(memory)
cpu.on_read = lambda address: 0x80 if address == 0xD012 else None   # a value, or None for what is in memory
cpu.on_write = lambda address, value: address >= 0xD000             # True keeps the value out of memory

def output(cpu):                                # instead of the ROM routine at $ffd2
    print(chr(cpu.a), end="")
    cpu.rts()
    return True                                 # the instruction at $ffd2 does not run

cpu.traps[0xFFD2] = output
cycles = cpu.call(0xC000, a=0x2A)               # raises CpuError if it cannot go on
cpu.memory[0x0400:0x0406]
```

**What it promises**

- The 151 official opcodes do what an NMOS 6502 does, decimal mode and the cycle count included. The tests compare ADC and
  SBC for every pair of values, and the cycles of every opcode, with published descriptions. With the emulator at hand
  (see below), they also compare registers, flags, memory and cycles after random code, and all of ADC and SBC, with VICE.
- It stops with a message, and does not guess, at an unofficial opcode, at a BRK (unless you ask it to go on through the
  vector at `$fffe`), after too many instructions, and when a routine returns with the stack out of balance.
- The read and write hooks see every read and write that an instruction makes, pointers and the stack included.

**What it cannot do**

- It knows only a processor and 64 KB of plain memory. There are no VIC, SID or CIA chips, no ROMs, no interrupts, and no
  memory switch at `$01`. A routine that waits for the screen or a timer waits until the limit, unless a hook answers it.
- Cycles are those of the instructions alone. On a real C64 the VIC chip also takes time from the processor.
- The hooks do not see the fetching of instructions, nor the extra reads and writes that a real 6502 makes in spare
  cycles. An `INC` is one read and one write here, where a real one writes twice.
- It does not run unofficial opcodes.
- It was not compared with a real C64, only with published descriptions and with the VICE emulator.

## Disassembler and tracer: `c64re.disasm`

Turns bytes into 6502 code. Given the places where a program starts, it follows every branch, call and jump, so that code
and data come apart, and then tells you who uses an address.

**In:** one or more files, as for `c64re.cpu`, the starting points, and, if you like, a file with your notes.
**Out:** a disassembly, a report, a listing, or the instructions that use an address.

| Command | What it does |
|---|---|
| `range FIRST-LAST FILE...` | Disassembles these bytes as if all of them were code |
| `trace FILE... --entry ADDRESS` | Reports what is code, what is data, and everything that could not be followed |
| `list FILE... --entry ADDRESS` | Prints a listing with labels, comments and data |
| `refs ADDRESS FILE... --entry ADDRESS` | Shows who reads, writes, calls or jumps to an address or a range |

An example with a made-up program. It prints a text that follows the call to a routine, and changes its own first
instruction. The file [examples/notes.txt](../examples/notes.txt) says where it starts, that the routine reads the bytes after
the call up to a zero, and what some places are called.

```
$ python3 -c "open('example.bin','wb').write(bytes.fromhex('a2058e20d02020c048454c4c4f00ee01c060' + '00' * 14 +
> '6885fb6885fca000e6fbd002e6fcb1fbf00620d2ff4c28c0a5fc48a5fb4860'))"
$ python3 -m c64re.disasm trace example.bin@c000 --entry c000
...
Routines that may read the bytes after a call. The trace took those bytes for code. Say what is there with --inline:
  $c020 pulls its return address at $c020 and reads through it at $c02e; called from $c005
...
$ python3 -m c64re.disasm list example.bin@c000 --notes examples/notes.txt --range c000-c011
...
start:
$c000  a2 05     ldx #$05                   ; SELF-MODIFYING: changed by $c00e
$c002  8e 20 d0  stx border                 ; the colour of the border
$c005  20 20 c0  jsr print_text
$c008            .byte $48, $45, $4c, $4c, $4f, $00              |hello.|
$c00e  ee 01 c0  inc start+1                ; SELF-MODIFYING: changes the code at $c001
$c011  60        rts
```

**Bytes after a call.** Many games put a text or numbers right after a `JSR`, and the routine skips them. The trace names
the routines that seem to do this. Tell it what is there, with `--inline ADDRESS=2` for two bytes, `=zero` for everything
up to and including the first 0, or `=stop` for a routine that does not come back to its caller. In Python it can also be a
function. Until you do, the trace takes these bytes for code.

**Self-modifying code.** Every report, listing and answer shows the traced instructions that write into traced code,
without being asked, because the bytes in the file are then not the code that runs. An instruction with an index register
is listed as "may change" when it can reach code. Writes through a pointer can go anywhere, so they are listed apart.

The notes file can hold starting points, such routines, code ranges, labels and comments. In Python:

```python
from c64re.disasm import Notes, listing, references, trace
from c64re.memory import Memory

memory = Memory()
memory.load_file("example.bin", 0xC000)
result = trace(memory, entries=[0xC000], inline={0xC020: "zero"})
result.instructions[0xC000].text                # "ldx #$05"
result.code, result.data                        # as (first, last) pairs
result.problems                                 # what could not be followed, with the kind, the address and a text
result.self_modifying, result.pointer_writes
references(result, 0xD020)                      # the instruction, the use, and whether it is certain
listing(result, Notes(labels={0xC000: "start"}))
```

**What the trace reports**

- Jumps through a pointer, and an `RTS` after two bytes were pushed. It does not follow them; give their targets as more
  starting points.
- Unofficial opcodes and `BRK`, where it stops.
- Branches, calls and jumps out of the loaded memory. It takes a call there to come back.
- Instructions that share bytes with others. This is sometimes a trick, and often a sign that data was taken for code.

**What it cannot do**

- See code that is reached only through a pointer, a table of addresses or an interrupt. Such code is listed as data.
- Know what a pointer points to, or the value of an index register. `refs` shows who uses the pointer itself, and marks
  the instructions that reach an address only with the right index. Addresses built from two immediate values are not found.
- Find every routine that reads the bytes after a call: it reads only the first instructions of each, straight on.
- Follow code as it is after it changed itself, or code that a program unpacks or copies first. For that, load the memory
  as it is afterwards, for example with `c64re.cpu`.
- Know which way a branch goes. After a branch that is always taken, such as `clc` then `bcc`, or `lda #0` then `beq`, it
  reads on as if the branch could fall through, and shows the data there as code. Give the data's place as a code range
  that ends before it, or mark it in your notes.
- Name unofficial opcodes. They are shown as `.byte`.
- Print a listing that an assembler accepts.

## Disk search: `c64re.disksearch`

Finds text, and instructions that use an address, anywhere on a disk, before you know its files. It also shows which parts
of the disk nothing explains yet.

**In:** a G64 file, which is never changed.
**Out:** a list of places, as `TRACK/SECTOR+$OFFSET`, or a map of the disk.

| Command | What it does |
|---|---|
| `text IMAGE TEXT` | Finds a text in ASCII, in PETSCII, in screen codes and in reversed screen codes |
| `texts IMAGE` | Lists everything that looks like text; `--min` sets the shortest, `--all` turns the filter off |
| `uses IMAGE ADDRESS` | Finds bytes that look like an instruction using an address or a range `FIRST-LAST` |
| `map IMAGE` | Shows what each part of the disk belongs to; `--known FILE` adds what you know, `--only unexplained` shows the rest |

An example, on the made-up disk of `c64re.testdisk` from above, which has one bad checksum:

```
$ python3 -m c64re.disksearch text example.g64 notes
not searched: track 5 sector 3: bad checksum: $55 on the disk, $00 from the data
17/13+$0a "notes"  ascii/petscii/screen: NOTES
18/1+$25  ascii/petscii/screen: NOTES
2 places with this text
$ python3 -m c64re.disksearch map example.g64 --known examples/sectors.txt
1/0-1/20         21  known        title picture
2/0               1  known        level table
2/1-5/2          65  blank
5/3               1  damaged      bad checksum: $55 on the disk, $00 from the data
...
```

For a file of the directory, its name follows the place, and for a program also the address in memory where it is loaded:
`17/19+$b2 "hello" $09ad`. [examples/sectors.txt](../examples/sectors.txt) shows how to write down what you know.

In Python:

```python
from c64re.disksearch import Search, read_known, runs, sector_map
from c64re.g64 import Disk

search = Search(Disk.open("example.g64"))
for hit in search.find_text("notes"):
    print(hit.places[0], hit.encodings, hit.text)
search.texts(minimum=8)
search.uses(0xD000, 0xD3FF, indexed=True)       # also those that get there only with an index register
search.skipped, search.problems                 # what was not searched, and what else is wrong with the disk
runs(sector_map(search, read_known("examples/sectors.txt")))
```

**What it promises**

- Text and instructions that run from one sector into the next are found in plain sector order, and along the chain of each
  file in the directory, without the two bytes in each sector that point to the next one.
- All 48 opcodes with a two-byte address are searched for, and for addresses below `$0100` also the short forms.
- A sector that is damaged or missing is reported and not searched, and nothing is joined across it. The reports go to the
  error output, so that they stay visible when you filter the results.
- If the sectors where the directory should be do not look like one, it says so and does not use them.

**What it cannot do**

- Tell an instruction from data that happens to look like one. Expect false hits; `c64re.disasm` can tell more about a file.
- Find text that is packed, encrypted or in a character set of the game's own, or an address that is put together from two
  separate bytes, kept in a table, or reached through a pointer or a branch.
- Follow files that are not in an ordinary directory. If they use a sector order of their own, text and instructions that
  cross into the next sector can be missed.
- Know what the sectors with the positions of a relative file belong to. The map shows them as unexplained.
- Search for any other pattern of bytes: `text`, `texts` and `uses` are its searches. For others, read the sectors with
  `c64re.g64` in Python.
- Look at half tracks, or at data outside ordinary sectors.
