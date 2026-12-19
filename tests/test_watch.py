"""c64re.watch, against the stand-in for VICE in tests/fakevice.py, and against the real one if its path is given.

What an instruction really uses is known from the hooks of c64re.cpu, which see every use of memory."""
import collections
import contextlib
import io
import os
import random
import unittest

from c64re import watch as module
from c64re.cpu import Cpu
from c64re.emulator import Registers
from c64re.disasm import decode
from c64re.emulator import EmulatorError
from c64re.inputs import Replay, Script, check
from c64re.memory import Memory
from c64re.opcodes import OPCODES
from c64re.testdisk import DiskMaker
from c64re.watch import SteadyChanges, Watch, matching, read_loaders, steady
from tests import test_vice
from tests.test_emulator import LOOP, ROOT, WithFolder
from tests.test_vice import START, VICE, WithVice, state

LOADERS = os.path.join(ROOT, "examples", "loaders.ini")
CODES = {(opcode.mnemonic, opcode.mode): code for code, opcode in OPCODES.items()}
CASES = int(os.environ.get("C64RE_CASES", "1500")) // 15


def assemble(first, *items):
    """A little assembler: texts are labels, the others are (mnemonic, mode, operand). An operand can be a label, or
    (label, number) for a place after it. Returns the bytes and the labels."""
    labels = {}
    for _ in range(2):
        data = b""
        for item in items:
            if isinstance(item, str):
                labels[item] = first + len(data)
                continue
            name, mode, operand = (*item, "imp", 0)[:3] if len(item) > 1 else (item[0], "imp", 0)
            label, more = operand if isinstance(operand, tuple) else (operand, 0)
            value = (labels.get(label, first) if isinstance(label, str) else label) + more
            size = OPCODES[CODES[name, mode]].length - 1
            if mode == "rel":
                value = value - (first + len(data) + 2) & 0xFF
            data += bytes([CODES[name, mode]]) + value.to_bytes(2, "little")[:size]
    return data, labels


# Every addressing mode, pointers, the stack, code that changes another instruction, and one that changes itself
EVERYTHING, LABELS = assemble(
    0xC000,
    ("ldx", "imm", 0xF8), ("txs",), ("ldx", "imm", 5), ("ldy", "imm", 3), ("lda", "imm", 5), ("sta", "zp", 0x40),
    "loop", ("lda", "imm", 0x41), ("sta", "zp", 0x10), ("sta", "zpx", 0xFF), ("stx", "zpy", 0x20), ("ldx", "zpy", 0x20),
    ("sty", "zpx", 0x10), ("ldy", "zpx", 0x10), ("sta", "abs", 0x2000), ("cmp", "abs", 0x2000), ("sta", "abx", 0x20FF),
    ("lda", "aby", 0x20FE), ("sta", "izy", 0x30), ("lda", "izy", 0x30), ("sta", "izx", 0x2B), ("adc", "izx", 0x2B),
    ("inc", "zp", 0x10), ("dec", "abs", 0x2000), ("asl", "zpx", 0x10), ("ror", "abx", 0x20FF), ("bit", "zp", 0x10),
    ("pha",), ("php",), ("plp",), ("pla",), ("jsr", "abs", "routine"), ("jmp", "ind", "pointer"),
    "back", ("inc", "abs", ("changed", 1)), "changed", ("lda", "abs", 0x2000), ("dec", "zp", 0x40), ("bne", "rel", "loop"),
    ("lda", "imm", 0x77), "itself", ("sta", "abs", ("itself", 1)), "end", ("jmp", "abs", "end"),
    "routine", ("tsx",), ("lda", "abx", 0x0101), ("ldx", "imm", 5), ("rts",), "pointer", ("brk",), ("brk",))
EVERYTHING = EVERYTHING[:-2] + LABELS["back"].to_bytes(2, "little")
POINTERS = b"\x00\x21"                                  # for $30


# The program itself switches the chips and the ROMs off and on, in several ways. While bit 0 is no output, it reads as 1.
SWITCHING, SWITCH_LABELS = assemble(
    0xC000, ("lda", "imm", 0x34), ("sta", "zp", 1), "ram", ("sta", "abs", 0xD020), ("inc", "zp", 1),
    "chips", ("sta", "abs", 0xD020), ("ldx", "imm", 0x2E), ("stx", "zp", 0), ("ldx", "imm", 0x36), ("stx", "zp", 1),
    "no output", ("lda", "abs", 0xA000), ("ldy", "imm", 0x2F), ("sty", "zp", 0), "output", ("ldy", "abs", 0xA000),
    ("ldx", "imm", 0x37), ("stx", "zp", 1), *[("dec", "zp", 1)] * 4, "characters", ("ldx", "abs", 0xD020),
    ("sta", "zp", 0x70), ("sty", "zp", 0x71), ("stx", "zp", 0x72), ("lsr", "zp", 1), "unknown", ("lda", "abs", 0xE000),
    ("lda", "imm", 0x37), ("sta", "zp", 1), "known", ("lda", "abs", 0xE000), "end", ("jmp", "abs", "end"))


def memory_switch(test, emulator):
    """Watch the program above, and check the names of the memory that it used."""
    emulator.write(0xA000, b"\x99", "ram")
    emulator.write(0xC000, SWITCHING)
    emulator.set_registers(pc=0xC000, i=1)
    watch = Watch(emulator)
    for address in (0xD020, 0xA000, 0xE000):
        watch.add(address)
    watch.run(1)
    memory = {use.address: (use.memory, use.certain) for use in watch.uses()}
    expected = {"ram": ("RAM", True), "chips": ("chips", True), "no output": ("BASIC", True), "output": ("RAM", True),
                "characters": ("ROM", True), "unknown": (memory[SWITCH_LABELS["unknown"]][0], False), "known": ("KERNAL", True)}
    test.assertEqual(memory, {SWITCH_LABELS[name]: entry for name, entry in expected.items()})


def really_used(memory, registers, steps):
    """What the simulator sees: how often each (kind, instruction, address), each (instruction, value written), and the text of
    each instruction when it ran."""
    cpu = Cpu(memory, follow_brk=True)
    for name, value in registers.items():
        setattr(cpu, name, value)
    used, values, texts, now = collections.Counter(), collections.Counter(), collections.defaultdict(set), [None]

    def on_read(address):
        if OPCODES[memory[now[0]]].mode != "imm":                   # the value after a "#" belongs to the instruction
            used["read", now[0], address] += 1

    def on_write(address, value):
        used["write", now[0], address] += 1
        values[now[0], value] += 1

    cpu.on_read, cpu.on_write = on_read, on_write
    for _ in range(steps):
        now[0] = cpu.pc
        shown = Memory()
        shown.load(cpu.pc, bytes(memory[cpu.pc:cpu.pc + 3]))
        texts[cpu.pc].add(decode(shown, cpu.pc).text)
        cpu.step()
    return used, values, texts


def found(uses):
    """The same from a list of Use."""
    used, values = collections.Counter(), collections.Counter()
    for use in uses:
        for address, count in use.used.items():
            used[use.kind, use.address, address] += count
        for value, count in use.values.items():
            values[use.address, value] += count
    return used, values


class Names(unittest.TestCase):
    def test_memory(self):
        for address, port, kind, expected in (
                (0x1000, 7, "read", "RAM"), (0xA000, 7, "read", "BASIC"), (0xA000, 7, "write", "RAM"), (0xBFFF, 6, "read", "RAM"),
                (0xC000, 7, "read", "RAM"), (0xD000, 7, "read", "chips"), (0xD000, 5, "write", "chips"),
                (0xDFFF, 3, "read", "ROM"), (0xD000, 3, "write", "RAM"), (0xD000, 4, "read", "RAM"), (0xD000, 0, "write", "RAM"),
                (0xE000, 6, "read", "KERNAL"), (0xE000, 7, "write", "RAM"), (0xE000, 5, "read", "RAM")):
            with self.subTest(address=address, port=port, kind=kind):
                self.assertEqual(module.memory_at(address, port, kind), expected)

    def test_shortened(self):
        self.assertEqual(module.shortened([1, 2], 2), [1, 2])
        self.assertEqual(module.shortened("abcd", 2), ["a", "b", "... (2 more)"])


class Values(unittest.TestCase):
    def test_changed(self):
        """What INC and the like wrote, from the value before and the flags after: against the simulator, for all values."""
        for name in ("inc", "dec", "asl", "lsr", "rol", "ror"):
            unknown = 0
            for value in range(256):
                for carry in (0, 1):
                    cpu = Cpu()
                    cpu.load(0xC000, bytes([CODES[name, "zp"], 0x10]))
                    cpu.memory[0x10], cpu.c, cpu.pc = value, carry, 0xC000
                    cpu.step()
                    access = module._Access(1, "store", 0x10, 0xC000, bytes(cpu.memory[0xC000:0xC002]), "", 0, 0, 0, 0xFF,
                                            cpu.status, 5)
                    result = module.changed(access, value)
                    self.assertIn(result, (cpu.memory[0x10], None))
                    self.assertIsNone(module.changed(access, None))
                    unknown += result is None
            self.assertEqual(unknown, 2 * 254 if name == "rol" else 0, name)


    def test_pointer_writes(self):
        """What the opcodes that write through a pointer can write over a byte that held $13."""
        access = module._Access(1, "store", 0x10, 0xC000, b"", "", 0xF0, 0x3C, 0x01, 0xFF, 0, 5)
        expected = {0x81: {0xF0}, 0x83: {0x30}, 0x93: {0x30 & 0xC1}, 0x13: {0x26}, 0x23: {0x26, 0x27}, 0x43: {0x09},
                    0x53: {0x09}, 0x63: {0x09, 0x89}, 0xC3: {0x12}, 0xF3: {0x14}}
        for code, values in expected.items():
            self.assertEqual(module.pointer_writes(code, 0x13, access, 0xC001), values, f"${code:02x}")

    def test_unofficial_opcodes_do_not_fit(self):
        """What an unofficial opcode uses is not in the table, so it cannot be shown to fit."""
        access = module._Access(1, "load", 0xFB, 0xC000, bytes.fromhex("f4fb"), "noop $fb,x", 0, 0, 0, 0xFF, 0, 5)
        self.assertFalse(module.fits("read", access, 0))
        self.assertTrue(module.fits("read", access._replace(data=bytes.fromhex("b5fb")), 0))       # lda $fb,x


class Uses(WithFolder):
    def setUp(self):
        super().setUp()
        self.emulator = self.start()
        self.emulator.run(1)

    def everything(self, emulator):
        emulator.write(0xC000, EVERYTHING)
        emulator.write(0x30, POINTERS)
        emulator.set_registers(pc=0xC000)

    def test_against_the_simulator(self):
        self.everything(self.emulator)
        before = bytearray(self.emulator.memory())
        used, values, _ = really_used(before, {"pc": 0xC000, "i": 1}, 400)
        for exact in (True, False):
            with self.subTest(exact=exact):
                emulator = self.start()
                emulator.run(1)
                self.everything(emulator)
                watch = Watch(emulator)
                watch.add(2, 0xFFFF, exact=exact)
                self.assertEqual(watch.run(1).reason, "frames")
                uses = watch.uses()
                self.assertEqual(found(uses)[0], used)
                self.assertEqual(found(uses)[1], values)
                self.assertEqual([use.address for use in uses if not use.certain], [LABELS["itself"]])
                changed = [use for use in uses if use.address == LABELS["changed"]]
                self.assertEqual([list(use.forms) for use in changed], [[f"lda $200{at}" for at in range(1, 6)]])
                self.assertIn("lda $2001 (and 4 other forms); 5 times; frame 0; $2001-$2005", str(changed[0]))

    def test_watching_changes_nothing(self):
        plain, watched = self.start(), self.start()
        for emulator in (plain, watched):
            emulator.run(1)
            self.everything(emulator)
        watch = Watch(watched)
        watch.add(0x0000, 0xFFFF)
        self.assertEqual(plain.run(3), watch.run(3))
        watch.uses()
        for run in (plain.run, watch.run, watched.run):             # also while it goes on, and when it is over
            if run == watched.run:
                watch.stop()
                plain.run(2)
            run(2)
        self.assertEqual((plain.memory(), plain.registers(), plain.cycles(), plain.frame),
                         (watched.memory(), watched.registers(), watched.cycles(), watched.frame))
        self.assertEqual(watched.call("vice_checkpoint_list")["checkpoints"], [])
        watched.save(self.path("a.vsf"))
        with open(self.path("a.vsf.json"), encoding="utf-8") as file:
            self.assertIn('"run 7 frames"', file.read())            # the note is as if nobody had watched

    def interrupts(self, emulator, code):
        """A made-up loop with the flag I off, the RAM in place of the ROMs, and an interrupt routine at $c100."""
        emulator.write(0xC100, bytes.fromhex("48 e650 68 40"))      # pha, inc $50, pla, rti
        emulator.write(0xFFFE, b"\x00\xc1", "ram")
        emulator.write(0xDC0D, b"\x81")
        emulator.write(1, b"\x35")
        emulator.write(0xC000, code)
        emulator.set_registers(pc=0xC000, i=0, sp=0xF0)

    def test_interrupts(self):
        """The interrupt comes after each of the instructions once, also after those that use the stack."""
        code, labels = assemble(0xC000, "loop", ("pha",), ("pla",), ("jsr", "abs", "routine"), ("inc", "zp", 0x60),
                                "more", ("nop",), ("bne", "rel", "loop"), ("beq", "rel", "loop"), "routine", ("php",), ("plp",), ("rts",))
        self.emulator.cycles()
        for exact in (True, False):
            emulator = self.start()
            emulator.run(1)
            self.interrupts(emulator, code)
            if exact:                                               # fewer writes: ldx #0, dex, bne -3, jmp to the loop
                emulator.write(labels["more"], bytes.fromhex("4c00c2"))
                emulator.write(0xC200, bytes.fromhex("a200 ca d0fd 4c00c0"))
            watch = Watch(emulator)
            watch.add(0x01D0, 0x01FF, exact=exact)
            watch.add(0x0050)
            watch.add(0x0060)
            watch.add(0xFFFE, on="read")
            frames = 3 if exact else 12
            watch.run(frames)
            uses = {(use.kind, use.address): use for use in watch.uses()}
            count = emulator.read(0x50)[0]
            loops = uses["read", labels["loop"] + 5].count
            self.assertEqual((count, loops % 256), (frames - 1, emulator.read(0x60)[0]))   # the last one waits
            self.assertEqual(uses["read", None].used, {0xFFFE: count})
            self.assertEqual(uses["write", None].count, 3 * count)
            self.assertIn(uses["write", None].where, "RAM")
            self.assertEqual((uses["read", 0xC101].count, uses["write", 0xC101].count), (count, count))
            for address, each in (("loop", 1), ("routine", 1)):
                self.assertIn(uses["write", labels[address]].count - each * loops, (0, 1))
                self.assertEqual(len(uses["write", labels[address]].used), 1)
            self.assertIn(uses["write", labels["loop"] + 2].count - 2 * loops, (0, 2))
            self.assertEqual(set(uses["write", labels["loop"] + 2].values), {0xC0, 0x04})
            self.assertTrue(all(use.certain for use in uses.values()))
            if exact:
                self.assertNotIn(None, uses["write", None].values)

    def test_roms_and_chips(self):
        self.loop(self.emulator)                                    # inc $d020, lda $fb, sta $2000, jmp $c000
        watch = Watch(self.emulator)
        watch.add(0xD020)
        watch.add(0xFB)
        watch.run(1)
        uses = watch.uses()
        self.assertEqual([(use.kind, use.address, use.where, use.memory) for use in uses],
                         [("read", 0xC000, "RAM", "chips"), ("write", 0xC000, "RAM", "chips"), ("read", 0xC003, "RAM", "RAM")])
        self.assertEqual(list(uses[1].values), [None])              # a chip does not show what was written
        self.assertIn("inc $d020; ", str(uses[1]))
        self.assertTrue(str(uses[1]).endswith("$d020 (chips); values ?"))
        emulator = self.start()
        watch = Watch(emulator)
        watch.add(0xFC, on="write")
        watch.add(0xFB, on="write")
        watch.run(8)
        other, use = watch.uses()
        self.assertEqual((use.address, use.where, use.text, use.first, use.last), (0xFCEA, "KERNAL", "inc $fc", 0, 7))
        self.assertRegex(str(use), r"^write \$fcea \(KERNAL\)  inc \$fc; \d+ times; frames 0-7; \$00fc; values \$01 \$02 .*"
                                   r"\$10 \.\.\. \(\d+ more\)$")
        self.assertRegex(str(other), r"^write \$fce6 \(KERNAL\)  inc \$fb; \d+ times; frames 0-7; \$00fb; values \$01 \$02 .*")

    def test_the_memory_switch(self):
        memory_switch(self, self.emulator)

    def test_by_hand(self):
        """Looking at memory, and changing it between two runs, is not taken for the program."""
        self.loop(self.emulator)
        watch = Watch(self.emulator)
        watch.add(0x0000, 0x2FFF)
        for _ in range(3):
            watch.run(1)
            self.assertEqual(self.emulator.read(0, 2), b"\x2f\x37")
            self.emulator.write(0x2500, b"\1")
            self.emulator.write(0xD020, b"\1", "io")
        self.assertEqual({(use.kind, use.address) for use in watch.uses()}, {("read", 0xC003), ("write", 0xC005)})

    def test_a_read_breakpoint_and_a_look_by_hand(self):
        self.loop(self.emulator)
        self.emulator.breakpoint(0x0000, 0x0001, on="read")
        self.emulator.breakpoint(0x0000, 0x0001, on="write")
        self.assertEqual(self.emulator.read(0, 2), b"\x2f\x37")
        self.assertEqual(self.emulator.run(2).reason, "frames")

    def test_the_end_of_a_run(self):
        self.loop(self.emulator)
        watch = Watch(self.emulator)
        watch.add(0x2000)
        number = self.emulator.breakpoint(0xC003)
        self.assertEqual(watch.run(5), ("breakpoint", 0, 0xC003, (number,)))
        self.emulator.remove_breakpoint(number)
        self.assertEqual(watch.run(5, seconds=0).reason, "time")
        self.assertEqual(watch.run(1)[:2], ("frames", 1))
        for wrong in (0, 1.5):
            with self.assertRaisesRegex(EmulatorError, "not a number of frames"):
                watch.run(wrong)

    def test_mistakes(self):
        watch = Watch(self.emulator)
        for wrong in ({"first": 5, "last": 4}, {"first": 0x10000}, {"first": -1}, {"first": 5, "on": "run"},
                      {"first": 5, "on": ""}):
            with self.subTest(wrong), self.assertRaises(EmulatorError):
                watch.add(**wrong)
        self.assertEqual(watch.uses(), [])
        watch.add(0x2000)
        with self.assertRaisesRegex(EmulatorError, "another watch"):
            Watch(self.emulator).add(0x2000)
        watch.run(1)
        with self.assertRaisesRegex(EmulatorError, "before the first run"):
            watch.add(0x2001)
        watch.stop()
        second = Watch(self.emulator)
        second.add(0x00FB, on="write")
        second.run(1)
        self.assertEqual([use.address for use in second.uses()], [0xFCE6])

    def test_it_dies(self):
        emulator = self.start(fault="die:vice_frame_advance")
        watch = Watch(emulator)
        watch.add(0x2000)
        with self.assertRaisesRegex(EmulatorError, "ended during"):
            watch.run(3)
        with self.assertRaisesRegex(EmulatorError, "cannot be used any more"):
            watch.uses()


# A made-up program that calls the KERNAL to load a file, with its name at $c080
def load_program(secondary=1, device=8):
    """lda #secondary, sta $b9, and so on, then ldx #$00, ldy #$40, lda #0, jsr $ffd5, and a loop"""
    return assemble(0xC000, *(item for address, value in ((0xB9, secondary), (0xBA, device), (0xB7, 3), (0xBB, 0x80), (0xBC, 0xC0))
                              for item in (("lda", "imm", value), ("sta", "zp", address))),
                    ("ldx", "imm", 0x00), ("ldy", "imm", 0x40), ("lda", "imm", 0), "call", ("jsr", "abs", 0xFFD5),
                    "end", ("jmp", "abs", "end"))


class Sure(WithFolder):
    """What is shown without the mark (?) is right; values that are not known are None."""

    def watch(self, code, address, exact=False, last=None, on="read write", **registers):
        emulator = self.start()
        emulator.write(0xC000, bytes.fromhex(code))
        emulator.set_registers(pc=0xC000, **registers)
        watch = Watch(emulator)
        watch.add(address, last, on, exact)
        return emulator, watch

    def test_a_pointer_after_a_shift(self):
        """LDA ($fb),Y reads $fc as a pointer, not as the value that it loads into A, so the INC after it is not known."""
        # lda #$c4, sta $fc, lda #0, sta $fb, tay, sec, rol $fc, lda ($fb),y, inc $fc, jmp *
        emulator, watch = self.watch("a9c4 85fc a900 85fb a8 38 26fc b1fb e6fc 4c10c0", 0xFC)
        watch.run(1)
        increment, = (use for use in watch.uses() if use.text == "inc $fc" and use.kind == "write")
        self.assertEqual(list(increment.values), [None])
        self.assertEqual(emulator.read(0xFC)[0], 0x8A)

    def test_under_a_rom(self):
        """INC reads the ROM and writes to the RAM below it."""
        for exact in (False, True):
            emulator, watch = self.watch("ee00e0 4c03c0", 0xE000, exact)           # inc $e000, jmp *
            watch.run(1)
            read, write = watch.uses()
            self.assertEqual((read.memory, write.memory, list(write.values)), ("KERNAL", "RAM", [0xEB]))
            self.assertEqual((emulator.read(0xE000, bank="rom"), emulator.read(0xE000, bank="ram")), (b"\xea", b"\xeb"))

    def test_an_instruction_that_overwrites_itself(self):
        """STA becomes STX: the mark, and the value from what was there before."""
        for address, last in ((0xC004, None), (0xC100, None), (0x0002, 0xFFFF)):
            with self.subTest(address=address):
                # lda #$8e, ldx #5, sta *, jmp *
                emulator, watch = self.watch("a98e a205 8d04c0 4c07c0", address, last=last)
                watch.run(1)
                written = [use for use in watch.uses() if use.address == 0xC004]
                if address == 0xC100:
                    self.assertEqual(written, [])
                    continue
                self.assertEqual([(use.text, use.certain, list(use.values)) for use in written], [("stx $c004", False, [0x8E])])

    def test_through_a_pointer_where_nobody_looks(self):
        """STA ($fb),Y writes $b1 over its own opcode, so it looks like LDA ($fb),Y. Only the pointer is watched."""
        for target, certain in ((0xC004, False), (0x2000, True)):
            for on in ("read write", "read"):
                with self.subTest(target=target, on=on):
                    # lda #$b1, ldy #0, sta ($fb),y, jmp *
                    emulator, watch = self.watch("a9b1 a000 91fb 4c06c0", 0xFB, on=on)
                    emulator.write(0xFB, target.to_bytes(2, "little"))
                    watch.run(1)
                    use, = watch.uses()
                    self.assertEqual((use.text, use.certain), ("sta ($fb),y" if certain else "lda ($fb),y", certain))

    def test_an_unofficial_opcode_through_a_pointer_where_nobody_looks(self):
        """SLO ($fb),Y shifts its own opcode $13 to $26, so it looks like ROL $fb. The stand-in cannot run unofficial opcodes,
        so the watch is shown what VICE shows."""
        _, watch = self.watch("ea", 0xFB, on="read")
        rol = module._Access(0, "load", 0xFB, 0xC00A, bytes.fromhex("26fb"), "rol $fb", 0x0A, 0, 0, 0xFF, 0, 5)
        self.assertTrue(watch._unseen(rol, {0xFB}))
        self.assertFalse(watch._unseen(rol._replace(used=0x10), {0x10}))       # the pointer was not what it read
        # An operand: STA ($fb),Y wrote $fc over its own $fb, through the pointer at $fb
        self.assertTrue(watch._unseen(rol._replace(data=bytes.fromhex("91fc"), a=0xFC), {0xFB}))

    def test_code_in_a_rom_cannot_have_changed(self):
        """PHA in the KERNAL, with A holding its opcode: a write through a pointer goes to the RAM below, not over it."""
        _, watch = self.watch("ea", 0x01F0, on="write")
        pha = module._Access(0, "store", 0x01F0, 0xFF48, b"\x48", "pha", 0x48, 0, 0, 0xEF, 0, 5)
        self.assertFalse(watch._unseen(pha, set()))
        self.assertTrue(watch._unseen(pha._replace(pc=0xC048), set()))         # in the RAM it may have

    def test_the_memory_switch_after_a_shift(self):
        """After ROL $01, which bits are there is not known, also not after a write to $00."""
        # clc, rol $01, lda #$2f, sta $00, lda $a000, jmp *
        emulator, watch = self.watch("18 2601 a92f 8500 ad00a0 4c0ac0", 0xA000, on="read")
        watch.run(1)
        use, = watch.uses()
        self.assertEqual((use.memory, use.certain), ("BASIC", False))
        self.assertEqual(emulator.read(0xA000), emulator.read(0xA000, bank="ram"))     # it was the RAM

    def test_the_memory_switch_by_hand(self):
        emulator, watch = self.watch("ad00a0 4c00c0", 0xA000, on="read")           # lda $a000, jmp $c000
        watch.run(1)
        emulator.write(1, b"\x36")                                                 # BASIC is switched off
        watch.run(2)
        lines = [(use.memory, use.first, use.last, use.certain) for use in watch.uses()]
        self.assertIn(("RAM", 1, 2, True), lines)
        self.assertTrue(all(not certain or (memory, last) == ("BASIC", 0) or (memory, first) == ("RAM", 1)
                            for memory, first, last, certain in lines), lines)

    def test_registers_changed_at_a_stop(self):
        """VICE logs the last instruction before a stop only when the machine goes on, with the registers that it has then."""
        emulator, watch = self.watch("a905 8d0020 4c05c0", 0x2000)                # lda #5, sta $2000, jmp *
        watch._learn_numbers()                                                     # as run() does
        emulator.step(2)
        emulator.set_registers(a=0x77)
        watch._learn_numbers()
        emulator.step(1)
        use, = watch.uses()
        self.assertEqual((list(use.values), use.certain), ([None], False))


class RandomCode:
    """Random code that uses pointers, shifts, $0000 and $0001, addresses under the ROMs and itself, in an emulator that is
    watched. What really happened is seen by stepping another one, with the hooks of c64re.cpu."""

    CHIPS_OK = (range(0xD800, 0xDC00), range(0xD020, 0xD02F))       # chips that may be used: the colours

    def area(self, address, lines, kind="read"):
        return module.memory_at(address, lines, kind)

    def view(self, ram, port):
        """Memory as the processor sees it."""
        lines, view = (port[1] | ~port[0]) & 7, bytearray(ram)
        view[0:2] = port
        if lines & 3 == 3:
            view[0xA000:0xC000] = self.rom[0:0x2000]
        if lines & 2:
            view[0xE000:] = self.rom[0x4000:]
        if lines & 3 and not lines & 4:
            view[0xD000:0xE000] = self.rom[0x3000:0x4000]
        return view, lines

    def code(self, rng, start, pointers, data):
        codes, code = {(opcode.mnemonic, opcode.mode): number for number, opcode in OPCODES.items()}, bytearray()
        anything = [number for number, opcode in OPCODES.items() if opcode.mnemonic not in ("brk", "jmp", "jsr", "rts", "rti")]
        while len(code) < rng.randint(6, 30):
            here, kind = start + len(code), rng.random()
            if kind < 0.12:
                name = rng.choice(["inc", "dec", "asl", "lsr", "rol", "ror"])
                code += bytes([codes[name, "zp"], rng.choice([*pointers, 1, 0])])
            elif kind < 0.25:
                name = rng.choice(["inc", "dec", "asl", "lsr", "rol", "ror", "sta", "lda"])
                address = rng.choice([0xA000, 0xE000, 0xD800, start, here, here + 1, data, 0x0100 + rng.randrange(256)])
                code += bytes([codes[name, rng.choice(["abs", "abx"])]]) + address.to_bytes(2, "little")
            elif kind < 0.45:
                name, mode = rng.choice(["lda", "sta", "sta", "adc", "cmp"]), rng.choice(["izx", "izy", "izy"])
                code += bytes([codes[name, mode], rng.choice(pointers)])
            elif kind < 0.55:
                code += bytes([codes[rng.choice(["lda", "ldx", "ldy"]), "imm"],
                               rng.choice([0x2F, 0x37, 0x36, 0x35, 0x34, 0x30, rng.randrange(256), rng.choice(list(OPCODES))])])
            elif kind < 0.65:
                code += bytes([codes[rng.choice(["sta", "stx", "sty"]), "zp"], rng.choice([0, 1, 1, *pointers])])
            elif kind < 0.72:
                code += bytes([codes[rng.choice(["pha", "pla", "php", "tax", "tay", "txa", "inx", "iny", "sec"]), "imp"]])
            else:
                number = rng.choice(anything)
                code += bytes([number]) + bytes(rng.choice([*pointers, rng.randrange(256)])
                                                for _ in range(OPCODES[number].length - 1))
        return bytes(code)

    def truth(self, emulator, ram, limit):
        """Step the emulator, and return what each instruction really did, and the addresses of the instructions."""
        uses, places = [], [emulator.registers().pc]
        for step in range(limit):
            port, registers = emulator.read(0, 2), emulator.registers()
            view, lines = self.view(ram, port)
            pc = registers.pc
            if not 2 <= pc < 0xFFFD or "chips" in (self.area(pc, lines), self.area(pc + 2, lines)) or view[pc] in (0, None) \
                    or view[pc] not in OPCODES:
                break
            cpu, used = Cpu(view), []
            for name, value in registers._asdict().items():
                setattr(cpu, name, value)
            immediate = OPCODES[view[pc]].mode == "imm"
            cpu.on_read = lambda address: None if immediate else used.append(("read", address, None))
            cpu.on_write = lambda address, value: used.append(("write", address, value))
            shown = Memory()
            shown.load(pc, bytes(view[pc:pc + 3]))
            text = decode(shown, pc).text
            cpu.step()
            chips = [kind for kind, address, _ in used if self.area(address, lines, kind) == "chips"]
            if any(self.area(address, lines, kind) == "chips" and not any(address in part for part in self.CHIPS_OK)
                   for kind, address, _ in used):
                break
            after = emulator.step()                                 # what the simulator read from a chip is not known
            if "read" not in chips and after != Registers(*(getattr(cpu, name) for name in Registers._fields)):
                raise AssertionError(f"the simulator and the emulator differ after {text} at ${pc:04x}")
            for kind, address, value in used:
                memory = self.area(address, lines, kind)
                uses.append((step, kind, address, pc, self.area(pc, lines), memory, value, text))
                if kind == "write" and memory == "RAM" and address > 1:
                    ram[address] = value
            places.append(cpu.pc)
        return uses, places

    def compare(self, watched, stepped, cases, seed):
        """Returns how many values were not known, of how many."""
        rng, self.rom = random.Random(seed), watched.read(0xA000, 0x6000, "rom")
        ram = bytearray(rng.choices(list(OPCODES), k=65536))
        for emulator in (watched, stepped):
            emulator.write(0, b"\x2f\x37")
            emulator.write(2, bytes(ram[2:]), "ram")
        unknown = values = marked = counted = 0
        for case in range(cases):
            start = rng.choice([rng.randrange(0x0200, 0x9F00), rng.randrange(0xC000, 0xCF00), rng.randrange(0xA000, 0xBF00),
                                rng.randrange(0xE000, 0xFF00), rng.randrange(0x40, 0xC0), rng.randrange(0x0100, 0x01E0)])
            pointers, data = [rng.randrange(2, 0xFE) for _ in range(2)], rng.randrange(0x0200, 0x9000)
            code = self.code(rng, start, pointers, data)
            for pointer in pointers:
                target = rng.choice([data, start, start + rng.randrange(len(code)), 0xA000, 0xE000, 0, 1]) - rng.choice([0, 1])
                ram[pointer:pointer + 2] = (target & 0xFFFF).to_bytes(2, "little")
            ram[start:start + len(code)] = code
            port = bytes([rng.choice([0x2F] * 6 + [0x2E, 0x28, 0x00]), rng.choice([0x37] * 4 + [0x36, 0x35, 0x34, 0x33, 0x30])])
            registers = {"pc": start, "a": rng.choice([rng.randrange(256), 0x91, 0xB1]),
                         "x": rng.choice([0, 1, rng.randrange(256)]), "y": rng.choice([0, 1, rng.randrange(256)]),
                         "sp": rng.randrange(256),
                         **{name: rng.randrange(2) for name in "nvzc"}, "d": 0, "i": 1}
            for emulator in (watched, stepped):
                emulator.write(0, b"\x2f\x37")
                for address in (*pointers, start):
                    emulator.write(address, bytes(ram[address:address + (len(code) if address == start else 2)]), "ram")
                emulator.write(1, port[1:])
                emulator.write(0, port[:1])
                emulator.set_registers(**registers)
            watch, wanted = Watch(watched), set()
            on = rng.choice(["read write", "read write", "read", "write"])
            parts = [(2, 0xFFFF)] if rng.random() < 0.3 else [rng.choice(
                [(pointers[0], pointers[0]), (pointers[0], pointers[0] + 1), (start, start + len(code)), (data, data),
                 (0xA000, 0xA000), (0xE000, 0xE010), (1, 1), (0, 1), (0x0100, 0x01FF), (0xD800, 0xDBFF)])
                for _ in range(rng.randint(1, 3))]
            exact = case % 2 == 1
            for first, last in parts:
                watch.add(first, last, on, exact)
                wanted |= set(range(first, last + 1))
            watch._learn_numbers()                                  # as run() does
            uses, places = self.truth(stepped, ram, rng.randint(2, 40))
            last_step = len(places) - 2
            if len(places) > 1 and not exact:
                watched.step(len(places) - 1)
            elif len(places) > 1:                                   # through the watch, which stops at each write
                number = watched.breakpoint(places[-1])             # where it stands, it counts only the next time
                for _ in range(places[1:].count(places[-1])):
                    self.assertEqual(watch.run(20).reason, "breakpoint", f"case {case}")
                watched.remove_breakpoint(number)
            found = watch.uses()
            watch.stop()
            really, all_uses = collections.Counter(), collections.Counter()
            for step, kind, address, pc, where, memory, value, text in uses:
                if address in wanted and kind in on:
                    group = kind, pc, where, memory
                    really.update([("text", group, text), ("used", group, address), ("value", group, value)])
                    all_uses[kind, pc, address, step == last_step] += 1
            seen = collections.Counter()
            for use in found:
                group = use.kind, use.address, use.where, use.memory
                counted += use.count
                marked += 0 if use.certain else use.count
                values += sum(use.values.values())
                unknown += use.values.get(None, 0)
                for address, count in use.used.items():
                    seen[use.kind, use.address, address] += count
                for what, items in (("text", use.forms), ("used", use.used), ("value", use.values)):
                    for item, count in items.items():
                        if use.certain and item is not None and really[what, group, item] < count:
                            raise AssertionError(f"case {case}: {use}")
            for kind, pc, address in {key[:3] for key in all_uses} | set(seen):    # every use, also with the mark
                surely, perhaps = (all_uses[kind, pc, address, last] for last in (False, True))
                self.assertIn(seen[kind, pc, address] - surely, range(perhaps + 1),
                              f"case {case}: {kind} at ${pc:04x} of ${address:04x}")
            self.assertEqual(stepped.read(2, 0xFFFE, "ram"), ram[2:], f"case {case}")
        self.assertEqual(watched.read(2, 0xFFFE, "ram"), ram[2:])
        self.assertLess(marked, counted // 8)
        self.assertLess(unknown, values // 3)
        return unknown, values


class RandomCodeInTheStandIn(RandomCode, WithFolder):
    def test_random_code(self):
        self.compare(self.start(), self.start(), max(CASES // 30, 10), 3)


class Loads(WithFolder):
    def watch(self, code, loaders=(), frames=2, more=()):
        emulator = self.start()
        emulator.run(1)
        emulator.write(0xC000, code)
        emulator.write(0xC080, b"ABC")
        for address, data in more:
            emulator.write(address, data)
        emulator.set_registers(pc=0xC000)
        watch = Watch(emulator)
        watch.add_loads(loaders)
        watch.run(frames)
        return watch

    def test_the_kernal(self):
        code, labels = load_program()
        load, = self.watch(code).loads
        self.assertEqual((load.loader, load.frame, load.end, load.caller, load.where), ("KERNAL", 0, 0, labels["call"], "RAM"))
        self.assertEqual(load.details, {"name": "abc", "device": 8, "secondary": 1, "start": 0x2000, "after": 0x2002,
                                        "error": None})
        self.assertEqual(str(load), f'KERNAL: "abc", device 8, secondary 1, start $2000, after $2002; from ${labels["call"]:04x}; '
                                    "frames 0-0")
        load, = self.watch(load_program(secondary=0)[0]).loads
        self.assertEqual(load.details["start"], 0x4000)             # what the program asked for
        load, = self.watch(load_program(device=1)[0]).loads
        self.assertIsNone(load.details["start"])                    # not known for the tape

    def test_nothing_is_left_behind(self):
        watch = self.watch(load_program()[0])
        self.assertEqual(len(watch.emulator.call("vice_checkpoint_list")["checkpoints"]), 1)
        watch.stop()
        self.assertEqual(watch.emulator.call("vice_checkpoint_list")["checkpoints"], [])
        self.assertEqual(len(watch.loads), 1)

    def test_other_code_at_the_same_address(self):
        """With the KERNAL switched off, $ffd5 is not its routine."""
        code, _ = assemble(0xC000, ("lda", "imm", 0x35), ("sta", "zp", 1), ("jsr", "abs", 0xFFD5), "end", ("jmp", "abs", "end"))
        self.assertEqual(self.watch(code, more=[(0xFFD5, b"\x60")]).loads, [])

    def test_the_games_own(self):
        """The loaders of the example, in made-up code. One ends with RTS, the other one at an address."""
        loader = bytes.fromhex("8d80c1 8604 a910 8505 a907 60")     # sta $c180, stx $04, lda #$10, sta $05, lda #7, rts
        code, labels = assemble(
            0xC000, ("lda", "imm", 17), ("sta", "zp", 2), ("lda", "imm", 3), ("sta", "zp", 3), ("jsr", "abs", 0xC100),
            "first", ("lda", "imm", 0x8D), ("sta", "abs", 0xC100), ("lda", "imm", 1), ("ldx", "imm", 0x80),
            ("ldy", "imm", 0x20), "second", ("jsr", "abs", 0xC100), ("jmp", "abs", 0xC200))
        watch = self.watch(code, read_loaders(LOADERS), more=[
            (0xC100, b"\x60" + loader[1:]), (0xC200, bytes.fromhex("4c1ac2")), (0xC21A, bytes.fromhex("4c1ac2")), (0xC220, b"A")])
        one, two = watch.loads                                      # the first call was before the loader was there
        self.assertEqual((one.loader, one.caller, one.end), ("sectors", labels["second"], 0))
        self.assertEqual(one.details, {"track": 17, "sector": 3, "side": 1, "to": 0x2080, "status": 7, "last": 0x1080})
        self.assertEqual((two.loader, two.caller, two.end, two.details), ("end of a side", None, 0, {"side": '"a"'}))
        self.assertIn('end of a side: side "a"; not from a JSR', str(two))

    def test_one_that_does_not_come_back(self):
        code, _ = assemble(0xC000, ("jsr", "abs", 0xC200))
        load, = self.watch(code, read_loaders(LOADERS), more=[(0xC200, bytes.fromhex("4c00c3")),
                                                              (0xC300, bytes.fromhex("4c00c3"))]).loads
        self.assertIsNone(load.end)
        self.assertIn("frame 0, did not return", str(load))

    def test_mistakes_in_the_file(self):
        start = "[a]\nstart = c100\n"
        for text, message in (("", "no loader in it"), ("start = 5", "no section"), ("[a]\n", "\"start\" is missing"),
                              (start + "stop = 5", "unknown entry: stop"), ("[a]\nstart = xyz", "\\[a\\]: not a hexadecimal"),
                              (start + "end = back", "not a hexadecimal"), (start + "code = 8", "non-hexadecimal|fromhex"),
                              (start + "at start = x", "cannot understand \"x\""),
                              (start + "at end = t: text c000", "cannot understand"),
                              (start + "at end = t: text c000 0", "cannot understand"),
                              (start + "at end = t: b", "cannot understand")):
            with self.subTest(text), self.assertRaisesRegex(EmulatorError, message):
                read_loaders(self.path("bad.ini", text.encode()))


class Changes(WithFolder):
    def test_steady(self):
        for values, by, every, expected in (
                ((1, 2, 3, 4), 1, 1, True), ((254, 255, 0, 1), 1, 1, True), ((4, 3, 2, 1), -1, 1, True), ((1, 2, 2, 3), 1, 1, False),
                ((1, 3, 5, 7), 1, 1, False), ((1, 3, 5, 7), 2, 1, True), ((1, 1, 1, 1), 1, 1, False),
                ((1, 1, 2, 2, 3, 3), 1, 2, True), ((1, 2, 2, 3, 3, 4), 1, 2, True), ((1, 1, 1, 1, 2, 2, 3), 1, 2, False),
                ((1, 1, 2, 2, 3, 3, 3, 3), 1, 2, False), ((1, 1, 2, 2, 2, 3), 1, 2, False), ((1, 1, 1, 2, 2, 2), 1, 3, False)):
            with self.subTest(values=values, by=by, every=every):
                self.assertEqual(steady(by, every)(values), expected)
        for wrong in ((0, 1), (256, 1), (1, 0)):
            with self.assertRaises(EmulatorError):
                steady(*wrong)

    def test_one_sample_at_a_time(self):
        """SteadyChanges finds what matching() with steady() finds, without keeping the samples."""
        generator, total = random.Random(64), 0
        for by, every in ((1, 1), (-1, 1), (2, 1), (1, 2), (3, 3)):
            for _ in range(30):
                count = generator.randrange(1, 12)
                memories = [bytearray(generator.randbytes(600))]
                for at in range(1, count):
                    memory = bytearray(memories[-1])
                    for address in range(600):
                        kind = address % 7
                        if kind < 3 and at % every == address % every:
                            memory[address] = (memory[address] + by) % 256
                        elif kind == 3 and generator.random() < 0.3:
                            memory[address] = generator.randrange(256)
                        elif kind == 4 and at % every == 0 and generator.random() < 0.9:
                            memory[address] = (memory[address] + by) % 256
                    memories.append(memory)
                changes = SteadyChanges(by, every)
                for memory in memories:
                    changes.add(memory)
                with self.subTest(by=by, every=every, count=count):
                    self.assertEqual(changes.found(), matching(memories, steady(by, every)))
                    total += len(changes.found())
                    self.assertEqual((changes.first, changes.last, changes.samples),
                                     (bytes(memories[0]), bytes(memories[-1]), count))
        self.assertGreater(total, 1000)
        self.assertEqual(SteadyChanges().found(), [])

    def test_matching(self):
        memories = [bytes([1, 5, 9]), bytes([2, 5, 8]), bytes([3, 5, 8])]
        self.assertEqual(matching(memories, steady()), [0])
        self.assertEqual(matching(memories, lambda values: values[-1] < values[0]), [2])


class CommandLine(WithFolder):
    def run_it(self, command, *words):
        self.path("test.ini", f"[emulator]\nprogram = {ROOT}/tests/fakevice.py\ndisplay = none\n".encode())
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            status = module.main([command, self.path("test.ini"), *words])
        return status, output.getvalue(), errors.getvalue()

    def snapshot(self, code):
        emulator = self.start()
        emulator.run(1)
        emulator.write(0xC000, code)
        emulator.write(0xC080, b"ABC")
        emulator.set_registers(pc=0xC000)
        emulator.save(self.path("a.vsf"))
        emulator.stop()
        return self.path("a.vsf")

    def test_a_log_that_cannot_be_read(self):
        """Another version of VICE that writes its log a little differently must not look like "nothing uses this"."""
        self.path("other.ini", f"[emulator]\nprogram = {ROOT}/tests/fakevice.py\ndisplay = none\n"
                               f"arguments = -fakefault otherlog\n".encode())
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            status = module.main(["uses", self.path("other.ini"), "--frames", "3", "00fb-00fc"])
        self.assertEqual(status, 1, output.getvalue())
        self.assertIn("error: VICE's monitor log has a line that c64re.watch cannot read", errors.getvalue())

    def test_uses(self):
        status, output, errors = self.run_it("uses", "--frames", "3", "--from", "1", "00fb-00fc", "--on", "write")
        self.assertEqual((status, errors), (0, ""))
        lines = output.splitlines()
        self.assertTrue(lines[0].startswith("write $fce6 (KERNAL)  inc $fb; "))
        self.assertTrue(lines[1].startswith("write $fcea (KERNAL)  inc $fc; "))
        self.assertEqual(lines[2], "2 instructions in 2 frames; frame 0 of the watch is frame 1")
        disk = self.path("one.g64", b"one")
        script = Script(snapshot=self.snapshot(LOOP))
        script.disk("one", disk)
        script.insert(0, "one")
        script.end(2)
        script.save(self.path("script.txt"))
        words = ["2000", "--script", self.path("script.txt"), "--snapshot", self.path("a.vsf"), "--exact"]
        status, output, errors = self.run_it("uses", *words, "--disk", f"one={disk}")
        self.assertEqual((status, errors), (0, ""))
        self.assertIn("sta $2000; ", output)
        self.assertEqual(output.splitlines()[-2:], [
            "1 instruction in 2 frames",
            '"times" counts the bytes read or written: one JSR writes 2. (?) marks what may be wrong, ? a value that is '
            'not known.'])
        for wrong in ([*words], [*words, "--disk", disk], ["2000", "--frames", "2", "--from", "2"],
                      ["2000", "--frames", "2", "--disk", disk, "--disk", disk]):
            self.assertEqual(self.run_it("uses", *wrong)[0], 1)

    def test_loads_and_changes(self):
        snapshot = self.snapshot(load_program()[0])
        status, output, errors = self.run_it("loads", "--frames", "2", "--snapshot", snapshot, "--loaders", LOADERS)
        self.assertEqual((status, errors), (0, ""))
        self.assertIn('KERNAL: "abc", device 8', output)
        self.assertEqual(output.splitlines()[-1], "1 load in 2 frames")
        emulator = self.start()                                     # an interrupt that counts frames in $50
        emulator.run(1)
        Uses.interrupts(self, emulator, bytes.fromhex("4c00c0"))
        os.unlink(self.path("a.vsf"))
        os.unlink(self.path("a.vsf.json"))
        emulator.save(self.path("a.vsf"))
        status, output, errors = self.run_it("changes", "--frames", "6", "--from", "1", "--snapshot", self.path("a.vsf"))
        self.assertEqual((status, errors), (0, ""))
        self.assertEqual(output, "$0050  from $00 to $05\n1 byte changed by 1 in every 1 frame, in 5 frames\n")


class WithTheRealEmulator(WithVice):
    def test_everything_against_the_simulator(self):
        emulator = self.start()
        emulator.run(START)
        emulator.write(0xC000, EVERYTHING)
        emulator.write(0x30, POINTERS)
        emulator.write(0x01F0, bytes(16))
        emulator.set_registers(pc=0xC000, i=1, c=0, d=0)
        registers = emulator.registers()._asdict()
        used, values, _ = really_used(bytearray(emulator.memory()), registers, 400)
        watch = Watch(emulator)
        watch.add(2, 0xFFFF)
        watch.run(1)
        uses = watch.uses()
        self.assertEqual(found(uses), (used, values))
        self.assertEqual([use.address for use in uses if not use.certain], [LABELS["itself"]])

    def test_random_code_against_the_simulator(self):
        rng = random.Random(64)
        emulator = test_vice.TheSimulator.bare_machine(self)
        compared, uncertain, known = 0, 0, 0
        for case in range(CASES):
            if case % 50 == 0:
                memory = bytearray(rng.choices(list(OPCODES), k=65536))
                memory[0:2] = b"\x2f\x30"
                emulator.write(2, memory[2:])
            start = rng.randrange(0x0100, 0x0200) if rng.random() < 0.2 else rng.randrange(2, 65536)
            registers = {"pc": start, **{name: rng.randrange(256) for name in ("a", "x", "y", "sp")},
                         **{name: rng.randrange(2) for name in "nvdizc"}}
            steps = test_vice.TheSimulator.how_far(self, memory, registers, rng.randint(1, 80))
            if not steps:
                continue
            emulator.set_registers(**registers)
            used, values, texts = really_used(bytearray(memory), registers, steps - 1)     # the last one may be missing
            really_used(memory, registers, steps)
            watch = Watch(emulator)
            watch.add(0x0000, 0xFFFF)
            watch._learn_numbers()                                  # as run() does
            emulator.step(steps)
            uses = watch.uses()
            watch.stop()
            self.assertEqual(found(uses)[0], used, f"case {case}: {registers}")
            for (address, value), count in found(uses)[1].items():
                if value is not None:
                    self.assertGreaterEqual(values[address, value], count, f"case {case}: {registers}")
                    known += count
            doubtful = {address for use in uses if use.kind == "write" and None in use.values
                        and (use.text[:3] in ("rol", "brk") or not use.certain) for address in use.used}
            for use in uses:
                if None in use.values:                              # the value before it was not known either
                    self.assertTrue(doubtful & set(use.used), f"case {case}: {registers}, {use}")
                compared += use.count
                uncertain += not use.certain
                if use.certain:
                    self.assertLessEqual(set(use.forms), texts[use.address], f"case {case}: {registers}")
        self.assertEqual(emulator.read(2, 65534, "ram"), memory[2:])
        if CASES >= 100:
            self.assertGreater(compared, 3000)
            self.assertGreater(known, 500)
        self.assertLess(uncertain, compared // 50)

    def test_random_code_with_all_that_is_sure(self):
        """With and without stops at each write."""
        RandomCode.compare(self, test_vice.TheSimulator.bare_machine(self), test_vice.TheSimulator.bare_machine(self),
                           CASES * 2, 64)

    view, area, code, truth, CHIPS_OK = (RandomCode.view, RandomCode.area, RandomCode.code, RandomCode.truth,
                                         RandomCode.CHIPS_OK)

    def test_unofficial_opcodes(self):
        """ISC ($fb),Y that makes itself NOOP $fb,X, SLO ($fb),Y that makes itself ROL $fb, and LAX $fb that stays: each has
        the mark, because what an unofficial opcode uses is not known here."""
        for code, shown in (("f3fb", "noop $fb,x"), ("13fb", "rol $fb"), ("a7fb", "lax $fb")):
            with self.subTest(shown):
                emulator = self.start()
                emulator.run(START)
                # lda #$0a, sta $fb, lda #$c0, sta $fc, ldy #0, the opcode at $c00a, jmp *
                emulator.write(0xC000, bytes.fromhex(f"a90a85fba9c085fca000{code}4c0cc0"))
                emulator.set_registers(pc=0xC000)
                watch = Watch(emulator)
                watch.add(0xFB, on="read")
                watch.run(1)
                use, = (use for use in watch.uses() if use.address == 0xC00A)
                self.assertEqual((use.text, use.certain), (shown, False))

    def test_code_in_the_rom_that_pushes_its_own_opcode(self):
        """PHA at $ff48 in the KERNAL, when A happens to hold $48, its own opcode: no mark, and the value is known."""
        for value in (0x47, 0x48):
            emulator = self.start()
            emulator.run(START)
            emulator.write(0xC000, bytes([0xA9, value, 0x58, 0x4C, 0x03, 0xC0]))     # lda #value, cli, jmp *
            emulator.set_registers(pc=0xC000)
            watch = Watch(emulator)
            watch.add(0x0100, 0x01FF, on="write")
            watch.run(3)
            use, = (use for use in watch.uses() if use.address == 0xFF48)
            self.assertEqual((use.text, use.certain, list(use.values)), ("pha", True, [value]))

    def test_the_memory_switch(self):
        emulator = self.start()
        emulator.run(START)
        rom = emulator.read(0xA000, bank="rom") + b"\x99" + emulator.read(0xD020, bank="rom")
        memory_switch(self, emulator)
        self.assertEqual(emulator.read(0x70, 3), rom)               # what the program itself found there

    def test_a_look_by_hand(self):
        """Reading the memory switch and writing by hand are not taken for uses by the program."""
        emulator = self.start()
        emulator.run(START)
        emulator.write(0xC000, bytes.fromhex("78 a501 8d0020 4c01c0"))      # sei, lda $01, sta $2000, jmp back
        emulator.set_registers(pc=0xC000)
        numbers = [emulator.breakpoint(0x0000, 0x0001, on="read", condition="A == $12"), emulator.breakpoint(0x3000, on="write")]
        self.assertEqual(emulator.read(0, 2), b"\x2f\x37")
        self.assertEqual(emulator.run(1).reason, "frames")
        for number in numbers:
            emulator.remove_breakpoint(number)
        watch = Watch(emulator)
        watch.add(0x0000, 0x2FFF)
        for _ in range(3):
            watch.run(1)
            emulator.read(0, 2)
            emulator.write(0x2100, b"\1")
            emulator.write(0xD020, b"\1", "io")
            emulator.picture()
        self.assertEqual([(use.kind, use.address) for use in watch.uses()], [("read", 0xC001), ("write", 0xC003)])

    simulator = staticmethod(test_vice.TheSimulator.simulator)

    def interrupted(self, emulator):
        """A loop with the RAM in place of the ROMs, and two timers: one interrupts every 331 cycles, the other one every 1009
        cycles with an NMI. So they come after every instruction, also after those that use the stack, and after jumps. The
        routines and the loop count how often they ran, with two bytes each."""
        count = (lambda at, name: [("inc", "zp", at), ("bne", "rel", name), ("inc", "zp", at + 1), name])
        code, labels = assemble(
            0xC000, ("sei",), ("ldx", "imm", 0xFF), ("txs",), ("lda", "imm", 0x7F), ("sta", "abs", 0xDC0D), ("sta", "abs", 0xDD0D),
            ("lda", "abs", 0xDC0D), ("lda", "abs", 0xDD0D), ("lda", "imm", 0x35), ("sta", "zp", 1),
            ("lda", "imm", 331 & 255), ("sta", "abs", 0xDC04), ("lda", "imm", 331 >> 8), ("sta", "abs", 0xDC05),
            ("lda", "imm", 1009 & 255), ("sta", "abs", 0xDD04), ("lda", "imm", 1009 >> 8), ("sta", "abs", 0xDD05),
            ("lda", "imm", 0x81), ("sta", "abs", 0xDC0D), ("sta", "abs", 0xDD0D), ("lda", "imm", 0x11), ("sta", "abs", 0xDC0E),
            ("sta", "abs", 0xDD0E), ("cli",),
            "loop", ("pha",), ("php",), ("jsr", "abs", "routine"), ("plp",), ("pla",), ("sta", "izy", 0x30),
            ("inc", "abs", ("changed", 1)), "changed", ("sta", "abx", 0x2000), ("bit", "zp", 0x60), ("bvc", "rel", "there"),
            "there", *count(0x54, "counted"), ("jmp", "abs", "loop"),
            "routine", ("tya",), ("pha",), ("pla",), ("rts",),
            "irq", ("pha",), ("lda", "abs", 0xDC0D), *count(0x50, "irq counted"), ("pla",), ("rti",),
            "nmi", ("pha",), ("lda", "abs", 0xDD0D), *count(0x52, "nmi counted"), ("pla",), ("rti",))
        emulator.write(0xC000, code)
        emulator.write(0x30, POINTERS)
        emulator.write(0x50, bytes(16))
        emulator.write(0xFFFA, labels["nmi"].to_bytes(2, "little") + bytes(2) + labels["irq"].to_bytes(2, "little"), "ram")
        emulator.set_registers(pc=0xC000, y=3, x=0)
        return labels

    def test_interrupts_at_every_place(self):
        plain = self.start()
        plain.run(START)
        self.interrupted(plain)
        plain.run(40)
        expected = (state(plain), plain.picture())
        emulator = self.start()
        emulator.run(START)
        labels = self.interrupted(emulator)
        watch = Watch(emulator)
        watch.add(0x0000, 0xFFFF)
        watch.run(40)
        uses = {(use.kind, use.address): use for use in watch.uses()}
        self.assertEqual((state(emulator), emulator.picture()), expected)       # watching changed nothing, cycles included
        irqs, nmis, loops = (int.from_bytes(emulator.read(at, 2), "little") for at in (0x50, 0x52, 0x54))
        self.assertGreater(irqs, 1500)
        self.assertGreater(nmis, 500)
        self.assertEqual([use for use in uses.values() if not use.certain], [])
        taken = uses["read", None]
        for address, count in ((0xFFFE, irqs), (0xFFFA, nmis)):     # the last one may not have counted itself yet
            self.assertIn(taken.used[address] - count, (0, 1))
            self.assertEqual(taken.used[address], taken.used[address + 1])
        self.assertEqual(uses["write", None].count, 3 * (taken.used[0xFFFE] + taken.used[0xFFFA]))
        loop = labels["loop"]
        for at, kind, each in ((loop, "write", 1), (loop + 1, "write", 1), (loop + 2, "write", 2), (loop + 5, "read", 1),
                               (loop + 6, "read", 1), (loop + 7, "write", 1), (loop + 7, "read", 2), (loop + 9, "read", 1),
                               (labels["changed"], "write", 1), (labels["routine"] + 1, "write", 1),
                               (labels["routine"] + 2, "read", 1), (labels["routine"] + 3, "read", 2)):
            with self.subTest(hex(at), kind=kind):
                self.assertIn(uses[kind, at].count - each * loops, (0, each))
        self.assertEqual(len(uses["write", labels["changed"]].forms), 256)
        self.assertEqual(uses["write", loop].where, "RAM")

    def test_values_and_interrupts(self):
        """With a stop at every write: the same run, and nothing about the stack is unknown."""
        runs = []
        for watched in (False, True):
            emulator = self.start()
            emulator.run(START)
            self.interrupted(emulator)
            if watched:
                watch = Watch(emulator)
                watch.add(0x0100, 0x01FF, exact=True)
                watch.add(0x0050, 0x0055, on="write", exact=True)
                watch.run(1)
            else:
                emulator.run(1)
            runs.append((state(emulator), emulator.picture()))
        self.assertEqual(*runs)
        uses = watch.uses()
        self.assertEqual([use for use in uses if None in use.values or not use.certain], [])
        counted, = (use for use in uses if use.used.keys() == {0x50} and use.kind == "write")
        self.assertEqual(list(counted.values), [value % 256 for value in range(1, counted.count + 1)])

    def test_loads_in_a_replay(self):
        """BASIC loads a file twice and asks for one that is not there. The replay is the same with the watch and without."""
        maker = DiskMaker(title="test", tracks=35)
        maker.add_file("long", b"\x00\x20" + random.Random(1).randbytes(800))
        maker.save(self.path("a.g64"))
        script = Script()
        script.disk("a", self.path("a.g64"))
        script.insert(0, "a")
        frame = script.type(START, 'LOAD"LONG",8,1\n') + 350
        frame = script.type(frame, 'LOAD"NIX",8\n') + 150
        script.end(script.type(frame, 'LOAD"LONG",8\n') + 350)
        files = {"a": self.path("a.g64")}

        def settings():
            from c64re.emulator import Config
            return Config(VICE, speed_up=self.speed_up, folder=self.work, ports=(6800, 6899))

        with Replay(settings(), script, files) as replay:
            replay.play()
            expected = (state(replay.emulator), replay.emulator.picture())
        with Replay(settings(), script, files) as replay:
            watch = Watch(replay.emulator)
            watch.add_loads()
            watch.add(0x231F)                                       # the last byte
            replay.play(run=watch.run)
            self.assertEqual((state(replay.emulator), replay.emulator.picture()), expected)
            uses = watch.uses()
        self.assertTrue(check(settings(), script, files, every=300).passed)
        details = [load.details for load in watch.loads]
        self.assertEqual([load["name"] for load in details], ["long", "nix", "long"])
        self.assertEqual([load["start"] for load in details], [0x2000, 0x0801, 0x0801])
        self.assertEqual([load["after"] for load in details], [0x2320, None, 0x0B21])
        self.assertEqual([load["error"] for load in details], [None, 4, None])          # 4 is "file not found"
        self.assertEqual({load.where for load in watch.loads}, {"KERNAL"})
        self.assertTrue(all(load.end > load.frame > START for load in watch.loads))
        writes = [use for use in uses if use.kind == "write" and use.first > START]
        self.assertEqual([(use.text, use.where, use.count) for use in writes], [("sta ($ae),y", "KERNAL", 1)])
        self.assertTrue(watch.loads[0].frame < writes[0].first <= watch.loads[0].end)

    def test_bytes_that_count_frames(self):
        emulator = self.start()
        emulator.run(START)
        # sei; wait for line 100 and then for line 0; inc $2000, dec $2001, and $2002 in every second frame; again
        emulator.write(0xC000, bytes.fromhex("78 a97f 8d0ddd ad12d0 c964 d0f9 ad12d0 d0fb ee0020 ce0120 ad0020 4a 90e8 ee0220 4c06c0"))
        emulator.write(0x2000, b"\xfa\x03\x00")
        emulator.set_registers(pc=0xC000)
        emulator.run(3)
        memories = [emulator.memory()]
        for _ in range(12):
            emulator.run(1)
            memories.append(emulator.memory())
        for by, every, expected in ((1, 1, 0x2000), (-1, 1, 0x2001), (1, 2, 0x2002)):
            with self.subTest(by=by, every=every):
                self.assertIn(expected, matching(memories, steady(by, every)))



class Printing(unittest.TestCase):
    def test_a_use_of_many_places(self):
        """One instruction that used more than 8 separate places is printed with the first 8, not a crash."""
        use = module.Use("write", 0xC000, "STA $0400,X", {"STA $0400,X": 12}, "RAM", "RAM", 12, 0, 3,
                         {0x0400 + 2 * at: 1 for at in range(12)}, {1: 12}, True)
        self.assertEqual(str(use), "write $c000  STA $0400,X; 12 times; frames 0-3; $0400, $0402, $0404, $0406, $0408, "
                                   "$040a, $040c, $040e, ... (4 more); values $01")


if __name__ == "__main__":
    unittest.main()
