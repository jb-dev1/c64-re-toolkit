r"""Start private copies of the VICE emulator, and drive them from Python.

    from c64re.emulator import Config, Emulator
    with Emulator(Config.load("emulator.ini"), disk="game.g64") as emulator:
        emulator.run(150)                       # 150 frames: the C64 has started
        emulator.type('LOAD"*",8,1\n')
        ended = emulator.run_to(0xC000, frames=5000)
        ended.reason                            # "address", "breakpoint", "frames" (it never got there) or "time"
        emulator.read(0x0400, 40)
        emulator.save("loaded.vsf")

Run "python3 -m c64re.emulator --help" for the command line. docs/emulator.md says which emulator it needs and how to get it.

The emulated machine stands still except during run(), run_to(), step(), tap() and type(). It starts stopped at power-on,
before its first instruction. Wherever it stops, the instruction at the program counter has not run yet. The next run begins
with that instruction, so a breakpoint on it counts only when the program gets there again.

c64re.vice starts the emulator and sends it the commands. Its NoAnswer error means that nobody knows whether a command was
carried out; this emulator then accepts nothing but stop().
"""
import argparse
import collections
import contextlib
import dataclasses
import hashlib
import json
import os
import secrets
import shutil
import sys
import time
import typing

from c64re.g64 import count_of, hex_dump, run_command, save_new
from c64re.memory import SIZE, address_range, hexadecimal, range_text
from c64re.vice import Config, EmulatorError, NoAnswer, Vice

__all__ = ["Config", "Ended", "Emulator", "EmulatorError", "NoAnswer", "Registers", "keys_for"]

CHUNK = 100                     # frames in one command; between two commands the time limit is checked
SLOWEST = 2                     # seconds that the add-on gives a single frame before it gives up
STEPS = 1000                    # how many of the last steps the note of a snapshot lists

# The keyboard matrix: (row, column) for each key. RESTORE is not in the matrix.
KEYS = {name: divmod(number, 8) for number, name in enumerate(
    "DEL RETURN RIGHT F7 F1 F3 F5 DOWN 3 W A 4 Z S E LSHIFT 5 R D 6 C F T X 7 Y G 8 B H U V 9 I J 0 M K O N "
    "+ P L - . : @ , POUND * ; HOME RSHIFT = ARROWUP / 1 ARROWLEFT CTRL 2 SPACE COMMODORE Q STOP".split())}
SHIFTED = dict(zip("!\"#$%&'()<>[]?", "123456789,.:;/"))
JOYSTICK = ("up", "down", "left", "right", "fire")
BREAK_ON = {"run": "exec", "read": "load", "write": "store"}
BANKS = ("cpu", "ram", "rom", "io")
IO_FIRST, IO_LAST = 0xD000, 0xDFFF
FRAME_END = {"ntsc": 12, "pal": 0}     # the line of the picture at whose beginning VICE ends a frame
LINES = {"ntsc": (263, 65), "pal": (312, 63)}       # lines in a frame, and cycles in a line


class Ended(typing.NamedTuple):
    """What ended a run. `reason` is one of:

    "frames"        all frames were done; run_to() did not get to its address
    "address"       run_to() got to its address
    "breakpoint"    one or more breakpoints stopped it; `breakpoints` has the numbers of those made with breakpoint()
    "time"          the time limit in seconds was over. Where it stopped then depends on the speed of your computer.

    `frames` counts the frames that ended during the run, and `pc` is where the program goes on."""
    reason: str
    frames: int
    pc: int
    breakpoints: tuple = ()


class Registers(typing.NamedTuple):
    """The processor, with the names that c64re.cpu uses. Each flag is 0 or 1."""
    pc: int
    a: int
    x: int
    y: int
    sp: int
    n: int
    v: int
    d: int
    i: int
    z: int
    c: int


@dataclasses.dataclass
class _Breakpoint:
    first: int
    last: int
    kinds: tuple
    condition: str = None
    stop: bool = True
    number: int = None              # the one that VICE knows it by, which can change


class Emulator(Vice):
    """One private emulator and the C64 in it. It runs from the moment it is made until stop(), or until the end of a `with`
    block.

    `frame` counts the frames since power-on. `disks` gives the private copy of the disk in each drive. `changed_by_hand` is
    True once memory or registers were set from outside, and None when that is not known, because a snapshot came without a
    note or command() was used.

    Use one emulator from one thread at a time. Different emulators do not disturb each other."""

    def __init__(self, config, disk=None):
        super().__init__(config, disk)
        self.frame, self.changed_by_hand = 0, False
        self._by_hand = 0                       # how often memory or registers were changed, for c64re.watch
        self._keys, self._sticks = set(), {}
        self._hits, self._breakpoints, self._made, self._aside = {}, {}, 0, False
        self._steps, self._left_out = collections.deque(maxlen=STEPS), 0
        self._step(f"power on, {config.model}")
        if disk:
            self._step(self._disk_text(8, disk))

    def command(self, name, /, **parameters):
        """Send any other command of the add-on, such as command("vice_backtrace"), and return its answer. This module does
        not know what the command changes, so afterwards `changed_by_hand` is no longer False."""
        self._step(f"command {name}")
        self.changed_by_hand = self.changed_by_hand or None
        self._by_hand += 1
        return self.call(name, **parameters)

    # ------------------------------------------------------------------------------------------------ running

    def run(self, frames=1, seconds=None):
        """Run a number of frames, each up to the moment when a picture is finished. A breakpoint can end the run in the
        middle of a frame; the next frame then ends at the end of that same picture. Returns an Ended, so check its
        reason. `seconds` is the limit in real time; without it, that of the config file."""
        if not isinstance(frames, int) or frames < 1:
            raise EmulatorError(f"not a number of frames: {frames}")
        ended = self._run(frames, seconds)
        self._step("run", ended)
        return ended

    def run_to(self, address, frames=1000, seconds=None):
        """Run until the program gets to an address, before the instruction there, but at most so many frames."""
        if not isinstance(frames, int) or frames < 1:
            raise EmulatorError(f"not a number of frames: {frames}")
        _check_range(address, 1)
        target = _Breakpoint(address, address, ("run",))
        self._insert(target)
        try:
            ended = self._run(frames, seconds, target)
        finally:
            if not self._lost:
                self._take_out(target)
        self._step("run", ended)
        return ended

    def _run(self, frames, seconds, target=None):
        end = time.monotonic() + (self.config.time_limit if seconds is None else seconds)
        passed = self._pass([target] if target else [])
        done = 0
        if passed:
            done, numbers = passed
            self.frame += done
            if numbers or done >= frames:
                pc = self.registers().pc
                return Ended("breakpoint", done, pc, numbers) if numbers else Ended("frames", done, pc)
        while True:
            count = min(frames - done, CHUNK)
            answer = self.call("vice_frame_advance", SLOWEST * count, frames=count)
            pc = answer.get("PC", 0) & 0xFFFF
            done += answer["frames"]
            self.frame += answer["frames"]
            if answer.get("timed_out"):
                self._wait_until_stopped(time.monotonic() + self.config.answer_limit)
                return Ended("time", done, self.registers().pc)
            if answer.get("stopped_early"):
                hits = self._new_hits()
                if not hits:
                    raise EmulatorError(f"something other than a breakpoint stopped the machine at ${pc:04x}")
                reason = "address" if target and target.number in hits else "breakpoint"
                numbers = tuple(number for number, entry in self._breakpoints.items() if entry.number in hits)
                return Ended(reason, done, pc, numbers)
            if done >= frames:
                return Ended("frames", done, pc)
            if time.monotonic() >= end:
                return Ended("time", done, pc)

    def _pass(self, extra=()):
        """VICE may count a breakpoint on the instruction where the machine stands before that instruction has run, or not; it
        depends on how the machine came to stand there. So that every run begins with that instruction, it runs alone first,
        with those breakpoints taken out; the add-on's command to switch one off answers, but does nothing. Returns None if
        there are none, or else how many frames ended in it, 0 or 1, and the numbers of the breakpoints on memory that stopped
        it."""
        running = [entry for entry in (*self._breakpoints.values(), *extra) if entry.stop and "run" in entry.kinds]
        if not running:
            return None
        pc = self.registers().pc
        here = [entry for entry in running if entry.first <= pc <= entry.last]
        if not here:
            return None
        line = self._line()
        for entry in here:
            self._take_out(entry)
        try:
            if not self._step_one().get("completed"):
                self._wait_until_stopped(time.monotonic() + self.config.answer_limit)
        finally:
            if not self._lost:
                for entry in here:
                    self._insert(entry)
        hits = self._new_hits()
        ended = FRAME_END.get(self.config.model)
        frames = int(ended is not None and line != ended and self._line() == ended)
        return frames, tuple(number for number, entry in self._breakpoints.items() if entry.number in hits)

    def _step_one(self):
        """Run one instruction, and return VICE's answer. After some stops, VICE counts the instruction where the machine
        stands as done before it runs it, and a step of one runs nothing. Then it is asked again."""
        before = self.cycles()
        for _ in range(2):
            answer = self.call("vice_execution_step", SLOWEST, count=1)
            if not answer.get("completed") or self.cycles() != before:
                break
        return answer

    def _line(self):
        """The line of the picture that the video chip is drawing. Line 0 began at cycle 0; $d012 shows the line one cycle
        late at the beginning of line 0."""
        lines, cycles = LINES[self.config.model]
        return self.cycles() // cycles % lines

    def step(self, instructions=1):
        """Run so many instructions. Returns the registers. A breakpoint on the way is an error, which leaves the machine
        there; one on the first instruction does not count. `frame` does not count the frames that end during steps."""
        if not isinstance(instructions, int) or not 1 <= instructions <= 10000:
            raise EmulatorError(f"not a number of instructions from 1 to 10000: {instructions}")
        passed = self._pass()
        answer = {"completed": not passed[1]} if passed else self._step_one()
        if instructions > 1 and answer.get("completed"):
            answer = self.call("vice_execution_step", SLOWEST, count=instructions - 1)
        self._step(f"step {count_of(instructions, 'instruction')}")
        if not answer.get("completed"):
            self._wait_until_stopped(time.monotonic() + self.config.answer_limit)
            self._new_hits()
            raise EmulatorError(f"the machine stopped at ${self.registers().pc:04x}, before the end of "
                                f"{count_of(instructions, 'instruction')}")
        return self.registers()

    def cycles(self):
        """The number of processor cycles since power-on."""
        return int(self.call("vice_cycles_stopwatch", action="read")["cycles"])

    # ------------------------------------------------------------------------------------------------ breakpoints

    def breakpoint(self, address, last=None, on="run", condition=None, stop=True):
        """Stop whenever the program runs, reads or writes an address, or one in a range. `on` is "run", "read", "write" or
        several of them, such as "read write". It stops before an instruction that it runs, and after one that reads or
        writes. `condition` is one of VICE's monitor, such as "A == $05". Returns the number of the breakpoint.
        With stop=False the machine runs on, and VICE only writes to its log what happened; c64re.watch reads that."""
        kinds = on.split()
        if not kinds or not set(kinds) <= set(BREAK_ON):
            raise EmulatorError(f"on: {on!r} is not made of {', '.join(BREAK_ON)}")
        first, last = address, address if last is None else last
        _check_range(first, last - first + 1)
        self._made += 1
        new = _Breakpoint(first, last, kinds, condition, stop)
        self._insert(new)
        self._breakpoints[self._made] = new
        return self._made

    def _insert(self, breakpoint):
        breakpoint.number = self.call("vice_checkpoint_add", start=breakpoint.first, end=breakpoint.last, stop=breakpoint.stop,
                                      **{BREAK_ON[kind]: True for kind in breakpoint.kinds})["checkpoint_num"]
        if breakpoint.condition is not None:
            try:
                self.call("vice_checkpoint_set_condition", checkpoint_num=breakpoint.number, condition=breakpoint.condition)
            except EmulatorError:
                if not self._lost:
                    self._take_out(breakpoint)
                raise

    def _take_out(self, breakpoint):
        self.call("vice_checkpoint_delete", checkpoint_num=breakpoint.number)
        self._hits.pop(breakpoint.number, None)

    def remove_breakpoint(self, number):
        if number not in self._breakpoints:
            raise EmulatorError(f"there is no breakpoint {number}")
        self._take_out(self._breakpoints.pop(number))

    def _new_hits(self):
        """VICE's numbers of the breakpoints that were hit since the last time."""
        result = set()
        for entry in self.call("vice_checkpoint_list")["checkpoints"]:
            number, hits = entry["checkpoint_num"], entry["hit_count"]
            if hits != self._hits.get(number, 0) and entry["stop"]:
                result.add(number)
            self._hits[number] = hits
        return result

    # ------------------------------------------------------------------------------------------------ memory and registers

    def read(self, address, size=1, bank="cpu"):
        """Memory as bytes. The bank "cpu" is what the program itself would read now, which depends on the memory switch at
        $01. "ram" is the RAM, also where a ROM or a chip lies over it; "rom" and "io" show those. Reading changes nothing,
        also not in the chips, and some registers give another value here than in a program: $d41b always reads 0."""
        _check_range(address, size)
        _check_bank(bank)
        result = b""
        with self._unwatched() if bank == "cpu" and address < 2 else contextlib.nullcontext():
            while len(result) < size:       # one command reads at most 65535 bytes
                part = min(size - len(result), SIZE // 2)
                answer = self.call("vice_memory_read", address=address + len(result), size=part, bank=bank, encoding="hex")
                result += bytes.fromhex(answer["data_hex"])
        return result

    @contextlib.contextmanager
    def _unwatched(self):
        """While VICE watches memory for a breakpoint, it takes some uses by hand for uses by the program, and the next run
        would stop at once: all writes, and reading the port of the processor at $0000 and $0001. The breakpoints that watch
        memory are therefore taken out for a moment; to switch them off is not enough."""
        if self._aside:                     # write() reads the port too
            yield
            return
        watching = [entry for entry in self._breakpoints.values() if set(entry.kinds) != {"run"}]
        for entry in watching:
            self._take_out(entry)
        self._aside = True
        try:
            yield
        finally:
            self._aside = False
            if not self._lost:
                for entry in watching:
                    self._insert(entry)

    def memory(self):
        """All 65536 bytes of RAM."""
        return self.read(0, SIZE, "ram")

    def write(self, address, data, bank="cpu"):
        """Change memory by hand. With "cpu" it goes where a program's write would go now: to the chips if they are visible
        at $d000-$dfff, or else to the RAM, also under a ROM. "ram" and "io" always reach the RAM or the chips; for that
        the memory switch at $00 and $01 is changed for a moment, if needed."""
        data = bytes(data)
        _check_range(address, len(data))
        if bank not in ("cpu", "ram", "io"):
            raise EmulatorError(f"bank: {bank!r} is not one of cpu, ram, io")
        last = address + len(data) - 1
        if bank == "io" and not IO_FIRST <= address <= last <= IO_LAST:
            raise EmulatorError(f"{range_text(address, last)} is not in the I/O area, $d000-$dfff")
        if bank == "ram" and address < 2:
            raise EmulatorError("the RAM at $0000 and $0001 cannot be written: the processor's own port lies over it")
        self._step(f"write {count_of(len(data), 'byte')} at {range_text(address, last)} by hand")
        self.changed_by_hand = True
        self._by_hand += 1
        with self._unwatched():
            self._write_to(bank, address, data)

    def _write_to(self, bank, address, data):
        """The lowest three bits of $01 choose the memory, but only those that $00 makes outputs; the others read as 1. So
        they become outputs for a moment, and $01 is read only then: for the bits that are outputs, VICE shows what was
        written there."""
        outputs = switch = None
        if bank != "cpu" and address <= IO_LAST and address + len(data) > IO_FIRST:
            outputs = self.read(0)[0]
            if outputs & 7 != 7:
                self._write(0, bytes([outputs | 7]))
            switch = self.read(1)[0]
            self._write(1, bytes([switch & 0xF8 | (5 if bank == "io" else 0)]))
        self._write(address, data)
        if switch is not None:
            self._write(1, bytes([switch]))
            if outputs & 7 != 7:
                self._write(0, bytes([outputs]))

    def _write(self, address, data):
        for at in range(0, len(data), SIZE // 2):
            self.call("vice_memory_write", address=address + at, data=list(data[at:at + SIZE // 2]))

    def registers(self):
        answer = self.call("vice_registers_get")
        # After an instruction that ends at $ffff, VICE gives the program counter as $10000.
        return Registers(answer["PC"] & 0xFFFF, *(int(answer[name.upper()]) for name in Registers._fields[1:]))

    def set_registers(self, **values):
        """Change registers or flags by hand, for example set_registers(pc=0xC000, a=1, c=0)."""
        for name, value in values.items():
            limit = {"pc": 0xFFFF, "a": 0xFF, "x": 0xFF, "y": 0xFF, "sp": 0xFF}.get(name, 1)
            if name not in Registers._fields:
                raise EmulatorError(f"there is no register {name}")
            if not 0 <= value <= limit:
                raise EmulatorError(f"register {name} cannot hold {value}")
        self._step("set by hand " + ", ".join(f"{name}=${value:02x}" for name, value in values.items()))
        self.changed_by_hand = True
        self._by_hand += 1
        for name, value in values.items():
            self.call("vice_registers_set", register=name.upper(), value=int(value))

    # ------------------------------------------------------------------------------------------------ keys and joystick

    def press(self, *keys):
        """Press keys and hold them until release(). A key is a letter, a digit, one of + - * / = @ : ; , . or a name:
        RETURN SPACE DEL HOME STOP RESTORE DOWN RIGHT F1 F3 F5 F7 LSHIFT RSHIFT CTRL COMMODORE POUND ARROWUP ARROWLEFT."""
        self._set_keys(keys, True)

    def release(self, *keys):
        """Release keys; without any, all that are held."""
        self._set_keys(keys or sorted(self._keys), False)

    def _set_keys(self, keys, pressed):
        keys = [key.upper() for key in keys]
        for key in keys:
            if key not in KEYS and key != "RESTORE":
                raise EmulatorError(f"there is no key {key!r}")
        for key in keys:
            if key == "RESTORE":
                self.call("vice_keyboard_restore", pressed=pressed)
            else:
                self.call("vice_keyboard_matrix", row=KEYS[key][0], col=KEYS[key][1], pressed=pressed)
            (self._keys.add if pressed else self._keys.discard)(key)
        if keys:
            self._step(f"{'press' if pressed else 'release'} {' '.join(keys)}")

    def tap(self, *keys, hold=3, after=3):
        """Press keys together for `hold` frames, release them, and run `after` more frames. If a breakpoint stops the
        machine on the way, that is an error."""
        self.press(*keys)
        self._run_through(hold, f"{' '.join(keys)} was pressed and is still held")
        self.release(*keys)
        self._run_through(after, f"{' '.join(keys)} was pressed and released")

    def _run_through(self, frames, state):
        ended = self.run(frames)
        if ended.reason != "frames":
            raise EmulatorError(f"the run ended at ${ended.pc:04x}, by a {ended.reason}"
                                f"{' limit' if ended.reason == 'time' else ''}, after {state}")

    def type(self, text, hold=3, after=3):
        """Type a text, one key after the other. "\\n" is RETURN. Letters are typed without SHIFT, so they come out as the C64
        shows them after power-on, in capitals. Frames are counted as in tap()."""
        for keys in keys_for(text):
            self.tap(*keys, hold=hold, after=after)

    def joystick(self, *directions, port=2):
        """Hold the joystick in a position, any of "up", "down", "left", "right" and "fire", until the next call. Without
        any, let go of it."""
        if port not in (1, 2) or not set(directions) <= set(JOYSTICK):
            raise EmulatorError(f"not a joystick position: port {port}, {' '.join(map(str, directions))}")
        self.call("vice_joystick_set", port=port, direction=[name for name in directions if name != "fire"],
                   fire="fire" in directions)
        self._sticks[port] = [name for name in JOYSTICK if name in directions]
        self._step(f"joystick {port}: {' '.join(self._sticks[port]) or 'let go'}")

    # ------------------------------------------------------------------------------------------------ disks


    def _disk_text(self, unit, path):
        return f"disk in drive {unit}: {os.path.basename(path)}, sha256 {_sha256(self.disks[unit])}"

    def attach(self, path, unit=8):
        """Put a disk into a drive. The emulator gets a private copy, so your file never changes."""
        copy = self._copy_disk(path)
        self.call("vice_disk_attach", unit=unit, path=copy)
        self.disks[unit] = copy
        self._step(self._disk_text(unit, path))

    def detach(self, unit=8, save=None):
        """Take the disk out of a drive. With `save`, its present contents go to that new file, with all that was written
        to it."""
        if unit not in self.disks:
            raise EmulatorError(f"there is no disk in drive {unit}")
        self.call("vice_disk_detach", unit=unit)
        copy = self.disks.pop(unit)
        self._step(f"no disk in drive {unit}")
        if save is not None:
            with open(copy, "rb") as file:
                save_new(save, file.read())

    # ------------------------------------------------------------------------------------------------ snapshots and pictures

    def save(self, path, comment="", overwrite=False):
        """Save the whole machine, disk included, to a snapshot file of VICE, and a note about it to the same name with
        ".json" added. The note says how the snapshot was made and whether memory was changed by hand."""
        note = _note_path(path)
        if not overwrite and os.path.lexists(note):
            raise EmulatorError(f"{note}: already exists")
        private = os.path.join(self._snapshots, f"{secrets.token_hex(8)}.vsf")
        self.call("vice_snapshot_save", name=os.path.basename(private)[:-4], include_disks=True)
        with open(private, "rb") as file:
            data = file.read()
        _remove(private, private[:-4] + ".json")
        save_new(path, data, overwrite)
        contents = {"format": 1, "comment": comment, "sha256": hashlib.sha256(data).hexdigest(), "model": self.config.model,
                    "frame": self.frame, "changed_by_hand": self.changed_by_hand, "keys_held": sorted(self._keys),
                    "joysticks": {str(port): held for port, held in self._sticks.items() if held},
                    "earlier_steps_left_out": self._left_out,
                    "steps": list(self._steps)}
        save_new(note, json.dumps(contents, indent=1).encode() + b"\n", overwrite)

    def load(self, path):
        """Load a snapshot, and return its note, or None if it has none. The machine is stopped, as it was when the
        snapshot was made; keys and joysticks are held again. Breakpoints stay."""
        note, digest = None, _sha256(path)
        if os.path.exists(_note_path(path)):
            note = _read_note(_note_path(path))
            if note["sha256"] != digest:
                raise EmulatorError(f"{path}: its note was written for another file")
            if note["model"] != self.config.model:
                raise EmulatorError(f"{path}: made on a machine of the model {note['model']}, and this one is "
                                    f"{self.config.model}")
        private = os.path.join(self._snapshots, f"{secrets.token_hex(8)}.vsf")
        shutil.copyfile(path, private)
        # Twice, because one time is not enough: in a new emulator the machine looks right then, but the drive does not,
        # and the next loading runs differently.
        for _ in range(2):
            self.call("vice_snapshot_load", name=os.path.basename(private)[:-4])
        _remove(private)
        # VICE does not bring back what was held, although the program may be in the middle of reading it. RESTORE is left
        # out: it works at the moment when it is pressed, and the snapshot holds the effect.
        self.release()
        sticks = {int(port): held for port, held in note["joysticks"].items()} if note else {}
        for port in self._sticks | sticks:
            self.joystick(*sticks.get(port, ()), port=port)
        self.press(*(key for key in (note["keys_held"] if note else ()) if key != "RESTORE"))
        self.frame = note["frame"] if note else 0
        self.changed_by_hand = note["changed_by_hand"] if note else None
        self._steps.clear()
        self._left_out = 0
        self._step(f"load snapshot {os.path.basename(path)}, sha256 {digest}" + ("" if note else ", which has no note"))
        return note

    def picture(self, path=None, overwrite=False, kind="png"):
        """The screen as a PNG image, in bytes; with `path`, also saved to that file. With kind "bmp", a BMP file instead,
        whose 16 colours VICE puts in the order of the colour numbers. In the middle of a frame, the lower part is still that
        of the frame before."""
        if kind not in ("png", "bmp"):
            raise EmulatorError(f"kind: {kind!r} is not one of png, bmp")
        private = os.path.join(self._folder, f"picture.{kind}")
        self.call("vice_display_screenshot", path=private, format=kind.upper())
        with open(private, "rb") as file:
            data = file.read()
        _remove(private)
        if path is not None:
            save_new(path, data, overwrite)
        return data

    def _step(self, text, ended=None):
        """Remember what was done, for the note of a snapshot. Runs that follow each other become one step."""
        if ended is not None:
            frames = ended.frames
            whole = ended.reason == "frames"
            if whole and self._steps and self._steps[-1].startswith("run ") and self._steps[-1].endswith((" frame", " frames")):
                frames += int(self._steps.pop().split()[1])
            text = f"run {count_of(frames, 'frame')}" + ("" if whole else f", stopped by {ended.reason} at ${ended.pc:04x}")
        self._left_out += len(self._steps) == STEPS
        self._steps.append(text)


def keys_for(text):
    """The keys to press together for each character of a text, as type() does it."""
    result = []
    for character in text:
        key = {"\n": "RETURN", " ": "SPACE"}.get(character, character.upper())
        result.append(("LSHIFT", SHIFTED[key]) if key in SHIFTED else (key,))
        if result[-1][-1] not in KEYS:
            raise EmulatorError(f"cannot type {character!r}")
    return result


def _check_range(address, size):
    if not 0 <= address < SIZE:
        raise EmulatorError(f"not an address: {address}")
    if size < 1 or address + size > SIZE:
        raise EmulatorError(f"not a range in memory: {count_of(size, 'byte')} at ${address:04x}")


def _check_bank(bank):
    if bank not in BANKS:
        raise EmulatorError(f"bank: {bank!r} is not one of {', '.join(BANKS)}")


def _sha256(path):
    with open(path, "rb") as file:
        return hashlib.sha256(file.read()).hexdigest()


def _remove(*paths):
    for path in paths:
        if os.path.exists(path):
            os.unlink(path)


def _note_path(path):
    return os.fspath(path) + ".json"


def _read_note(path):
    try:
        with open(path, encoding="utf-8") as file:
            note = json.load(file)
        if note["format"] == 1 and {"sha256", "model", "frame", "changed_by_hand", "keys_held", "joysticks"} <= set(note):
            return note
    except (ValueError, KeyError, TypeError):
        pass
    raise EmulatorError(f"{path}: not a note that this module wrote")


# ---------------------------------------------------------------------------------------------------- command line

class _Action(argparse.Action):
    """Collects the options that do something, in the order in which they were given."""

    def __call__(self, parser, namespace, value, option_string=None):
        namespace.actions = [*(namespace.actions or []), (option_string, value)]


def command_run(arguments):
    with Emulator(Config.load(arguments.config), arguments.disk) as emulator:
        for option, value in arguments.actions or []:
            if option in ("--frames", "--until"):
                ended = emulator.run(value) if option == "--frames" else emulator.run_to(value, arguments.most)
                which = f" {', '.join(map(str, ended.breakpoints))}" if ended.breakpoints else ""
                print(f"{count_of(ended.frames, 'frame')}, ended by: {ended.reason}{which}, at ${ended.pc:04x}")
                if option == "--until" and ended.reason != "address":
                    raise EmulatorError(f"the program did not get to ${value:04x}")
            elif option == "--type":
                emulator.type(value.replace("\\n", "\n"))
            elif option == "--load":
                note = emulator.load(value)
                by_hand = {True: "yes", False: "no", None: "not known"}[emulator.changed_by_hand]
                print(f"{value}: frame {emulator.frame}, changed by hand: {by_hand}"
                      + ("" if note else "; it has no note"))
            elif option == "--show":
                first, last = value
                print(hex_dump(emulator.read(first, last - first + 1, arguments.bank), first, 4))
            elif option == "--picture":
                emulator.picture(value)
                print(f"{value}: the screen at frame {emulator.frame}")
            elif option == "--save":
                emulator.save(value)
                print(f"{value}: snapshot at frame {emulator.frame}")
        registers = emulator.registers()
        print(" ".join(f"{name}={value:0{4 if name == 'pc' else 2 if name in ('a', 'x', 'y', 'sp') else 1}x}"
                       for name, value in registers._asdict().items()))


def _positive(text):
    if not text.isdecimal() or int(text) < 1:
        raise argparse.ArgumentTypeError(f"not a number of frames: {text}")
    return int(text)


def make_parser():
    parser = argparse.ArgumentParser(
        prog="python3 -m c64re.emulator",
        description="Start a private emulator, do what the options say in the order in which they are given, and stop it. "
                    "Addresses are hexadecimal, numbers of frames are decimal.")
    parser.set_defaults(function=command_run, actions=None)
    parser.add_argument("config", metavar="CONFIG", help="the config file; examples/emulator.ini shows what is in it")
    parser.add_argument("--disk", help="a disk image for drive 8; the emulator gets a copy")
    parser.add_argument("--most", type=_positive, default=1000, metavar="FRAMES",
                        help="the most frames that --until may take (default: %(default)s)")
    parser.add_argument("--bank", choices=BANKS, default="cpu", help="which memory --show shows (default: %(default)s)")
    for name, kind, metavar, text in (
            ("--load", str, "FILE", "go on from a snapshot"),
            ("--frames", _positive, "FRAMES", "run so many frames"),
            ("--until", hexadecimal, "ADDRESS", "run until the program gets to this address"),
            ("--type", str, "TEXT", r"type a text; \n is the RETURN key"),
            ("--show", address_range, "FIRST-LAST", "show this memory"),
            ("--picture", str, "FILE", "save the screen as a PNG image"),
            ("--save", str, "FILE", "save a snapshot, with a note beside it")):
        parser.add_argument(name, type=kind, metavar=metavar, action=_Action, dest="actions", help=text)
    return parser


def main(argv=None):
    return run_command(make_parser(), argv)


if __name__ == "__main__":
    sys.exit(main())
