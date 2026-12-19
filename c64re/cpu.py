r"""Run one routine of a C64 program without an emulator, and look at memory afterwards.

    from c64re.cpu import Cpu
    cpu = Cpu()
    cpu.load(0xC000, b"\xa2\x05\xa9\x2a\x9d\x00\x04\xca\x10\xfa\x60")
    cpu.call(0xC000, a=0, x=0, y=0)             # returns the number of cycles; raises CpuError if it cannot go on
    cpu.memory[0x0400:0x0406]

Run "python3 -m c64re.cpu --help" for the command line.

This is a 6502 with 64 KB of plain memory and nothing else. It does not know the C64's chips (VIC, SID, CIA), its ROMs,
interrupts, or the memory switch at $01: a write to $d020 is a write to memory, and a call to $ffd2 finds whatever was
loaded there. Stand in for what a routine needs with hooks:

    cpu.on_read = function(address)             # returns a value from 0 to 255, or None for what is in memory
    cpu.on_write = function(address, value)     # returns True to keep the value out of memory
    cpu.traps[0xffd2] = function(cpu)           # called before the instruction there; returns True if that must not run,
                                                # after it has set cpu.pc itself, for example with cpu.rts()

The read and write hooks see every use of memory by an instruction, pointers and the stack included. They do not see the
processor fetch the instructions themselves, except the value after a "#", nor the extra reads and writes that a real 6502
makes in spare cycles.
"""
import argparse
import sys

from c64re.g64 import G64Error, count_of, hex_dump, run_command, save_new
from c64re.memory import (SIZE, Memory, add_files, address_range, hexadecimal, load_files, positive, range_text,
                          ranges)
from c64re.opcodes import OPCODES

RETURN = 0xFFFF                 # where call() makes a routine return to
LIMIT = 5_000_000
STACK, BREAK_VECTOR = 0x0100, 0xFFFE


class CpuError(G64Error):
    """The simulator cannot go on; the message says where and why. Registers and memory stay as they are then."""


class Cpu:
    """A 6502. Registers a, x, y, sp, pc; flags n, v, d, i, z, c, each 0 or 1; `cycles` counts up from 0.

    `memory` is a bytearray of 65536 bytes: the one you give, not a copy, or that of a c64re.memory.Memory. With
    `follow_brk` the processor goes on at a BRK through the vector at $fffe, as a real one does. Without it a BRK is an
    error, because it most often means that the code has run into empty memory."""

    def __init__(self, memory=None, follow_brk=False):
        if memory is None:
            memory = bytearray(SIZE)
        elif isinstance(memory, Memory):
            memory = memory.data
        if not isinstance(memory, bytearray) or len(memory) != SIZE:
            raise CpuError(f"the memory must be a bytearray of {SIZE} bytes")
        self.memory, self.follow_brk = memory, follow_brk
        self.a = self.x = self.y = self.pc = 0
        self.sp = 0xFD
        self.n = self.v = self.d = self.z = self.c = 0
        self.i = 1
        self.cycles = self.instructions = 0
        self.on_read = self.on_write = None
        self.traps = {}

    def load(self, address, data):
        if not 0 <= address <= SIZE - len(data):
            raise CpuError(f"{count_of(len(data), 'byte')} do not fit at {address:#06x}")
        self.memory[address:address + len(data)] = data

    # ------------------------------------------------------------------------------------------------ running

    def call(self, address, a=None, x=None, y=None, limit=LIMIT):
        """Call a routine and return when it returns. Registers that are not given stay as they are. Returns the cycles
        it took, with those of its last RTS but not those of a JSR to it. `limit` is a number of instructions."""
        for name, value in (("a", a), ("x", x), ("y", y)):
            if value is not None:
                if not 0 <= value <= 0xFF:
                    raise CpuError(f"register {name} cannot hold {value}")
                setattr(self, name, value)
        before, level, start = self.pc, self.sp, self.cycles
        self.push(RETURN - 1 >> 8)
        self.push(RETURN - 1 & 0xFF)
        self.run(address, RETURN, limit)
        if self.sp != level:
            raise CpuError(f"the routine at ${address:04x} came back with the stack pointer at ${self.sp:02x} "
                           f"instead of ${level:02x}")
        self.pc = before
        return self.cycles - start

    def run(self, address, until, limit=LIMIT):
        """Run from an address until the processor gets to `until`, before the instruction there."""
        if not 0 <= address < SIZE:
            raise CpuError(f"not an address: {address}")
        self.pc = address
        for _ in range(limit):
            if self.pc == until:
                return
            trap = self.traps.get(self.pc)
            if trap is None or not trap(self):
                self.step()
        if self.pc != until:
            raise CpuError(f"still running after {count_of(limit, 'instruction')}, now at ${self.pc:04x}")

    def step(self):
        """Run one instruction."""
        address, memory = self.pc, self.memory
        step = _STEPS[memory[address]]
        if step is None:
            raise CpuError(f"${memory[address]:02x} at ${address:04x} is an unofficial opcode, which is not simulated")
        length, cycles, mode, work = step
        if work is Cpu._brk and not self.follow_brk:
            raise CpuError(f"BRK at ${address:04x}: the code may have run into memory where nothing was loaded")
        low = memory[address + 1 & 0xFFFF]
        self.pc = address + length & 0xFFFF
        self.cycles += cycles
        self.instructions += 1
        if length == 3:
            low |= memory[address + 2 & 0xFFFF] << 8
        work(self, mode(self, low) if mode else address + 1 & 0xFFFF)

    # ------------------------------------------------------------------------------------------------ memory

    def read(self, address):
        if self.on_read:
            value = self.on_read(address)
            if value is not None:
                if not 0 <= value <= 0xFF:
                    raise CpuError(f"on_read returned {value} for ${address:04x}, which is not a byte")
                return value
        return self.memory[address]

    def write(self, address, value):
        if not (self.on_write and self.on_write(address, value)):
            self.memory[address] = value

    def push(self, value):
        self.write(STACK + self.sp, value)
        self.sp = self.sp - 1 & 0xFF

    def pull(self):
        self.sp = self.sp + 1 & 0xFF
        return self.read(STACK + self.sp)

    def rts(self):
        """Return from the routine, as the instruction RTS does."""
        low = self.pull()
        self.pc = (low | self.pull() << 8) + 1 & 0xFFFF

    # ------------------------------------------------------------------------------------------------ flags

    @property
    def status(self):
        """The flags in one byte, as PHP stores them: with bits 4 and 5 set."""
        return self.n << 7 | self.v << 6 | 0x30 | self.d << 3 | self.i << 2 | self.z << 1 | self.c

    @status.setter
    def status(self, value):
        self.n, self.v, self.d = value >> 7, value >> 6 & 1, value >> 3 & 1
        self.i, self.z, self.c = value >> 2 & 1, value >> 1 & 1, value & 1

    def _result(self, value):
        """Set N and Z from a result, and return it as a byte."""
        value &= 0xFF
        self.n, self.z = value >> 7, int(not value)
        return value

    # ------------------------------------------------------------------------------------------------ addresses

    def _zp(self, operand):
        return operand

    def _zpx(self, operand):
        return operand + self.x & 0xFF

    def _zpy(self, operand):
        return operand + self.y & 0xFF

    def _pointer(self, operand):
        return self.read(operand) | self.read(operand + 1 & 0xFF) << 8

    def _izx(self, operand):
        return self._pointer(operand + self.x & 0xFF)

    def _izy(self, operand):
        return self._pointer(operand) + self.y & 0xFFFF

    def _izy_page(self, operand):
        return self._crossing(self._pointer(operand), self.y)

    def _abs(self, operand):
        return operand

    def _abx(self, operand):
        return operand + self.x & 0xFFFF

    def _aby(self, operand):
        return operand + self.y & 0xFFFF

    def _abx_page(self, operand):
        return self._crossing(operand, self.x)

    def _aby_page(self, operand):
        return self._crossing(operand, self.y)

    def _crossing(self, base, index):
        if (base & 0xFF) + index > 0xFF:
            self.cycles += 1
        return base + index & 0xFFFF

    def _ind(self, operand):                    # the NMOS 6502 does not carry into the high byte of the pointer's address
        return self.read(operand) | self.read(operand & 0xFF00 | operand + 1 & 0xFF) << 8

    def _rel(self, operand):
        return self.pc + (operand ^ 0x80) - 0x80 & 0xFFFF

    # ------------------------------------------------------------------------------------------------ instructions

    def _lda(self, address):
        self.a = self._result(self.read(address))

    def _ldx(self, address):
        self.x = self._result(self.read(address))

    def _ldy(self, address):
        self.y = self._result(self.read(address))

    def _sta(self, address):
        self.write(address, self.a)

    def _stx(self, address):
        self.write(address, self.x)

    def _sty(self, address):
        self.write(address, self.y)

    def _and(self, address):
        self.a = self._result(self.a & self.read(address))

    def _ora(self, address):
        self.a = self._result(self.a | self.read(address))

    def _eor(self, address):
        self.a = self._result(self.a ^ self.read(address))

    def _bit(self, address):
        value = self.read(address)
        self.n, self.v, self.z = value >> 7, value >> 6 & 1, int(not self.a & value)

    def _compare(self, register, address):
        value = self.read(address)
        self.c = int(register >= value)
        self._result(register - value)

    def _cmp(self, address):
        self._compare(self.a, address)

    def _cpx(self, address):
        self._compare(self.x, address)

    def _cpy(self, address):
        self._compare(self.y, address)

    def _adc(self, address):
        a, value = self.a, self.read(address)
        total = a + value + self.c
        self._result(total)                     # in decimal mode Z stays as this sets it
        if self.d:
            low = (a & 0x0F) + (value & 0x0F) + self.c
            high = (a >> 4) + (value >> 4) + (low > 9)
            self.n = high >> 3 & 1              # N and V come from the sum before its high digit is corrected
            self.v = (~(a ^ value) & (a ^ high << 4)) >> 7 & 1
            self.c = int(high > 9)
            self.a = (high + 6 * self.c & 0x0F) << 4 | low + 6 * (low > 9) & 0x0F
        else:
            self.v = (~(a ^ value) & (a ^ total)) >> 7 & 1
            self.c = total >> 8
            self.a = total & 0xFF

    def _sbc(self, address):
        a, value, borrow = self.a, self.read(address), 1 - self.c
        total = a - value - borrow              # in decimal mode all flags stay as this sets them
        self._result(total)
        self.v = ((a ^ value) & (a ^ total)) >> 7 & 1
        self.c = int(total >= 0)
        if self.d:
            low = (a & 0x0F) - (value & 0x0F) - borrow
            high = (a >> 4) - (value >> 4) - (low < 0)
            self.a = (high - 6 * (high < 0) & 0x0F) << 4 | low - 6 * (low < 0) & 0x0F
        else:
            self.a = total & 0xFF

    def _inc(self, address):
        self.write(address, self._result(self.read(address) + 1))

    def _dec(self, address):
        self.write(address, self._result(self.read(address) - 1))

    def _shift_left(self, value, carry):
        self.c = value >> 7
        return self._result(value << 1 | carry)

    def _shift_right(self, value, carry):
        self.c = value & 1
        return self._result(value >> 1 | carry << 7)

    def _asl(self, address):
        self.write(address, self._shift_left(self.read(address), 0))

    def _lsr(self, address):
        self.write(address, self._shift_right(self.read(address), 0))

    def _rol(self, address):
        self.write(address, self._shift_left(self.read(address), self.c))

    def _ror(self, address):
        self.write(address, self._shift_right(self.read(address), self.c))

    def _asl_a(self, _):
        self.a = self._shift_left(self.a, 0)

    def _lsr_a(self, _):
        self.a = self._shift_right(self.a, 0)

    def _rol_a(self, _):
        self.a = self._shift_left(self.a, self.c)

    def _ror_a(self, _):
        self.a = self._shift_right(self.a, self.c)

    def _inx(self, _):
        self.x = self._result(self.x + 1)

    def _iny(self, _):
        self.y = self._result(self.y + 1)

    def _dex(self, _):
        self.x = self._result(self.x - 1)

    def _dey(self, _):
        self.y = self._result(self.y - 1)

    def _tax(self, _):
        self.x = self._result(self.a)

    def _tay(self, _):
        self.y = self._result(self.a)

    def _txa(self, _):
        self.a = self._result(self.x)

    def _tya(self, _):
        self.a = self._result(self.y)

    def _tsx(self, _):
        self.x = self._result(self.sp)

    def _txs(self, _):
        self.sp = self.x                        # sets no flags

    def _pha(self, _):
        self.push(self.a)

    def _php(self, _):
        self.push(self.status)

    def _pla(self, _):
        self.a = self._result(self.pull())

    def _plp(self, _):
        self.status = self.pull()

    def _clc(self, _):
        self.c = 0

    def _sec(self, _):
        self.c = 1

    def _cli(self, _):
        self.i = 0

    def _sei(self, _):
        self.i = 1

    def _cld(self, _):
        self.d = 0

    def _sed(self, _):
        self.d = 1

    def _clv(self, _):
        self.v = 0

    def _nop(self, _):
        pass

    def _branch(self, address, condition):
        if condition:
            self.cycles += 1 + (address >> 8 != self.pc >> 8)
            self.pc = address

    def _bpl(self, address):
        self._branch(address, not self.n)

    def _bmi(self, address):
        self._branch(address, self.n)

    def _bvc(self, address):
        self._branch(address, not self.v)

    def _bvs(self, address):
        self._branch(address, self.v)

    def _bcc(self, address):
        self._branch(address, not self.c)

    def _bcs(self, address):
        self._branch(address, self.c)

    def _bne(self, address):
        self._branch(address, not self.z)

    def _beq(self, address):
        self._branch(address, self.z)

    def _jmp(self, address):
        self.pc = address

    def _jsr(self, address):
        back = self.pc - 1 & 0xFFFF             # the last byte of this instruction; RTS adds the one
        self.push(back >> 8)
        self.push(back & 0xFF)
        # The processor gets the high byte of the target only now. It matters when the code is in the stack page, and the
        # return address has just replaced that byte.
        self.pc = address & 0xFF | self.memory[back] << 8

    def _rts(self, _):
        self.rts()

    def _rti(self, _):
        self.status = self.pull()
        low = self.pull()
        self.pc = low | self.pull() << 8

    def _brk(self, _):
        back = self.pc + 1 & 0xFFFF             # one byte after the BRK is skipped
        self.push(back >> 8)
        self.push(back & 0xFF)
        self.push(self.status)
        self.i = 1
        self.pc = self.read(BREAK_VECTOR) | self.read(BREAK_VECTOR + 1) << 8


def _steps():
    """For each opcode (length, cycles, the method that finds the address or None, the method that does the work)."""
    steps = [None] * 256
    for code, opcode in OPCODES.items():
        mode = None
        if opcode.mode not in ("imp", "acc", "imm"):
            mode = getattr(Cpu, f"_{opcode.mode}{'_page' if opcode.page_cycle else ''}")
        work = getattr(Cpu, f"_{opcode.mnemonic}{'_a' if opcode.mode == 'acc' else ''}")
        steps[code] = opcode.length, opcode.cycles, mode, work
    return steps


_STEPS = _steps()


# ---------------------------------------------------------------------------------------------------- command line

def byte(text):
    return hexadecimal(text, 2)


def poke(text):
    address, separator, data = text.partition("=")
    try:
        if separator and data:
            return hexadecimal(address), bytes.fromhex(data)
    except ValueError:
        pass
    raise argparse.ArgumentTypeError(f"not ADDRESS=BYTES, such as 00fb=0020: {text}")


def command_run(arguments):
    memory = load_files(arguments.files)
    for address, data in arguments.poke:
        memory.load(address, data, "--poke")
    if arguments.out and not arguments.save:
        raise CpuError("--out needs --save, which says what to write")
    if arguments.save and not arguments.out:
        raise CpuError("--save needs --out, the new file")
    cpu, before = Cpu(memory, arguments.follow_brk), bytes(memory.data)
    error = None
    try:
        if arguments.until is None:
            cpu.call(arguments.call, arguments.a, arguments.x, arguments.y, arguments.limit)
        else:
            cpu.a, cpu.x, cpu.y = arguments.a, arguments.x, arguments.y
            cpu.run(arguments.call, arguments.until, arguments.limit)
    except CpuError as problem:                 # what it did until then may show why
        error = problem
    print(f"{'stopped' if error else 'done'}: {count_of(cpu.instructions, 'instruction')}, "
          f"{count_of(cpu.cycles, 'cycle')}")
    print(f"a={cpu.a:02x} x={cpu.x:02x} y={cpu.y:02x} sp={cpu.sp:02x} "
          f"n={cpu.n} v={cpu.v} d={cpu.d} i={cpu.i} z={cpu.z} c={cpu.c}")
    changed = ranges(address for address in range(SIZE) if before[address] != cpu.memory[address])
    print("changed:", ", ".join(range_text(*pair) for pair in changed) or "nothing")
    for first, last in arguments.show:
        print(hex_dump(cpu.memory[first:last + 1], first, 4))
    if error:
        raise error
    if arguments.save:
        first, last = arguments.save
        save_new(arguments.out, bytes(cpu.memory[first:last + 1]))
        print(f"{arguments.out}: {range_text(first, last)}")


def make_parser():
    parser = argparse.ArgumentParser(
        prog="python3 -m c64re.cpu",
        description="Load files, call one routine, and show what it did. All numbers are hexadecimal, except the limit.")
    parser.set_defaults(function=command_run)
    add_files(parser)
    parser.add_argument("--call", type=hexadecimal, required=True, metavar="ADDRESS", help="the routine")
    for name in "axy":
        parser.add_argument(f"--{name}", type=byte, default=0, metavar="BYTE", help=f"register {name} at the start")
    parser.add_argument("--poke", type=poke, action="append", default=[], metavar="ADDRESS=BYTES",
                        help="change memory first, for example 00fb=0020; can be given more than once")
    parser.add_argument("--until", type=hexadecimal, metavar="ADDRESS",
                        help="run until it gets to this address, instead of until it returns")
    parser.add_argument("--limit", type=positive, default=LIMIT, help="the most instructions to run (default: %(default)s)")
    parser.add_argument("--follow-brk", action="store_true", help="at a BRK go on through the vector at fffe")
    parser.add_argument("--show", type=address_range, action="append", default=[], metavar="FIRST-LAST",
                        help="show this memory afterwards; can be given more than once")
    parser.add_argument("--save", type=address_range, metavar="FIRST-LAST", help="write this memory to the file --out")
    parser.add_argument("--out", help="the new file for --save; it gets the plain bytes, without an address in front")
    return parser


def main(argv=None):
    return run_command(make_parser(), argv)


if __name__ == "__main__":
    sys.exit(main())
