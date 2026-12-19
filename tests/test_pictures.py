"""c64re.pictures and c64re.png, on made-up memory, and against the emulator if its path is given:

    C64RE_VICE=/path/to/vice-mcp/bin/x64sc python3 -m unittest tests.test_pictures

Against the emulator, random screens in every mode, with sprites and a split, are drawn here and by VICE, and compared pixel by
pixel as colour numbers. The character ROM and the colours of VICE's pictures are read from the running emulator."""
import contextlib
import io
import os
import random
import struct
import unittest
import zlib

from c64re import pictures as module
from c64re.g64 import G64Error
from c64re.pictures import (Band, PictureError, Screen, bitmap_picture, character_sheet, collect, draw, read_charrom,
                            read_palette, read_vice_files, sprite_pixels, sprite_sheet)
from c64re.png import GREYS, Image, PngError, decode_png, encode_png, read_png, write_png
from tests import fakevice, vicprograms
from tests.test_emulator import ROOT, WithFolder
from tests.test_vice import VICE, WithVice

CASES = int(os.environ.get("C64RE_CASES", "1500")) // 50          # random screens for each model, with and without a split
FONT = bytes(range(256)) * 16                                       # a made-up character ROM: code c, line l holds 8c + l


def registers(**values):
    """The registers of a plain text screen at $0400 with the font at $2000, changed by `values`: name=value, where the
    name is the register in hexadecimal, such as d020=2."""
    result = bytearray(47)
    result[0x11], result[0x16], result[0x18] = 0x1B, 0xC8, 0x18
    result[0x20], result[0x21] = 14, 6
    for name, value in values.items():
        result[int(name, 16) - 0xD000] = value
    return bytes(result)


def memory(**places):
    """64 KB of zeros, with bytes at addresses: a1000=b"..."."""
    result = bytearray(65536)
    for name, data in places.items():
        address = int(name[1:], 16)
        result[address:address + len(data)] = data
    return bytes(result)


def screen(ram=None, colours=None, bands=None, model="pal", charrom=FONT, **values):
    return Screen(ram or memory(), colours or bytes(1024), bands or [Band(0, registers(**values))], model, charrom)


def at(picture, x, line, model="pal"):
    """The colour at an X coordinate of the sprites and a line of the frame."""
    geometry = module.MODELS[model]
    return picture.image.rows[(line - geometry.first) % geometry.lines][x + 8]


def sprite(number, x, y, colour=1, **values):
    """Registers for one sprite, enabled."""
    result = {f"d0{number * 2:02x}": x & 0xFF, f"d0{number * 2 + 1:02x}": y, "d015": 1 << number,
              f"d0{0x27 + number:02x}": colour}
    if x > 255:
        result["d010"] = 1 << number
    result.update(values)
    return result


class Png(WithFolder):
    def test_round_trip(self):
        image = Image(5, 3)
        image.rows[1][2], image.rows[2][4] = 7, 15
        palette = [(value, 255 - value, value // 2) for value in range(0, 256, 16)]
        back = decode_png(encode_png(image, palette))
        self.assertEqual(back.rows[1][2], palette[7])
        self.assertEqual(back.rows[0][0], palette[0])
        image.rows[0][1] = 1
        grey = decode_png(encode_png(image))                        # 0 black, 1 white, the others greys between
        self.assertEqual((grey.rows[0][0], grey.rows[0][1], grey.rows[1][2], grey.rows[2][4]),
                         ((0, 0, 0), (255, 255, 255), (107, 107, 107), (215, 215, 215)))
        greys = [colour[0] for colour in GREYS]
        self.assertEqual(greys[2:], sorted(set(greys[2:])))
        self.assertTrue(all(30 <= value <= 225 for value in greys[2:]))
        path = self.path("a.png")
        write_png(path, image)
        self.assertEqual(read_png(path).rows[0][1], (255, 255, 255))
        with self.assertRaises(G64Error):
            write_png(path, image)                                  # no overwriting without asking
        write_png(path, image, overwrite=True)

    def test_filters(self):
        """Every filter of PNG, as other programs write them, for pictures of grey, RGB, RGBA and a palette."""
        rng = random.Random(5)
        for kind, samples in ((0, 1), (2, 3), (6, 4), (4, 2)):
            width, height = 7, 6
            raw = [bytes(rng.randrange(256) for _ in range(width * samples)) for _ in range(height)]
            filtered, previous = b"", bytes(width * samples)
            for y, line in enumerate(raw):
                method = y % 5
                out = bytearray()
                for at, value in enumerate(line):
                    left = line[at - samples] if at >= samples else 0
                    up, corner = previous[at], previous[at - samples] if at >= samples else 0
                    guess = left + up - corner
                    near = min((abs(guess - left), 0, left), (abs(guess - up), 1, up), (abs(guess - corner), 2, corner))[2]
                    out.append(value - (0, left, up, left + up >> 1, near)[method] & 0xFF)
                filtered += bytes([method]) + out
                previous = line
            data = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, kind, 0, 0, 0))
                    + chunk(b"IDAT", zlib.compress(filtered)) + chunk(b"IEND", b""))
            image = decode_png(data)
            for y, line in enumerate(raw):
                expected = [tuple(line[at:at + 3]) if samples >= 3 else (line[at],) * 3
                            for at in range(0, len(line), samples)]
                self.assertEqual(image.rows[y], expected, f"kind {kind}, line {y}")

    def test_too_large_or_damaged_header(self):
        """A small file whose header claims a huge picture is refused before its pixels are unpacked; a header of the wrong
        length is a PngError."""
        big = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 6000, 6000, 8, 0, 0, 0, 0))
               + chunk(b"IDAT", zlib.compress(bytes(6000 * 6001))) + chunk(b"IEND", b""))
        with self.assertRaisesRegex(PngError, "6000 x 6000 pixels is more than this reads"):
            decode_png(big)
        for width, height in ((1, 1 << 22), (1 << 22, 1)):      # few pixels, but as a column it took 734 MB
            thin = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0))
                    + chunk(b"IDAT", zlib.compress(bytes((width + 1) * height))) + chunk(b"IEND", b""))
            with self.assertRaisesRegex(PngError, f"{width} x {height} pixels is more than this reads"):
                decode_png(thin)
        bomb = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 2, 2, 8, 0, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(bytes(50_000_000))) + chunk(b"IEND", b""))
        self.assertEqual(decode_png(bomb).rows, [[(0, 0, 0)] * 2] * 2)
        with self.assertRaisesRegex(PngError, "header is damaged"):
            decode_png(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", b"\0\0") + chunk(b"IEND", b""))

    def test_broken(self):
        good = encode_png(Image(2, 2))
        for data, message in ((b"GIF89a", "not a PNG"), (good[:40] + b"x" + good[41:], "damaged"),
                              (good.replace(b"IDAT", b"IDAX", 1), "damaged")):
            with self.subTest(message), self.assertRaisesRegex(PngError, message):
                decode_png(data)
        with self.assertRaisesRegex(PngError, "not a colour"):
            encode_png(Image(1, 1, 16))
        for palette in ([(1, 2)] * 16, [(1, 2, 3, 4)] * 16, [(1, 2, 256)] * 16):
            with self.assertRaisesRegex(PngError, "each colour of a palette"):
                encode_png(Image(1, 1), palette)
        with self.assertRaises(PngError):
            Image(0, 5)


def chunk(kind, data):
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


class Modes(unittest.TestCase):
    """Each mode on made-up memory. The display window begins at X 24 and line 51; character row 0 at line 51."""

    def test_size_and_border(self):
        for model, size in (("pal", (384, 272)), ("ntsc", (384, 247))):
            picture = draw(screen(model=model))
            self.assertEqual((picture.image.width, picture.image.height), size)
            self.assertEqual((at(picture, -8, 51, model), at(picture, 23, 51, model), at(picture, 24, 50, model)), (14,) * 3)
            self.assertEqual((at(picture, 24, 51, model), at(picture, 343, 250, model)), (6, 6))
            self.assertEqual((at(picture, 344, 100, model), at(picture, 100, 251, model)), (14, 14))
            self.assertEqual(picture.problems, [])

    def test_standard_text(self):
        # code 3 at the first place, whose line 0 is $81: the colour RAM there, $d021 elsewhere
        picture = draw(screen(memory(a0400=b"\x03", a2018=b"\x81\xff"), bytes([5]) + bytes(1023)))
        self.assertEqual([at(picture, x, 51) for x in range(24, 32)], [5, 6, 6, 6, 6, 6, 6, 5])
        self.assertEqual([at(picture, x, 52) for x in range(24, 26)], [5, 5])
        self.assertEqual(at(picture, 32, 51), 6)                     # code 0 is empty

    def test_multicolour_text(self):
        values = dict(d016=0xD8, d021=1, d022=2, d023=3)
        ram = memory(a0400=b"\x03\x03", a2018=b"\x1b")              # 00 01 10 11
        picture = draw(screen(ram, bytes([0x0C, 0x04]) + bytes(1022), **values))
        self.assertEqual([at(picture, x, 51) for x in range(24, 32)], [1, 1, 2, 2, 3, 3, 4, 4])
        self.assertEqual([at(picture, x, 51) for x in range(32, 40)], [1, 1, 1, 4, 4, 1, 4, 4])     # bit 3 clear: hires

    def test_bitmaps(self):
        ram = memory(a0400=b"\x52", a2000=b"\x1b")
        hires = draw(screen(ram, bytes([7]) + bytes(1023), d011=0x3B))
        self.assertEqual([at(hires, x, 51) for x in range(24, 32)], [2, 2, 2, 5, 5, 2, 5, 5])
        multi = draw(screen(ram, bytes([7]) + bytes(1023), d011=0x3B, d016=0xD8, d021=9))
        self.assertEqual([at(multi, x, 51) for x in range(24, 32)], [9, 9, 5, 5, 2, 2, 7, 7])

    def test_extended_colours(self):
        ram = memory(a0400=bytes([0xC1]), a2008=b"\x80")             # code $c1: background 3, character 1
        picture = draw(screen(ram, bytes([7]) + bytes(1023), d011=0x5B, d021=1, d022=2, d023=3, d024=4))
        self.assertEqual([at(picture, x, 51) for x in range(24, 27)], [7, 4, 4])

    def test_the_modes_that_show_black(self):
        """They are black, but a sprite behind them is hidden where they would have a foreground."""
        ram = memory(a0400=b"\x01", a2008=b"\xf0", a2000=b"\xf0", a0340=b"\xff" * 63, a07f8=b"\x0d")
        for control, mode in ((0x5B, 0xD8), (0x7B, 0xC8), (0x7B, 0xD8)):
            with self.subTest(f"{control:02x} {mode:02x}"):
                picture = draw(screen(ram, bytes([8]) + bytes(1023), d011=control, d016=mode,
                                      **sprite(0, 24, 50, 1, d01b=1)))
                self.assertEqual([at(picture, x, 51) for x in range(24, 32)], [0, 0, 0, 0, 1, 1, 1, 1])

    def test_idle_state_and_vertical_scroll(self):
        """With a vertical scroll of 7, row 0 begins at line 55; above it the chip shows the byte at $3fff."""
        ram = memory(a3fff=b"\x80", a0400=b"\x01", a2008=b"\xff" * 8)
        picture = draw(screen(ram, bytes([5]) * 1024, d011=0x1F))
        self.assertEqual([at(picture, x, 52) for x in range(24, 26)], [0, 6])     # black: the matrix is 0 then
        self.assertEqual([at(picture, x, 55) for x in range(24, 26)], [5, 5])
        down = draw(screen(ram, bytes([5]) * 1024, d011=0x18))       # 0: row 0 at line 48, 3 lines above the window
        self.assertEqual(at(down, 24, 51), 5)
        self.assertEqual(at(down, 24, 248), 0)                       # after the last row: idle again

    def test_horizontal_scroll_and_the_small_window(self):
        ram = memory(a0400=b"\x01", a2008=b"\x80")
        picture = draw(screen(ram, bytes([5]) * 1024, d016=0xCB))
        self.assertEqual([at(picture, x, 51) for x in range(24, 29)], [6, 6, 6, 5, 6])
        small = draw(screen(ram, bytes([5]) * 1024, d011=0x13, d016=0xC0))
        self.assertEqual([at(small, x, 55) for x in (30, 31, 334, 335)], [14, 6, 6, 14])
        self.assertEqual([at(small, 100, line) for line in (54, 55, 246, 247)], [14, 6, 6, 14])

    def test_left_of_the_first_character(self):
        """There the chip shows the code of the last character that it drew, as VICE does: in extended colours, the
        background that code chooses."""
        ram = memory(a0400=b"\x00" * 39 + b"\xc0")
        picture = draw(screen(ram, d011=0x5B, d016=0xCA, d021=1, d024=4))
        self.assertEqual([at(picture, x, 52) for x in range(24, 27)], [4, 4, 1])

    def test_screen_off(self):
        picture = draw(screen(d011=0x0B, **sprite(0, 100, 100)))
        self.assertEqual({value for row in picture.image.rows for value in row}, {14})

    def test_banks_and_the_character_rom(self):
        ram = memory(a4400=b"\x02", a6010=b"\x80", ac400=b"\x02", ae010=b"\x80", a0400=b"\x02")
        for bank, expected in ((0x96, 1), (0x94, 1), (0x97, 0)):    # banks 1 and 3: RAM; bank 0: the ROM, line 0 of code 2
            with self.subTest(bank=bank):
                picture = draw(Screen(ram, bytes([1]) * 1024, [Band(0, registers(d018=0x18), bank)], "pal", bytes(4096)))
                self.assertEqual(at(picture, 24, 51), 1 if expected else 6)
        rom = bytearray(4096)
        rom[0x810] = 0x80                                            # $1800: the second half, line 0 of code 2
        picture = draw(Screen(ram, bytes([1]) * 1024, [Band(0, registers(d018=0x16), 0x97)], "pal", bytes(rom)))
        self.assertEqual(at(picture, 24, 51), 1)
        picture = draw(Screen(ram, bytes([1]) * 1024, [Band(0, registers(d018=0x16), 0x97)], "pal"))
        self.assertIn("character ROM", picture.problems[0])


class Sprites(unittest.TestCase):
    SOLID = b"\xff" * 63

    def ram(self, *pointers):
        return memory(a0340=self.SOLID, a0380=b"\x80\x00\x01" + b"\x00" * 57 + b"\x80\x00\x01", a07f8=bytes(pointers))

    def test_place_and_size(self):
        """A sprite with Y n begins in line n + 1, at its X: 24 x 21 pixels, or twice that, wide or tall."""
        for wide, tall in ((0, 0), (1, 0), (0, 1), (1, 1)):
            with self.subTest(wide=wide, tall=tall):
                picture = draw(screen(self.ram(13), **sprite(0, 100, 100, 7, d01d=wide, d017=tall)))
                width, height = 24 << wide, 21 << tall
                inside = [(x, line) for line in range(95, 150) for x in range(90, 160) if at(picture, x, line) == 7]
                self.assertEqual((min(inside), max(inside)), ((100, 101), (99 + width, 100 + height)))
                self.assertEqual(len(inside), width * height)

    def test_multicolour(self):
        data = b"\x1b" + b"\x00" * 62
        picture = draw(screen(memory(a0340=data, a07f8=b"\x0d"), **sprite(0, 100, 100, 7, d01c=1, d025=2, d026=3)))
        self.assertEqual([at(picture, x, 101) for x in range(100, 108)], [6, 6, 2, 2, 7, 7, 3, 3])

    def test_order_and_priority(self):
        """A lower number is in front. A sprite with its bit in $d01b is behind the foreground, and so are those behind it:
        the sprite in front decides."""
        ram = memory(a0340=self.SOLID, a07f8=b"\x0d\x0d", a0400=b"\x01", a2008=b"\xff" * 8)
        both = {**sprite(0, 24, 50, 2), **sprite(1, 30, 50, 3), "d015": 3}
        picture = draw(screen(ram, bytes([5]) * 1024, **both))
        self.assertEqual([at(picture, x, 52) for x in (24, 30, 50)], [2, 2, 3])
        behind = draw(screen(ram, bytes([5]) * 1024, **both, d01b=1))
        self.assertEqual([at(behind, x, 52) for x in (24, 30, 35, 50)], [5, 5, 2, 3])    # 30: sprite 1 is hidden too
        self.assertEqual(at(behind, 24, 51 + 8 * 25 - 1), 6)        # line 250: no character there

    def test_under_the_border_and_at_the_edges(self):
        ram = self.ram(13)
        picture = draw(screen(ram, **sprite(0, 10, 40)))
        self.assertEqual({at(picture, x, line) for x in range(10, 34) for line in range(41, 62)}, {14, 1})
        self.assertEqual(at(picture, 24, 51), 1)
        self.assertEqual(at(picture, 23, 51), 14)
        for x, model, seen in ((500, "pal", 24), (504, "pal", None), (508, "ntsc", 24), (511, "ntsc", 24)):
            with self.subTest(x=x, model=model):                    # 48 wide: on the right, and on, from X 0
                picture = draw(screen(ram, model=model, **sprite(0, x, 100, d01d=1)))
                self.assertEqual(at(picture, 24, 101, model) == 1, seen is not None)

    def test_shown_twice(self):
        """A sprite that begins again after it ended, with the Y of a second band: drawn, and said."""
        first = registers(**sprite(0, 100, 60))
        second = registers(**sprite(0, 100, 150))
        picture = draw(screen(self.ram(13), bands=[Band(0, first), Band(100, second)]))
        self.assertEqual((at(picture, 100, 61), at(picture, 100, 151)), (1, 1))
        self.assertIn("sprite 0 is shown 2 times", picture.problems[0])

    def test_pointers_of_a_band(self):
        ram = self.ram(13)
        first = Band(0, registers(**sprite(0, 100, 60)))
        second = Band(100, registers(**sprite(0, 100, 150)), memory={0x07F8: 14})
        picture = draw(screen(ram, bands=[first, second]))
        self.assertEqual([at(picture, x, 152) for x in (100, 101)], [6, 6])     # $0380: only the first and last pixel
        self.assertEqual([at(picture, x, 151) for x in (100, 101, 123)], [1, 6, 1])


class Bands(unittest.TestCase):
    def test_a_split(self):
        bands = [Band(0, registers(d020=1)), Band(150, registers(d020=2, d021=3))]
        picture = draw(screen(bands=bands))
        self.assertEqual([at(picture, 0, line) for line in (149, 150, 287, 16)], [1, 2, 2, 1])      # line 0 begins band 1
        self.assertEqual([at(picture, 100, line) for line in (149, 150)], [6, 3])
        self.assertEqual((picture.problems, picture.unsure), ([], set()))

    def test_a_change_where_it_can_be_seen(self):
        bands = [Band(0, registers(d020=1)), Band(150, registers(d020=2), cycle=30)]
        picture = draw(screen(bands=bands))
        self.assertEqual([at(picture, 0, line) for line in (150, 151)], [1, 2])
        self.assertEqual(picture.unsure, {150 - 16})
        self.assertIn("line 150 at cycle 30", picture.problems[0])

    def test_sprites_see_a_change_before_the_end_of_the_line(self):
        """From cycle 55 on, the chip looks at the sprites of the next line: a sprite enabled at cycle 40 of line 100, with
        Y = 100, begins in line 101."""
        bands = [Band(0, registers()), Band(100, registers(**sprite(0, 100, 100)), cycle=40)]
        picture = draw(screen(memory(a0340=b"\xff" * 63, a07f8=b"\x0d"), bands=bands))
        self.assertEqual(at(picture, 100, 101), 1)
        late = [Band(0, registers()), Band(100, registers(**sprite(0, 100, 100)), cycle=62)]
        self.assertEqual(at(draw(screen(memory(a0340=b"\xff" * 63, a07f8=b"\x0d"), bands=late)), 100, 101), 6)

    def test_a_bad_line_that_begins_where_the_line_can_be_seen(self):
        """A write to $d011 at cycle 22 of line 153 makes it a bad line: the chip reads part of the row again, and shows that
        until the next bad line. Every line until then is named. From the idle state, the rows are shifted until the frame
        ends."""
        bands = [Band(0, registers(d011=0x18)), Band(153, registers(d011=0x19), cycle=22)]
        picture = draw(screen(bands=bands, model="ntsc"))
        rows = {module.row_of(screen(model="ntsc"), line) for line in range(153, 161)}
        self.assertLessEqual(rows, picture.unsure)
        self.assertNotIn(module.row_of(screen(model="ntsc"), 161), picture.unsure)
        self.assertTrue(any("bad line in line 153" in problem and "153 to 160" in problem for problem in picture.problems),
                        picture.problems)
        idle = [Band(0, registers(d011=0x1F)), Band(0x33, registers(d011=0x1B), cycle=30)]
        picture = draw(screen(bands=idle, model="ntsc"))
        named = {(row + 28) % 263 for row in picture.unsure}
        self.assertLessEqual(set(range(0x33, 263)), named)
        self.assertNotIn(0x32, named)

    def test_a_bad_line_that_ends_before_the_line_can_be_seen(self):
        """A write to $d011 at cycle 8 of line 153 ends the bad line that its first cycles had: VICE shows every row after it
        shifted until the frame ends, and every line from 153 on is named. One at cycle 11 that begins a bad line is named
        until the next bad line."""
        bands = [Band(0, registers(d011=0x19)), Band(153, registers(d011=0x1A), cycle=8)]
        picture = draw(screen(bands=bands, model="pal"))
        named = {(row + 16) % 312 for row in picture.unsure}
        self.assertLessEqual(set(range(153, 16 + 272)), named)
        self.assertNotIn(152, named)
        self.assertTrue(any("bad line in line 153" in problem for problem in picture.problems), picture.problems)
        bands = [Band(0, registers(d011=0x18)), Band(153, registers(d011=0x19), cycle=11)]
        named = {(row + 16) % 312 for row in draw(screen(bands=bands, model="pal")).unsure}
        self.assertEqual(named, set(range(153, 161)))

    def test_a_bottom_border_that_closes_late(self):
        """$d011 makes line 247 the bottom line after its first cycle: VICE closes the border only at the left edge, after
        the chip fetched a character of that line, which the first line of the next frame shows left of its first one."""
        for cycle, named in ((9, True), (0, False)):
            with self.subTest(cycle=cycle):
                bands = [Band(0, registers(d011=0x1B, d016=0xC9)), Band(247, registers(d011=0x13, d016=0xC9), cycle=cycle)]
                picture = draw(screen(bands=bands))
                self.assertEqual(module.row_of(screen(), 51) in picture.unsure, named)

    def test_a_border_that_no_line_opens_or_closes(self):
        """Whether it is open depends on the frames before: every line is named."""
        bands = [Band(12, registers(d011=0x03)), Band(100, registers(d011=0x1B)), Band(249, registers(d011=0x03))]
        picture = draw(screen(bands=bands, model="ntsc"))
        self.assertEqual(picture.unsure, set(range(247)))
        self.assertTrue(any("upper and lower border" in problem for problem in picture.problems), picture.problems)

    def test_mistakes(self):
        for kwargs, message in (({"model": "secam"}, "model"), ({"ram": bytes(100)}, "memory has 100 bytes"),
                                ({"colours": bytes(5)}, "colour RAM"), ({"charrom": bytes(9)}, "character ROM"),
                                ({"bands": [Band(400, registers())]}, "line 400"),
                                ({"bands": [Band(0, bytes(5))]}, "5 registers"),
                                ({"bands": [Band(0, registers()), Band(0, registers())]}, "two bands"),
                                ({"bands": [Band(0, registers(), cycle=70)]}, "cycle 70"),
                                ({"bands": [Band(0, registers(), 300)]}, "not a byte")):
            with self.subTest(message), self.assertRaisesRegex(PictureError, message):
                draw(screen(**kwargs))
        with self.assertRaisesRegex(PictureError, "no band"):
            draw(Screen(memory(), bytes(1024), [], "pal"))


class RawBytes(unittest.TestCase):
    def test_sprite_pixels(self):
        rows = sprite_pixels(b"\x80\x00\x01" + b"\x00" * 60)
        self.assertEqual((rows[0][0], rows[0][1], rows[0][23], len(rows), len(rows[0])), (2, 0, 2, 21, 24))
        rows = sprite_pixels(b"\x1b" + b"\x00" * 62, multicolour=True)
        self.assertEqual(rows[0][:8], [0, 0, 1, 1, 2, 2, 3, 3])
        with self.assertRaises(PictureError):
            sprite_pixels(b"\x00" * 62)

    def test_sheets(self):
        data = (b"\xff" * 63 + b"\x00") * 9 + b"\xff" * 10
        image = sprite_sheet(data, colours=(0, 2, 5, 3), columns=4)
        self.assertEqual((image.width, image.height), (4 * 25 + 1, 3 * 22 + 1))
        self.assertEqual((image.rows[0][0], image.rows[1][1], image.rows[1][24], image.rows[1][26]), (0, 5, 5, 5))
        self.assertEqual(image.rows[1][25], 0)                      # the gap between two sprites
        font = character_sheet(b"\x80" + b"\x00" * 7 + b"\x01" + b"\x00" * 7, colours=(0, 1), columns=2)
        self.assertEqual((font.width, font.height, font.rows[1][1], font.rows[1][2]), (19, 10, 1, 0))
        coloured = character_sheet(b"\x1b" * 8, multicolour=True, colours=(0, 1, 2, 3), columns=1)
        self.assertEqual(coloured.rows[1][1:9], [0, 0, 1, 1, 2, 2, 3, 3])
        for wrong in (lambda: sprite_sheet(b"\x00" * 10), lambda: character_sheet(b"\x00" * 3),
                      lambda: sprite_sheet(b"\x00" * 64, colours=(1, 2)), lambda: character_sheet(b"\0" * 8, colours=(0, 16))):
            with self.assertRaises(PictureError):
                wrong()

    def test_bitmaps(self):
        cells = bitmap_picture(bytes(range(16)), width=16)
        self.assertEqual((cells.width, cells.height), (16, 8))
        self.assertEqual(cells.rows[1][8:16], [0, 0, 0, 0, 1, 0, 0, 1])          # byte 9: the second cell, line 1
        rows = bitmap_picture(bytes(range(16)), width=16, layout="rows")
        self.assertEqual(rows.rows[0][8:16], [0, 0, 0, 0, 0, 0, 0, 1])           # byte 1
        multi = bitmap_picture(b"\x1b", width=8, multicolour=True, colours=(4, 5, 6, 7), layout="rows")
        self.assertEqual(multi.rows[0], [4, 4, 5, 5, 6, 6, 7, 7])
        for wrong in ({"width": 12}, {"layout": "spiral"}, {"width": 800}):
            with self.subTest(wrong), self.assertRaises(PictureError):
                bitmap_picture(bytes(16), **wrong)


class ViceNumbers(unittest.TestCase):
    def test_a_bmp_of_vice(self):
        """The colour numbers come from the order of the colours in the file, not from their red, green and blue."""
        image = module.vice_numbers(fakevice.bmp(384, 247, 9, [(255 - n, n, 7) for n in range(16)]))
        self.assertEqual((image.width, image.height, {value for row in image.rows for value in row}), (384, 247, {9}))
        with self.assertRaisesRegex(PictureError, "not a BMP"):
            module.vice_numbers(encode_png(Image(2, 2)))


class Files(WithFolder):
    PALETTE = "# made up\n# TYPE:VICII\n\n" + "".join(f"# colour {n}\n{n:02X} {n * 16:02X} {255 - n:02X}\n" for n in range(16))

    def test_palette_and_rom(self):
        path = self.path("made.vpl", self.PALETTE.encode())
        palette = read_palette(path)
        self.assertEqual((len(palette), palette[2]), (16, (2, 32, 253)))
        for text, message in (("01 02\n" * 16, "not a colour"), ("01 02 03\n" * 15, "15 colours"), ("xx yy zz\n", "not a")):
            with self.subTest(message), self.assertRaisesRegex(PictureError, message):
                read_palette(self.path("bad.vpl", text.encode()))
        self.assertEqual(read_charrom(self.path("rom.bin", bytes(8192))), bytes(4096))
        with self.assertRaisesRegex(PictureError, "4096"):
            read_charrom(self.path("short.bin", bytes(10)))
        folder = os.path.join(self.folder, "vice", "C64")
        os.makedirs(folder)
        for name, data in (("pepto-pal.vpl", self.PALETTE.encode()), ("chargen-901225-01.bin", FONT)):
            with open(os.path.join(folder, name), "wb") as file:
                file.write(data)
        self.assertEqual(read_vice_files(os.path.dirname(folder), "pal"), (palette, FONT))
        self.assertEqual(read_vice_files(folder, "pal")[1], FONT)
        with self.assertRaises(OSError):
            read_vice_files(folder, "ntsc")                          # no NTSC palette there

    def run_it(self, *words):
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            status = module.main(list(words))
        return status, output.getvalue(), errors.getvalue()

    def test_command_line(self):
        ram = self.path("ram.bin", memory(a0400=b"\x01", a2008=b"\x80"))
        colours = self.path("colours.bin", bytes([2]) * 1024)
        regs = self.path("regs.bin", registers())
        palette = self.path("made.vpl", self.PALETTE.encode())
        status, output, _ = self.run_it("screen", ram, colours, regs, self.path("s.png"), "--palette", palette, "--model",
                                        "pal")
        self.assertEqual(status, 0, output)
        image = read_png(self.path("s.png"))
        self.assertEqual((image.width, image.height, image.rows[35][32]), (384, 272, (2, 32, 253)))
        bands = self.path("bands.json", module._bands_text([Band(0, registers()), Band(100, registers(d020=1))]).encode())
        status, output, _ = self.run_it("screen", ram, colours, self.path("t.png"), "--bands", bands)
        self.assertEqual(read_png(self.path("t.png")).rows[100][0], (255, 255, 255))
        self.assertIn("in greys, 0 black and 1 white: give --palette for colours", output)
        data = self.path("data.bin", b"\x00\x00" + b"\xff" * 64 * 3)
        for command, more, size in (("sprites", ["--count", "2"], (51, 23)), ("chars", ["--multicolour"], (145, 19)),
                                    ("bitmap", ["--width", "16", "--layout", "rows"], (16, 96))):
            with self.subTest(command):
                status, output, errors = self.run_it(command, data + "@2", self.path(f"{command}.png"), *more)
                self.assertEqual(status, 0, errors)
                image = read_png(self.path(f"{command}.png"))
                self.assertEqual((image.width, image.height), size)
        status, _, errors = self.run_it("screen", ram, colours, regs, self.path("s.png"))
        self.assertNotEqual(status, 0)
        self.assertIn("exists", errors)
        status, _, errors = self.run_it("bitmap", data, self.path("x.png"), "--width", "7")
        self.assertIn("multiple of 8", errors)
        status, _, errors = self.run_it("screen", ram, colours, self.path("y.png"))
        self.assertIn("give the file of the registers", errors)

    def test_small_mistakes_and_defaults(self):
        data = self.path("data.bin", b"\xff" * 64 * 3)
        status, _, errors = self.run_it("sprites", data + "@zz", self.path("a.png"))
        self.assertEqual((status, errors), (1, "error: not a hexadecimal number of up to 6 digits: zz\n"))
        for count in ("0", "-1", "x"):
            with self.subTest(count), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                self.run_it("sprites", data, self.path("b.png"), "--count", count)
        status, _, errors = self.run_it("sprites", data, self.path("c.png"), "--colours", "0,1")    # one colour: two
        self.assertEqual((status, errors), (0, ""))
        self.assertEqual(read_png(self.path("c.png")).rows[1][1], (255, 255, 255))
        status, _, errors = self.run_it("sprites", data, self.path("d.png"), "--colours", "0,1", "--multicolour")
        self.assertIn("give 4 colour numbers", errors)
        status, _, errors = self.run_it("chars", data, self.path("e.png"))         # visible without a palette
        self.assertEqual(read_png(self.path("e.png")).rows[1][1], (255, 255, 255))
        self.assertEqual(module.make_parser().parse_args(["chars", data, "f.png"]).model, "ntsc")
        self.assertEqual((Screen(bytes(65536), bytes(1024), [Band(0, bytes(47))]).model,
                          module.read_vice_files.__defaults__), ("ntsc", ("ntsc",)))
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            module.make_parser().parse_args(["capture", "x.ini", "f.png", "--model", "pal"])   # the config's model holds
        example = read_palette(os.path.join(ROOT, "examples", "palette.txt"))
        status, _, errors = self.run_it("chars", data, self.path("g.png"), "--palette",
                                        os.path.join(ROOT, "examples", "palette.txt"), "--colours", "6,7")
        self.assertEqual(read_png(self.path("g.png")).rows[1][1], example[7])

    def test_file_of_bands(self):
        bands = [Band(0, registers()), Band(100, registers(d020=1), 0x96, {0x07F8: 13}, cycle=20)]
        path = self.path("bands.json", module._bands_text(bands, {0x2000, 0x10005}).encode())
        back, changed = module.read_bands(path)
        self.assertEqual((back, changed), (bands, {0x2000, 0x10005}))
        self.assertEqual(module.read_bands(self.path("list.json", b'[{"first": 3, "registers": "' + bytes(47).hex().encode()
                                                     + b'"}]'))[0], [Band(3, bytes(47))])
        with self.assertRaisesRegex(PictureError, "not a file of bands"):
            module.read_bands(self.path("bad.json", b'{"bands": [{"first": 1}]}'))


class Collect(WithFolder):
    """collect() with the stand-in for VICE, whose chips are plain memory, except the line of the picture."""

    def test_bands_from_a_program(self):
        emulator = self.start()
        emulator.run(1)
        # wait for line 100, border 2; wait for line 200, border 5; wait for line 0, again
        code = bytes.fromhex("ad12d0 c964 d0f9 a902 8d20d0 ad12d0 c9c8 d0f9 a905 8d20d0 ad12d0 d0fb 4c00c0")
        emulator.write(0xC000, code)
        emulator.write(0xD020, b"\x05")
        emulator.set_registers(pc=0xC000)
        emulator.run(2)
        found = collect(emulator)
        lines = sorted((band.first, band.registers[0x20]) for band in found.bands)
        self.assertEqual([value for _, value in lines], [5, 2, 5])
        self.assertEqual([line for line, _ in lines][1:], [100, 200])
        self.assertEqual((len(found.memory), len(found.colours), found.model), (65536, 1024, "ntsc"))
        self.assertEqual(emulator.run(1).reason, "frames")          # no breakpoint is left
        picture = draw(found)
        self.assertEqual(at(picture, 0, 99, "ntsc"), 5)
        self.assertEqual(at(picture, 0, 101, "ntsc"), 2)

    def test_not_at_the_end_of_a_frame(self):
        emulator = self.start()
        emulator.run(1)
        emulator.step(300)
        with self.assertRaisesRegex(PictureError, "end of a frame"):
            collect(emulator)


@unittest.skipUnless(VICE, "set C64RE_VICE to the path of x64sc with the vice-mcp add-on")
class AgainstTheEmulator(WithVice):
    """Random screens, drawn here and by VICE: no difference, except in lines that the result names."""

    def test_colour_numbers_of_vices_picture(self):
        """The way that the README recommends: VICE's picture as a BMP file, and vice_numbers()."""
        for model in ("ntsc", "pal"):
            emulator = self.start(model=model)
            emulator.run(150)
            for number in range(16):
                emulator.write(0xD020, bytes([number]), "io")
                emulator.run(1)
                image = module.vice_numbers(emulator.picture(kind="bmp"))
                self.assertEqual((image.rows[0][0], image.rows[-1][-1]), (number, number), f"{model}, colour {number}")
            emulator.stop()

    def compare(self, model, split, seed):
        rng = random.Random(seed)
        geometry = module.MODELS[model]
        emulator = self.start(model=model)
        emulator.run(150)
        emulator.write(vicprograms.CODE, bytes.fromhex("78 4c0110"))
        emulator.set_registers(pc=vicprograms.CODE)
        charrom = emulator.read(0xD000, 4096, "rom")
        compared = 0
        for case in range(CASES):
            ram = rng.randbytes(65536)
            emulator.write(2, ram[2:0x1000], "ram")
            emulator.write(0x2000, ram[0x2000:], "ram")
            emulator.write(0xD800, rng.randbytes(1024), "io")
            first = (vicprograms.random_registers(rng), rng.randrange(256))
            if split:
                # anywhere, also where bad lines and the borders begin and end, with any $d011
                second = vicprograms.random_registers(rng)
                place = rng.randrange(geometry.lines)
                back = rng.choice([line for line in range(geometry.lines)
                                   if 10 < (line - place) % geometry.lines < geometry.lines - 10])
                code = vicprograms.program(first, (second, rng.randrange(256)), place, back)
            else:
                code = vicprograms.program(first)
            emulator.write(vicprograms.CODE, code, "ram")
            emulator.set_registers(pc=vicprograms.CODE)
            emulator.run(3)
            screen = collect(emulator)
            screen.charrom = charrom
            picture = draw(screen)
            shot = module.vice_numbers(emulator.picture(kind="bmp"))
            different = [(x, y) for y in range(shot.height) for x in range(shot.width)
                         if y not in picture.unsure and shot.rows[y][x] != picture.image.rows[y][x]]
            self.assertEqual(different[:10], [], f"{model}, case {case}: {len(different)} pixels differ")
            compared += shot.width * (shot.height - len(picture.unsure))
        return compared

    def test_random_screens(self):
        for model in ("ntsc", "pal"):
            with self.subTest(model):
                self.assertGreater(self.compare(model, False, 1), CASES * 90000)

    def test_random_screens_with_a_split(self):
        for model in ("ntsc", "pal"):
            with self.subTest(model):
                # a split that changes $d011 can make many lines unsure, but most of the picture is still compared
                self.assertGreater(self.compare(model, True, 2), CASES * 60000)


if __name__ == "__main__":
    unittest.main()
