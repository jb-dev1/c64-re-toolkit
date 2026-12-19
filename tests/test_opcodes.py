"""Tests for c64re.opcodes, against a published table."""
import unittest

from c64re.opcodes import OPCODES, operand_value, reach
from tests.published import published_cycles


class Table(unittest.TestCase):
    def test_against_the_published_table(self):
        published = published_cycles()
        self.assertEqual(len(published), 151)
        self.assertEqual(sorted(OPCODES), sorted(published))
        for code, (mnemonic, mode, cycles, stars) in published.items():
            opcode = OPCODES[code]
            self.assertEqual((opcode.code, opcode.mnemonic, opcode.mode, opcode.cycles, opcode.page_cycle),
                             (code, mnemonic, mode, cycles, stars == 1), f"${code:02x}")
            self.assertEqual(opcode.use == "branch", stars == 2)

    def test_lengths(self):
        self.assertEqual(sum(opcode.length == 1 for opcode in OPCODES.values()), 29)
        self.assertEqual({opcode.mode for opcode in OPCODES.values() if opcode.length == 3}, {"abs", "abx", "aby", "ind"})
        self.assertEqual(sum(opcode.length == 3 for opcode in OPCODES.values()), 48)

    def test_uses(self):
        uses = {}
        for opcode in OPCODES.values():
            uses.setdefault(opcode.use, set()).add(opcode.mnemonic)
        self.assertEqual(uses["write"], {"sta", "stx", "sty"})
        self.assertEqual(uses["modify"], {"asl", "lsr", "rol", "ror", "inc", "dec"})
        self.assertEqual(uses["read"], {"lda", "ldx", "ldy", "cmp", "cpx", "cpy", "bit", "and", "ora", "eor", "adc", "sbc"})
        self.assertEqual((uses["jump"], uses["call"]), ({"jmp"}, {"jsr"}))
        self.assertIsNone(OPCODES[0xA9].use)                # an immediate value is not an address
        self.assertIsNone(OPCODES[0x0A].use)

    def test_operands(self):
        self.assertIsNone(operand_value(OPCODES[0x60], 0x1000, b"\x60"))
        self.assertEqual(operand_value(OPCODES[0xAD], 0x1000, b"\xad\x34\x12"), 0x1234)
        self.assertEqual(operand_value(OPCODES[0xB1], 0x1000, b"\xb1\xfb"), 0xFB)
        self.assertEqual(operand_value(OPCODES[0xD0], 0x1000, b"\xd0\xfe"), 0x1000)
        self.assertEqual(operand_value(OPCODES[0xD0], 0x1000, b"\xd0\x7f"), 0x1081)
        self.assertEqual(operand_value(OPCODES[0xD0], 0x1000, b"\xd0\x80"), 0x0F82)
        self.assertEqual(operand_value(OPCODES[0xD0], 0xFFF0, b"\xd0\x20"), 0x0012)

    def test_reach(self):
        def check(code, operand, first, last, expected):
            self.assertEqual(reach(OPCODES[code], operand, first, last), expected)
        check(0xAD, 0x1234, 0x1234, 0x1234, "exact")        # lda $1234
        check(0xAD, 0x1234, 0x1235, 0x1300, None)
        check(0xBD, 0x1200, 0x12FF, 0x12FF, "may")          # lda $1200,x
        check(0xBD, 0x1200, 0x1300, 0x1300, None)
        check(0xBD, 0x1200, 0x1100, 0x11FF, None)
        check(0xBD, 0x1200, 0x1200, 0x1200, "exact")
        check(0xBD, 0xFFF0, 0x0005, 0x0005, "may")
        check(0xB5, 0xF0, 0x05, 0x05, "may")                # lda $f0,x stays in page zero
        check(0xB5, 0xF0, 0x100, 0x1FF, None)
        check(0xB1, 0xFB, 0xFC, 0xFC, "exact")              # lda ($fb),y uses both bytes of the pointer
        check(0xB1, 0xFF, 0x00, 0x00, "exact")
        check(0xB1, 0xFB, 0xFD, 0xFFFF, None)
        check(0x6C, 0x12FF, 0x1200, 0x1200, "exact")        # jmp ($12ff) takes its high byte from $1200
        check(0x6C, 0x12FF, 0x1300, 0x1300, None)
        check(0xA9, 0x12, 0x12, 0x12, None)                 # lda #$12


class CommandLine(unittest.TestCase):
    def test_the_table(self):
        import contextlib
        import io
        from c64re import opcodes
        with contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(opcodes.main([]), 0)
        lines = said.getvalue().splitlines()
        self.assertEqual(len(lines), 151)
        self.assertIn("$bd  lda abx  3 bytes  4+ cycles", lines)


if __name__ == "__main__":
    unittest.main()
