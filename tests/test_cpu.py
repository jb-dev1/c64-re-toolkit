"""Tests for c64re.cpu, with made-up routines and the published facts in tests.published."""
import contextlib
import io
import unittest

from c64re import cpu as cpu_module
from c64re.cpu import Cpu, CpuError
from c64re.memory import Memory
from c64re.opcodes import OPCODES
from tests import published
from tests.test_g64 import TemporaryFolder

ORIGIN = 0x1000


def loaded(code, **registers):
    """A processor about to run this code, which is at $1000."""
    cpu = Cpu()
    cpu.load(ORIGIN, bytes.fromhex(code))
    cpu.pc = ORIGIN
    for name, value in registers.items():
        setattr(cpu, name, value)
    return cpu


def flags(cpu):
    return "".join(name if getattr(cpu, name) else "." for name in "nvdizc")


class Arithmetic(unittest.TestCase):
    """Every pair of values, with and without carry, in both modes."""

    def check(self, code, decimal, expected):
        cpu = Cpu()
        memory = cpu.memory
        memory[ORIGIN] = code
        for c in (0, 1):
            for a in range(256):
                for b in range(256):
                    memory[ORIGIN + 1] = b
                    cpu.pc, cpu.a, cpu.c, cpu.d = ORIGIN, a, c, decimal
                    cpu.step()
                    if (cpu.a, cpu.n, cpu.v, cpu.z, cpu.c) != expected(a, b, c):
                        self.fail(f"a={a:02x} b={b:02x} c={c}: {(cpu.a, cpu.n, cpu.v, cpu.z, cpu.c)}, "
                                  f"not {expected(a, b, c)}")

    def test_adc_binary(self):
        self.check(0x69, 0, published.binary_adc)

    def test_adc_decimal(self):
        self.check(0x69, 1, published.decimal_adc)

    def test_sbc_binary(self):
        self.check(0xE9, 0, published.binary_sbc)

    def test_sbc_decimal(self):
        self.check(0xE9, 1, published.decimal_sbc)

    def test_the_published_examples(self):
        # From the same page of Bruce Clark: $58 + $46 + 1 = 105, and $90 - $0f, which is not a proper number, is $8b.
        self.assertEqual(published.decimal_adc(0x58, 0x46, 1)[::4], (0x05, 1))
        self.assertEqual(published.decimal_sbc(0x90, 0x0F, 1)[0], 0x8B)

    def test_all_proper_decimal_numbers(self):
        # What every book says: two-digit numbers add and subtract like two-digit numbers.
        for first in range(100):
            for second in range(100):
                a, b = int(str(first), 16), int(str(second), 16)
                self.assertEqual(published.decimal_adc(a, b, 0)[::4],
                                 (int(str((first + second) % 100), 16), int(first + second > 99)))
                self.assertEqual(published.decimal_sbc(a, b, 1)[::4],
                                 (int(str((first - second) % 100), 16), int(first >= second)))


class Cycles(unittest.TestCase):
    def run_one(self, code, mode, cross):
        """The cycles and instruction address after one instruction, whose index crosses into the next page or not."""
        cpu = Cpu(follow_brk=True)
        operand = {"abx": b"\xf0\x20", "aby": b"\xf0\x20", "izy": b"\x40", "abs": b"\x00\x20", "ind": b"\x00\x20"}
        cpu.load(ORIGIN, bytes([code]) + operand.get(mode, b"\x40"))
        cpu.load(0x0040, b"\xf0\x20")
        cpu.pc, cpu.x, cpu.y = ORIGIN, *((0x10, 0x10) if cross else (0x0F, 0x0F))
        cpu.step()
        return cpu.cycles

    def test_every_opcode(self):
        for code, (mnemonic, mode, cycles, stars) in published.published_cycles().items():
            if stars < 2:
                with self.subTest(opcode=f"{code:02x} {mnemonic} {mode}"):
                    self.assertEqual(self.run_one(code, mode, False), cycles)
                    self.assertEqual(self.run_one(code, mode, True), cycles + stars)

    def test_branches(self):
        conditions = {0x10: ("n", 0), 0x30: ("n", 1), 0x50: ("v", 0), 0x70: ("v", 1),
                      0x90: ("c", 0), 0xB0: ("c", 1), 0xD0: ("z", 0), 0xF0: ("z", 1)}
        branches = {code for code, entry in published.published_cycles().items() if entry[3] == 2}
        self.assertEqual(branches, set(conditions))
        for code, (flag, taken) in conditions.items():
            # (where, distance, where to): the page that counts is that of the next instruction
            for origin, distance, target, cycles in ((0x1000, 0x10, 0x1012, 3), (0x10F0, 0x10, 0x1102, 4),
                                                     (0x1000, 0xF0, 0x0FF2, 4), (0x10FE, 0x05, 0x1105, 3),
                                                     (0x10FE, 0xFE, 0x10FE, 4), (0x10FD, 0x80, 0x107F, 3)):
                for value in (0, 1):
                    cpu = Cpu()
                    cpu.load(origin, bytes([code, distance]))
                    cpu.pc = origin
                    setattr(cpu, flag, value)
                    cpu.step()
                    self.assertEqual((cpu.pc, cpu.cycles), (target, cycles) if value == taken else (origin + 2, 2),
                                     f"{code:02x} at {origin:04x}")

    def test_a_whole_routine(self):
        # ldx #5 / lda #$2a / sta $0400,x / dex / bpl / rts: 2 + 2 + 6 * (5 + 2 + 3) - 1 + 6
        cpu = loaded("a205 a92a 9d0004 ca 10fa 60")
        self.assertEqual(cpu.call(ORIGIN), 69)
        self.assertEqual(cpu.memory[0x03FF:0x0407], b"\0" + b"\x2a" * 6 + b"\0")
        self.assertEqual(cpu.instructions, 21)
        self.assertEqual(cpu.call(ORIGIN), 69)          # only those of this call
        self.assertEqual(cpu.cycles, 138)


class Instructions(unittest.TestCase):
    def check(self, code, expected, **registers):
        """Run the instructions up to the end of `code`, and compare a, x, y and the flags."""
        cpu = loaded(code, **registers)
        while cpu.pc != ORIGIN + len(bytes.fromhex(code)):
            cpu.step()
        self.assertEqual(f"{cpu.a:02x} {cpu.x:02x} {cpu.y:02x} {flags(cpu)}", expected, code)
        return cpu

    def test_registers(self):
        self.check("a980", "80 00 00 n..i..")
        self.check("a900", "00 00 00 ...iz.", a=5)
        self.check("a27f a080", "00 7f 80 n..i..")
        self.check("a981 aa a8", "81 81 81 n..i..")
        self.check("8a", "00 00 01 ...iz.", a=9, y=1)
        self.check("98", "01 00 01 ...i..", a=9, y=1)
        self.check("e8 88", "00 00 ff n..i..", x=0xFF)
        self.check("ca c8", "00 ff 00 ...iz.", y=0xFF)
        self.check("ba", "00 fd 00 n..i..")
        self.assertEqual(self.check("9a", "00 00 00 n..i..", n=1).sp, 0)

    def test_flag_instructions(self):
        self.check("38 f8 58", "00 00 00 ..d..c")
        self.check("18 d8 78 b8", "00 00 00 ...i..", c=1, d=1, i=0, v=1)
        self.check("ea", "01 02 03 nvdizc", a=1, x=2, y=3, n=1, v=1, d=1, z=1, c=1)

    def test_every_value(self):
        for value in range(256):
            for other in (0x00, 0x01, 0x7F, 0x80, 0xA5, 0xFF):
                operand = f"{other:02x}"
                for code, result in ((f"29{operand}", value & other), (f"09{operand}", value | other),
                                     (f"49{operand}", value ^ other)):
                    cpu = loaded(code, a=value)
                    cpu.step()
                    self.assertEqual((cpu.a, cpu.n, cpu.z), (result, result >> 7, int(result == 0)))
                for code, register in (("c9", "a"), ("e0", "x"), ("c0", "y")):
                    cpu = loaded(code + operand, **{register: value})
                    cpu.step()
                    self.assertEqual((getattr(cpu, register), cpu.c, cpu.z, cpu.n),
                                     (value, value >= other, value == other, (value - other) % 256 // 128))
                cpu = loaded("2440", a=value)
                cpu.memory[0x40] = other
                cpu.step()
                self.assertEqual((cpu.a, cpu.n, cpu.v, cpu.z), (value, other >> 7, other >> 6 & 1, not value & other))
            for carry in (0, 1):
                for in_a, in_memory, result, out in (("0a", "0640", value * 2 % 256, value // 128),
                                                     ("4a", "4640", value // 2, value % 2),
                                                     ("2a", "2640", value * 2 % 256 + carry, value // 128),
                                                     ("6a", "6640", value // 2 + 128 * carry, value % 2),
                                                     (None, "e640", (value + 1) % 256, carry),
                                                     (None, "c640", (value - 1) % 256, carry)):
                    cpu = loaded(in_memory, c=carry)
                    cpu.memory[0x40] = value
                    cpu.step()
                    expected = result, out, result // 128, int(result == 0)
                    self.assertEqual((cpu.memory[0x40], cpu.c, cpu.n, cpu.z), expected)
                    if in_a:
                        cpu = loaded(in_a, a=value, c=carry)
                        cpu.step()
                        self.assertEqual((cpu.a, cpu.c, cpu.n, cpu.z), expected)

    def test_addresses(self):
        cpu = Cpu()
        cpu.load(0x0010, b"\x00\x20")           # a pointer to $2000
        cpu.load(0x0000, b"\x20")               # with the $80 at $ff, a pointer across the end of page zero: $2080
        cpu.memory[0xFF] = 0x80
        marks = {0x0005: 1, 0x2000: 2, 0x2005: 3, 0x2085: 4, 0x2105: 5, 0x0015: 6}
        for address, value in marks.items():
            cpu.memory[address] = value
        for code, x, y, value in (("a505", 0, 0, 1), ("b5f0", 0x15, 0, 1), ("b5f0", 0x25, 0, 6), ("ad0520", 0, 0, 3),
                                  ("bd0020", 5, 0, 3), ("b90020", 0, 5, 3), ("bd0620", 0xFF, 0, 5), ("bd06ff", 0xFF, 0, 1),
                                  ("a100", 0x10, 0, 2), ("a111", 0xFF, 0, 2), ("b110", 0, 5, 3), ("b1ff", 0, 5, 4),
                                  ("b1ff", 0, 0x85, 5), ("b610", 0, 5, 6), ("b4f0", 0x15, 0, 1)):
            cpu.load(ORIGIN, bytes.fromhex(code))
            cpu.pc, cpu.x, cpu.y = ORIGIN, x, y
            cpu.step()
            self.assertEqual({"b6": cpu.x, "b4": cpu.y}.get(code[:2], cpu.a), value, code)

    def test_stores_set_no_flags(self):
        for code, value in (("8540", 1), ("8640", 2), ("8440", 3), ("8d4000", 1), ("8e4000", 2), ("8c4000", 3),
                            ("953e", 1), ("943e", 3), ("963d", 2), ("9d3e00", 1), ("993d00", 1)):
            cpu = self.check(code, "01 02 03 nvdizc", a=1, x=2, y=3, n=1, v=1, d=1, z=1, c=1)
            self.assertEqual(cpu.memory[0x40], value, code)

    def test_jump_through_a_pointer_at_the_end_of_a_page(self):
        cpu = loaded("6cff20")
        cpu.load(0x20FF, b"\x34\x56")
        cpu.memory[0x2000] = 0x12
        cpu.step()
        self.assertEqual(cpu.pc, 0x1234)

    def test_stack(self):
        cpu = self.check("a980 48 a900 68", "80 00 00 n..i..")
        self.assertEqual((cpu.sp, cpu.memory[0x01FD]), (0xFD, 0x80))
        cpu = self.check("08", "00 00 00 nvdizc", n=1, v=1, d=1, z=1, c=1)
        self.assertEqual(cpu.memory[0x01FD], 0xFF)
        cpu = self.check("08", "00 00 00 ......", i=0)
        self.assertEqual(cpu.memory[0x01FD], 0x30)
        for value in range(256):
            cpu = loaded("28", sp=0xFF)                 # the stack pointer wraps around
            cpu.memory[0x0100] = value
            cpu.step()
            self.assertEqual((cpu.status, cpu.sp), (value | 0x30, 0x00))

    def test_calls(self):
        cpu = loaded("200020")
        cpu.memory[0x2000] = 0x60
        cpu.step()
        self.assertEqual((cpu.pc, cpu.memory[0x01FC:0x01FE], cpu.sp), (0x2000, b"\x02\x10", 0xFB))
        cpu.step()
        self.assertEqual((cpu.pc, cpu.sp), (0x1003, 0xFD))

    def test_a_call_in_the_stack_page_that_overwrites_itself(self):
        """The return address replaces the high byte of the target before the processor gets it. Seen in VICE."""
        cpu = Cpu()
        cpu.load(0x0192, bytes.fromhex("206984"))
        cpu.pc, cpu.sp = 0x0192, 0x95
        cpu.step()
        self.assertEqual((cpu.pc, cpu.memory[0x0192:0x0196]), (0x9469, b"\x20\x69\x94\x01"))

    def test_break_and_return_from_it(self):
        cpu = Cpu(follow_brk=True)
        cpu.load(0xFFFE, b"\x00\x20")
        cpu.load(0x2000, b"\x40")
        cpu.pc, cpu.i, cpu.c = ORIGIN, 0, 1
        cpu.step()
        self.assertEqual((cpu.pc, cpu.i, cpu.memory[0x01FB:0x01FE]), (0x2000, 1, b"\x31\x02\x10"))
        cpu.step()
        self.assertEqual((cpu.pc, cpu.i, cpu.c, cpu.sp), (0x1002, 0, 1, 0xFD))


class Stopping(unittest.TestCase):
    def assert_stops(self, code, text, **options):
        cpu = loaded(code)
        with self.assertRaises(CpuError) as caught:
            cpu.call(ORIGIN, **options)
        self.assertIn(text, str(caught.exception))
        return cpu

    def test_brk(self):
        cpu = self.assert_stops("e8 00", "BRK at $1001")
        self.assertEqual((cpu.pc, cpu.x), (0x1001, 1))

    def test_every_unofficial_opcode(self):
        for code in set(range(256)) - set(OPCODES):
            self.assert_stops(f"{code:02x}", f"${code:02x} at $1000 is an unofficial opcode")

    def test_endless_loop(self):
        self.assert_stops("4c0010", "still running after 1000 instructions, now at $1000", limit=1000)
        cpu = loaded("ea ea 60")
        cpu.call(ORIGIN, limit=3)                       # just enough

    def test_unbalanced_stack(self):
        self.assert_stops("a9ff 48 a9fe 48 60", "stack pointer at $fb instead of $fd")

    def test_wrong_arguments(self):
        for wrong in (lambda: Cpu().call(0x10000), lambda: Cpu().call(0, a=256), lambda: Cpu().call(0, y=-1),
                      lambda: Cpu(bytearray(100)), lambda: Cpu(bytes(0x10000)), lambda: Cpu().load(0xFFFF, b"ab"),
                      lambda: Cpu().load(-1, b"a")):
            with self.assertRaises(CpuError):
                wrong()


class Hooks(unittest.TestCase):
    def test_reads_and_writes(self):
        # lda $d012 / sta $d020 / inc $d019 / rts
        cpu, log = loaded("ad12d0 8d20d0 ee19d0 60"), []

        def on_read(address):
            log.append(("read", address))
            return {0xD012: 0x77, 0xD019: 0x01}.get(address)

        def on_write(address, value):
            log.append(("write", address, value))
            return address == 0xD020

        cpu.on_read, cpu.on_write = on_read, on_write
        cpu.call(ORIGIN)
        self.assertEqual(log, [("write", 0x01FD, 0xFF), ("write", 0x01FC, 0xFE), ("read", 0xD012),
                               ("write", 0xD020, 0x77), ("read", 0xD019), ("write", 0xD019, 2),
                               ("read", 0x01FC), ("read", 0x01FD)])
        self.assertEqual((cpu.memory[0xD020], cpu.memory[0xD019]), (0, 2))

    def test_pointers_and_stack_are_seen(self):
        # lda ($fb),y / sta ($fd,x) / jmp ($0300)
        cpu, seen = loaded("b1fb 81fd 6c0003"), []
        cpu.load(0x00FB, b"\x00\x20\x00\x30")
        cpu.on_read = lambda address: seen.append(address)
        for _ in range(3):
            cpu.step()
        self.assertEqual(seen, [0xFB, 0xFC, 0x2000, 0xFD, 0xFE, 0x0300, 0x0301])

    def test_a_hook_can_replace_a_pointer(self):
        cpu = loaded("b1fb 60")
        cpu.memory[0x2000] = 9
        cpu.on_read = {0xFB: 0x00, 0xFC: 0x20}.get
        cpu.call(ORIGIN)
        self.assertEqual(cpu.a, 9)

    def test_a_wrong_value_from_a_hook(self):
        cpu = loaded("ad12d0")
        cpu.on_read = lambda address: 256
        with self.assertRaisesRegex(CpuError, "on_read returned 256 for \\$d012"):
            cpu.step()

    def test_traps(self):
        # jsr $ffd2 / inx / rts
        cpu, printed = loaded("20d2ff e8 60"), []

        def output(cpu):
            printed.append(cpu.a)
            cpu.rts()
            return True

        cpu.traps[0xFFD2] = output
        cpu.traps[0x1003] = lambda cpu: printed.append("inx")       # returns None, so the instruction runs too
        cpu.call(ORIGIN, a=0x41)
        self.assertEqual((printed, cpu.x), ([0x41, "inx"], 1))

    def test_a_call_from_a_trap(self):
        cpu = loaded("e8 e8 60")
        cpu.load(0x2000, b"\xc8\x60")
        cpu.traps[0x1001] = lambda cpu: cpu.call(0x2000) and None
        cpu.call(ORIGIN)
        self.assertEqual((cpu.x, cpu.y, cpu.sp), (2, 1, 0xFD))

    def test_a_trap_that_never_moves_on(self):
        cpu = loaded("60")
        cpu.traps[ORIGIN] = lambda cpu: True
        with self.assertRaisesRegex(CpuError, "still running"):
            cpu.call(ORIGIN, limit=10)


class MemoryUse(unittest.TestCase):
    def test_memory_is_shared(self):
        memory = Memory()
        memory.load(ORIGIN, bytes.fromhex("8d0020 60"))
        cpu = Cpu(memory)
        cpu.call(ORIGIN, a=7)
        self.assertEqual(memory.data[0x2000], 7)
        self.assertIs(Cpu(memory.data).memory, memory.data)

    def test_run_until(self):
        cpu = loaded("e8 e8 c8 60")
        cpu.run(ORIGIN, 0x1002)
        self.assertEqual((cpu.x, cpu.y, cpu.pc), (2, 0, 0x1002))


class CommandLine(TemporaryFolder):
    def run_tool(self, *arguments):
        out, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(errors):
            status = cpu_module.main([str(argument) for argument in arguments])
        return status, out.getvalue(), errors.getvalue()

    def setUp(self):
        super().setUp()
        self.program = self.write("fill.prg", bytes.fromhex("00c0 a205 9d0004 ca 10fa 60"))

    def test_call(self):
        status, out, errors = self.run_tool(self.program, "--call", "c000", "--a", "2a", "--show", "0400-0407",
                                            "--save", "0401-0406", "--out", self.path("out"))
        self.assertEqual((status, errors), (0, ""))
        self.assertEqual(self.read("out"), b"\x2a" * 5 + b"\0")
        for text in ("done: 20 instructions, 67 cycles", "a=2a x=ff y=00 sp=fd n=1", "$0400-$0405",
                     "0400: 2a 2a 2a 2a 2a 2a 00 00"):
            self.assertIn(text, out)
        status, _, errors = self.run_tool(self.program, "--call", "c000", "--save", "0400", "--out", self.program)
        self.assertEqual(status, 1)
        self.assertIn("already exists", errors)

    def test_plain_bytes_poke_and_until(self):
        plain = self.write("plain", bytes.fromhex("b1fb c8 60"))
        status, out, _ = self.run_tool(plain + "@2000", "--call", "2000", "--poke", "00fb=0030", "--poke", "3005=99",
                                       "--y", "5", "--until", "2003")
        self.assertEqual(status, 0)
        self.assertIn("a=99 x=00 y=06", out)

    def test_errors(self):
        stuck = self.write("stuck", bytes.fromhex("00c0 a901 8d0004 00"))
        status, out, errors = self.run_tool(stuck, "--call", "c000", "--show", "0400")
        self.assertEqual(status, 1)
        self.assertIn("stopped: 2 instructions", out)       # what it did until then is still shown
        self.assertIn("0400: 01", out)
        self.assertIn("error: BRK at $c005", errors)
        for arguments in (["--call", "c000", "--save", "0400"], ["--call", "c000", "--out", self.path("x")]):
            self.assertEqual(self.run_tool(self.program, *arguments)[0], 1)
        self.assertEqual(self.run_tool(self.path("none"), "--call", "c000")[0], 1)
        for arguments in (["--call", "xyz"], ["--call", "c000", "--a", "100"], ["--call", "c000", "--poke", "fb"], []):
            with self.assertRaises(SystemExit):
                self.run_tool(self.program, *arguments)

    def test_overlapping_files_are_reported(self):
        other = self.write("other", b"\x60")
        status, _, errors = self.run_tool(self.program, other + "@c000", "--call", "c000")
        self.assertEqual(status, 0)
        self.assertIn("other replaces bytes of", errors)


if __name__ == "__main__":
    unittest.main()
