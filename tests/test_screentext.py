"""c64re.screentext, on made-up fonts and screens, and against the emulator if its path is given:

    C64RE_VICE=/path/to/vice-mcp/bin/x64sc python3 -m unittest tests.test_screentext

Against the emulator, text is written to the screen with the C64's own font and with a made-up one in a bitmap, and read back
from memory and from VICE's own picture."""
import contextlib
import io
import random
import unittest

from c64re import screentext as module
from c64re.pictures import Band, Screen, draw
from c64re.png import Image, decode_png, write_png
from c64re.screentext import (UNKNOWN, Font, TextError, changed_cells, find_lines, read_bitmap, read_picture, read_screen,
                              wait_until_still)
from tests import vicprograms
from tests.test_emulator import WithFolder
from tests.test_vice import VICE, WithVice

LETTERS = " ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.,!?"


def made_up_font(seed=1, count=len(LETTERS)):
    """8 bytes of random shapes for each letter, all different and none the inverse of another; the first is empty."""
    rng, shapes = random.Random(seed), [bytes(8)]
    while len(shapes) < count:
        shape = rng.randbytes(8)
        if shape not in shapes and bytes(value ^ 0xFF for value in shape) not in shapes:
            shapes.append(shape)
    return b"".join(shapes)


FONT_BYTES = made_up_font()


def codes(text):
    return bytes(LETTERS.index(letter) for letter in text)


def bitmap_of(lines, font_bytes=FONT_BYTES, columns=40, invert=()):
    """A bitmap with the lines of text in its cells, in the order of the C64."""
    result = bytearray(columns * len(lines) * 8)
    for row, line in enumerate(lines):
        for column, letter in enumerate(line):
            glyph = font_bytes[LETTERS.index(letter) * 8:][:8]
            if (row, column) in invert:
                glyph = bytes(value ^ 0xFF for value in glyph)
            at = (row * columns + column) * 8
            result[at:at + 8] = glyph
    return bytes(result)


def picture_of(text, x, y, font_bytes=FONT_BYTES, paper=6, ink=1, size=(120, 40)):
    image = Image(*size, paper)
    for index, letter in enumerate(text):
        glyph = font_bytes[LETTERS.index(letter) * 8:][:8]
        for line, value in enumerate(glyph):
            for bit in range(8):
                if value >> (7 - bit) & 1:
                    image.rows[y + line][x + index * 8 + bit] = ink
    return image


class Fonts(unittest.TestCase):
    def test_from_bytes_and_duplicates(self):
        font = Font.from_bytes(FONT_BYTES, LETTERS)
        self.assertEqual((len(font.shapes), font.duplicates()), (len(LETTERS), []))
        same = Font.from_bytes(FONT_BYTES[:16] + FONT_BYTES[8:16], " AB")      # A and B have the same shape
        self.assertEqual(same.duplicates(), ["AB"])
        skipped = Font.from_bytes(FONT_BYTES[:24], ["x", None, "z"])
        self.assertEqual(sorted(letter for letters in skipped.shapes.values() for letter in letters), ["x", "z"])
        with self.assertRaisesRegex(TextError, "need"):
            Font.from_bytes(b"\0" * 7, "A")
        back = Font.from_text(same.to_text())
        self.assertEqual(back.shapes, same.shapes)
        with self.assertRaisesRegex(TextError, "not a font"):
            Font.from_text("{}")

    def test_multicolour_shapes(self):
        """A pair of bits is two pixels, set whatever its colour."""
        font = Font.from_bytes(b"\x1b\xe4" + bytes(6), "a", multicolour=True)
        self.assertEqual(list(font.shapes), [b"\x3f\xfc" + bytes(6)])

    def test_rom_letters(self):
        rom = bytearray(4096)
        for code in range(512):
            rom[code * 8] = code & 0xFF                 # made up: code c begins with the byte c, line 1 with its half
            rom[code * 8 + 1] = code >> 8
        upper, lower = Font.from_rom(bytes(rom)), Font.from_rom(bytes(rom), lower=True)
        self.assertEqual(read_screen(bytes([1, 2, 32, 48]), bytes(rom), upper, columns=4).lines, ["AB 0"])
        self.assertEqual(read_screen(bytes([1, 65]), bytes(rom[0x800:]), lower, columns=2).lines, ["aA"])
        self.assertEqual(read_screen(bytes([96]), bytes(rom), upper, columns=1).lines, [UNKNOWN])      # a graphic


class Memory(unittest.TestCase):
    def setUp(self):
        self.font = Font.from_bytes(FONT_BYTES, LETTERS)

    def test_a_screen_of_characters(self):
        screen = codes("HELLO WORLD.") + codes(" " * 28) + codes("LINE 2!") + codes(" " * 33)
        text = read_screen(screen, FONT_BYTES + bytes(2048 - len(FONT_BYTES)), self.font)
        self.assertEqual([line.rstrip() for line in text.lines], ["HELLO WORLD.", "LINE 2!"])
        self.assertEqual((text.unknown, text.ambiguous, text.inverted), ([], {}, set()))

    def test_unknown_inverted_and_ambiguous(self):
        charset = bytearray(FONT_BYTES + bytes(2048 - len(FONT_BYTES)))
        charset[200 * 8:200 * 8 + 8] = bytes(value ^ 0xFF for value in FONT_BYTES[8:16])   # code 200: A inverted
        charset[201 * 8:201 * 8 + 8] = b"\x01" * 8                                          # code 201: no letter
        text = read_screen(bytes([1, 200, 201, 2]), bytes(charset), self.font, columns=4)
        self.assertEqual(text.lines, ["AA" + UNKNOWN + "B"])
        self.assertEqual((text.unknown, text.inverted), ([(0, 2)], {(0, 1)}))
        same = Font.from_bytes(FONT_BYTES[:8] + FONT_BYTES[8:16] * 2, " AB")
        text = read_screen(bytes([1, 0]), bytes(charset), same, columns=2)
        self.assertEqual((text.lines, text.ambiguous), ([UNKNOWN + " "], {(0, 0): "AB"}))   # never one of them by chance

    def test_bitmap(self):
        bitmap = bitmap_of(["PLAYER 1", "SCORE 990"], columns=10, invert={(1, 0)})
        text = read_bitmap(bitmap, self.font, columns=10, rows=2)
        self.assertEqual(text.lines, ["PLAYER 1  ", "SCORE 990 "])
        self.assertEqual(text.inverted, {(1, 0)})
        damaged = bytearray(bitmap)
        damaged[3] ^= 0x10                              # one pixel of the P
        text = read_bitmap(bytes(damaged), self.font, columns=10, rows=2)
        self.assertEqual((text.lines[0][0], text.unknown), (UNKNOWN, [(0, 0)]))
        with self.assertRaisesRegex(TextError, "need"):
            read_bitmap(bitmap, self.font, columns=40, rows=25)

    def test_multicolour_bitmap_with_masks(self):
        """A multicolour font whose pairs are 00 and 11, drawn in other colours by an exclusive or, as programs do."""
        glyphs = bytes(value & 0xF0 | value >> 4 & 0x0F for value in random.Random(3).randbytes(32))
        glyphs = bytes(sum(3 << shift for shift in (0, 2, 4, 6) if value >> shift & 1) for value in glyphs)  # 00 or 11
        font = Font.from_bytes(bytes(8) + glyphs, " ABCD", multicolour=True)
        cells = b"".join(bytes(value ^ mask for value in glyphs[index * 8:index * 8 + 8])
                         for index, mask in enumerate((0x00, 0x55, 0xAA, 0xFF)))
        text = read_bitmap(cells, font, columns=4, rows=1)
        self.assertEqual((text.lines, text.inverted), (["ABCD"], {(0, 3)}))
        self.assertEqual(read_bitmap(cells, font, columns=4, rows=1, masks=(0x00,)).unknown, [(0, 1), (0, 2), (0, 3)])

    def test_multicolour_bitmap_by_shapes(self):
        """A font without bytes, such as one learned from a picture, finds letters in any pair of bits on any other."""
        glyphs = random.Random(3).randbytes(8 * 4)
        font = Font(8, multicolour=True)
        for index, letter in enumerate("ABCD"):
            font.add(letter, module._shape(glyphs[index * 8:index * 8 + 8], True))
        cell = bytearray()
        for index, (ink, paper) in enumerate(((3, 0), (1, 2), (2, 1), (0, 3))):
            for value in glyphs[index * 8:index * 8 + 8]:
                pairs = [value >> (6 - 2 * at) & 3 for at in range(4)]
                cell.append(sum((ink if pair else paper) << (6 - 2 * at) for at, pair in enumerate(pairs)))
        text = read_bitmap(bytes(cell), font, columns=4, rows=1)
        self.assertEqual((text.lines, text.inverted), (["ABCD"], {(0, 3)}))


class Pictures(unittest.TestCase):
    def setUp(self):
        self.font = Font.from_bytes(FONT_BYTES, LETTERS)

    def test_at_a_place(self):
        image = picture_of("READY.", 3, 5)
        text = read_picture(image, self.font, 3, 5, columns=6, rows=1)
        self.assertEqual(text.lines, ["READY."])
        self.assertEqual(read_picture(image, self.font, 4, 5, columns=6, rows=1).unknown[0], (0, 0))
        edge = read_picture(image, self.font, 100, 5, columns=6, rows=1)
        self.assertEqual(edge.lines, ["  " + UNKNOWN * 4])                    # cells that reach out of the picture

    def test_anywhere(self):
        """Text that does not begin on a multiple of 8 pixels, in two lines that do not share a grid."""
        image = picture_of("HELLO", 13, 2)
        for index, letter in enumerate("WORLD"):
            glyph = picture_of(letter, 0, 0)
            for line in range(8):
                image.rows[21 + line][37 + index * 8:45 + index * 8] = glyph.rows[line][:8]
        lines = find_lines(image, self.font, paper=6)
        self.assertEqual([(text.lines[0], text.x, text.y) for text in lines], [("HELLO", 13, 2), ("WORLD", 37, 21)])

    def test_by_colours(self):
        """With the colours of the pairs of bits, a multicolour font from memory is matched exactly: letters that differ
        only in their colours are told apart, which their shapes cannot do."""
        glyph = bytes([0x55, 0x55, 0, 0, 0, 0, 0, 0])
        font = Font.from_bytes(bytes(8) + glyph + bytes(value << 1 for value in glyph), " AB", multicolour=True)
        self.assertEqual(font.duplicates(), ["AB"])
        image = Image(16, 8, 0)
        for x in range(8):
            image.rows[0][x] = image.rows[1][x] = 5            # A: pairs 01
            image.rows[0][8 + x] = image.rows[1][8 + x] = 7    # B: pairs 10
        self.assertEqual(read_picture(image, font, 0, 0, 2, 1).ambiguous, {(0, 0): "AB", (0, 1): "AB"})
        self.assertEqual(read_picture(image, font, 0, 0, 2, 1, colours=(0, 5, 7, 9)).lines, ["AB"])
        self.assertEqual(read_picture(image, font, 0, 0, 2, 1, colours=(0, 5, 8, 9)).unknown, [(0, 1)])    # no colour 7
        with self.assertRaisesRegex(TextError, "colours"):
            read_picture(image, font, 0, 0, 2, 1, colours=(0, 5))

    def test_heavy_letters_without_paper(self):
        """A letter with more ink than paper looks like its complement. Without a paper colour it is learned as it is, and
        read as itself only if its complement is no other letter: then the cell is ambiguous, never the other letter."""
        heavy = {"M": bytes([0x7E, 0x66, 0x7E, 0x7E, 0x7E, 0x66, 0x7E, 0x00]),
                 "W": bytes([0x7E, 0x7E, 0x66, 0x7E, 0x66, 0x7E, 0x7E, 0x00])}
        image = Image(24, 8, 6)
        for index, letter in enumerate("MW"):
            for line, value in enumerate(heavy[letter]):
                for bit in range(8):
                    if value >> (7 - bit) & 1:
                        image.rows[line][4 + index * 8 + bit] = 1
        learned = Font.learn(image, "MW", 4, 0)
        self.assertEqual(sorted(learned.shapes), sorted(heavy.values()))
        text = read_picture(image, learned, 4, 0, columns=2, rows=1, paper=6)
        self.assertEqual((text.lines, text.inverted), (["MW"], set()))
        twins = Font.from_bytes(heavy["M"] + bytes(value ^ 0xFF for value in heavy["M"]), "Mm")
        self.assertEqual(read_picture(image, twins, 4, 0, columns=1, rows=1).ambiguous, {(0, 0): "Mm"})
        self.assertEqual(read_picture(image, twins, 4, 0, columns=1, rows=1, paper=6).lines, ["M"])
        shapes = Font()
        shapes.merge(twins).glyphs.clear()                      # the same letters, as if learned from a picture
        self.assertEqual(read_bitmap(heavy["M"], shapes, columns=1, rows=1).ambiguous, {(0, 0): "Mm"})
        with self.assertRaisesRegex(TextError, "not all in the picture"):
            Font.learn(image, "MWX", 4, 0)

    def test_found_lines_keep_only_their_own_cells(self):
        """Cells left out at the ends of a line leave nothing behind in `ambiguous` or `inverted`."""
        font = Font.from_bytes(FONT_BYTES[:8] * 2 + FONT_BYTES[8:8 * len(LETTERS)], "_" + LETTERS)   # " " and "_" alike
        for text in find_lines(picture_of("HIT", 24, 8, size=(80, 24)), font, paper=6):
            self.assertEqual(text.lines, ["HIT"])
            self.assertEqual(text.ambiguous, {})
            self.assertTrue(all(0 <= column < 3 for _, column in [*text.unknown, *text.inverted]))
        inverted = picture_of("HIT", 24, 8, size=(80, 24))
        for x in range(8, 16):                                  # a reversed space left of the line, which is left out
            for y in range(8, 16):
                inverted.rows[y][x] = 1
        for text in find_lines(inverted, self.font, paper=6):
            self.assertEqual((text.lines, text.inverted), (["HIT"], set()))

    def test_learn(self):
        image = picture_of("ABC", 8, 8, ink=2)
        learned = Font.learn(image, "ABC", 8, 8)
        self.assertEqual(read_picture(picture_of("CAB", 0, 0), learned, 0, 0, 3, 1).lines, ["CAB"])
        bigger = Font.learn(picture_of("ABA", 0, 0), "ABX", 0, 0)
        self.assertEqual(bigger.duplicates(), ["AX"])


class Changes(WithFolder):
    def test_cells(self):
        before = bytes(1000)
        after = bytearray(before)
        after[41] = after[999] = 7
        self.assertEqual(changed_cells(before, bytes(after)), [(1, 1), (24, 39)])
        bitmap = bytearray(8000)
        bitmap[8 * 40 + 3] = 1
        self.assertEqual(changed_cells(bytes(8000), bytes(bitmap), size=8), [(1, 0)])
        one, other = Image(16, 16), Image(16, 16)
        other.rows[9][3] = 4
        self.assertEqual(changed_cells(one, other), [(1, 0)])
        with self.assertRaises(TextError):
            changed_cells(bytes(10), bytes(11))

    def test_wait_until_still(self):
        """The stand-in's program counts in $00fb and $00fc; when the screen holds them, it is never still."""
        emulator = self.start()
        emulator.write(0xD018, b"\x00")                 # the screen at $0000
        emulator.write(0xDD00, b"\x03")
        self.assertIsNone(wait_until_still(emulator, most=5))
        self.assertEqual(wait_until_still(emulator, lambda machine: machine.read(0x0400, 1000), frames=3), 3)


class CommandLine(WithFolder):
    def run_it(self, *words):
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            status = module.main(list(words))
        return status, output.getvalue(), errors.getvalue()

    def test_mistakes_get_a_message(self):
        """A bad offset and a font file that is not text end with one line, not a traceback."""
        self.path("shapes.bin", bytes(range(256)) * 2)
        self.path("rom.bin", bytes(4096))
        self.path("bad.font", b"\xff\xfe")
        write_png(self.path("all.png"), Image(40, 16))
        for words, message in ((["screen", self.path("shapes.bin") + "@zz", self.path("rom.bin"), "--rom", self.path("rom.bin")],
                                "not a hexadecimal number of up to 6 digits: zz"),
                               (["picture", self.path("all.png"), "--font-file", self.path("bad.font")], "not a font file"),
                               (["learn", self.path("all.png"), "AB", self.path("out.font"), "--x", "1", "--y", "1", "--add",
                                 self.path("bad.font")], "not a font file")):
            with self.subTest(words[0]):
                status, _, errors = self.run_it(*words)
                self.assertEqual(status, 1)
                self.assertIn(message, errors)
                self.assertEqual(len(errors.splitlines()), 1, errors)

    def test_commands(self):
        font = self.path("font.bin", FONT_BYTES)
        screen = self.path("screen.bin", codes("HI THERE") + codes(" " * 992))
        status, output, errors = self.run_it("screen", screen, font, "--font", font, "--letters", LETTERS, "--rows", "1")
        self.assertEqual((status, output.splitlines()[0].rstrip()), (0, "HI THERE"), errors)
        bitmap = self.path("bitmap.bin", bitmap_of(["GAME OVER"]))
        status, output, _ = self.run_it("bitmap", bitmap, "--font", font, "--letters", LETTERS, "--rows", "1")
        self.assertEqual(output.splitlines()[0].rstrip(), "GAME OVER")
        palette = [(value * 16, value * 16, value * 16) for value in range(16)]
        png = self.path("text.png")
        write_png(png, picture_of("PRESS FIRE", 5, 9, size=(100, 30)), palette)
        status, output, _ = self.run_it("picture", png, "--font", font, "--letters", LETTERS)
        self.assertEqual(output.splitlines(), ["  5,  9: PRESS FIRE"])
        status, output, _ = self.run_it("learn", png, "PRESS", self.path("learned.json"), "--x", "5", "--y", "9")
        self.assertIn("4 shapes", output)                                         # S twice
        status, output, _ = self.run_it("picture", png, "--font-file", self.path("learned.json"), "--x", "5", "--y", "9",
                                        "--columns", "10", "--rows", "1", "--paper", "606060")
        self.assertEqual(output.splitlines()[0], "PRESS~~~RE")                  # the space, F and I were not learned
        self.assertIn("3 cells match no letter", output)
        other = self.path("other.bin", codes("HI THARE") + codes(" " * 992))
        status, output, _ = self.run_it("changes", screen, other)
        self.assertEqual(output.splitlines()[-1], "1 cell changed")
        status, _, errors = self.run_it("screen", screen, font)
        self.assertIn("give a font", errors)


@unittest.skipUnless(VICE, "set C64RE_VICE to the path of x64sc with the vice-mcp add-on")
class AgainstTheEmulator(WithVice):
    def test_the_screen_of_basic(self):
        """What BASIC prints, read from memory with the C64's font, and from VICE's picture, as it is and as
        c64re.pictures draws it."""
        emulator = self.start()
        emulator.run(150)
        emulator.type('PRINT "HELLO, 64";\n')
        emulator.run(30)
        rom = emulator.read(0xD000, 4096, "rom")
        font = Font.from_rom(rom)
        text = read_screen(emulator.read(0x0400, 1000), rom, font)
        self.assertIn("HELLO, 64", [line.rstrip() for line in text.lines])
        self.assertIn("READY.", [line.rstrip() for line in text.lines])
        lines = [line.lines[0] for line in find_lines(decode_png(emulator.picture()), font)]
        self.assertIn("HELLO, 64", lines)
        self.assertIn("READY.", lines)
        picture = draw(Screen(emulator.memory(), emulator.read(0xD800, 1024, "io"),
                              [Band(0, emulator.read(0xD000, 47, "io"), emulator.read(0xDD00, 1, "io")[0])], "ntsc", rom))
        self.assertEqual(read_picture(picture.image, font, 32, 23, rows=25).lines, text.lines)

    def test_a_made_up_font_in_a_bitmap_off_the_grid(self):
        """A bitmap with text in a made-up font, scrolled by 3 pixels sideways and 2 down, inverted in one place: read from
        memory, and from VICE's picture anywhere."""
        emulator = self.start()
        emulator.run(150)
        lines = ["THE QUICK BROWN FOX", "JUMPS OVER 12 DOGS!"]
        bitmap = bitmap_of(lines, invert={(1, 0)})
        ram = bytearray(65536)
        ram[0x2000:0x2000 + len(bitmap)] = bitmap
        ram[0x0400:0x07E8] = bytes([0x16]) * 1000                 # ink 1, paper 6
        emulator.write(0x2000, bytes(ram[0x2000:0x4000]), "ram")
        emulator.write(0x0400, bytes(ram[0x0400:0x07E8]), "ram")
        registers = bytearray(47)
        registers[0x11], registers[0x16], registers[0x18], registers[0x20] = 0x3D, 0xCB, 0x18, 14
        emulator.write(vicprograms.CODE, vicprograms.program((registers, 0x97)), "ram")
        emulator.set_registers(pc=vicprograms.CODE)
        emulator.run(3)
        font = Font.from_bytes(FONT_BYTES, LETTERS)
        text = read_bitmap(emulator.read(0x2000, 8000, "ram"), font, rows=2)
        self.assertEqual([line.rstrip() for line in text.lines], lines)
        self.assertEqual(text.inverted, {(1, 0)})
        found = find_lines(decode_png(emulator.picture()), font)
        # A vertical scroll of 5 puts row 0 two lines below the top of the window, which is in row 23 of the picture
        self.assertEqual([(line.lines[0], line.x - 32, line.y - 23) for line in found], [(lines[0], 3, 2), (lines[1], 3, 10)])


if __name__ == "__main__":
    unittest.main()
