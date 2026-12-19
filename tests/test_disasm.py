"""Tests for c64re.disasm, on made-up code."""
import contextlib
import io
import os
import random
import re
import unittest

from c64re import disasm
from c64re.disasm import DisasmError, Notes, decode, disassemble, listing, references, trace
from c64re.memory import Memory
from tests.published import published_cycles
from tests.test_g64 import TemporaryFolder

NOTES = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "examples", "notes.txt")
# A made-up program: it prints a text that follows the call, and changes its own first instruction.
EXAMPLE = (bytes.fromhex("a205 8e20d0 2020c0") + b"HELLO\0" + bytes.fromhex("ee01c0 f001 60 6cfe03")).ljust(0x20, b"\x2a") \
    + bytes.fromhex("68 85fb 68 85fc a000 e6fb d002 e6fc b1fb f006 20d2ff 4c28c0 a5fc 48 a5fb 48 60")


def memory_of(*parts):
    """memory_of(0x1000, "a9 05 60", 0x2000, b"data")"""
    memory = Memory()
    for address, data in zip(parts[::2], parts[1::2]):
        memory.load(address, bytes.fromhex(data) if isinstance(data, str) else data)
    return memory


def traced(program, **options):
    """Trace code at $1000 from its first byte."""
    return trace(memory_of(0x1000, program), [0x1000], **options)


def problems(result):
    return [(problem.kind, problem.address) for problem in result.problems]


class Decoding(unittest.TestCase):
    def test_text_of_every_mode(self):
        for code, text in (("60", "rts"), ("0a", "asl a"), ("a905", "lda #$05"), ("a5fb", "lda $fb"), ("b5fb", "lda $fb,x"),
                           ("b6fb", "ldx $fb,y"), ("a1fb", "lda ($fb,x)"), ("b1fb", "lda ($fb),y"), ("ad0500", "lda $0005"),
                           ("bd3412", "lda $1234,x"), ("b93412", "lda $1234,y"), ("6c3412", "jmp ($1234)"),
                           ("203412", "jsr $1234"), ("d0fe", "bne $1000"), ("d080", "bne $0f82"), ("107f", "bpl $1081")):
            self.assertEqual(decode(memory_of(0x1000, code), 0x1000).text, text)

    def test_every_opcode(self):
        published = published_cycles()
        for code in range(256):
            instruction = decode(memory_of(0x1000, bytes([code, 1, 2])), 0x1000)
            if code in published:
                mnemonic, mode, _, _ = published[code]
                self.assertEqual(instruction.text.split()[0], mnemonic)
                self.assertEqual(len(instruction.data), {"imp": 1, "acc": 1, "abs": 3, "abx": 3, "aby": 3, "ind": 3}.get(mode, 2))
                self.assertIsNone(instruction.problem)
            else:
                self.assertEqual((instruction.text, instruction.opcode), (f".byte ${code:02x}", None))
                self.assertIn("unofficial", instruction.problem)

    def test_the_end_of_the_loaded_memory(self):
        instruction = decode(memory_of(0x1000, "ad 00"), 0x1000)
        self.assertEqual((instruction.text, len(instruction.data)), (".byte $ad", 1))
        self.assertIn("cut off", instruction.problem)
        self.assertIsNone(decode(memory_of(0x1000, "ad 00", 0x1002, "10"), 0x1000).problem)
        self.assertIn("cut off", decode(memory_of(0xFFFF, "a9", 0x0000, "05"), 0xFFFF).problem)
        with self.assertRaises(DisasmError):
            decode(memory_of(0x1000, "60"), 0x1001)

    def test_a_range(self):
        found = disassemble(memory_of(0x1000, "a905 02 8d20d0 60"), 0x1000, 0x1003)
        self.assertEqual([(entry.address, entry.text) for entry in found],
                         [(0x1000, "lda #$05"), (0x1002, ".byte $02"), (0x1003, "sta $d020")])


class Tracing(unittest.TestCase):
    def test_code_and_data_come_apart(self):
        # jsr $100b / beq $1008 / jmp $100f / rts / data / inx / rts / data / iny / rts
        result = traced("200b10 f003 4c0f10 60 ffff e8 60 ffff c8 60")
        self.assertEqual(result.code, [(0x1000, 0x1008), (0x100B, 0x100C), (0x100F, 0x1010)])
        self.assertEqual(result.data, [(0x1009, 0x100A), (0x100D, 0x100E)])
        self.assertEqual(sorted(result.instructions), [0x1000, 0x1003, 0x1005, 0x1008, 0x100B, 0x100C, 0x100F, 0x1010])
        self.assertEqual(result.problems, [])

    def test_nothing_unusual(self):
        result = traced("200510 60 ff a900 60")
        self.assertEqual((result.problems, result.inline_routines, result.self_modifying, result.pointer_writes),
                         ([], [], [], []))

    def test_several_starting_points(self):
        result = trace(memory_of(0x1000, "60 ff 60", 0x2000, "60"), [0x1000, 0x1002, 0x2000])
        self.assertEqual(result.code, [(0x1000, 0x1000), (0x1002, 0x1002), (0x2000, 0x2000)])
        with self.assertRaises(DisasmError):
            traced("60", code=[(0x1000, 0x1001)])
        with self.assertRaises(DisasmError):
            trace(memory_of(0x1000, "60"), [0x1001])

    def test_jump_through_a_pointer(self):
        result = traced("6c0310 3412")
        self.assertEqual(problems(result), [("computed jump", 0x1000)])
        self.assertIn("holds $1234 as loaded", result.problems[0].text)
        self.assertEqual(result.code, [(0x1000, 0x1002)])
        self.assertIn("not loaded", traced("6c1403").problems[0].text)
        result = trace(memory_of(0x1000, "6cff20", 0x20FF, "34", 0x2000, "12"), [0x1000])
        self.assertIn("holds $1234", result.problems[0].text)       # the high byte comes from the same page

    def test_jump_by_rts(self):
        self.assertEqual(problems(traced("bd0020 48 bd0021 48 60")), [("computed jump", 0x1008)])
        self.assertEqual(problems(traced("48 8a 48 a200 68 aa 68 60")), [])

    def test_unofficial_opcode(self):
        result = traced("a900 a7fb 60")
        self.assertEqual(problems(result), [("unofficial", 0x1002)])
        self.assertIn("$a7", result.problems[0].text)
        self.assertEqual(result.code, [(0x1000, 0x1001)])

    def test_brk(self):
        self.assertEqual(problems(traced("e8 00 60")), [("brk", 0x1001)])

    def test_out_of_the_loaded_memory(self):
        result = traced("20d2ff 90f0 4c0020")
        self.assertEqual([(problem.kind, problem.address, problem.target) for problem in result.problems],
                         [("outside", 0x1000, 0xFFD2), ("outside", 0x1003, 0x0FF5), ("outside", 0x1005, 0x2000)])
        self.assertEqual(problems(traced("e8 e8")), [("end", 0x1001)])
        self.assertEqual(problems(traced("e8 ad00")), [("end", 0x1001)])
        self.assertEqual(problems(trace(memory_of(0xFFFF, "e8", 0x0000, "60"), [0xFFFF])), [("end", 0xFFFF)])

    def test_code_in_the_middle_of_an_instruction(self):
        # beq $1003 / bit $01a9 / rts, which skips lda #$01
        result = traced("f001 2ca901 60")
        self.assertEqual(problems(result), [("overlap", 0x1003)])
        self.assertEqual(result.code, [(0x1000, 0x1005)])

    def test_code_ranges(self):
        # Nothing leads to $1002; its branch leads to $1008. An unofficial opcode does not end a range.
        result = traced("60 ff e8 02 d002 60 ff c8 60", code=[(0x1002, 0x1006)])
        self.assertEqual(result.code, [(0x1000, 0x1000), (0x1002, 0x1002), (0x1004, 0x1006), (0x1008, 0x1009)])
        self.assertEqual(problems(result), [("unofficial", 0x1003)])

    def test_random_bytes(self):
        source = random.Random(5)
        for _ in range(200):
            memory = memory_of(0x1000, source.randbytes(300), 0x1200, source.randbytes(100))
            inline = {0x1000 + source.randrange(300): source.choice([0, 1, 3, "zero", "stop"]) for _ in range(5)}
            result = trace(memory, [0x1000, 0x1080], inline, [(0x1100, 0x1120)])
            covered = {address for first, last in result.code + result.data for address in range(first, last + 1)}
            self.assertEqual(len(covered), 400)
            self.assertEqual(listed_bytes(listing(result)), {address: memory.data[address] for address in covered})


class BytesAfterACall(unittest.TestCase):
    #       jsr $1008 / two bytes / inx / rts, and a routine
    CODE = "200810 0200 e8 60 ff {}"
    POINTER = "68 85fb 68 85fc a001 b1fb 60"

    def test_a_number_of_bytes(self):
        result = traced(self.CODE.format("60"), inline={0x1008: 2})
        self.assertEqual(result.code, [(0x1000, 0x1002), (0x1005, 0x1006), (0x1008, 0x1008)])
        self.assertEqual((result.arguments, result.problems), ({0x1003: 2}, []))
        self.assertEqual(traced(self.CODE.format("60"), inline={0x1008: 0}).arguments, {})

    def test_up_to_a_zero(self):
        result = traced(self.CODE.format("60"), inline={0x1008: "zero"})
        self.assertEqual(result.arguments, {0x1003: 2})
        self.assertEqual(problems(traced("200010 41", inline={0x1000: "zero"})), [("inline", 0x1000)])

    def test_a_routine_that_does_not_come_back(self):
        result = traced(self.CODE.format("68 68 60"), inline={0x1008: "stop"})
        self.assertEqual(result.code, [(0x1000, 0x1002), (0x1008, 0x100A)])

    def test_a_function(self):
        def rule(memory, address):
            return address + memory.data[address] if memory.data[address] else None
        self.assertEqual(traced(self.CODE.format("60"), inline={0x1008: rule}).arguments, {0x1003: 2})
        self.assertEqual(traced("200010 00", inline={0x1000: rule}).code, [(0x1000, 0x1002)])

    def test_a_routine_outside_the_loaded_memory(self):
        self.assertEqual(traced("200020 02 60", inline={0x2000: 1}).arguments, {0x1003: 1})

    def test_likely_routines_are_found(self):
        for routine, reason in ((self.POINTER, "reads through it"),
                                ("84fd 68 85fb 68 85fc a001 b1fb 60", "reads through it"),          # saves y first
                                ("68 8d3412 68 8d3512 60", "never puts it back"),
                                ("68 68 60", "perhaps it does not come back"),
                                ("48 68 68 aa 60", "pulls its return address at $100a"),
                                ("ba bd0101 85fb bd0201 85fc a001 b1fb 60", "from the stack at $1009 and reads through it"),
                                ("48 ba bd0201 85fb 60", "from the stack at $100a"),
                                ("4c0b10 " + self.POINTER, "reads through it")):
            result = traced(self.CODE.format(routine))
            self.assertEqual([(found.address, found.calls) for found in result.inline_routines], [(0x1008, [0x1000])], routine)
            self.assertIn(reason, result.inline_routines[0].reason)

    def test_other_routines_are_not_taken_for_one(self):
        for routine in ("60", "48 8a 48 68 aa 68 60", "08 78 28 60", "ba bd0301 60", "ba 48 bd0301 60", "68", "6c3412"):
            found = traced(self.CODE.format(routine)).inline_routines
            self.assertEqual(len(found), int(routine == "68"), routine)

    def test_a_known_routine_is_not_reported_again(self):
        self.assertEqual(traced(self.CODE.format(self.POINTER), inline={0x1008: 2}).inline_routines, [])


class SelfModifying(unittest.TestCase):
    def writes(self, code, **options):
        return [(write.instruction.address, write.target, write.changed and write.changed.address, write.certain)
                for write in traced(code, **options).self_modifying]

    def test_every_way_to_write(self):
        for code in ("8d0110", "8e0110", "8c0110", "ee0110", "ce0110", "0e0110", "4e0110", "2e0110", "6e0110"):
            self.assertEqual(self.writes(code + "60"), [(0x1000, 0x1001, 0x1000, True)], code)
        self.assertEqual(self.writes("ad0110 60"), [])
        self.assertEqual(self.writes("8d0410 60"), [])                      # the byte after the code

    def test_with_an_index(self):
        self.assertEqual(self.writes("9d0110 60"), [(0x1000, 0x1001, 0x1000, False)])
        self.assertEqual(self.writes("99010f 60"), [(0x1000, 0x1000, 0x1000, False)])       # $0f01 + $ff = $1000
        self.assertEqual(self.writes("99000f 60"), [])
        self.assertEqual(self.writes("fe0410 60"), [])

    def test_in_page_zero(self):
        result = trace(memory_of(0x0070, "e671 d6f0 60"), [0x0070])
        self.assertEqual([(write.target, write.certain) for write in result.self_modifying], [(0x71, True), (0x70, False)])

    def test_the_operand_of_a_jump(self):
        result = traced("8d0510 4c0710 60")
        self.assertEqual(result.self_modifying[0].changed.text, "jmp $1007")
        self.assertIn("changes the operand of jmp $1007 at $1003", "\n".join(disasm.report(result)))
        self.assertIn("changes the opcode of jmp $1007", "\n".join(disasm.report(traced("8d0310 4c0710 60"))))

    def test_bytes_after_a_call(self):
        self.assertEqual(self.writes("8d0610 200810 05 60 60", inline={0x1008: 1}), [(0x1000, 0x1006, None, True)])

    def test_writes_through_a_pointer_are_listed(self):
        result = traced("91fb 81fb b1fb 60")
        self.assertEqual([entry.address for entry in result.pointer_writes], [0x1000, 0x1002])
        self.assertIn("2 instructions write through a pointer", "\n".join(disasm.report(result)))


class References(unittest.TestCase):
    def find(self, code, first, last=None):
        return [(reference.instruction.address, reference.use, reference.certain)
                for reference in references(traced(code), first, last)]

    def test_uses(self):
        code = "ad0020 8d0020 ee0020 200510 6c0020"
        self.assertEqual(self.find(code, 0x2000), [(0x1000, "read", True), (0x1003, "write", True), (0x1006, "modify", True),
                                                   (0x100C, "pointer", True)])
        self.assertEqual(self.find("200510 d000 4c0510", 0x1005),
                         [(0x1000, "call", True), (0x1003, "branch", True), (0x1005, "jump", True)])

    def test_ranges_and_indexes(self):
        code = "ad0020 bd0020 b9f01f a5fb b1fb 60"
        self.assertEqual(self.find(code, 0x2005), [(0x1003, "read", False), (0x1006, "read", False)])
        self.assertEqual(self.find(code, 0x2000, 0x20FF), [(0x1000, "read", True), (0x1003, "read", True),
                                                           (0x1006, "read", False)])
        self.assertEqual(self.find(code, 0xFB), [(0x1009, "read", True), (0x100B, "pointer", True)])
        self.assertEqual(self.find(code, 0xFC), [(0x100B, "pointer", True)])
        self.assertEqual(self.find(code, 0xD020), [])


def listed_bytes(text):
    """{address: byte} of everything that a listing shows, which may show nothing twice."""
    found = {}
    for line in text.split("\n"):
        match = re.match(r"\$([0-9a-f]{4})  (.{8})  ([^;|]*)", line)
        if match:
            address, data, shown = int(match[1], 16), match[2], match[3]
            values = bytes.fromhex(data) if data.strip() else [int(value, 16) for value in re.findall(r"\$(..)\b", shown)]
            for offset, value in enumerate(values):
                assert address + offset not in found, line
                found[address + offset] = value
    return found


class Listing(unittest.TestCase):
    def example(self, **options):
        memory = memory_of(0xC000, EXAMPLE)
        notes = Notes.read(NOTES)
        return listing(trace(memory, notes.entries, notes.inline, notes.code), notes, **options)

    def assert_lines(self, text, *lines):
        for line in lines:
            self.assertIn(line, [re.sub(" +", " ", entry) for entry in text.split("\n")])

    def test_the_example(self):
        text = self.example()
        self.assertEqual(listed_bytes(text), dict(enumerate(EXAMPLE, 0xC000)))
        self.assert_lines(text, "start:", "$c000 a2 05 ldx #$05 ; SELF-MODIFYING: changed by $c00e",
                          "$c002 8e 20 d0 stx border ; the colour of the border", "$c005 20 20 c0 jsr print_text",
                          "$c008 .byte $48, $45, $4c, $4c, $4f, $00 |hello.|",
                          "$c00e ee 01 c0 inc start+1 ; SELF-MODIFYING: changes the code at $c001",
                          "loc_c014:", "$c011 f0 01 beq loc_c014")

    def test_only_a_range(self):
        self.assertEqual(sorted(listed_bytes(self.example(first=0xC005, last=0xC010))), list(range(0xC005, 0xC011)))

    def test_without_automatic_labels(self):
        text = self.example(automatic=False)
        self.assert_lines(text, "$c011 f0 01 beq $c014", "start:")
        self.assertNotIn("loc_", text)

    def test_automatic_labels(self):
        result = traced("200710 d000 c8 60 60")
        self.assertEqual(disasm.automatic_labels(result), {0x1007: "sub_1007", 0x1005: "loc_1005"})
        self.assertIn("sub_1007:\n$1005", listing(result, Notes(labels={0x1005: "sub_1007"})))    # the user's name wins

    def test_code_in_the_middle_of_an_instruction(self):
        text = listing(traced("f001 2ca901 60"))
        self.assertEqual(len(listed_bytes(text)), 6)
        self.assertIn("; also $1003  lda #$01", text)
        self.assertIn("loc_1003 is at $1003", text)
        text = listing(traced("f001 a9ad 0020 60", code=[(0x1002, 0x1003)]))       # lda #$ad, with lda $2000 from its end
        self.assert_lines(text, "; also $1003 lda $2000", "$1004 00 20 .byte $00, $20 ; the rest of the instruction at $1003")
        self.assertEqual(len(listed_bytes(text)), 7)

    def test_a_comment_inside_an_instruction_or_data(self):
        text = listing(traced("ad0020 60 01020304"), Notes(comments={0x1001: "low byte", 0x1006: "here"}))
        self.assert_lines(text, "$1000 ad 00 20 lda $2000 ; low byte", "$1006 03 04 .byte $03, $04 |..| ; here")

    def test_separate_parts(self):
        text = listing(trace(memory_of(0x1000, "60", 0x2000, "01"), [0x1000]))
        self.assertIn("rts\n\n$2000", text)

    def test_the_first_address(self):
        self.assertEqual(listed_bytes(listing(trace(memory_of(0, "60"), [0]))), {0: 0x60})


class ReadingNotes(TemporaryFolder):
    def test_all_kinds(self):
        notes = Notes.read(self.write("notes", b"# first\n\nentry c000\nentry $c0a0 # why\ncode c200-c2ff\ninline c300 12\n"
                                               b"inline c400 stop # why\nlabel c000 main.loop\ncomment c000 a # b\n"))
        self.assertEqual((notes.entries, notes.code, notes.inline, notes.labels, notes.comments),
                         ([0xC000, 0xC0A0], [(0xC200, 0xC2FF)], {0xC300: 12, 0xC400: "stop"}, {0xC000: "main.loop"},
                          {0xC000: "a # b"}))

    def test_errors_name_the_line(self):
        for line in ("entry", "entry xyz", "entry c000 c001", "jump c000", "inline c000", "inline c000 -1", "inline c000 many",
                     "label c000 2nd", "label c000", "label c001 one", "label c002 other", "code c001-c000"):
            path = self.write("notes", f"label c001 other\n{line}\n".encode())
            with self.assertRaisesRegex(DisasmError, "line 2: "):
                Notes.read(path)
        with self.assertRaises(DisasmError):
            Notes.read(self.write("notes", b"\xff\xfe"))


class CommandLine(TemporaryFolder):
    def run_tool(self, *arguments):
        out, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(errors):
            status = disasm.main([str(argument) for argument in arguments])
        return status, out.getvalue(), errors.getvalue()

    def setUp(self):
        super().setUp()
        self.program = self.write("example.bin", EXAMPLE) + "@c000"

    def test_range(self):
        status, out, errors = self.run_tool("range", "c000-c004", self.program)
        self.assertEqual((status, errors), (0, ""))
        self.assertIn("$c002  8e 20 d0  stx $d020", out)
        self.assertIn("an unofficial opcode", self.run_tool("range", "c01a-c01a", self.write("odd", b"\x02") + "@c01a")[1])
        status, _, errors = self.run_tool("range", "c030-c050", self.program)
        self.assertEqual((status, "nothing is loaded at $c03f" in errors), (1, True))

    def test_trace_warns_without_being_asked(self):
        status, out, _ = self.run_tool("trace", self.program, "--entry", "c000")
        self.assertEqual(status, 0)
        self.assertIn("Routines that may read the bytes after a call", out)
        self.assertIn("$c020 pulls its return address at $c020 and reads through it at $c02e; called from $c005", out)
        self.assertIn("No traced instruction names an address in traced code to write to.", out)
        for command in (["trace"], ["list"], ["refs", "0400"]):
            status, out, _ = self.run_tool(*command, self.program, "--entry", "c000", "--inline", "c020=zero")
            self.assertEqual(status, 0)
            self.assertIn("SELF-MODIFYING CODE", out)
            self.assertIn("$c00e  inc $c001       changes the operand of ldx #$05 at $c000", out)

    def test_refs(self):
        out = self.run_tool("refs", "d000-d3ff", self.program, "--notes", NOTES)[1]
        self.assertIn("$c002  8e 20 d0  stx $d020        write", out)
        self.assertIn("1 instruction in the traced code uses $d000-$d3ff", out)

    def test_list(self):
        status, out, _ = self.run_tool("list", self.program, "--notes", NOTES, "--range", "c000-c004", "--plain")
        self.assertEqual(status, 0)
        self.assertIn("stx border", out)
        self.assertNotIn("\n$c005", out)

    def test_errors(self):
        for arguments in (["trace", self.program], ["trace", self.program, "--entry", "d000"],
                          ["trace", self.path("none"), "--entry", "c000"],
                          ["trace", self.program, "--notes", self.path("none")]):
            status, _, errors = self.run_tool(*arguments)
            self.assertEqual(status, 1)
            self.assertTrue(errors.startswith("error: "), errors)
        for arguments in (["--inline", "c000"], ["--inline", "c000=x"], ["--code", "c000-"], ["--entry", "12345"]):
            with self.assertRaises(SystemExit):
                self.run_tool("trace", self.program, *arguments)


if __name__ == "__main__":
    unittest.main()
