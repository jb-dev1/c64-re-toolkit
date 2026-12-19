"""Tests with the real VICE, the one with the vice-mcp add-on. They use only made-up programs and disks.

Optional. Give the path to the program x64sc to run them; README.md says which version and how to get it:

    C64RE_VICE=/path/to/vice-mcp/bin/x64sc python3 -m unittest

They compare c64re.emulator with itself, c64re.cpu with the emulated processor, and a disk that c64re.g64 changed with what
the emulated drive reads from it. The speed-up is built and used if there is a C compiler.
"""
import os
import random
import shutil
import subprocess
import tempfile
import threading
import unittest

from c64re.cpu import Cpu, CpuError
from c64re.emulator import FRAME_END, Config, Emulator, EmulatorError
from c64re.g64 import Disk
from c64re.opcodes import OPCODES
from c64re.testdisk import DiskMaker
from tests.test_emulator import breakpoint_where_it_stands, steps_after_any_stop

VICE = os.environ.get("C64RE_VICE")
CASES = int(os.environ.get("C64RE_CASES", "1500"))      # how many pieces of random code the simulator is compared on
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
START = 150                                             # frames from power-on until the C64 waits for a command


def build_speed_up(folder):
    compiler = shutil.which("cc")
    if not compiler:
        return ""
    library = os.path.join(folder, "shorttick.so")
    subprocess.run([compiler, "-O2", "-fPIC", "-shared", "-o", library, os.path.join(ROOT, "c64re", "shorttick.c"), "-ldl"],
                   check=True)
    return library


@unittest.skipUnless(VICE, "set C64RE_VICE to the path of x64sc with the vice-mcp add-on")
class WithVice(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.shared = os.path.realpath(folder.name)
        cls.speed_up = build_speed_up(cls.shared)

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = os.path.realpath(folder.name)
        self.work = os.path.join(self.folder, "work")

    def tearDown(self):
        self.doCleanups()
        self.assertFalse(os.path.exists(self.work) and os.listdir(self.work), "an emulator left its folder behind")

    def path(self, name):
        return os.path.join(self.folder, name)

    def start(self, disk=None, **entries):
        emulator = Emulator(Config(**{"program": VICE, "speed_up": self.speed_up, "folder": self.work,
                                      "ports": (6800, 6899), **entries}), disk)
        self.addCleanup(emulator.stop)
        return emulator

    def disk(self, name="test.g64", length=3000):
        """A disk with a long made-up program for $2000."""
        maker = DiskMaker(title="test", tracks=35)
        maker.add_file("long", b"\x00\x20" + random.Random(1).randbytes(length))
        maker.save(self.path(name))
        return self.path(name)


def state(emulator):
    return (emulator.memory(), emulator.read(0xD000, 0x1000, "io"), emulator.registers(), emulator.cycles())


class TheEmulator(WithVice):
    def test_two_runs_from_power_on_are_the_same(self):
        disk = self.disk()
        for model in ("ntsc", "pal"):
            states = []
            for run in range(2):
                with self.start(disk, model=model) as emulator:
                    self.assertEqual(emulator.registers().pc, 0xFCE2)
                    states.append([])
                    emulator.run(START)
                    states[run].append(state(emulator))
                    emulator.type('LOAD"LONG",8,1\n')
                    for _ in range(8):                      # while the drive is busy
                        emulator.run(60)
                        states[run].append((*state(emulator), emulator.picture()))
            with self.subTest(model):
                self.assertEqual(states[0], states[1])
                self.assertNotEqual(states[0][1][0][0x2000:0x2100], bytes(256))     # it did load
        self.assertNotEqual(states[0][0][1], b"")

    def test_speed_and_settings_do_not_matter(self):
        """With and without the speed-up, at full and at real speed, and in one or many pieces."""
        disk, results = self.disk(), []
        for entries, pieces in (({}, 1), ({"speed_up": ""}, 1), ({"warp": False}, 1), ({}, 300)):
            with self.start(disk, **entries) as emulator:
                emulator.run(START)
                emulator.type('LOAD"LONG",8,1\n', hold=2, after=2)
                for _ in range(pieces):
                    emulator.run(300 // pieces)
                results.append((state(emulator), emulator.picture()))
        for other in results[1:]:
            self.assertEqual(results[0], other)

    def test_many_at_once(self):
        disk = self.disk()

        def work(number, name):
            with self.start(disk) as emulator:
                emulator.run(START)
                emulator.write(0xC000, bytes.fromhex("ee2004 d0fb ee2104 4c00c0"))      # counts on the screen
                emulator.write(0x0420, bytes([number, number]))
                emulator.set_registers(pc=0xC000)
                emulator.run(200 + number)
                emulator.save(self.path(f"{name}{number}.vsf"))
                return state(emulator), emulator.port, emulator.pid

        alone, together = [work(number, "alone") for number in range(6)], [None] * 6
        threads = [threading.Thread(target=lambda n=n: together.__setitem__(n, work(n, "together"))) for n in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual([entry[0] for entry in alone], [entry[0] for entry in together])
        self.assertEqual(len({entry[1] for entry in together}), 6)
        for entry in together:
            self.assertFalse(os.path.exists(f"/proc/{entry[2]}"))

    def test_the_original_disk_never_changes(self):
        path = self.disk()
        os.chmod(path, 0o400)                               # the copy can be written to all the same
        with open(path, "rb") as file:
            before = file.read()
        with self.start(path) as emulator:
            emulator.run(START)
            emulator.type('10 REM MADE UP\nSAVE"NEW",8\n')
            emulator.run(900)
            emulator.detach(save=self.path("saved.g64"))
        with open(path, "rb") as file:
            self.assertEqual(file.read(), before)
        self.assertIn("new", str(Disk.open(self.path("saved.g64")).directory()).lower())

    def test_snapshots(self):
        """Saved while the drive is busy and keys are held; loaded into emulators with different pasts."""
        disk, other = self.disk(), self.disk("other.g64", 500)
        emulator = self.start(disk)
        emulator.run(START)
        emulator.type('LOAD"LONG",8,1\n')
        emulator.run(150)
        emulator.press("A")
        emulator.joystick("up", "fire")
        emulator.run(5)
        emulator.save(self.path("a.vsf"))
        expected = [state(emulator)]
        for frames in (1, 60, 400):
            emulator.run(frames)
            expected.append(state(emulator))
        emulator.save(self.path("b.vsf"))
        pasts = {"itself": lambda: emulator, "new": lambda: self.start(disk), "no disk": self.start,
                 "another disk": lambda: self.start(other)}
        for name, make in pasts.items():
            with self.subTest(name), make() as target:
                if name != "new":
                    target.run(START + 7)
                    target.press("B")
                    target.joystick("left", port=1)
                    target.run(3)
                target.load(self.path("a.vsf"))
                found = [state(target)]
                for frames in (1, 60, 400):
                    target.run(frames)
                    found.append(state(target))
                for at, (one, two) in enumerate(zip(expected, found)):
                    self.assertEqual(one, two, f"part {at}")
                self.assertEqual(target.frame, emulator.frame)

    def test_breakpoints(self):
        emulator = self.start()
        emulator.run(START)
        emulator.write(0xC000, bytes.fromhex("78 ee20d0 a5fb 8d0020 4c01c0"))
        emulator.set_registers(pc=0xC000)
        run, read = emulator.breakpoint(0xC004), emulator.breakpoint(0xFB, on="read")
        write = emulator.breakpoint(0x2000, 0x20FF, on="write")
        emulator.write(0x2000, b"\1")                       # this must not count
        for expected in ((0xC004, run), (0xC006, read), (0xC009, write), (0xC004, run)):
            ended = emulator.run(2)
            self.assertEqual((ended.reason, ended.pc, ended.breakpoints), ("breakpoint", expected[0], expected[1:]))
        emulator.write(0x2000, b"\1", "ram")
        for number in (read, write):
            emulator.remove_breakpoint(number)
        before = emulator.cycles()
        self.assertEqual(emulator.run_to(0xC004).reason, "address")
        self.assertIn(emulator.cycles() - before, (16, 16 + 43))        # once around, perhaps with a bad line
        emulator.remove_breakpoint(run)
        emulator.write(0xFB, b"\0")
        number = emulator.breakpoint(0xC001, condition="A == $05")
        self.assertEqual(emulator.run(2).reason, "frames")
        emulator.write(0xFB, b"\5")
        self.assertEqual(emulator.run(2).breakpoints, (number,))
        with self.assertRaises(EmulatorError):
            emulator.breakpoint(0xC001, condition="this is no condition")
        emulator.remove_breakpoint(number)
        self.assertEqual(emulator.run_to(0x8000, frames=3)[:2], ("frames", 3))

    def test_memory_banks(self):
        emulator = self.start()
        emulator.run(START)
        before = emulator.memory()
        emulator.write(0xCFFF, b"\1\2\3", "ram")
        emulator.write(0xD020, b"\5", "io")
        emulator.write(0xE000, b"\7")
        after = emulator.memory()
        self.assertEqual([at for at in range(2, 65536) if before[at] != after[at]], [0xCFFF, 0xD000, 0xD001, 0xE000])
        self.assertEqual(emulator.read(0xD020)[0] & 15, 5)
        self.assertEqual(emulator.read(0xE000, bank="rom"), emulator.read(0xE000))
        self.assertEqual((emulator.read(0xE000, bank="ram"), emulator.read(1)), (b"\7", b"\x37"))

    def test_memory_banks_when_the_switch_is_made_of_inputs(self):
        """A program can make the lowest bits of $01 inputs; they then read as 1. The RAM is reached even so."""
        emulator = self.start()
        emulator.run(START)
        emulator.write(0, b"\x28")
        emulator.write(1, b"\x30")
        ram, io = emulator.read(0xD021, 2, "ram"), emulator.read(0xD021, 2, "io")
        emulator.write(0xD021, b"\x07", "ram")
        emulator.write(0xD022, b"\x08", "io")
        self.assertEqual(emulator.read(0xD021, 2, "ram"), b"\x07" + ram[1:])
        self.assertEqual(emulator.read(0xD021, 1, "io")[0] & 15, io[0] & 15)
        self.assertEqual(emulator.read(0xD022, 1, "io")[0] & 15, 8)
        self.assertEqual(emulator.read(0, 2), b"\x28\x37")
        emulator.write(0, b"\x2f")
        self.assertEqual(emulator.read(1), b"\x30")

    def test_a_breakpoint_where_it_stands(self):
        emulator = self.start()
        emulator.run(START)
        breakpoint_where_it_stands(self, emulator)
        steps_after_any_stop(self, emulator)

    def test_a_frame_that_ends_in_the_first_instruction(self):
        """If the frame ends with the instruction that runs first, that frame counts, in NTSC and in PAL."""
        for model in ("ntsc", "pal"):
            machines = [self.start(model=model) for _ in range(3)]
            for emulator in machines:
                emulator.run(1)
                emulator.write(0x0800, b"\xea" * 9000 + bytes.fromhex("4c282b"))     # nop, longer than a frame; jmp *
                emulator.set_registers(pc=0x0800, i=1)
            probe, one, other = machines
            steps = probe.step(8000) and 8000
            while probe._line() != FRAME_END[model]:
                probe.step()
                steps += 1
            for emulator in (one, other):
                emulator.step(steps - 1)
            with self.subTest(model):
                self.assertNotEqual(one._line(), FRAME_END[model])
                one.breakpoint(one.registers().pc)
                self.assertEqual(one.run(1), other.run(1))
                self.assertEqual((one._line(), one.cycles()), (FRAME_END[model], other.cycles()))

    def test_keys_and_joystick(self):
        emulator = self.start()
        emulator.run(START)
        emulator.type("?1+2:REM \"!#$%&'()<>[];=*/@,.\n")
        screen = emulator.read(0x0400, 1000)
        self.assertIn(b"\x20\x33\x20", screen)              # it printed 3
        self.assertIn(bytes(range(0x21, 0x2A)).replace(b"\"", b"") + b"<>\x1b\x1d;=*/\0,.", screen)
        # Every row of the keyboard, and the joystick in port 1: sei, sta $dc00, lda $dc01, sta $2000, jmp to itself
        emulator.write(0xC000, bytes.fromhex("78 8d00dc ad01dc 8d0020 4c0ac0"))
        emulator.press("Q")
        emulator.joystick("right", port=1)
        emulator.set_registers(pc=0xC000, a=0x7F)
        emulator.run(1)
        self.assertEqual(emulator.read(0x2000), bytes([0xFF & ~(1 << 6) & ~(1 << 3)]))
        emulator.release()
        emulator.joystick(port=1)
        emulator.write(0x0318, b"\x00\x30")                 # RESTORE interrupts even this, through the vector at $0318
        self.assertEqual(emulator.run_to(0x3000, frames=2).reason, "frames")
        emulator.press("RESTORE")
        self.assertEqual(emulator.run_to(0x3000, frames=2).reason, "address")

    def test_sound_chip_runs(self):
        """A program that reads random numbers from $d41b gets some, also at full speed."""
        emulator = self.start()
        emulator.run(START)
        emulator.write(0xC000, bytes.fromhex("78a9ff8d0ed48d0fd4a9818d12d4a200a0c888d0fdad1bd49d00c1e8e010d0f04c20c0"))
        emulator.set_registers(pc=0xC000)
        emulator.run(5)
        self.assertGreater(len(set(emulator.read(0xC100, 16))), 8)

    def test_picture(self):
        emulator = self.start()
        emulator.run(START)
        before = emulator.picture()
        self.assertEqual(before[:8], b"\x89PNG\r\n\x1a\n")
        emulator.write(0xD020, b"\2")
        emulator.run(1)
        self.assertNotEqual(emulator.picture(), before)

    def test_end_of_memory(self):
        emulator = self.start()
        emulator.run(START)
        emulator.write(1, b"\x34")
        emulator.write(0xFFFF, b"\xea")
        emulator.set_registers(pc=0xFFFF, i=1)
        self.assertEqual(emulator.step().pc, 0)

    def test_a_crashed_processor(self):
        emulator = self.start()
        emulator.run(START)
        emulator.write(0xC000, b"\x02")
        emulator.set_registers(pc=0xC000)
        self.assertEqual(emulator.run(5)[:3], ("frames", 5, 0xC000))

    def test_time_limit_and_death(self):
        emulator = self.start()
        self.assertEqual(emulator.run(1000000, seconds=0.5).reason, "time")
        os.kill(emulator.pid, 9)
        with self.assertRaisesRegex(EmulatorError, "ended"):
            while True:
                emulator.run(1)


class TheSimulator(WithVice):
    """c64re.cpu against the emulated processor."""

    def bare_machine(self):
        """A C64 of which only the processor and 64 KB of RAM are left: no picture, no interrupts, no chips, no ROM."""
        emulator = self.start()
        emulator.run(START)
        # sei; stop both timer chips and forget their interrupts; no picture, sprites or interrupts of the video chip;
        # jmp to itself
        emulator.write(0xC000, bytes.fromhex("78 a97f 8d0ddc 8d0ddd ad0ddc ad0ddd a900 8d0edc 8d0fdc 8d0edd 8d0fdd"
                                             "8d15d0 8d1ad0 a90b 8d11d0 a9ff 8d19d0 4c2dc0"))
        emulator.set_registers(pc=0xC000)
        emulator.run(3)
        self.assertEqual(emulator.registers().pc, 0xC02D)
        emulator.write(1, b"\x30")
        return emulator

    def test_random_code(self):
        rng = random.Random(1541)
        emulator, seen = self.bare_machine(), dict.fromkeys(OPCODES, 0)
        memory = None
        for case in range(CASES):
            if case % 100 == 0:                             # only official opcodes, so every byte can be run
                memory = bytearray(rng.choices(list(OPCODES), k=65536))
                memory[0:2] = b"\x2f\x30"
                emulator.write(2, memory[2:])
            # Often in the stack page, where a program can overwrite the very instruction that runs.
            start = rng.randrange(0x0100, 0x0200) if rng.random() < 0.2 else rng.randrange(2, 65536)
            registers = {"pc": start, **{name: rng.randrange(256) for name in ("a", "x", "y", "sp")},
                         **{name: rng.randrange(2) for name in "nvdizc"}}
            steps = self.how_far(memory, registers, rng.randint(1, 80))
            if not steps:
                continue
            cpu = self.simulator(memory, registers)
            path = []
            for _ in range(steps):
                path.append(f"${cpu.pc:04x} {OPCODES[memory[cpu.pc]].mnemonic}")
                seen[memory[cpu.pc]] += 1
                cpu.step()
            emulator.set_registers(**registers)
            before = emulator.cycles()
            found = emulator.step(steps)
            cycles = emulator.cycles() - before
            expected = tuple(getattr(cpu, name) for name in found._fields)
            self.assertEqual((tuple(found), cycles), (expected, cpu.cycles), f"case {case}: {registers}, {path}")
            if emulator.read(2, 65534, "ram") != memory[2:]:
                self.fail(f"case {case}: different memory after {registers}, {path}")
        if CASES >= 1000:
            self.assertEqual([code for code, count in seen.items() if count < 20], [])      # every opcode was run often

    @staticmethod
    def simulator(memory, registers):
        cpu = Cpu(memory, follow_brk=True)
        for name, value in registers.items():
            setattr(cpu, name, value)
        return cpu

    def how_far(self, memory, registers, limit):
        """How many instructions can be compared: until one is unofficial, or uses $0000 or $0001, which are no plain memory
        on a C64."""
        cpu = self.simulator(bytearray(memory), registers)

        def check(address, _=None):
            if address < 2:
                raise CpuError("the port of the processor")

        cpu.on_read = cpu.on_write = check
        for done in range(limit):
            if cpu.pc < 2 or cpu.pc > 0xFFFD:
                return done
            try:
                cpu.step()
            except CpuError:
                return done
        return limit

    def test_a_call_in_the_stack_page_that_overwrites_itself(self):
        """Random code meets this too rarely: the return address replaces the high byte of the target of the JSR."""
        emulator, memory = self.bare_machine(), bytearray(65536)
        memory[0x0192:0x0195] = bytes.fromhex("206984")
        emulator.write(0x0192, memory[0x0192:0x0195])
        registers = {"pc": 0x0192, "sp": 0x95}
        cpu = self.simulator(memory, registers)
        cpu.step()
        emulator.set_registers(**registers)
        before = emulator.cycles()
        self.assertEqual((emulator.step().pc, emulator.cycles() - before), (cpu.pc, cpu.cycles))
        self.assertEqual(emulator.read(0x0192, 4), memory[0x0192:0x0196])

    def test_decimal_and_binary_arithmetic_completely(self):
        """ADC and SBC for all values of A, the operand and the carry, with the flags, and all compared in one program."""
        # sei, sed or cld, ldy #0
        # for each operand at $10, for each X: clc, txa, adc $10, php, sta ($fb),y, iny, pla, sta ($fb),y, iny; again with sec
        half = "8a {op}10 08 91fb c8 68 91fb c8"
        code = ("78 {mode} a000 a200 18" + half + "38" + half + "d002 e6fc e8 d0e1 e610 c611 d0d9 4c2bc0")
        emulator = self.bare_machine()
        for mode in ("f8", "d8"):
            for op in ("65", "e5"):
                program = bytes.fromhex(code.format(op=op, mode=mode))
                for first in range(0, 256, 32):
                    memory = bytearray(65536)
                    for address, data in ((0xC000, program), (0x10, bytes([first, 32])), (0xFB, b"\x00\x40")):
                        memory[address:address + len(data)] = data
                        emulator.write(address, data)
                    cpu = Cpu(memory)
                    cpu.run(0xC000, 0xC02B)
                    emulator.set_registers(pc=0xC000, a=0, x=0, y=0, sp=0xFD, n=0, v=0, z=0, c=0, d=0, i=1)
                    before = emulator.cycles()
                    self.assertEqual(emulator.run_to(0xC02B).reason, "address")
                    with self.subTest(mode=mode, op=op, first=first):
                        self.assertEqual(emulator.cycles() - before, cpu.cycles)
                        self.assertEqual(emulator.read(0x4000, 0x8000, "ram"), memory[0x4000:0xC000])


class AChangedDisk(WithVice):
    def test_a_changed_program_runs(self):
        """c64re.g64 changes one sector of a program, and the emulated drive reads it."""
        # jmp over made-up bytes to a part in a later sector: lda #$11, sta $0400, rts
        code = bytearray(b"\x00\xc0\x4c\x00\xc3" + random.Random(2).randbytes(0x2FD) + bytes.fromhex("a911 8d0004 60"))
        maker = DiskMaker(title="test", tracks=35)
        maker.add_file("prog", bytes(code))
        maker.save(self.path("before.g64"))
        disk = Disk.open(self.path("before.g64"))
        pattern, changed = bytes.fromhex("a9118d0004"), []
        for track in range(1, 36):
            for sector in range(17):
                data = bytearray(disk.read_sector(track, sector))
                at = data.find(pattern)
                if at >= 0:
                    data[at + 1] = 0x22
                    disk.write_sector(track, sector, data)
                    changed.append((track, sector))
        self.assertEqual(len(changed), 1)
        disk.save(self.path("after.g64"))
        for name, expected in (("before.g64", 0x11), ("after.g64", 0x22)):
            with self.start(self.path(name)) as emulator:
                emulator.run(START)
                emulator.type('LOAD"PROG",8,1\n')
                emulator.run(400)
                self.assertEqual(emulator.read(0xC000, 0x301), bytes(code[2:0x303]))
                emulator.type("NEW\nSYS49152\n")
                self.assertEqual(emulator.read(0x0400), bytes([expected]))


if __name__ == "__main__":
    unittest.main()
