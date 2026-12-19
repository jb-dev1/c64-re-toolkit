r"""Watch memory while a game runs: which instructions read or write an address, which files are loaded, which bytes count.

    from c64re.emulator import Config, Emulator
    from c64re.watch import Watch
    with Emulator(Config.load("emulator.ini"), disk="game.g64") as emulator:
        watch = Watch(emulator)
        watch.add(0x0400, 0x07E7, on="write")   # who writes to the screen
        watch.add_loads()                       # and what is loaded
        watch.run(600)                          # frames; or with c64re.inputs: replay.play(run=watch.run)
        for use in watch.uses():
            print(use)
        for load in watch.loads:
            print(load)

Run "python3 -m c64re.watch --help" for the command line.

How it knows the instruction: VICE can write each use of an address to the log of its monitor, without stopping the machine.
It adds the address of the instruction that it ran, the registers and the cycle. So nothing is guessed from the place where
the program goes on, which can be anywhere after a jump or an interrupt. What VICE cannot tell is whether the program or the
processor itself, when it takes an interrupt, used the stack. For that, all writes to the stack page are counted: an interrupt
makes three more than the instruction before it.

VICE shows an instruction as it is in memory after it ran, which can be something else if it changed itself or switched other
memory to its place. So the Watch keeps track of what is in the watched memory and of the memory switch, and finds out what the
instruction was before. Where it cannot be sure, it says so: None for a value, and certain=False for the rest.
"""
import argparse
import bisect
import collections
import configparser
import copy
import dataclasses
import os
import re
import sys
import time
import typing

from c64re.emulator import Config, Ended, EmulatorError
from c64re.g64 import count_of, petscii, run_command
from c64re.inputs import Replay, Script
from c64re.memory import SIZE, address_range, hexadecimal, range_text, ranges
from c64re.opcodes import OPCODES
from c64re.vice import LOG

__all__ = ["Load", "Loader", "SteadyChanges", "Use", "Watch", "matching", "read_loaders", "steady"]

STACK = range(0x0100, 0x0200)
VECTORS = range(0xFFFA, 0x10000)
CHIPS = range(0xD000, 0xE000)
ROM = 0xA000                    # where the first ROM begins
INTERRUPT = "interrupt"
LONG_LOG = 1 << 20              # bytes of VICE's log that may wait before they are read
LOAD = 0xFFD5                   # where programs call the KERNAL to load a file
# The opcodes that write through a pointer: what they do, and the register that they add. Only $81 and $91, STA, are official.
POINTERS = {0x81: ("sta", "x"), 0x91: ("sta", "y"), 0x83: ("sax", "x"), 0x93: ("sha", "y"),
            **{code + more: (name, "y" if more else "x")
               for code, name in ((0x03, "slo"), (0x23, "rla"), (0x43, "sre"), (0x63, "rra"), (0xC3, "dcp"), (0xE3, "isc"))
               for more in (0, 0x10)}}
LOADING = {code: opcode.mnemonic[-1] for code, opcode in OPCODES.items() if opcode.mnemonic in ("lda", "ldx", "ldy")}
LINE = re.compile(r"#(\d+) \((?:Trace|Stop on) +(load|store|exec) ([0-9a-f]{4})\)")
LOOSE = re.compile(r"#\d+ \((?:Trace|Stop on)")      # what any first line of a use looks like
STATE = re.compile(r"\.C:([0-9a-f]{4})  ((?:[0-9A-F]{2} )+) +(.*?) +- A:(..) X:(..) Y:(..) SP:(..) (.)(.).(.)(.)(.)(.)(.) +(\d+)$")


def _unreadable(line, first):
    """A line of VICE's monitor log that is not in the form that this module reads. Going on would leave out a use without a
    word, which would read as "nothing used this"."""
    after = f", after {first.group(0)!r}" if first else ""
    raise EmulatorError(f"VICE's monitor log has a line that c64re.watch cannot read{after}: {line[:100]!r}; this version "
                        "of VICE may write its log in another form")


class Use(typing.NamedTuple):
    """An instruction that used the watched memory, and all that it did there. It stays the same Use if the program changes
    the address in the instruction."""
    kind: str                   # "read" or "write"
    address: int                # of the instruction; None if the processor itself did it, when it took an interrupt
    text: str                   # the instruction, or "interrupt". If the program changes it, as it was the first time.
    forms: dict                 # how often, for each text that it had
    where: str                  # the memory that it ran in: RAM, KERNAL or BASIC
    memory: str                 # the memory that it used: RAM, KERNAL, BASIC, chips, or ROM for that of the characters
    count: int                  # of the bytes that it read or wrote: one JSR writes two
    first: int                  # the first and the last frame in which it happened. The watch begins with frame 0.
    last: int
    used: dict                  # how often, for each address that it used
    values: dict                # how often, for each value that it wrote; None stands for values that are not known
    certain: bool               # False if the text or one of the kinds of memory may be wrong, for some of the uses. The
                                # addresses are right even then.

    def __str__(self):
        place = "the processor" if self.address is None else f"${self.address:04x}"
        where = "" if self.where == "RAM" else f" ({self.where})"
        others = f" (and {count_of(len(self.forms) - 1, 'other form')})" if len(self.forms) > 1 else ""
        text = [f"{self.kind:5} {place}{where}  {self.text}{others}{'' if self.certain else '  (?)'}",
                count_of(self.count, "time"),
                f"frame {self.first}" if self.first == self.last else f"frames {self.first}-{self.last}",
                f"{', '.join(shortened(range_text(*pair) for pair in ranges(self.used)))}"
                f"{'' if self.memory == 'RAM' else f' ({self.memory})'}"]
        if self.kind == "write":
            values = ["?" if value is None else f"${value:02x}" for value in self.values]
            text.append("values " + " ".join(shortened(values, 16)))
        return "; ".join(text).replace("...-$", "...")


class Load(typing.NamedTuple):
    """One loading of a file, or of whatever the game's own loader loads."""
    loader: str                 # "KERNAL", or the name from the file with the loaders
    frame: int                  # when it began and ended. The watch begins with frame 0.
    end: int                    # None if it did not come back as long as the watch lasted
    caller: int                 # the JSR that it returns behind; None if there is none
    where: str                  # the memory of that JSR, as in Use
    details: dict               # for the KERNAL: name, device, secondary, start, after and error; else those of the Loader

    def __str__(self):
        shown = {name: value for name, value in self.details.items() if value is not None}
        parts = [f'"{shown.pop("name")}"'] if self.loader == "KERNAL" and "name" in shown else []
        parts += [f"{name} {value}" for name, value in shown.items()]
        caller = "not from a JSR" if self.caller is None else (
            f"from ${self.caller:04x}" + ("" if self.where == "RAM" else f" ({self.where})"))
        frames = f"frame {self.frame}, did not return" if self.end is None else f"frames {self.frame}-{self.end}"
        return "; ".join([f"{self.loader}: {', '.join(parts)}", caller, frames])


class _Access(typing.NamedTuple):
    """One entry of VICE's log."""
    number: int                 # of the breakpoint
    kind: str
    used: int
    pc: int
    data: bytes                 # the instruction, as it is afterwards
    text: str
    a: int
    x: int
    y: int
    sp: int
    status: int
    clock: int


class _Look(typing.NamedTuple):
    """What was in memory at a stop, at the cycle `clock`. `port` is None if nothing was changed by hand."""
    clock: int
    port: bytes                 # $0000 and $0001
    memory: list                # pairs: an address, and the RAM from there on


class _Port:
    """The memory switch: the port of the processor at $0001, and at $0000 which of its bits are outputs. Follows what the
    program writes there. Bits that are no outputs read as 1; here only the lowest three matter: `lines`, as a program reads
    them. If `sure` is False, they are only a guess."""

    def __init__(self, outputs, value):
        self.outputs, self.value = outputs, value
        self._outputs_known, self._bits_known = True, outputs & 7       # what is written to the other bits does not show
        self._settle()

    def _settle(self):
        self.lines = (self.value | ~self.outputs) & 7
        self.sure = self._outputs_known and not self.outputs & 7 & ~self._bits_known

    def write(self, access, known):
        """`known` says whether the instruction is."""
        opcode = OPCODES.get(access.data[0]) if known else None
        new = written(access, 0) if known else None
        if new is None and opcode and (self.sure if access.used else self._outputs_known):
            old = self.lines if access.used else self.outputs
            new = {"inc": old + 1, "dec": old - 1, "asl": old << 1}.get(opcode.mnemonic)
        if access.used:                         # the others, such as LSR, need bits that are not known here
            self.value, self._bits_known = (self.value, 0) if new is None else (new & 0xFF, 7)
        else:
            self.outputs, self._outputs_known = (self.outputs, False) if new is None else (new & 0xFF, True)
        self._settle()

    def shows(self, address, kind="read"):
        """The memory at an address, and whether that is sure."""
        if address < 0xA000 or 0xC000 <= address < 0xD000:
            return "RAM", True
        return memory_at(address, self.lines, kind), self.sure or not switched(address, kind)


class _Group:
    """What is known about the uses that are put together in one Use."""

    def __init__(self, frame):
        self.count, self.first, self.last, self.certain = 0, frame, frame, True
        self.forms, self.used, self.values = collections.Counter(), collections.Counter(), collections.Counter()


class Watch:
    """Watches memory and loading in a c64re.emulator.Emulator. Run the emulator with run() of the watch, not with its own, as
    long as the watch lasts, and do not load a snapshot. The program notices nothing: it does the same, at the same cycle."""

    def __init__(self, emulator):
        self.emulator, self.frame, self.loads = emulator, 0, []
        self._at = {}                           # what to do at a breakpoint, by its number
        self._roles, self._vices_numbers = {}, {}       # what a breakpoint that fills the log is for
        self._watched = {"read": set(), "write": set()}
        self._followed = set()                  # all addresses where every write is seen, also if only reading is asked for
        self._frame_ends, self._port, self._memory_at = [], None, {}
        self._contents, self._looks = {}, collections.deque()   # what is in that RAM, as far as it is known, and each _Look
        self._rom, self._by_hand = b"", 0
        self._groups, self._text, self._pending, self._line = {}, "", [], None
        self._first = self._first_line = None
        self._waiting = []                      # loads that have not come back
        self._log = os.path.join(emulator._folder, LOG)

    # ------------------------------------------------------------------------------------------------ what to watch

    def add(self, first, last=None, on="read write", exact=False):
        """Watch an address, or a range of them. `on` is "read", "write" or both. What was written is known from the registers,
        or from what was in memory before. For ROL, BRK and unofficial opcodes, and for what the processor puts on the stack
        when it takes an interrupt, that is sometimes not enough. With `exact`, the machine stops at each write, to look. That
        takes about five milliseconds each time."""
        last, kinds = first if last is None else last, set(on.split())
        if not kinds or not kinds <= {"read", "write"}:
            raise EmulatorError(f"on: {on!r} is not made of read, write")
        if not 0 <= first <= last < SIZE:
            raise EmulatorError(f"not a range of addresses: {first} to {last}")
        if self.frame:
            raise EmulatorError("add everything before the first run")
        if not self._port:
            self._begin_log()
            self._port, self._by_hand = _Port(*self.emulator.read(0x0000, 2)), self.emulator._by_hand
            self._rom = self.emulator.read(ROM, SIZE - ROM, "rom")
            self._trace("port", "write", 0x0000, 0x0001)
        asked = set(range(first, last + 1))
        if "read" in kinds:
            for part in ranges(asked - self._watched["read"]):
                self._trace("read", "read", *part)
            self._watched["read"] |= asked
        # Writes are followed even if only reading is asked for: what is in memory says what an instruction was.
        new, seen = asked - self._followed, asked - self._watched["write"] if "write" in kinds else set()
        for part in ranges(new):
            self._trace("write", "write", *part)
        if exact:
            for part in ranges(seen):
                self._at[self._trace("stop", "write", *part, stop=True)] = lambda part=part: self._keep(*part)
        self._watched["write"] |= seen
        self._followed |= new
        traced = self._roles.values()
        vectors = "read" in kinds and not asked.isdisjoint(VECTORS)
        if "stack" not in traced and (vectors or not new.isdisjoint(STACK)):
            self._trace("stack", "write", STACK[0], STACK[-1])
        if "vectors" not in traced and vectors:
            self._trace("vectors", "read", VECTORS[0], VECTORS[-1])

    def _begin_log(self):
        """VICE's log may have lines from before, and VICE gives the same numbers again when no breakpoint is left. So make one
        that stays and does nothing. What is in the log before the line about it does not count."""
        if getattr(self.emulator, "_watch", None):
            raise EmulatorError("another watch is looking at the memory of this emulator; stop() it first")
        self.emulator._watch = self
        self._start = self.emulator.cycles()
        self._first = self.emulator.breakpoint(0x0000, stop=False)
        self._first_line = f"TRACE: {self.emulator._breakpoints[self._first].number} "

    def _trace(self, role, kind, first, last, stop=False):
        number = self.emulator.breakpoint(first, last, on=kind, stop=stop)
        self._roles[number] = role
        return number

    def add_loads(self, loaders=()):
        """Log every file that the KERNAL loads, and every use of the game's own loaders: a list of Loader, such as
        read_loaders() returns."""
        self._at[self.emulator.breakpoint(LOAD)] = self._kernal_load
        for loader in loaders:
            self._at[self.emulator.breakpoint(loader.start)] = lambda loader=loader: self._loader_starts(loader)

    def stop(self):
        """Take all breakpoints out again. What was found stays."""
        self._flush()
        for number in {*self._at, *self._roles, *([self._first] if self._first else [])}:
            self.emulator.remove_breakpoint(number)
        if self._first:
            self.emulator._watch = None
        self._at, self._roles, self._first = {}, {}, None

    # ------------------------------------------------------------------------------------------------ running

    def run(self, frames=1, seconds=None):
        """Run a number of frames, as Emulator.run() does, and watch. Only a breakpoint that is not one of the watch, or the
        time limit, can end it early."""
        if not isinstance(frames, int) or frames < 1:
            raise EmulatorError(f"not a number of frames: {frames}")
        emulator, done = self.emulator, 0
        end = time.monotonic() + (emulator.config.time_limit if seconds is None else seconds)
        while True:
            self._learn_numbers()
            ended = emulator._run(1, max(0, end - time.monotonic()))
            if ended.frames:
                done += 1
                self.frame += 1
                if self._roles:
                    self._frame_ends.append(emulator.cycles())
                    if os.path.getsize(self._log) > LONG_LOG:
                        self._read_log()
            theirs = tuple(number for number in ended.breakpoints if number not in self._at)
            for number in ended.breakpoints:
                if number in self._at:
                    self._at[number]()
            if theirs:
                result = Ended("breakpoint", done, ended.pc, theirs)
            elif done == frames:
                result = Ended("frames", done, ended.pc)
            elif ended.reason == "time" or time.monotonic() >= end:
                result = Ended("time", done, ended.pc)
            else:
                continue
            emulator._step("run", result)
            return result

    def _learn_numbers(self):
        """The numbers that VICE gives to our breakpoints. They change when something is written by hand, so then also look at
        what is in memory now."""
        emulator, port = self.emulator, None
        if self._port and emulator._by_hand != self._by_hand:
            port, self._by_hand = emulator.read(0x0000, 2), emulator._by_hand       # this changes the numbers too
        new = {emulator._breakpoints[number].number: role for number, role in self._roles.items()}
        if port or not new.keys() <= self._vices_numbers.keys():
            self._vices_numbers.update(new)
            self._looks.append(_Look(emulator.cycles(), port, [(first, emulator.read(first, last - first + 1, "ram"))
                                                               for first, last in ranges(self._followed - {0, 1})]))

    def _keep(self, first, last):
        """Keep what is in memory just after a write, for the instructions that do not show in the registers what they wrote."""
        self._memory_at.setdefault(self.emulator.cycles(), {})[first] = self.emulator.read(first, last - first + 1, "ram")

    # ------------------------------------------------------------------------------------------------ VICE's log

    def _read_log(self):
        """Read what VICE has written since the last time, and empty the file. VICE adds to its end, wherever that is."""
        with open(self._log, "r+", encoding="latin-1") as file:
            lines = (self._text + file.read()).split("\n")
            file.truncate(0)
        self._text = lines.pop()
        for line in lines:
            if self._first_line:
                if line.startswith(self._first_line):
                    self._first_line = None
                continue
            match = LINE.match(line)
            if match or LOOSE.match(line):
                if self._line or not match:     # a use without its second line, or a first line of another form
                    _unreadable(line, self._line)
                self._line = match
                continue
            match = self._line and STATE.match(line)
            if self._line and not match:
                _unreadable(line, self._line)
            if match:
                number, kind, used = self._line.groups()
                pc, data, text, a, x, y, sp, *flags, clock = match.groups()
                status = int("".join("0" if flag == "." else "1" for flag in (flags[0], flags[1], ".", *flags[2:])), 2)
                self._take(_Access(int(number), kind, int(used, 16), int(pc, 16), bytes.fromhex(data), text.lower(),
                                   int(a, 16), int(x, 16), int(y, 16), int(sp, 16), status, int(clock)))
            self._line = None
        return lines

    def _take(self, access):
        """Collect what belongs to one instruction: VICE looks at it once, at one cycle."""
        if access.number not in self._vices_numbers or access.clock <= self._start:
            return                              # VICE looks at the last instruction before the watch only now
        if self._pending and (self._pending[0].clock, self._pending[0].pc) != (access.clock, access.pc):
            self._instruction()
        self._pending.append(access)

    def _flush(self):
        """VICE keeps the last part of its log back until there is enough of it. So make it write more, until the beginning of
        that is in the file. Then everything before it is there as well."""
        if not self._roles:
            return
        self._learn_numbers()
        call, made = self.emulator.call, []
        try:
            for _ in range(50):
                for _ in range(20):
                    made.append(call("vice_checkpoint_add", start=0, end=0xFFFF, stop=False, load=True, store=True,
                                     exec=True)["checkpoint_num"])
                if any(line.startswith(f"TRACE: {made[0]} ") for line in self._read_log()):
                    break
            else:
                raise EmulatorError("VICE does not write the log of its monitor")
        finally:
            if not self.emulator._lost:
                for number in made:
                    call("vice_checkpoint_delete", checkpoint_num=number)
        if self._pending:
            self._instruction()

    def _instruction(self):
        """Find out what one instruction did, and what an interrupt just after it."""
        group, self._pending = self._pending, []
        one = group[0]
        while self._looks and self._looks[0].clock < one.clock:
            look = self._looks.popleft()
            for first, data in look.memory:
                self._contents.update(enumerate(data, first))
            if look.port:
                self._port = _Port(*look.port)
        # VICE looks at the last instruction before a stop only when the machine goes on. If something was changed by hand in
        # between, it takes that for what the instruction did.
        touched = any(look.port and look.clock == one.clock for look in self._looks)
        roles = {"read": [], "write": [], "stack": [], "vectors": [], "port": [], "stop": []}
        for access in group:
            roles[self._vices_numbers[access.number]].append(access)
        really = self._really(one, {access.used for access in group if access.kind == "store"},
                              {access.used for access in group if access.kind == "load"}, bool(roles["port"]), not touched)
        code = (really or one.data)[0]
        if code == 0x20 or touched and really is None and self._like_a_call(one, roles["stack"]):
            # a JSR fetches its third byte late, and only this fetch is in the log
            for kind in ("read", "vectors"):
                roles[kind] = [access for access in roles[kind] if access.used != one.pc + 2 & 0xFFFF]
        # Two more lists know better than the first two, because they have every use of their memory.
        stack, vectors = roles["stack"], roles["vectors"]
        interrupts = self._interrupts(code, len(stack)) if stack else 0
        counted = really is not None or len(stack) % 3 > 0      # or else it may have been a BRK
        uses = {}
        for kind, special, area, each, wanted in (("read", vectors, VECTORS, 2, self._watched["read"]),
                                                  ("write", stack, STACK, 3, self._followed)):
            first_one = len(special) - each * interrupts
            uses[kind] = [(access, False) for access in roles[kind] if not special or access.used not in area]
            uses[kind] += [(access, at >= first_one) for at, access in enumerate(special) if access.used in wanted]
        same = really == one.data and not touched
        if touched:                             # the registers in the log are those after the change
            really = None
        if really and not same:
            uses = {kind: [(access._replace(data=really), interrupted) for access, interrupted in entries]
                    for kind, entries in uses.items()}
        if really and not all(fits(kind, access, interrupts) for kind, entries in uses.items()
                              for access, interrupted in entries if not interrupted):
            really = None
        before = after = self._port
        if roles["port"]:
            after = copy.copy(before)
            for access in roles["port"]:
                after.write(access._replace(data=really or one.data), really is not None)
        where, certain = before.shows(one.pc)
        certain = certain and same and really is not None
        for access, interrupted in uses["read"]:
            if not interrupted:
                self._learn(access, before, really is not None)
            self._note("read", access, one.data[:1], where, after if interrupted else before,
                       counted if interrupted else certain, interrupted)
        for at, (access, interrupted) in enumerate(uses["write"]):
            again = any(later.used == access.used for later, _ in uses["write"][at + 1:])
            value = self._value(access, before, really is not None and not interrupted, interrupts, again)
            if access.used in self._watched["write"]:
                self._note("write", access, one.data[:1], where, before, counted if interrupted else certain, interrupted,
                           value)
        self._port = after

    @staticmethod
    def _interrupts(code, writes):
        """How many interrupts were taken just after an instruction, from the number of writes to the stack page: an
        instruction makes up to two of them, BRK makes three, and each interrupt three more."""
        return (writes - 3 if code == 0 and not writes % 3 else writes) // 3

    def _really(self, access, written_to, read_from, port_written, trusted=True):
        """The bytes of an instruction as they were when it ran, or None if that is not sure. VICE shows what is there
        afterwards. That is the same, unless it was written to just now, or there is other memory now. The only way to write
        to an instruction that does not show in the log is through a pointer, if nobody watches where that leads to. If
        something was changed by hand in between, what VICE shows is not `trusted` at all."""
        pc, shown, contents = access.pc, access.data, self._contents
        if trusted and (0x0200 <= pc and pc + len(shown) <= 0xA000 or 0xC000 <= pc and pc + len(shown) <= 0xD000) and not any(
                pc + at in written_to or contents.get(pc + at) is not None for at in range(len(shown))):
            result = shown                      # the usual case, quicker: plain RAM, where nothing is known or written
        else:
            result = self._bytes(access, written_to, port_written, trusted)
            if result is None:
                return None
        if result == shown and not any(address not in STACK for address in written_to) and self._unseen(access, read_from):
            return None
        return result

    def _bytes(self, access, written_to, port_written, trusted):
        """The same, byte after byte, from what is known about memory, or else from what VICE shows."""
        pc, shown, port, result = access.pc, access.data, self._port, bytearray()
        length = len(shown)
        while len(result) < length:
            at = len(result)
            address = pc + at & 0xFFFF
            memory, sure = port.shows(address)
            if not sure or memory == "chips" or address < 2:
                return None
            value = self._contents.get(address) if memory == "RAM" else self._rom[address - ROM]
            if value is None:
                if not trusted or at >= len(shown) or address in written_to:
                    return None
                if address in STACK and address not in self._followed and (address - access.sp - 1) % 256 < 9:
                    return None                 # what the stack holds was perhaps put there just now
                if port_written and switched(address) and (address in CHIPS or self._like_the_rom(pc, shown)):
                    return None
                value = shown[at]
            result.append(value)
            if not at and value != shown[0]:
                if value not in OPCODES:
                    return None
                length = OPCODES[value].length
        return bytes(result)

    @staticmethod
    def _like_a_call(access, stack):
        """Whether the writes to the stack are those of a JSR, perhaps with interrupts after it: two at the top."""
        level = access.sp + 3 * (len(stack) // 3)
        return len(stack) % 3 == 2 and [entry.used for entry in stack[:2]] == [STACK[0] + (level + more & 0xFF)
                                                                             for more in (2, 1)]

    def _like_the_rom(self, pc, shown):
        """Whether the bytes shown can be those of the ROM, which lies at their addresses."""
        return all(self._rom[pc + at - ROM] == value for at, value in enumerate(shown) if ROM <= pc + at < SIZE)

    def _unseen(self, access, read_from):
        """Whether an instruction can have written through a pointer over a byte of itself, where writes are not followed, and
        become what is shown. The pointer must then be what was read, and lead there, as far as it is known. Code in a ROM
        cannot have been overwritten: the write goes to the RAM below."""
        pc, shown = access.pc, access.data
        was = []                                # opcode, operand, and the address that was written to
        for code in POINTERS:
            if code != shown[0] and shown[0] in pointer_writes(code, code, access, pc):
                was.append((code, shown[1] if len(shown) > 1 else None, pc))
        if shown[0] in POINTERS:
            was += [(shown[0], operand, pc + 1 & 0xFFFF) for operand in range(256)
                    if len(shown) < 2 or shown[1] in pointer_writes(shown[0], operand, access, pc + 1 & 0xFFFF)]
        for code, operand, target in was:
            memory, sure = self._port.shows(target)
            if target in self._followed or sure and memory not in ("RAM", "chips"):
                continue
            if operand is None:
                return True
            index = POINTERS[code][1]
            low = operand + (access.x if index == "x" else 0) & 0xFF
            pointer = {low, low + 1 & 0xFF}
            if not read_from <= pointer | {target} or not pointer & self._watched["read"] <= read_from:
                continue
            more = access.y if index == "y" else 0
            known, high = (self._contents.get(address) for address in (low, low + 1 & 0xFF))
            if any(value + more & 0xFF == target & 0xFF and high in (None, target - value - more >> 8 & 0xFF)
                   for value in (range(256) if known is None else (known,))):
                return True
        return False

    def _learn(self, access, port, known):
        """A byte in RAM is known again when the program loads it into a register."""
        used = access.used
        if not known or access.data[0] not in LOADING or used < 2 or self._contents.get(used, 0) is not None:
            return
        mode, operand = OPCODES[access.data[0]].mode, access.data[1]
        pointer = operand + (access.x if mode == "izx" else 0) & 0xFF
        if port.shows(used) == ("RAM", True) and (mode not in ("izx", "izy") or used not in (pointer, pointer + 1 & 0xFF)):
            self._contents[used] = getattr(access, LOADING[access.data[0]])

    def _value(self, access, port, known, interrupts, again):
        """The value that was written, or None, and remember it. `again` is True if it has been overwritten since."""
        used, value = access.used, None
        memory, sure = port.shows(used, "write")
        in_ram = memory == "RAM" and used > 1
        if in_ram and sure and not again:
            value = self._kept(access)
        if value is None and known:
            value = written(access, interrupts)
            if value is None and used > 1:
                read, sure_too = port.shows(used)       # the processor can read a ROM there, and write to the RAM below
                old = None if read == "chips" or not sure_too else (
                    self._contents.get(used) if read == "RAM" else self._rom[used - ROM])
                value = changed(access, old)
        if used > 1 and (in_ram or not sure):
            self._contents[used] = value if sure else None
        return value

    def _note(self, kind, access, shown, where, port, certain, interrupted, value=None):
        frame = bisect.bisect_left(self._frame_ends, access.clock)
        memory, sure = port.shows(access.used, kind)
        key = (kind, None, b"", "RAM", memory) if interrupted else (kind, access.pc, shown, where, memory)
        group = self._groups.get(key)
        if group is None:
            group = self._groups[key] = _Group(frame)
        group.count += 1
        group.last = frame
        group.used[access.used] += 1
        group.forms[INTERRUPT if interrupted else access.text] += 1
        if kind == "write":
            group.values[value] += 1
        group.certain = group.certain and certain and sure

    def _kept(self, access):
        for first, data in self._memory_at.get(access.clock, {}).items():
            if first <= access.used < first + len(data):
                return data[access.used - first]
        return None

    def uses(self):
        """What was found, as a list of Use: first by the address of the instruction, then in the order in which it happened.
        Ask before the emulator is stopped. VICE looks at an instruction only when the machine goes on, so the very last one
        may be missing."""
        self._flush()
        result = [Use(kind, pc, next(iter(group.forms)), dict(group.forms), where, memory, group.count, group.first, group.last,
                      dict(sorted(group.used.items())), dict(group.values), group.certain)
                  for (kind, pc, _, where, memory), group in self._groups.items()]
        return sorted(result, key=lambda use: (-1 if use.address is None else use.address))

    # ------------------------------------------------------------------------------------------------ loading

    def _lines(self):
        return self.emulator.read(1)[0] & 7

    def _load_starts(self, loader, details, finish):
        """A loader was called. `finish` is called with its details when it comes back."""
        emulator = self.emulator
        level = emulator.registers().sp
        low, high = (emulator.read(STACK[0] + (level + at & 0xFF), bank="ram")[0] for at in (1, 2))
        back = (low | high << 8) + 1 & 0xFFFF
        caller = back - 3 if back >= 3 and emulator.read(back - 3) == b"\x20" else None
        self.loads.append(Load(loader, self.frame, None, caller, memory_at(back, self._lines()), details))
        return _Waiting(len(self.loads) - 1, back, level + 2 & 0xFF, finish)

    def _wait_for_return(self, waiting):
        number = self.emulator.breakpoint(waiting.back)

        def back():
            if self.emulator.registers().sp == waiting.level:
                self._load_ends(waiting, number)

        self._at[number] = back

    def _load_ends(self, waiting, *numbers):
        load = self.loads[waiting.index]
        waiting.finish(load.details)
        self.loads[waiting.index] = load._replace(end=self.frame)
        for number in numbers:
            del self._at[number]
            self.emulator.remove_breakpoint(number)

    def _kernal_load(self):
        emulator, registers = self.emulator, self.emulator.registers()
        if memory_at(LOAD, self._lines()) != "KERNAL":
            return
        zero_page = emulator.read(0x00, 0x100, "ram")
        name = emulator.read(int.from_bytes(zero_page[0xBB:0xBD], "little"), zero_page[0xB7] or 1)[:zero_page[0xB7]]
        device, secondary = zero_page[0xBA], zero_page[0xB9]
        details = {"name": petscii(name), "device": device, "secondary": secondary, "start": None, "after": None,
                   "error": None}
        if registers.a:
            details["only compared"] = "yes"
        watching = []

        def start_known():
            """The KERNAL puts the address where the next byte goes into $ae and $af, and begins with the one in the file."""
            details["start"] = _Address(int.from_bytes(emulator.read(0xAE, 2), "little"))
            number = watching.pop()
            del self._at[number]
            emulator.remove_breakpoint(number)

        def finish(details):
            registers = emulator.registers()
            while watching:
                number = watching.pop()
                del self._at[number]
                emulator.remove_breakpoint(number)
            if registers.c:
                details["error"] = registers.a
            else:
                details["after"] = _Address(registers.y << 8 | registers.x)

        if not secondary:
            details["start"] = _Address(registers.y << 8 | registers.x)
        elif device >= 4:
            watching.append(emulator.breakpoint(0xAF, on="write"))
            self._at[watching[0]] = start_known
        self._wait_for_return(self._load_starts("KERNAL", details, finish))

    def _loader_starts(self, loader):
        if loader.code and self.emulator.read(loader.start, len(loader.code)) != loader.code:
            return                              # something else is there now
        waiting = self._load_starts(loader.name, self._look(loader.at_start),
                                    lambda details: details.update(self._look(loader.at_end)))
        if not loader.ends:
            return self._wait_for_return(waiting)
        numbers = []

        def over():
            self._load_ends(waiting, *numbers)

        for address in loader.ends:
            numbers.append(self.emulator.breakpoint(address))
            self._at[numbers[-1]] = over

    def _look(self, things):
        registers = self.emulator.registers()
        return {name: look(self.emulator, registers) for name, look in things}


class _Waiting(typing.NamedTuple):
    index: int                  # in Watch.loads
    back: int
    level: int
    finish: typing.Callable


class _Address(int):
    def __str__(self):
        return f"${self:04x}"


def shortened(items, most=8):
    items = list(items)
    return items if len(items) <= most else items[:most] + [f"... ({len(items) - most} more)"]


def switched(address, kind="read"):
    """Whether it depends on the memory switch what a program finds at an address."""
    return address in CHIPS or kind == "read" and (0xA000 <= address < 0xC000 or address >= 0xE000)


def memory_at(address, port, kind="read"):
    """The memory that a program finds at an address: RAM, chips, or ROM with its name. `port` is the memory switch, the lowest
    three bits of $01 as a program reads them. Writes go to the RAM under a ROM."""
    if address in CHIPS and port & 3:
        return "chips" if port & 4 else "ROM" if kind == "read" else "RAM"
    if kind == "read" and address >= 0xE000 and port & 2:
        return "KERNAL"
    if kind == "read" and 0xA000 <= address < 0xC000 and port & 3 == 3:
        return "BASIC"
    return "RAM"


def written(access, interrupts):
    """The value that an instruction wrote, if the registers show it, or else None."""
    opcode = OPCODES.get(access.data[0])
    name = opcode and opcode.mnemonic
    if name in ("sta", "stx", "sty", "pha"):
        return {"sta": access.a, "stx": access.x, "sty": access.y, "pha": access.a}[name]
    if name == "php" and not interrupts:        # an interrupt changes the flag I
        return access.status | 0x30
    if name == "jsr":                           # first the high byte, then the low one, at the lower address
        back = access.pc + 2 & 0xFFFF
        low = access.used == STACK[0] + (access.sp + 3 * interrupts + 1 & 0xFF)
        return back & 0xFF if low else back >> 8
    return None


def pointer_writes(code, old, access, target):
    """The values that an instruction which writes through a pointer, as in POINTERS, can have written to `target` over a byte
    that held `old`. The flag C before it is not known. SHA writes A and X and the high byte of the pointer plus 1."""
    name, a, x = POINTERS[code][0], access.a, access.x
    if name in ("sta", "sax", "sha"):
        return {a} if name == "sta" else {a & x} if name == "sax" else {a & x & ((target - access.y & 0xFFFF) >> 8) + 1 & 0xFF}
    if name in ("slo", "rla"):
        return {old << 1 & 0xFF | carry for carry in ((0,) if name == "slo" else (0, 1))}
    if name in ("sre", "rra"):
        return {old >> 1 | carry << 7 for carry in ((0,) if name == "sre" else (0, 1))}
    return {old - 1 & 0xFF if name == "dcp" else old + 1 & 0xFF}


def changed(access, old):
    """The value that an instruction wrote which reads a byte, changes it and writes it back, from the value before and the
    flags after it. None if they do not tell."""
    opcode = OPCODES.get(access.data[0])
    if opcode is None or old is None:
        return None
    negative, zero = access.status >> 7, access.status >> 1 & 1
    if opcode.mnemonic == "rol":                # the lowest bit was the flag C before it, which is gone
        return 0 if zero else 1 if not old & 0x7F else None
    return {"inc": old + 1 & 0xFF, "dec": old - 1 & 0xFF, "asl": old << 1 & 0xFF, "lsr": old >> 1,
            "ror": old >> 1 | negative << 7}.get(opcode.mnemonic)


def fits(kind, access, interrupts):
    """Whether an instruction as it is in memory after it ran can have used this address. If not, it has changed itself, or the
    program has switched other memory to its place. Where that cannot be seen, such as with a pointer, the answer is yes. For
    an unofficial opcode it is no: what those use is not in the table."""
    opcode = OPCODES.get(access.data[0])
    if opcode is None:
        return False
    operand, name, used = int.from_bytes(access.data[1:], "little"), opcode.mnemonic, access.used
    level = access.sp + 3 * interrupts          # as it was before the interrupt
    if name in ("pha", "php", "jsr", "pla", "plp", "rts", "rti", "brk"):
        counts = {"pha": (1, 1), "php": (1, 1), "jsr": (1, 2), "brk": (1, 3), "pla": (0, 0), "plp": (0, 0), "rts": (-1, 0),
                  "rti": (-2, 0)}[name]
        on_stack = used in {STACK[0] + (level + at & 0xFF) for at in range(counts[0], counts[1] + 1)}
        pulls = name in ("pla", "plp", "rts", "rti")
        return on_stack and (kind == "read") == pulls or name == "brk" and kind == "read" and used in VECTORS
    if opcode.mode == "ind":
        return kind == "read" and used in (operand, operand & 0xFF00 | operand + 1 & 0xFF)
    if opcode.use not in ("read", "write", "modify") or opcode.mode in ("imp", "acc", "imm", "rel"):
        return False
    if opcode.mode in ("izx", "izy"):
        pointer = operand + (access.x if opcode.mode == "izx" else 0) & 0xFF
        return opcode.use == kind or kind == "read" and used in (pointer, pointer + 1 & 0xFF)
    if opcode.use not in (kind, "modify"):
        return False
    index = {"x": access.x, "y": access.y}.get(opcode.mode[-1], 0)
    return used == (operand + index & (0xFF if opcode.mode.startswith("zp") else 0xFFFF))


# ---------------------------------------------------------------------------------------------------- the game's own loaders

@dataclasses.dataclass(frozen=True)
class Loader:
    """A loader of the game. `ends` is empty if it comes back like a routine that was called with JSR. `at_start` and `at_end`
    are pairs: a name, and a function that gets the emulator and its registers, and returns what to show."""
    name: str
    start: int
    ends: tuple = ()
    code: bytes = b""
    at_start: tuple = ()
    at_end: tuple = ()


def read_loaders(path):
    """Read a file that describes the loaders of a game. examples/loaders.ini explains what is in it."""
    parser = configparser.ConfigParser(interpolation=None, delimiters=("=",))
    try:
        with open(path, encoding="utf-8") as file:
            parser.read_file(file)
    except (configparser.Error, UnicodeDecodeError) as error:
        raise EmulatorError(f"{path}: {error}") from None
    result = []
    for section in parser.sections():
        entries = dict(parser[section])
        try:
            unknown = set(entries) - {"start", "end", "code", "at start", "at end"}
            if unknown:
                raise ValueError(f"unknown entry: {', '.join(sorted(unknown))}")
            if "start" not in entries:
                raise ValueError("the entry \"start\" is missing")
            end = entries.get("end", "return")
            result.append(Loader(section, hexadecimal(entries["start"]),
                                 () if end == "return" else tuple(map(hexadecimal, end.split())),
                                 bytes.fromhex(entries.get("code", "")),
                                 *(tuple(_thing(text) for text in entries.get(name, "").split(",") if text.strip())
                                   for name in ("at start", "at end"))))
        except (ValueError, argparse.ArgumentTypeError) as error:
            raise EmulatorError(f"{path}: [{section}]: {error}") from None
    if not result:
        raise EmulatorError(f"{path}: there is no loader in it")
    return result


def _thing(text):
    """"track: x" -> ("track", a function that shows the register X)"""
    name, _, what = (part.strip() for part in text.partition(":"))
    words = what.split()
    if name and words in (["a"], ["x"], ["y"], ["sp"], ["n"], ["v"], ["z"], ["c"]):
        return name, lambda emulator, registers: getattr(registers, what)
    if name and words == ["xy"]:
        return name, lambda emulator, registers: _Address(registers.y << 8 | registers.x)
    if name and len(words) == 2 and words[0] in ("byte", "word"):
        address, size = hexadecimal(words[1]), 1 if words[0] == "byte" else 2
        kind = int if words[0] == "byte" else _Address
        return name, lambda emulator, registers: kind(int.from_bytes(emulator.read(address, size), "little"))
    if name and len(words) == 3 and words[0] == "text" and words[2].isdecimal() and int(words[2]):
        address, size = hexadecimal(words[1]), int(words[2])
        return name, lambda emulator, registers: f'"{petscii(emulator.read(address, size))}"'
    raise ValueError(f"cannot understand \"{text.strip()}\"")


# ---------------------------------------------------------------------------------------------------- bytes that change

def matching(memories, test):
    """The addresses whose values pass a test. `memories` holds the memory at several times, such as emulator.memory() after
    each frame, and test(values) gets the values that an address had, in this order: lambda values: values[-1] < values[0]"""
    return [address for address, values in enumerate(zip(*memories, strict=True)) if test(values)]


def steady(by=1, every=1):
    """A test for matching(): the value changes by the same amount, with 256 counting as 0, once in every so many samples, and
    not in between. It must have changed at least twice."""
    by %= 256
    if not by or every < 1:
        raise EmulatorError("a steady change is by a number other than 0, in every 1 or more samples")

    def test(values):
        changes = [at for at in range(len(values) - 1) if values[at] != values[at + 1]]
        return (len(changes) > 1 and changes[0] < every and len(values) - 2 - changes[-1] < every
                and all(later - earlier == every for earlier, later in zip(changes, changes[1:]))
                and all((values[at + 1] - values[at]) % 256 == by for at in changes))
    return test


class SteadyChanges:
    """matching(memories, steady(by, every)) for memory that comes one sample at a time: add() each sample, then found().
    It keeps a few numbers for each address, not every sample, so that an hour of frames needs no more memory than one."""

    PART = 256                              # bytes compared at once, to pass over what did not change

    def __init__(self, by=1, every=1):
        steady(by, every)                   # the same mistakes are refused
        self.by, self.every, self.samples = by % 256, every, 0
        self.first = self.last = None

    def add(self, memory):
        memory = bytes(memory)
        if self.first is None:
            self.first = self.last = memory
            size = len(memory)
            self._out, self._changes, self._first, self._latest = bytearray(size), [0] * size, [0] * size, [0] * size
            self.samples = 1
            return
        if len(memory) != len(self.first):
            raise EmulatorError("the samples of memory are not all of one size")
        at, last = self.samples - 1, self.last  # at: the number of the sample before this one
        for part in range(0, len(memory), self.PART):
            if memory[part:part + self.PART] == last[part:part + self.PART]:
                continue
            for address in range(part, min(part + self.PART, len(memory))):
                if memory[address] == last[address] or self._out[address]:
                    continue
                count = self._changes[address]
                if (memory[address] - last[address]) % 256 != self.by or \
                        (at - self._latest[address] != self.every if count else at >= self.every):
                    self._out[address] = 1
                    continue
                if not count:
                    self._first[address] = at
                self._changes[address], self._latest[address] = count + 1, at
        self.last = memory
        self.samples += 1

    def found(self):
        """The addresses that changed steadily in every sample so far."""
        return [address for address in range(len(self.first or b""))
                if not self._out[address] and self._changes[address] > 1
                and self.samples - 2 - self._latest[address] < self.every]


# ---------------------------------------------------------------------------------------------------- command line

def _replay(arguments):
    """The replay that the command line asks for, at the frame where the watch begins."""
    config, disks = Config.load(arguments.config), {}
    if arguments.script:
        script = Script.load(arguments.script)
        for text in arguments.disk:
            name, equals, path = text.partition("=")
            if not equals or name in disks:
                raise EmulatorError(f"--disk {text}: with a script, give each of its disks once, as NAME=FILE")
            disks[name] = path
    else:
        script = Script(config.model, arguments.snapshot)
        if len(arguments.disk) > 1:
            raise EmulatorError("more than one disk needs a script")
        for path in arguments.disk:
            script.disk("disk", path)
            script.insert(0, "disk")
            disks["disk"] = path
        script.end(arguments.frames)
    if arguments.start >= script.last:
        raise EmulatorError(f"there is nothing to watch from frame {arguments.start}: the end is at frame {script.last}")
    replay = Replay(config, script, disks, arguments.snapshot, arguments.other_files)
    try:
        if arguments.start:
            replay.play_to(arguments.start)
    except BaseException:
        replay.stop()
        raise
    return replay


def _begins(arguments):
    return f"; frame 0 of the watch is frame {arguments.start}" if arguments.start else ""


def command_uses(arguments):
    with _replay(arguments) as replay:
        watch = Watch(replay.emulator)
        for first, last in arguments.addresses:
            watch.add(first, last, arguments.on, arguments.exact)
        replay.play(run=watch.run)
        uses = watch.uses()
    for use in uses:
        print(use)
    print(f"{count_of(len(uses), 'instruction')} in {count_of(watch.frame, 'frame')}{_begins(arguments)}")
    if uses:
        print("\"times\" counts the bytes read or written: one JSR writes 2. (?) marks what may be wrong, ? a value that is "
              "not known.")


def command_loads(arguments):
    loaders = read_loaders(arguments.loaders) if arguments.loaders else []
    with _replay(arguments) as replay:
        watch = Watch(replay.emulator)
        watch.add_loads(loaders)
        replay.play(run=watch.run)
    for load in watch.loads:
        print(load)
    print(f"{count_of(len(watch.loads), 'load')} in {count_of(watch.frame, 'frame')}{_begins(arguments)}")


def command_changes(arguments):
    changes = SteadyChanges(arguments.by, arguments.every)
    with _replay(arguments) as replay:
        replay.play(every=1, look=lambda replay: changes.add(replay.emulator.memory()))
    found = changes.found()
    for address in found:
        print(f"${address:04x}  from ${changes.first[address]:02x} to ${changes.last[address]:02x}")
    print(f"{count_of(len(found), 'byte')} changed by {arguments.by} in every {count_of(arguments.every, 'frame')}, "
          f"in {count_of(changes.samples - 1, 'frame')}")


def make_parser():
    parser = argparse.ArgumentParser(
        prog="python3 -m c64re.watch",
        description="Run a game, or a script of c64re.inputs, and tell which instructions use an address, what is loaded, or "
                    "which bytes change steadily. Addresses are hexadecimal, other numbers decimal.")
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def command(name, function, text):
        result = commands.add_parser(name, help=text, description=text)
        result.set_defaults(function=function)
        result.add_argument("config", metavar="CONFIG", help="the config file of the emulator; see examples/emulator.ini")
        length = result.add_mutually_exclusive_group(required=True)
        length.add_argument("--script", metavar="FILE", help="play this input script; see examples/inputs.txt")
        length.add_argument("--frames", type=int, help="run so many frames, without a script")
        result.add_argument("--disk", action="append", default=[], metavar="FILE",
                            help="a disk image for drive 8; with a script NAME=FILE, for each of its disks")
        result.add_argument("--snapshot", metavar="FILE", help="start from a snapshot, not from power-on")
        result.add_argument("--other-files", action="store_true",
                            help="also accept disks and a snapshot that the script was not made with")
        result.add_argument("--from", type=int, default=0, dest="start", metavar="FRAME",
                            help="begin to watch at this frame; what is before it runs faster")
        return result

    uses = command("uses", command_uses, "List the instructions that read or write an address, and how many times they read "
                                         "or wrote a byte there: one JSR writes 2.")
    uses.add_argument("addresses", nargs="+", type=address_range, metavar="ADDRESS", help="an address or a range FIRST-LAST")
    uses.add_argument("--on", choices=("read", "write"), default="read write", help="only one of the two")
    uses.add_argument("--exact", action="store_true",
                      help="stop at each write, to see also the few values that are not known otherwise; slow")
    loads = command("loads", command_loads, "List every file that is loaded.")
    loads.add_argument("--loaders", metavar="FILE", help="the game's own loaders; see examples/loaders.ini")
    changes = command("changes", command_changes, "Find bytes in RAM that change steadily, such as counters of frames.")
    changes.add_argument("--by", type=int, default=1, help="how much each time; may be negative (default: %(default)s)")
    changes.add_argument("--every", type=int, default=1, metavar="FRAMES", help="how often (default: %(default)s)")
    return parser


def main(argv=None):
    return run_command(make_parser(), argv)


if __name__ == "__main__":
    sys.exit(main())
