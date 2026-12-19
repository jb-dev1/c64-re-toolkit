r"""Draw what the video chip of the C64 shows, from memory and the chip's registers, and draw raw bytes as sprites,
characters or bitmaps.

    from c64re.pictures import Band, Screen, draw, read_vice_files
    palette, charrom = read_vice_files("/usr/share/vice", "pal")          # from your own VICE; none is included here
    screen = Screen(ram, colours, [Band(0, registers, 0x97)], "pal", charrom)
    picture = draw(screen)
    picture.image.rows[y][x]                    # a colour number from 0 to 15
    picture.problems                            # what could not be drawn as it is
    write_png("screen.png", picture.image, palette)

    screen = collect(emulator)                  # one frame of a running c64re.emulator, with a band for each change
    sprite_sheet(data), character_sheet(font), bitmap_picture(data, 320)     # raw bytes, without a screen

Run "python3 -m c64re.pictures --help" for the command line.

The picture has the size of VICE's with its normal borders: 384 x 247 pixels in NTSC, 384 x 272 in PAL. Its column c shows the
X coordinate c - 8 of the sprites, and row r the line r + 28 of the picture in NTSC (after line 262 comes line 0), or r + 16
in PAL. The chip is drawn line by line: registers that change within a line, and memory that changes during the frame, are not
seen. A Band gives the registers from a line on.
"""
import argparse
import dataclasses
import json
import os
import sys

from c64re.g64 import G64Error, count_of, read_input, run_command
from c64re.memory import SIZE, hexadecimal, positive
from c64re.png import Image, write_png

__all__ = ["Band", "Picture", "Screen", "bitmap_picture", "character_sheet", "collect", "colour_numbers", "draw",
           "read_charrom", "read_palette", "read_vice_files", "sprite_pixels", "sprite_sheet", "vice_numbers"]

REGISTERS = 47                                  # $d000-$d02e
COLOURS = 1024                                  # the colour RAM, $d800-$dbff; only the lower four bits count


@dataclasses.dataclass(frozen=True)
class Geometry:
    lines: int                                  # in a frame
    cycles: int                                 # in a line
    width: int                                  # how many X coordinates a line has for the sprites
    first: int                                  # the line in the top row of VICE's picture
    height: int                                 # of VICE's picture
    frame_end: int                              # the line at whose beginning VICE ends a frame


MODELS = {"ntsc": Geometry(263, 65, 512, 28, 247, 12), "pal": Geometry(312, 63, 504, 16, 272, 0)}
LEFT = -8                                       # the X coordinate in the left column of VICE's picture
WIDTH = 384
VISIBLE = range(12, 61)                         # the cycles of a line, counted from 0, in which the picture can be seen
SPRITES = 55                                    # the cycle from which on the chip looks at the sprites for the next line
FETCHES = 52                                    # from here to cycle 11 of the next line it fetches their data
MATRIX = range(12, 55)                          # the cycles in which a change of $d011 can begin or end a bad line


class PictureError(G64Error):
    """Something cannot be drawn; the message says why."""


@dataclasses.dataclass
class Band:
    """The registers of the video chip from one line of the picture on, until the next band. The last band goes on at the
    top of the next frame, until the first one. `bank` is $dd00, whose lowest two bits choose the 16 KB that the chip sees.
    `memory` can hold bytes that were different while this band was shown, such as the pointers of the sprites:
    {address: value}. `cycle` is the cycle of the line, counted from 0, from which on the registers hold. In the part of the
    line that can be seen, from cycle 12 to 60, the line is drawn as before, and from the next line on as after; that line
    is then among the problems. From cycle 55 on, the sprites of the next line are as after."""
    first: int
    registers: bytes
    bank: int = 0x97
    memory: dict = dataclasses.field(default_factory=dict)
    cycle: int = 0


@dataclasses.dataclass
class Screen:
    """Everything that the picture is made of. `memory` is the 64 KB of RAM, `colours` the 1 KB of colour RAM. `charrom` is
    the 4 KB character ROM, which the chip sees at $1000-$1fff and $9000-$9fff; None if you do not have it. `problems` are
    things that the maker of the Screen knew could not be drawn, and `unsure` the lines of the picture that they concern.
    `changed` holds the addresses of RAM, and 0x10000 plus the place in the colour RAM, that changed while the frame was
    drawn: the lines that show them are drawn with memory as it is, and named among the problems."""
    memory: bytes
    colours: bytes
    bands: list
    model: str = "ntsc"
    charrom: bytes = None
    problems: list = dataclasses.field(default_factory=list)
    unsure: set = dataclasses.field(default_factory=set)
    changed: set = dataclasses.field(default_factory=set)


@dataclasses.dataclass
class Picture:
    """`image` holds colour numbers. `first_line` and `left` are the line and the X coordinate of the top left pixel.
    `problems` says what could not be drawn as it is, and `unsure` holds the rows of the image that this concerns."""
    image: Image
    first_line: int
    left: int
    problems: list
    unsure: set


# ---------------------------------------------------------------------------------------------------- the video chip

class _Chip:
    """The state of the video chip from line to line."""

    def __init__(self, screen, geometry, bands, problems):
        self.screen, self.geometry, self.problems = screen, geometry, problems
        # the band at the beginning of each line, and that at the cycle where the chip looks at the sprites
        self.band_of, self.end_of, self.early_of, self.last_of, self.first_of = [], [], [], [], []
        for line in range(geometry.lines):
            for when, table in ((VISIBLE.start, self.band_of), (SPRITES + 1, self.end_of), (16, self.early_of),
                                (geometry.cycles, self.last_of), (1, self.first_of)):
                earlier = [band for band in bands if (band.first, band.cycle) < (line, when)]
                table.append(earlier[-1] if earlier else bands[-1])
        # $d011 in the cycles where it can begin or end a bad line; and every value it has in line $30, which decides
        # whether there are bad lines in this frame
        self.inside = [[] for _ in range(geometry.lines)]
        # and the value that $d011 had in the first cycles of a line, before a write in cycles 1 to 11: the chip looks for a
        # bad line from the first cycle on
        self.early = [[] for _ in range(geometry.lines)]
        previous = bands[-1]
        for band in bands:
            if band.cycle in MATRIX:
                self.inside[band.first].append(band.registers[0x11])
            elif 0 < band.cycle < MATRIX.start:
                self.early[band.first].append(previous.registers[0x11])
            previous = band
        before = [band for band in bands if (band.first, band.cycle) < (0x30, 0)]
        self.den_values = [(before[-1] if before else bands[-1]).registers[0x11]]
        self.den_values += [band.registers[0x11] for band in bands if band.first == 0x30]
        self.vcbase, self.rc, self.display, self.den = 0, 7, False, False
        self.codes, self.cells = bytes(40), bytes(40)           # the row that the last bad line read
        self.latch = 0, 0                                       # the code and colour of the last character drawn
        self.vertical = True                                    # the flip-flop of the upper and lower border
        self.border_turns = 0                                   # how often a line set or cleared it, in this frame
        self.garbled, self.late = None, {}  # after a bad line that began or ended late: until when, and the lines
        self.latch_unsure, self.unsure_latch = False, set()     # whether the last character drawn is not sure; lines
        self.dma, self.shown, self.expand = [False] * 8, [False] * 8, [True] * 8
        self.mcbase, self.data = [63] * 8, [None] * 8
        self.next = []                                          # the sprites of the next line: (number, 3 bytes)
        self.starts = [[] for _ in range(8)]                    # the lines where each sprite began, in this frame
        self.charrom_missing = False
        self.touched, self.at = set(), 0                        # lines that show memory that changed; the line now
        self.stretch = bands[-1].registers[0x17]                # $d017 as the sprites saw it last
        self.wobbly = set()                                     # sprites whose stretching changed while they were shown
        self.wobbled = set()
        self.wobbling = [0] * 8             # lines after its end in which such a sprite may still be shown in VICE
        self.fetching = set()                                   # lines whose sprites were fetched while memory switched
        previous = bands[-1]
        self.switches = [[] for _ in range(geometry.lines)]     # the lines whose sprite data may come from two places
        for band in bands:
            switched = (band.registers[0x18] != previous.registers[0x18] or (band.bank ^ previous.bank) & 3
                        or band.memory != previous.memory)
            if switched and (band.cycle >= FETCHES or band.cycle < VISIBLE.start):
                self.switches[band.first if band.cycle >= FETCHES else band.first - 1].append(band)
            previous = band

    def read(self, band, offset):
        """A byte as the chip sees it: `offset` in its 16 KB."""
        bank = 3 - (band.bank & 3)
        offset &= 0x3FFF
        if bank in (0, 2) and 0x1000 <= offset < 0x2000:
            if self.screen.charrom is None:
                self.charrom_missing = True
                return 0
            return self.screen.charrom[offset - 0x1000]
        address = bank << 14 | offset
        value = band.memory.get(address)
        if value is not None:
            return value
        if address in self.screen.changed:
            self.touched.add(self.at)
        return self.screen.memory[address]

    def _bad(self, line, control):
        return self.den and 0x30 <= line <= 0xF7 and line & 7 == control & 7

    def line(self, line):
        """Go through one line, and return what is needed to draw it."""
        band, end = self.band_of[line], self.end_of[line]
        registers = band.registers
        control, matrix = registers[0x11], registers[0x18]
        if line == 0:
            self.vcbase, self.garbled = 0, None
        if line == 0x30:
            self.den = any(value & 0x10 for value in self.den_values)
        bad = self._bad(line, control)
        self.at = line
        if bad and self.garbled == "row":
            self.garbled = None
        if bad:
            self.display, self.rc = True, 0
            screen = (matrix >> 4) * 0x400
            self.codes = bytes(self.read(band, screen + (self.vcbase + at & 0x3FF)) for at in range(40))
            self.cells = bytes(self.screen.colours[self.vcbase + at & 0x3FF] & 15 for at in range(40))
            if any(SIZE + (self.vcbase + at & 0x3FF) in self.screen.changed for at in range(40)):
                self.touched.update(range(line, line + 8))
        # A write to $d011 that begins or ends a bad line in the middle of the line: the chip reads only part of the row
        # of characters, and shows that until the next bad line. If it was idle before, it also counts the row only in
        # part, and every row after it, until the frame ends, is shifted.
        if any(self._bad(line, value) != bad for value in self.inside[line]):
            self.garbled = "row" if self.display else "frame"
            self.display = True
            self.late[line] = line
        # A write before cycle 12 that ends a bad line: the chip was in a bad line in the first cycles, and VICE shows every
        # row after it shifted until the frame ends. One that begins a bad line is like one in the middle of the line.
        for value in self.early[line]:
            if self._bad(line, value) and not bad:
                self.garbled, self.display, self.late[line] = "frame", True, line
            elif self._bad(line, value) != bad:
                self.garbled = self.garbled or ("row" if self.display else "frame")
                self.display, self.late[line] = True, line
        if self.garbled:
            self.late[max(start for start in self.late if start <= line)] = line
        was_open = not self.vertical
        self._border(line, control)
        if was_open and self.vertical and line != self._bottom(self.first_of[line].registers[0x11]):
            # The bottom border closed in this line after its first cycle, at the left edge: the chip has fetched a
            # character or two of it, which the next line that is not under the border shows left of its first character
            self.latch_unsure = True
        graphics = None
        if not self.vertical:
            # Left of the first character, the line shows the last character of the line before that was not under the
            # upper or lower border. If that line was drawn approximately, so is this one.
            if self.latch_unsure and registers[0x16] & 7:
                self.unsure_latch.add(line)
            graphics = self._graphics(band)
            self.latch_unsure = bool(self.garbled)
        drawn = self.vertical
        self._border(line, self.last_of[line].registers[0x11])     # again in the last cycle of the line
        sprites = self.next
        # the end of the line: cycles 55 to 58
        if self.rc == 7:
            self.vcbase = self.vcbase + 40 * self.display & 0x3FF
            self.display = self.display and self._bad(line, end.registers[0x11])
        if self.display:
            self.rc = self.rc + 1 & 7
        self._sprites(end, line)
        return band, drawn, graphics, sprites

    @staticmethod
    def _bottom(control):
        return 251 if control & 8 else 247

    def _border(self, line, control):
        top, bottom = (51, 251) if control & 8 else (55, 247)
        if line == bottom:
            self.vertical = True
            self.border_turns += 1
        if line == top and control & 0x10:
            self.vertical = False
            self.border_turns += 1

    def _graphics(self, band):
        """Colour and foreground for the X coordinates 24 to 343."""
        registers = band.registers
        control, matrix = registers[0x11], registers[0x18]
        ecm, bmm, mcm = control >> 6 & 1, control >> 5 & 1, registers[0x16] >> 4 & 1
        backgrounds = [registers[0x21 + at] & 15 for at in range(4)]
        scroll = registers[0x16] & 7
        # Left of the first character, the chip shows the code and colour of the last character that it drew, with nothing
        # in front, in the mode of now. That was seen in VICE.
        result = [self._pixel(ecm, bmm, mcm, backgrounds, *self.latch, 0, at) for at in range(8)][:scroll]
        for column in range(40):
            if self.display:
                code, cell = self.codes[column], self.cells[column]
                if bmm:
                    address = (matrix & 8) << 10 | (self.vcbase + column & 0x3FF) << 3 | self.rc
                else:
                    address = (matrix >> 1 & 7) << 11 | code << 3 | self.rc
                if ecm:
                    address &= 0x39FF
            else:
                code = cell = 0
                address = 0x39FF if ecm else 0x3FFF
            data = self.read(band, address)
            result += [self._pixel(ecm, bmm, mcm, backgrounds, code, cell, data, at) for at in range(8)]
        self.latch = code, cell
        return result[:320]

    @staticmethod
    def _pixel(ecm, bmm, mcm, backgrounds, code, cell, data, at):
        bit, pair = data >> (7 - at) & 1, data >> (6 - (at & 6)) & 3
        if not ecm and not bmm and not mcm:
            return (cell if bit else backgrounds[0]), bit
        if not ecm and not bmm:
            if cell & 8:
                return [backgrounds[0], backgrounds[1], backgrounds[2], cell & 7][pair], pair >> 1
            return (cell & 7 if bit else backgrounds[0]), bit
        if not ecm and not mcm:
            return (code >> 4 if bit else code & 15), bit
        if not ecm:
            return [backgrounds[0], code >> 4, code & 15, cell][pair], pair >> 1
        if not bmm and not mcm:
            return (cell if bit else backgrounds[code >> 6]), bit
        # The modes that are not documented show black, but their foreground still counts for the sprites
        if bmm and not mcm:
            return 0, bit
        return 0, (pair >> 1 if bmm or cell & 8 else bit)

    def _sprites(self, band, line):
        """What the chip does for the sprites at the end of a line, and at the beginning of the next one."""
        registers = band.registers
        following = (line + 1) % self.geometry.lines
        early = self.early_of[following].registers[0x17]
        # If the stretching of a sprite changes while it is shown, VICE counts its lines in a way that depends on the
        # exact cycle. That is not drawn exactly.
        for number in range(8):
            if self.dma[number] and (self.stretch ^ registers[0x17] | registers[0x17] ^ early) >> number & 1:
                self.wobbly.add(number)
                self.wobbled.add(number)
        self.stretch = early
        for number in range(8):
            bit = 1 << number
            stretched = registers[0x17] & bit
            if not stretched:
                self.expand[number] = True
            else:
                self.expand[number] = not self.expand[number]
            hit = registers[number * 2 + 1] == line & 0xFF
            if registers[0x15] & bit and hit and not self.dma[number]:
                self.dma[number], self.mcbase[number] = True, 0
                self.starts[number].append(line)
                if stretched:
                    self.expand[number] = False
            if self.dma[number] and hit:
                self.shown[number] = True
            if self.dma[number]:
                pointer = self.read(band, (registers[0x18] >> 4) * 0x400 + 0x3F8 + number)
                self.data[number] = bytes(self.read(band, pointer * 64 + self.mcbase[number] + at) for at in range(3))
        self.next = [(number, self.data[number]) for number in range(8) if self.dma[number] and self.shown[number]]
        self.at = line + 1                                      # what the sprites fetched shows in the next line
        if self.next and self.switches[line]:
            # The chip fetches the data of sprites 0 to 2 before the end of the line, the others after it
            self.touched.add(line + 1)
            self.fetching.add(line + 1)
        if any(number in self.wobbly for number, _ in self.next) or any(self.wobbling):
            self.touched.add(line + 1)
        self.wobbling = [max(0, left - 1) for left in self.wobbling]
        for number in range(8):
            # the beginning of the next line: cycles 15 and 16
            if not early & 1 << number:
                self.expand[number] = True
            if self.dma[number] and self.expand[number]:
                self.mcbase[number] += 3
                if self.mcbase[number] >= 63:
                    self.dma[number] = self.shown[number] = False
            if not self.dma[number]:
                self.shown[number] = False
                if number in self.wobbly:
                    self.wobbly.discard(number)
                    self.wobbling[number] = 42


def _sprite_row(data, multicolour, stretched):
    """The pixels of one line of a sprite: 0 clear, 1 = $d025, 2 = its own colour, 3 = $d026."""
    bits = int.from_bytes(data, "big")
    if multicolour:
        row = [bits >> (22 - (at & ~1)) & 3 for at in range(24)]
    else:
        row = [(bits >> (23 - at) & 1) * 2 for at in range(24)]
    return [value for value in row for _ in range(2)] if stretched else row


def _check(screen):
    if screen.model not in MODELS:
        raise PictureError(f"model: {screen.model!r} is not one of {', '.join(MODELS)}")
    geometry = MODELS[screen.model]
    if len(screen.memory) != SIZE:
        raise PictureError(f"the memory has {count_of(len(screen.memory), 'byte')}, not {SIZE}")
    if len(screen.colours) != COLOURS:
        raise PictureError(f"the colour RAM has {count_of(len(screen.colours), 'byte')}, not {COLOURS}")
    if screen.charrom is not None and len(screen.charrom) != 4096:
        raise PictureError(f"the character ROM has {count_of(len(screen.charrom), 'byte')}, not 4096")
    if not screen.bands:
        raise PictureError("there is no band of registers")
    bands = sorted(screen.bands, key=lambda band: (band.first, band.cycle))
    for band in bands:
        if not 0 <= band.cycle < geometry.cycles:
            raise PictureError(f"the band at line {band.first} begins at cycle {band.cycle}, and a line has cycles 0 to "
                               f"{geometry.cycles - 1}")
        if not 0 <= band.first < geometry.lines:
            raise PictureError(f"a band begins at line {band.first}, and a frame of {screen.model} has lines 0 to "
                               f"{geometry.lines - 1}")
        if len(band.registers) != REGISTERS:
            raise PictureError(f"the band at line {band.first} has {count_of(len(band.registers), 'register')}, not "
                               f"{REGISTERS}")
        if not 0 <= band.bank <= 0xFF or any(not 0 <= value <= 0xFF for value in band.memory.values()):
            raise PictureError(f"the band at line {band.first} has a value that is not a byte")
    for one, other in zip(bands, bands[1:]):
        if (one.first, one.cycle) == (other.first, other.cycle):
            raise PictureError(f"two bands begin at line {one.first}, cycle {one.cycle}")
    return geometry, bands


def draw(screen, area=None):
    """Draw a Screen, and return a Picture. `area` is (first line, X coordinate on the left, width, height); without it, that
    of VICE's picture with normal borders."""
    geometry, bands = _check(screen)
    first_line, left, width, height = area or (geometry.first, LEFT, WIDTH, geometry.height)
    problems, unsure = list(screen.problems), set()
    changed = set()                                         # lines of the frame where the registers change where it shows
    for band in bands:
        if band.cycle in VISIBLE:
            changed.add(band.first)
            problems.append(f"the registers change in line {band.first} at cycle {band.cycle}, where the line can be seen: "
                            f"drawn as before, until the line ends")
        if SPRITES - 3 <= band.cycle <= SPRITES + 3:        # it is not known exactly when the chip looks
            changed.add((band.first + 1) % geometry.lines)
            problems.append(f"the registers change in line {band.first} at cycle {band.cycle}, about when the chip looks at "
                            f"the sprites of the next line")
    chip = _Chip(screen, geometry, bands, problems)
    lines = []
    for turn in range(2):                       # the first frame only brings the chip into its usual state
        chip.starts, chip.touched, chip.wobbled, chip.fetching = [[] for _ in range(8)], set(), set(), set()
        chip.border_turns, chip.late, chip.unsure_latch = 0, {}, set()
        lines = [chip.line(line) for line in range(geometry.lines)]
    touched = {line % geometry.lines for line in chip.touched}
    late = {line for first, last in chip.late.items() for line in range(first, last + 1)} | chip.unsure_latch
    border_unknown = chip.border_turns == 0
    image = Image(width, height)
    for row in range(height):
        line = (first_line + row) % geometry.lines
        band, vertical, graphics, sprites = lines[line]
        registers = band.registers
        border = registers[0x20] & 15
        left_edge, right_edge = (24, 344) if registers[0x16] & 8 else (31, 335)
        on_top = [None] * geometry.width          # for each X coordinate: colour and whether it is behind the foreground
        for number, data in reversed(sprites):
            bit = 1 << number
            start = registers[number * 2] | (registers[0x10] & bit) << 8 >> number
            if start >= geometry.width:             # in PAL, the X coordinates 504 to 511 never come
                continue
            stretched = bool(registers[0x1D] & bit)
            colours = (None, registers[0x25] & 15, registers[0x27 + number] & 15, registers[0x26] & 15)
            for at, value in enumerate(_sprite_row(data, registers[0x1C] & bit, stretched)):
                if value:
                    on_top[(start + at) % geometry.width] = colours[value], registers[0x1B] & bit
        pixels = image.rows[row]
        for column in range(width):
            x = left + column
            if vertical or not left_edge <= x < right_edge:
                pixels[column] = border
                continue
            colour, foreground = graphics[x - 24]
            sprite = on_top[x % geometry.width]
            if sprite and not (sprite[1] and foreground):
                colour = sprite[0]
            pixels[column] = colour
        if row in screen.unsure or line in changed or line in touched or line in late or border_unknown:
            unsure.add(row)
    for first, last in sorted(chip.late.items()):
        problems.append(f"$d011 began or ended a bad line in line {first}, where the line can be seen: the chip read only part of "
                        f"the row of characters, which is drawn approximately in lines {first} to {last}")
    if border_unknown:
        problems.append("no line of the frame opens or closes the upper and lower border: whether it is open depends on earlier "
                        "frames; drawn closed")
    for line in sorted(line % geometry.lines for line in chip.fetching):
        problems.append(f"the memory of the chip or the pointers of the sprites changed while it fetched the sprites for "
                        f"line {line}: drawn approximately")
    for number in sorted(chip.wobbled):
        problems.append(f"the stretching of sprite {number} changed while it was shown; its lines from then on are drawn "
                        f"approximately")
    shown = sorted(row for row in range(height) if (first_line + row) % geometry.lines in touched)
    if shown:
        problems.append(f"{count_of(len(shown), 'line')} of the picture show memory that changed while the frame was drawn, "
                        f"from line {(first_line + shown[0]) % geometry.lines} on; drawn with memory as it is")
    if chip.charrom_missing:
        problems.append("the chip reads the character ROM, which was not given; its bytes are drawn as 0")
    for number, starts in enumerate(chip.starts):
        if len(starts) > 1:
            problems.append(f"sprite {number} is shown {len(starts)} times in a frame, from lines "
                            f"{', '.join(map(str, starts))}; each time with memory as it is, and its pointer as the band says")
    return Picture(image, first_line, left, problems, unsure)


def row_of(screen, line):
    """The row of the picture where a line of the frame is drawn, for the default area of draw()."""
    geometry = MODELS[screen.model]
    return (line - geometry.first) % geometry.lines


# ---------------------------------------------------------------------------------------------------- from an emulator

def collect(emulator, frames=1, writes=True):
    """Run a c64re.emulator.Emulator for a frame and collect what its video chip uses: a band for every change of the
    registers or the pointers of the sprites, and memory as it is at the end. The emulator must stand at the end of a frame,
    as after run(); it stands at the end of the next one afterwards. With frames > 1, the frames before the last one are
    only run. `changed` gets every address that the program wrote to during the frame, through c64re.watch; with
    writes=False, which is quicker, only those that hold something else at the end than at the beginning."""
    model = emulator.config.model
    geometry = MODELS[model]
    if frames > 1:
        emulator.run(frames - 1)
    cycles = emulator.cycles()
    if cycles // geometry.cycles % geometry.lines != geometry.frame_end or cycles % geometry.cycles >= 30:
        raise PictureError("the emulator does not stand at the end of a frame; run() it first")

    def state():
        registers = emulator.read(0xD000, REGISTERS, "io")
        bank = emulator.read(0xDD00, 1, "io")[0]
        screen = (3 - (bank & 3)) << 14 | (registers[0x18] >> 4) * 0x400 + 0x3F8
        return registers, bank, screen, emulator.read(screen, 8, "ram")

    registers, bank, screen, pointers = state()
    before = emulator.memory() + emulator.read(0xD800, COLOURS, "io")
    bands = {(geometry.frame_end, 0): Band(geometry.frame_end, registers, bank, dict(enumerate(pointers, screen)))}
    problems, unsure = [], set()
    if not writes:
        problems.append("writes were not watched: a byte that changed and changed back while the frame was drawn is not seen")
    numbers = [emulator.breakpoint(0xD000, 0xD3FF, on="write"), emulator.breakpoint(0xDD00, 0xDDFF, on="write")]
    watched = {}

    def watch_pointers(screen):
        if screen not in watched:
            watched[screen] = emulator.breakpoint(screen, screen + 7, on="write")

    watch_pointers(screen)
    last = (registers, bank, pointers)
    watch = None
    if writes:
        from c64re.watch import Watch
        watch = Watch(emulator)
        watch.add(0x0002, 0xFFFF, on="write")
    try:
        while True:
            ended = watch.run(1) if watch else emulator.run(1)
            if ended.reason == "frames":
                break
            ours = set(numbers) | set(watched.values())
            if ended.reason != "breakpoint" or not set(ended.breakpoints) <= ours:
                raise PictureError(f"the frame did not end: the run was ended by {ended.reason} at ${ended.pc:04x}")
            registers, bank, screen, pointers = state()
            watch_pointers(screen)
            if (registers, bank, pointers) == last:
                continue
            last = (registers, bank, pointers)
            # The instruction has written in its last cycle, and the machine stands after it.
            cycles = emulator.cycles() - 1
            line, cycle = cycles // geometry.cycles % geometry.lines, cycles % geometry.cycles
            bands[line, cycle] = Band(line, registers, bank, dict(enumerate(pointers, screen)), cycle)
        written = []
        for use in watch.uses() if watch else ():
            for address in use.used:
                if use.memory != "chips":
                    written.append((address, set(use.values)))
                elif 0xD800 <= address < 0xDC00:                    # the colour RAM; the other chips are in the bands
                    written.append((SIZE + address - 0xD800, set(use.values)))
    finally:
        if not emulator._lost:
            if watch:
                watch.stop()
            for number in [*numbers, *watched.values()]:
                emulator.remove_breakpoint(number)
    after = emulator.memory() + emulator.read(0xD800, COLOURS, "io")
    changed = {at for at in range(SIZE) if before[at] != after[at]}
    changed |= {at for at in range(SIZE, SIZE + COLOURS) if (before[at] ^ after[at]) & 15}
    # A write of the value that is there at the end changes nothing that can be seen; one of another value did, for a while
    changed |= {at for at, values in written if any(value is None or (value ^ after[at]) & (15 if at >= SIZE else 0xFF)
                                                    for value in values)}
    return Screen(after[:SIZE], after[SIZE:], list(bands.values()), model, None, problems, unsure, changed)


# ---------------------------------------------------------------------------------------------------- raw bytes

def sprite_pixels(data, multicolour=False):
    """21 rows of 24 pixels of a sprite from its 63 bytes: 0 clear, 1 the colour of $d025, 2 its own, 3 that of $d026. A
    pixel of a multicolour sprite is two wide, as on the screen."""
    data = bytes(data)
    if len(data) < 63:
        raise PictureError(f"a sprite has 63 bytes, not {len(data)}")
    return [_sprite_row(data[row * 3:row * 3 + 3], multicolour, False) for row in range(21)]


def _sheet(items, item_width, item_height, columns, paint, background, gap=1):
    columns = max(1, min(columns, len(items)))
    rows = (len(items) + columns - 1) // columns
    image = Image(columns * (item_width + gap) + gap, rows * (item_height + gap) + gap, background)
    for index, item in enumerate(items):
        top, left = gap + index // columns * (item_height + gap), gap + index % columns * (item_width + gap)
        for y, line in enumerate(paint(item)):
            image.rows[top + y][left:left + item_width] = line
    return image


def _colours(colours, count):
    colours = tuple(colours)
    if len(colours) != count or any(not isinstance(value, int) or not 0 <= value <= 15 for value in colours):
        raise PictureError(f"give {count} colour numbers from 0 to 15, not {colours}")
    return colours


def sprite_sheet(data, multicolour=False, colours=(0, 11, 1, 12), columns=8, size=64):
    """Sprites from raw bytes, side by side: one each `size` bytes. `colours` are the numbers for: clear, $d025, the sprite's
    own colour, $d026. A part at the end that is shorter than 63 bytes is left out."""
    colours = _colours(colours, 4)
    data = bytes(data)
    items = [data[at:at + 63] for at in range(0, len(data) - 62, size)]
    if not items:
        raise PictureError("there are fewer than 63 bytes: not even one sprite")
    return _sheet(items, 24, 21, columns,
                  lambda item: [[colours[value] for value in row] for row in sprite_pixels(item, multicolour)], colours[0])


def _byte_pixels(value, multicolour, colours):
    if multicolour:
        return [colours[value >> (6 - (at & 6)) & 3] for at in range(8)]
    return [colours[value >> (7 - at) & 1] for at in range(8)]


def character_sheet(font, multicolour=False, colours=None, columns=16, height=8):
    """The characters of a font, 8 bytes each (or `height`), in rows of `columns`. `colours`: two numbers for 0 and 1, or
    four for the pairs of bits of a multicolour font."""
    colours = _colours(colours or ((0, 11, 12, 1) if multicolour else (0, 1)), 4 if multicolour else 2)
    font = bytes(font)
    items = [font[at:at + height] for at in range(0, len(font) - height + 1, height)]
    if not items:
        raise PictureError(f"there are fewer than {height} bytes: not even one character")
    return _sheet(items, 8, height, columns, lambda item: [_byte_pixels(value, multicolour, colours) for value in item],
                  colours[0])


def bitmap_picture(data, width=320, multicolour=False, colours=None, layout="cells"):
    """Bytes as a bitmap `width` pixels wide, a multiple of 8. "cells" is the order of the C64: 8 bytes for each square of
    8 x 8 pixels, from left to right. "rows" is one line of pixels after the other. Without a screen there are no colours
    for each cell, so `colours` are numbers as for character_sheet()."""
    colours = _colours(colours or ((0, 11, 12, 1) if multicolour else (0, 1)), 4 if multicolour else 2)
    data = bytes(data)
    if width < 8 or width % 8:
        raise PictureError(f"the width must be a multiple of 8, not {width}")
    if layout not in ("cells", "rows"):
        raise PictureError(f"layout: {layout!r} is not cells or rows")
    across = width // 8
    height = len(data) // across if layout == "rows" else len(data) // (across * 8) * 8
    if height < 1:
        raise PictureError(f"{count_of(len(data), 'byte')} do not fill one line of {width} pixels")
    image = Image(width, height)
    for y in range(height):
        for column in range(across):
            at = y * across + column if layout == "rows" else (y // 8 * across + column) * 8 + y % 8
            image.rows[y][column * 8:column * 8 + 8] = _byte_pixels(data[at], multicolour, colours)
    return image


# ---------------------------------------------------------------------------------------------------- VICE's files

def read_palette(path):
    """The 16 colours of a palette file of VICE (.vpl), or of any text file with three hexadecimal numbers on each line for
    red, green and blue. Lines that begin with # are left out."""
    data, _ = read_input(path, 1 << 20)
    colours = []
    for line in data.decode("latin-1").splitlines():
        words = line.split()
        if not words or words[0].startswith("#"):
            continue
        try:
            colour = tuple(int(word, 16) for word in words[:3])
        except ValueError:
            raise PictureError(f"{path}: not a colour: {line.strip()!r}") from None
        if len(colour) != 3 or not all(0 <= value <= 255 for value in colour):
            raise PictureError(f"{path}: not a colour: {line.strip()!r}")
        colours.append(colour)
    if len(colours) != 16:
        raise PictureError(f"{path}: has {count_of(len(colours), 'colour')}, not 16")
    return colours


def read_charrom(path):
    data, _ = read_input(path, 1 << 20)
    if len(data) not in (4096, 8192):
        raise PictureError(f"{path}: has {count_of(len(data), 'byte')}; a character ROM of the C64 has 4096")
    return data[:4096]


def read_vice_files(folder, model="ntsc"):
    """The palette that c64re.emulator gives VICE for this model, and the character ROM, from the folder of VICE's own files
    (the one that holds the folder C64) or from that folder C64 itself."""
    folder = os.path.expanduser(folder)
    if os.path.isdir(os.path.join(folder, "C64")):
        folder = os.path.join(folder, "C64")
    if model not in MODELS:
        raise PictureError(f"model: {model!r} is not one of {', '.join(MODELS)}")
    return (read_palette(os.path.join(folder, f"pepto-{model}.vpl")),
            read_charrom(os.path.join(folder, "chargen-901225-01.bin")))


def vice_numbers(data):
    """VICE's own picture as colour numbers, exactly: a BMP file as emulator.picture(kind="bmp") gives it, whose 16 colours
    VICE puts in the order of the colour numbers. This is the way to compare VICE's picture with draw()."""
    from c64re.recording import RecordingError, read_bmp
    try:
        frame = read_bmp(bytes(data), "VICE's picture")
    except RecordingError as error:
        raise PictureError(str(error)) from None
    image = Image(frame.width, frame.height)
    for y in range(frame.height):
        image.rows[y] = list(frame.pixels[y * frame.width:(y + 1) * frame.width])
    return image


def colour_numbers(image, palette):
    """A picture of (red, green, blue), such as read_png() gives, as colour numbers: each pixel the nearest colour of the
    palette. Returns the picture and how many pixels were not exactly a colour of it. Not for VICE's PNG pictures: VICE
    mixes their colours from its palette with settings of its own, so that the palette file does not match them. Take
    VICE's picture as a BMP file and use vice_numbers()."""
    result, inexact, nearest = Image(image.width, image.height), 0, {}
    for y, row in enumerate(image.rows):
        for x, pixel in enumerate(row):
            if pixel not in nearest:
                distances = [sum((one - other) ** 2 for one, other in zip(pixel[:3], colour)) for colour in palette]
                nearest[pixel] = min(range(len(palette)), key=distances.__getitem__), min(distances) > 0
            number, off = nearest[pixel]
            result.rows[y][x] = number
            inexact += off
    return result, inexact


# ---------------------------------------------------------------------------------------------------- command line

def _bytes_of(text):
    """"name.bin" or "name.bin@offset" (hexadecimal) -> the bytes from there on."""
    path, at, offset = text.rpartition("@")
    if not at or not path:
        path, offset = text, "0"
    try:
        start = hexadecimal(offset, 6)
    except argparse.ArgumentTypeError as error:
        raise PictureError(str(error)) from None
    data, _ = read_input(path, SIZE * 4)
    if start >= len(data):
        raise PictureError(f"{path}: has only {count_of(len(data), 'byte')}")
    return data[start:]


def _colour_list(text):
    try:
        return tuple(int(word) for word in text.split(","))
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a list of colour numbers: {text}") from None


def _palette_and_rom(arguments, model):
    palette = charrom = None
    if arguments.vice:
        palette, charrom = read_vice_files(arguments.vice, model)
    if arguments.palette:
        palette = read_palette(arguments.palette)
    if getattr(arguments, "charrom", None):
        charrom = read_charrom(arguments.charrom)
    return palette, charrom


def _save(arguments, image, palette, what):
    write_png(arguments.out, image, palette, arguments.overwrite)
    print(f"{arguments.out}: {what}, {image.width} x {image.height} pixels"
          + ("" if palette else ", in greys, 0 black and 1 white: give --palette for colours"))


def read_bands(path):
    """A file of bands, as `capture --keep` writes it: JSON, {"bands": [...], "changed": [...]}, where each band is
    {"first", "cycle", "registers", "bank", "memory"}, in hexadecimal where they are bytes or addresses, and "changed" is
    Screen.changed in hexadecimal. A plain list of bands is taken too. Returns the bands and `changed`."""
    data, _ = read_input(path, 1 << 24)
    try:
        items = json.loads(data)
        if isinstance(items, list):
            items = {"bands": items}
        bands = [Band(int(item["first"]), bytes.fromhex(item["registers"]), int(item.get("bank", "97"), 16),
                      {int(address, 16): int(value, 16) for address, value in item.get("memory", {}).items()},
                      int(item.get("cycle", 0))) for item in items["bands"]]
        return bands, {int(address, 16) for address in items.get("changed", [])}
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise PictureError(f"{path}: not a file of bands: {error}") from None


def _bands_text(bands, changed=()):
    return json.dumps({"bands": [{"first": band.first, "cycle": band.cycle, "registers": bytes(band.registers).hex(),
                                  "bank": f"{band.bank:02x}",
                                  "memory": {f"{address:04x}": f"{value:02x}" for address, value in sorted(band.memory.items())}}
                                 for band in sorted(bands, key=lambda band: (band.first, band.cycle))],
                       "changed": [f"{address:x}" for address in sorted(changed)]}, indent=1) + "\n"


def _show_picture(arguments, screen, palette):
    picture = draw(screen)
    _save(arguments, picture.image, palette, f"the screen of {screen.model}")
    for problem in picture.problems:
        print(f"cannot be drawn as it is: {problem}")


def command_screen(arguments):
    ram, _ = read_input(arguments.ram, SIZE)
    colours, _ = read_input(arguments.colours, COLOURS)
    changed = set()
    if arguments.bands:
        bands, changed = read_bands(arguments.bands)
    elif arguments.registers:
        registers, _ = read_input(arguments.registers, REGISTERS)
        bands = [Band(0, registers, arguments.bank)]
    else:
        raise PictureError("give the file of the registers, or --bands")
    palette, charrom = _palette_and_rom(arguments, arguments.model)
    _show_picture(arguments, Screen(ram, colours, bands, arguments.model, charrom, changed=changed), palette)


def command_capture(arguments):
    from c64re.emulator import Config, Emulator
    config = Config.load(arguments.config)
    with Emulator(config, arguments.disk) as emulator:
        if arguments.snapshot:
            emulator.load(arguments.snapshot)
        emulator.run(arguments.frames)
        screen = collect(emulator)
        emulator.picture(arguments.out + ".vice.png", arguments.overwrite) if arguments.vice_picture else None
    palette, charrom = _palette_and_rom(arguments, config.model)
    screen.charrom = charrom
    if arguments.keep:
        from c64re.g64 import save_new
        save_new(arguments.keep + ".ram", bytes(screen.memory), arguments.overwrite)
        save_new(arguments.keep + ".colours", bytes(screen.colours), arguments.overwrite)
        save_new(arguments.keep + ".bands", _bands_text(screen.bands, screen.changed).encode(), arguments.overwrite)
        print(f"{arguments.keep}.ram, .colours, .bands: what it is made of, for the command screen")
    _show_picture(arguments, screen, palette)


def command_sprites(arguments):
    palette, _ = _palette_and_rom(arguments, arguments.model)
    colours = arguments.colours or (0, 11, 1, 12)
    if len(colours) == 2 and not arguments.multicolour:     # one colour: clear, and the sprite's own
        colours = (colours[0], colours[0], colours[1], colours[1])
    image = sprite_sheet(_bytes_of(arguments.file)[:arguments.count * 64 if arguments.count else None],
                         arguments.multicolour, colours, arguments.columns)
    _save(arguments, image, palette, "sprites")


def command_chars(arguments):
    palette, _ = _palette_and_rom(arguments, arguments.model)
    data = _bytes_of(arguments.file)
    image = character_sheet(data[:arguments.count * 8 if arguments.count else None], arguments.multicolour,
                            arguments.colours, arguments.columns)
    _save(arguments, image, palette, "characters")


def command_bitmap(arguments):
    palette, _ = _palette_and_rom(arguments, arguments.model)
    data = _bytes_of(arguments.file)
    if arguments.height:
        data = data[:arguments.width // 8 * arguments.height]
    image = bitmap_picture(data, arguments.width, arguments.multicolour, arguments.colours, arguments.layout)
    _save(arguments, image, palette, "a bitmap")


def make_parser():
    parser = argparse.ArgumentParser(
        prog="python3 -m c64re.pictures",
        description="Draw what the video chip of the C64 shows, or raw bytes as sprites, characters or a bitmap, into a PNG "
                    "file. Without a palette, colour 0 is black, 1 white and the others greys between them. A palette "
                    "file has 16 lines of red, green and blue in hexadecimal; see examples/palette.txt.")
    commands = parser.add_subparsers(dest="command", required=True)

    def command(name, function, text):
        sub = commands.add_parser(name, help=text, description=text)
        sub.set_defaults(function=function)
        sub.add_argument("--vice", metavar="FOLDER", help="VICE's own files, for the palette and the character ROM")
        sub.add_argument("--palette", metavar="FILE", help="a palette file: VICE's .vpl, or see examples/palette.txt")
        if name != "capture":           # capture takes the model of the emulator's config
            sub.add_argument("--model", choices=MODELS, default="ntsc",
                             help="the video chip, and VICE's palette for it with --vice (default: %(default)s)")
        sub.add_argument("--overwrite", action="store_true", help="replace an existing picture")
        return sub

    sub = command("screen", command_screen, "Draw the screen from files: the RAM, the colour RAM and the registers")
    sub.add_argument("ram", metavar="RAM", help="64 KB of RAM")
    sub.add_argument("colours", metavar="COLOURS", help="the 1 KB of colour RAM, $d800-$dbff")
    sub.add_argument("registers", metavar="REGISTERS", nargs="?",
                     help="the 47 registers $d000-$d02e; or --bands for several")
    sub.add_argument("out", metavar="OUT", help="the PNG file")
    sub.add_argument("--bank", type=lambda text: hexadecimal(text, 2), default=0x97, metavar="DD00",
                     help="the value of $dd00, whose lowest two bits choose the memory of the chip (default: 97)")
    sub.add_argument("--bands", metavar="FILE", help="registers from several lines on, as capture --keep writes them")
    sub.add_argument("--charrom", metavar="FILE", help="the character ROM, if the screen uses it")

    sub = command("capture", command_capture, "Run an emulator, collect one frame and draw it")
    sub.add_argument("config", metavar="CONFIG", help="the config file of c64re.emulator")
    sub.add_argument("out", metavar="OUT", help="the PNG file")
    sub.add_argument("--snapshot", metavar="FILE", help="start from a snapshot")
    sub.add_argument("--disk", metavar="FILE", help="a disk for drive 8")
    sub.add_argument("--frames", type=int, default=1, metavar="N", help="run so many frames first (default: 1)")
    sub.add_argument("--keep", metavar="NAME", help="also save NAME.ram, NAME.colours and NAME.bands")
    sub.add_argument("--vice-picture", action="store_true", help="also save VICE's own picture to OUT.vice.png")

    for name, function, text in (("sprites", command_sprites, "Draw bytes as sprites, 64 bytes each"),
                                 ("chars", command_chars, "Draw bytes as characters, 8 bytes each"),
                                 ("bitmap", command_bitmap, "Draw bytes as a bitmap")):
        sub = command(name, function, text)
        sub.add_argument("file", metavar="FILE", help="the bytes; FILE@OFFSET to begin later, in hexadecimal")
        sub.add_argument("out", metavar="OUT", help="the PNG file")
        sub.add_argument("--multicolour", action="store_true", help="two bits for each pixel, which is two wide")
        sub.add_argument("--colours", type=_colour_list, metavar="N,N,...",
                         help="colour numbers: for 0 and 1, or for the pairs of bits 00, 01, 10, 11")
        if name == "bitmap":
            sub.add_argument("--width", type=int, default=320, help="in pixels, a multiple of 8 (default: %(default)s)")
            sub.add_argument("--height", type=int, help="in pixels; without it, as far as the bytes go")
            sub.add_argument("--layout", choices=("cells", "rows"), default="cells",
                             help="cells: 8 bytes for each square, as on the C64; rows: line after line")
        else:
            sub.add_argument("--count", type=positive, help="how many; without it, as far as the bytes go")
            sub.add_argument("--columns", type=int, default=8 if name == "sprites" else 16, help="side by side")
    return parser


def main(argv=None):
    return run_command(make_parser(), argv)


if __name__ == "__main__":
    sys.exit(main())
