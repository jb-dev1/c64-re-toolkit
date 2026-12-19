r"""Read the text on the screen of the C64 with the font that the program itself uses.

    from c64re.screentext import Font, find_lines, read_bitmap, read_picture, read_screen
    font = Font.from_rom(charrom)                               # the C64's own letters, from your VICE
    font = Font.from_bytes(memory[0x3000:0x3200], " ABCDEFGH")  # a program's font: a letter for each 8 bytes
    font = Font.learn(picture, "HELLO", x=24, y=51)            # or from a picture whose text you know
    read_screen(memory[0x0400:0x07E8], charset, font).lines     # a screen of characters, and the font it shows
    read_bitmap(memory[0x2000:0x3F40], font).lines              # text drawn into a bitmap
    read_picture(picture, font, x=32, y=35).lines               # text in a picture, at its position
    find_lines(picture, font)                                   # text anywhere in a picture, also between the cells

Run "python3 -m c64re.screentext --help" for the command line.

In memory, a letter is found by its bytes, also after an exclusive or with the masks that you give, which is how programs
draw text in other colours or inverted. In a picture, it is found by its shape: which of its pixels are set, at the size they
have on the screen, whatever their colours. A cell that matches no letter is never read as the most similar one: it becomes
UNKNOWN. Where two letters of the font are the same, the cell becomes UNKNOWN too, and the result says which letters it can
be.
"""
import argparse
import collections
import dataclasses
import json
import sys

from c64re.g64 import G64Error, count_of, read_input, run_command, save_new
from c64re.memory import SIZE, hexadecimal, positive
from c64re.png import read_png

__all__ = ["Font", "Text", "UNKNOWN", "changed_cells", "find_lines", "read_bitmap", "read_picture", "read_screen",
           "wait_until_still"]

UNKNOWN = "�"
# The letters of the screen codes 0 to 63 in both halves of the C64's character ROM, and 64 to 90 in the second half. The
# others are graphics, which are left out.
ROM_UPPER = "@ABCDEFGHIJKLMNOPQRSTUVWXYZ[£]↑← !\"#$%&'()*+,-./0123456789:;<=>?"
ROM_LOWER = "@abcdefghijklmnopqrstuvwxyz[£]↑← !\"#$%&'()*+,-./0123456789:;<=>?" + "─" + \
            "ABCDEFGHIJKLMNOPQRSTUVWXYZ"


class TextError(G64Error):
    """Text cannot be read like this; the message says why."""


def _shape(rows, multicolour):
    """The pixels that are set, as the screen shows them: a byte for each line, the leftmost pixel in the highest bit. A
    pair of bits of a multicolour font is two pixels, set if the pair is not 00."""
    if not multicolour:
        return bytes(rows)
    result = bytearray()
    for value in rows:
        bits = 0
        for pair in range(4):
            bits = bits << 2 | (3 if value >> (6 - 2 * pair) & 3 else 0)
        result.append(bits)
    return bytes(result)


class Font:
    """Letters `height` lines high and 8 pixels wide. `shapes` maps the shape of a letter on the screen to the letters that
    have it; `glyphs` maps its bytes in memory to them, if it came from memory. `multicolour` says that those bytes are
    pairs of bits."""

    def __init__(self, height=8, multicolour=False):
        if not 1 <= height <= 32:
            raise TextError(f"a letter cannot be {height} lines high")
        self.height, self.multicolour = height, multicolour
        self.shapes = collections.defaultdict(set)
        self.glyphs = collections.defaultdict(set)

    def add(self, letter, shape):
        shape = bytes(shape)
        if len(shape) != self.height:
            raise TextError(f"the shape of {letter!r} has {count_of(len(shape), 'line')}, not {self.height}")
        self.shapes[shape].add(letter)

    @classmethod
    def from_bytes(cls, data, letters, multicolour=False, height=8, skip=None):
        """A font from bytes in memory: `height` bytes for each letter, in the order of `letters`, a string or a list. A
        letter equal to `skip`, or None in a list, is left out, such as graphics."""
        font, data = cls(height, multicolour), bytes(data)
        if len(data) < len(letters) * height:
            raise TextError(f"{count_of(len(letters), 'letter')} need {len(letters) * height} bytes, and there are "
                            f"{len(data)}")
        for index, letter in enumerate(letters):
            if letter is not None and letter != skip:
                glyph = data[index * height:index * height + height]
                font.add(letter, _shape(glyph, multicolour))
                font.glyphs[glyph].add(letter)
        return font

    @classmethod
    def from_rom(cls, charrom, lower=False):
        """The letters of the C64's character ROM: its first half, capitals and graphics, or with `lower` its second half,
        small and capital letters. The graphics are left out. The reversed codes 128 to 255 are found as inverted text."""
        charrom = bytes(charrom)
        if len(charrom) not in (4096, 8192):
            raise TextError(f"a character ROM has 4096 bytes, not {len(charrom)}")
        half = charrom[0x800:0x1000] if lower else charrom[:0x800]
        return cls.from_bytes(half, ROM_LOWER if lower else ROM_UPPER)

    @classmethod
    def learn(cls, image, text, x, y, paper=None, height=8, step=8):
        """A font from a picture whose text is known: the letters of `text` stand in cells side by side from (x, y), `step`
        pixels apart. Pixels of the colour `paper` are not set. Without it, the paper is the most common colour of the
        outer pixels of all the cells, their first and last lines and columns, where letters keep their distance from each
        other; a letter with more ink than paper is then still learned as it is. A cell without that colour takes its own
        most common one."""
        font = cls(height)
        cells = []
        for index, letter in enumerate(text):
            cell = _cell(image, x + index * step, y, height)
            if cell is None:
                raise TextError(f"the cell of {letter!r}, at ({x + index * step}, {y}), is not all in the picture")
            cells.append(cell)
        if paper is None and cells:
            outer = collections.Counter(pixel for cell in cells for pixel in _outline(cell))
            paper = outer.most_common(1)[0][0]
            papers = [paper if any(paper in line for line in cell) else _most_common(cell) for cell in cells]
        else:
            papers = [paper] * len(cells)
        for letter, cell, cell_paper in zip(text, cells, papers):
            font.add(letter, _ink(cell, cell_paper))
        return font

    def merge(self, other):
        if other.height != self.height:
            raise TextError("the fonts have letters of different heights")
        for shape, letters in other.shapes.items():
            self.shapes[shape] |= letters
        for glyph, letters in other.glyphs.items():
            self.glyphs[glyph] |= letters
        return self

    def duplicates(self, exact=False):
        """The groups of different letters that have the same shape on the screen, or with `exact` the same bytes."""
        table = self.glyphs if exact else self.shapes
        return sorted("".join(sorted(letters)) for letters in table.values() if len(letters) > 1)

    def to_text(self):
        return json.dumps({"height": self.height, "shapes": {shape.hex(): "".join(sorted(letters))
                                                             for shape, letters in sorted(self.shapes.items())}},
                          indent=1, ensure_ascii=False) + "\n"

    @classmethod
    def from_text(cls, text):
        """A font as to_text() writes it: JSON, each shape in hexadecimal with its letters."""
        try:
            items = json.loads(text)
            font = cls(int(items["height"]))
            for shape, letters in items["shapes"].items():
                for letter in letters:
                    font.add(letter, bytes.fromhex(shape))
            return font
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            raise TextError(f"not a font: {error}") from None


@dataclasses.dataclass
class Text:
    """What was read: `lines` of text, one character for each cell. `unknown` holds the cells (line, column) that match no
    letter, `ambiguous` the cells that match several, with those letters, and `inverted` the cells whose letter is drawn in
    the colour of the paper on a cell of ink: the reversed letters of the C64. Both are UNKNOWN in `lines`."""
    lines: list
    unknown: list = dataclasses.field(default_factory=list)
    ambiguous: dict = dataclasses.field(default_factory=dict)
    inverted: set = dataclasses.field(default_factory=set)
    x: int = 0                          # where the first cell is, in a picture
    y: int = 0

    def __str__(self):
        return "\n".join(self.lines)


def _letter(font, shape, inverse=True, either=False):
    """The letter of a shape, or the letters that it may be, and whether it is inverted. With `either`, which colour is the
    paper is not known: the shape and its complement are both looked up, and if they are different letters, the cell may
    be either."""
    found = set(font.shapes.get(shape, ()))
    if either:
        found |= font.shapes.get(bytes(value ^ 0xFF for value in shape), set())
        return found or None, None, False
    reverse = set(font.shapes.get(bytes(value ^ 0xFF for value in shape), ())) if inverse and not found else set()
    if found:
        return found, None, False
    if reverse:
        return reverse, None, True
    return None, None, False


def _read(cells, font, inverse=True, either=False):
    """`cells`: lines of shapes, or None for a cell that is outside."""
    text = Text([])
    for row, line in enumerate(cells):
        characters = []
        for column, shape in enumerate(line):
            letters, alternatives, inverted = (_letter(font, shape, inverse, either) if shape is not None
                                               else (None, None, False))
            if letters and len(letters) == 1:
                characters.append(next(iter(letters)))
                if inverted:
                    text.inverted.add((row, column))
                continue
            characters.append(UNKNOWN)
            if letters or alternatives:
                text.ambiguous[row, column] = "".join(sorted(letters or alternatives))
            else:
                text.unknown.append((row, column))
        text.lines.append("".join(characters))
    return text


# ---------------------------------------------------------------------------------------------------- memory

def read_screen(codes, charset, font, columns=40, multicolour=False, colours=None):
    """Read a screen of characters: `codes` are its bytes, and `charset` the font that the chip shows, 8 bytes for each
    code (2 KB, or 4 KB of the character ROM, of which the first or second half is meant). In multicolour text, a character
    whose colour in `colours` (the colour RAM) has bit 3 set is multicolour; give `multicolour` for that."""
    codes, charset = bytes(codes), bytes(charset)
    if font.height != 8:
        raise TextError("a screen of characters has letters of 8 lines; the font has letters of another height")
    if columns < 1 or len(codes) % columns:
        raise TextError(f"{count_of(len(codes), 'byte')} do not make lines of {columns}")
    if len(charset) < 8 * 256 and max(codes, default=0) * 8 + 8 > len(charset):
        raise TextError(f"the font has {count_of(len(charset) // 8, 'character')}, and the screen uses code "
                        f"{max(codes)}")
    if font.glyphs and not multicolour:
        cells = [[charset[code * 8:code * 8 + font.height] for code in codes[row * columns:row * columns + columns]]
                 for row in range(len(codes) // columns)]
        return _read_exact(cells, font, (0x00, 0xFF))
    cells = []
    for row in range(len(codes) // columns):
        line = []
        for column in range(columns):
            at = row * columns + column
            code = codes[at]
            wide = multicolour and colours is not None and colours[at] & 8
            line.append(_shape(charset[code * 8:code * 8 + font.height], wide))
        cells.append(line)
    return _read(cells, font)


def _read_exact(cells, font, masks):
    """Lines of the bytes of cells: each is tried with each mask in turn, and the first that gives a letter is taken. The
    mask $ff means inverted."""
    text = Text([])
    for row, line in enumerate(cells):
        characters = []
        for column, data in enumerate(line):
            letters = None
            for mask in masks if data is not None else ():
                letters = font.glyphs.get(bytes(value ^ mask for value in data))
                if letters:
                    break
            if letters and len(letters) == 1:
                characters.append(next(iter(letters)))
                if mask == 0xFF:
                    text.inverted.add((row, column))
            else:
                characters.append(UNKNOWN)
                if letters:
                    text.ambiguous[row, column] = "".join(sorted(letters))
                else:
                    text.unknown.append((row, column))
        text.lines.append("".join(characters))
    return text


def _bitmap_shape(data, multicolour, paper):
    """Which pixels of a cell of a bitmap differ from the paper: 0 or 1, or the pair of bits 0 to 3."""
    if not multicolour:
        return bytes(value ^ (0xFF if paper else 0) for value in data)
    result = bytearray()
    for value in data:
        bits = 0
        for pair in range(4):
            bits = bits << 2 | (3 if value >> (6 - 2 * pair) & 3 != paper else 0)
        result.append(bits)
    return bytes(result)


def read_bitmap(bitmap, font, columns=40, rows=25, multicolour=None, masks=None):
    """Read text drawn into a bitmap, in the order of the C64: 8 bytes for each cell of 8 x 8 pixels, `columns` cells in a
    line. A font from memory is matched byte for byte, after an exclusive or with each of `masks` in turn, the first that
    gives a letter winning: by default $00 and $ff, for inverted letters, and for a multicolour font also $55 and $aa, for
    the other colours. A font learned from a picture is matched by its shapes: the pixels, or pairs of bits, that are not 0
    are set; if none is found, those that are not 1, and so on; in a font of one colour, a cell whose bits and their
    complement are two different letters is ambiguous, as the colours are not known. Text whose cells do not begin on a multiple of 8 pixels
    cannot be read here; draw it with c64re.pictures and use find_lines()."""
    bitmap = bytes(bitmap)
    height = font.height
    multicolour = font.multicolour if multicolour is None else multicolour
    if height != 8:
        raise TextError("a bitmap has cells of 8 lines; the font has letters of another height")
    if len(bitmap) < columns * rows * 8:
        raise TextError(f"{columns} x {rows} cells need {columns * rows * 8} bytes, and there are {len(bitmap)}")
    if font.glyphs:
        cells = [[bitmap[(row * columns + column) * 8:(row * columns + column) * 8 + 8] for column in range(columns)]
                 for row in range(rows)]
        return _read_exact(cells, font, masks or ((0x00, 0xFF, 0x55, 0xAA) if multicolour else (0x00, 0xFF)))
    text = Text([])
    for row in range(rows):
        characters = []
        for column in range(columns):
            data = bitmap[(row * columns + column) * 8:(row * columns + column) * 8 + 8]
            if multicolour:
                for paper in (0, 1, 2, 3):
                    letters, alternatives, _ = _letter(font, _bitmap_shape(data, multicolour, paper), False)
                    if letters or alternatives:
                        break
                inverted = paper == 3
            else:
                letters, alternatives, _ = _letter(font, _bitmap_shape(data, False, 0), False, either=True)
                inverted = _bitmap_shape(data, False, 0) not in font.shapes
            if letters and len(letters) == 1:
                characters.append(next(iter(letters)))
                if inverted:
                    text.inverted.add((row, column))
            else:
                characters.append(UNKNOWN)
                if letters or alternatives:
                    text.ambiguous[row, column] = "".join(sorted(letters or alternatives))
                else:
                    text.unknown.append((row, column))
        text.lines.append("".join(characters))
    return text


# ---------------------------------------------------------------------------------------------------- pictures

def _cell(image, x, y, height):
    if not (0 <= x and x + 8 <= image.width and 0 <= y and y + height <= image.height):
        return None
    return [image.rows[y + line][x:x + 8] for line in range(height)]


def _outline(cell):
    """The outer pixels of a cell: its first and last lines, and the first and last pixels of the others."""
    return [*cell[0], *cell[-1], *(line[0] for line in cell[1:-1]), *(line[-1] for line in cell[1:-1])]


def _most_common(cell):
    return collections.Counter(pixel for line in cell for pixel in line).most_common(1)[0][0]


def _ink(cell, paper):
    """The shape of a cell: the pixels whose colour is not `paper`, a colour or a set of colours."""
    papers = paper if isinstance(paper, (set, frozenset)) else {paper}
    result = bytearray()
    for line in cell:
        bits = 0
        for pixel in line:
            bits = bits << 1 | (pixel not in papers)
        result.append(bits)
    return bytes(result)


def _cell_bytes(cell, colours, multicolour):
    """The bytes of a cell of a picture, from the colours of its bits or pairs of bits; None if another colour is in it."""
    result = bytearray()
    for line in cell:
        value = 0
        for at in range(0, 8, 2 if multicolour else 1):
            pixel = line[at]
            if pixel not in colours or multicolour and line[at + 1] != pixel:
                return None
            value = value << (2 if multicolour else 1) | colours.index(pixel)
        result.append(value)
    return bytes(result)


def read_picture(image, font, x, y, columns=40, rows=25, paper=None, step=8, colours=None, masks=None):
    """Read text from a picture, such as c64re.pictures draws or c64re.png reads: cells `step` pixels apart from the pixel
    (x, y), which can be anywhere. `paper` is the colour of the background, a pixel value or a set of them; without it, the
    most common colour of each cell. Then no cell is said to be inverted, and as a letter with more ink than paper looks
    like the complement of itself, a cell is read as a letter only if its complement is no other letter of the font:
    otherwise it is ambiguous. Cells that reach out of the picture are
    UNKNOWN. With `colours`, the pixel values of the bits 0 and 1, or of the pairs 00, 01, 10 and 11 of a multicolour font
    from memory, the cells are turned back into bytes and matched exactly, with `masks` as in read_bitmap(); letters that
    differ only in their colours are then told apart."""
    if colours is not None:
        colours = list(colours)
        if len(colours) != (4 if font.multicolour else 2) or not font.glyphs:
            raise TextError("colours are for a font from memory: 2 of them, or 4 for a multicolour font")
        cells = [[None if cell is None else _cell_bytes(cell, colours, font.multicolour)
                  for cell in (_cell(image, x + column * step, y + row * font.height, font.height)
                               for column in range(columns))] for row in range(rows)]
        text = _read_exact(cells, font, masks or ((0x00, 0xFF, 0x55, 0xAA) if font.multicolour else (0x00, 0xFF)))
        text.x, text.y = x, y
        return text
    cells = []
    for row in range(rows):
        line = []
        for column in range(columns):
            cell = _cell(image, x + column * step, y + row * font.height, font.height)
            line.append(None if cell is None else _ink(cell, paper if paper is not None else _most_common(cell)))
        cells.append(line)
    text = _read(cells, font, either=paper is None)
    text.x, text.y = x, y
    if paper is None:                                   # which colour is the paper was only a guess for each cell
        text.inverted = set()
    return text


def find_lines(image, font, paper=None, least=3, step=8, colours=None, masks=None):
    """Find lines of text anywhere in a picture, also where they do not begin on a multiple of 8 pixels: every place is
    tried, and the lines with the most letters that are not spaces are kept, one where others would overlap it. `paper`,
    `colours` and `masks` are those of read_picture(); a multicolour font needs `colours` here. Returns a
    list of Text of one line each, from the top, with their place in `x` and `y`. A line needs `least` such letters. Cells
    at both ends that are empty or match no letter, such as those over the border, are left out."""
    found = []
    for y in range(image.height - font.height + 1):
        for x in range(step):
            columns = (image.width - x) // step
            text = read_picture(image, font, x, y, columns, 1, paper, step, colours, masks)
            count = sum(character not in (" ", UNKNOWN) for character in text.lines[0])
            if count >= least:
                found.append((count, -len(text.unknown), y, x, text))
    found.sort(key=lambda item: (-item[0], -item[1], item[2], item[3]))
    kept = []
    for count, _, y, x, text in found:
        if all(abs(y - other.y) >= font.height for other in kept):
            kept.append(text)
    for text in kept:                                   # leave out empty or unknown cells at both ends, such as the border
        line = text.lines[0]
        ends = " " + UNKNOWN
        start, end = len(line) - len(line.lstrip(ends)), len(line.rstrip(ends))
        text.lines = [line[start:end]]
        text.x += start * step
        text.unknown = [(0, column - start) for _, column in text.unknown if start <= column < end]
        text.ambiguous = {(0, column - start): letters for (_, column), letters in text.ambiguous.items()
                          if start <= column < end}
        text.inverted = {(0, column - start) for _, column in text.inverted if start <= column < end}
    return sorted(kept, key=lambda text: text.y)


# ---------------------------------------------------------------------------------------------------- changes

def changed_cells(before, after, columns=40, size=1):
    """The cells (line, column) that differ between two screens: bytes of a screen of characters (size 1) or of a bitmap
    (size 8), or two pictures, compared in cells of 8 x 8 pixels."""
    if hasattr(before, "rows"):
        if (before.width, before.height) != (after.width, after.height):
            raise TextError("the pictures have different sizes")
        return sorted({(y // 8, x // 8) for y in range(before.height) for x in range(before.width)
                       if before.rows[y][x] != after.rows[y][x]})
    before, after = bytes(before), bytes(after)
    if len(before) != len(after):
        raise TextError("the screens have different sizes")
    return [divmod(cell, columns) for cell in range(len(before) // size)
            if before[cell * size:cell * size + size] != after[cell * size:cell * size + size]]


def shown_screen(emulator):
    """The bytes that the video chip shows now: the screen of characters, or in bitmap mode the bitmap."""
    registers, bank = emulator.read(0xD011, 8, "io"), emulator.read(0xDD00, 1, "io")[0]
    base = (3 - (bank & 3)) << 14
    if registers[0] & 0x20:
        return emulator.read(base | (registers[7] & 8) << 10, 8000, "ram")
    return emulator.read(base | (registers[7] >> 4) * 0x400, 1000, "ram")


def wait_until_still(emulator, look=shown_screen, frames=2, most=600):
    """Run a c64re.emulator.Emulator frame after frame until what `look(emulator)` gives, by default the screen, stays the
    same for `frames` frames. Returns the number of frames run, or None if that did not happen within `most`."""
    last, same = look(emulator), 0
    for done in range(1, most + 1):
        ended = emulator.run(1)
        if ended.reason != "frames":
            raise TextError(f"the run was ended by {ended.reason} at ${ended.pc:04x}")
        now = look(emulator)
        same = same + 1 if now == last else 0
        last = now
        if same >= frames:
            return done
    return None


# ---------------------------------------------------------------------------------------------------- command line

def _bytes_of(text, size=None):
    path, at, offset = text.rpartition("@")
    if not at or not path:
        path, offset = text, "0"
    try:
        start = hexadecimal(offset, 6)
    except argparse.ArgumentTypeError as error:
        raise TextError(str(error)) from None
    data, _ = read_input(path, SIZE * 4)
    if start >= len(data):
        raise TextError(f"{path}: has only {count_of(len(data), 'byte')}")
    return data[start:start + size] if size else data[start:]


def _font_file(path):
    """A font file, as Font.to_text() writes it."""
    data, _ = read_input(path, 1 << 24)
    try:
        return Font.from_text(data.decode("utf-8"))
    except UnicodeDecodeError:
        raise TextError(f"{path}: not a font file: it is not text; a character ROM goes with --rom") from None


def _font(arguments):
    fonts = []
    if arguments.rom:
        rom = _bytes_of(arguments.rom, 4096)
        fonts.append(Font.from_rom(rom, arguments.lower))
    if arguments.font:
        if not arguments.letters:
            raise TextError("--font needs --letters: a letter for each character of it")
        fonts.append(Font.from_bytes(_bytes_of(arguments.font), arguments.letters, arguments.multicolour,
                                     skip=arguments.skip))
    if arguments.font_file:
        fonts.append(_font_file(arguments.font_file))
    if not fonts:
        raise TextError("give a font: --rom, --font with --letters, or --font-file")
    font = fonts[0]
    for other in fonts[1:]:
        font.merge(other)
    return font


def _show(text, font, start=""):
    for line in text.lines:
        print((start + line.replace(UNKNOWN, "~")).rstrip())
    if text.unknown:
        print(f"{count_of(len(text.unknown), 'cell')} {'matches' if len(text.unknown) == 1 else 'match'} no letter: ~")
    for (row, column), letters in sorted(text.ambiguous.items()):
        print(f"line {row}, column {column}: one of {letters}")
    if text.inverted:
        print(f"{count_of(len(text.inverted), 'cell')} inverted")
    duplicates = font.duplicates()
    if duplicates:
        print(f"letters with the same shape in the font: {' '.join(duplicates)}")


def command_screen(arguments):
    font = _font(arguments)
    codes = _bytes_of(arguments.screen, arguments.columns * arguments.rows)
    charset = _bytes_of(arguments.charset, 4096)
    if arguments.charset_half == "second":
        charset = charset[0x800:]
    _show(read_screen(codes, charset, font, arguments.columns), font)


def command_bitmap(arguments):
    font = _font(arguments)
    text = read_bitmap(_bytes_of(arguments.bitmap), font, arguments.columns, arguments.rows, arguments.multicolour)
    _show(text, font)


def _picture(arguments):
    return read_png(arguments.picture)


def command_picture(arguments):
    font, image = _font(arguments), _picture(arguments)
    paper = tuple(arguments.paper) if arguments.paper else None
    if arguments.x is None:
        for text in find_lines(image, font, paper, arguments.least):
            _show(text, font, f"{text.x:3},{text.y:3}: ")
        return
    _show(read_picture(image, font, arguments.x, arguments.y, arguments.columns, arguments.rows, paper), font)


def command_learn(arguments):
    image = read_png(arguments.picture)
    font = Font.learn(image, arguments.text, arguments.x, arguments.y)
    if arguments.add:
        font = _font_file(arguments.add).merge(font)
    save_new(arguments.out, font.to_text().encode(), arguments.overwrite)
    print(f"{arguments.out}: {count_of(len(font.shapes), 'shape')}")
    duplicates = font.duplicates()
    if duplicates:
        print(f"letters with the same shape: {' '.join(duplicates)}")


def command_changes(arguments):
    size = 8 if arguments.bitmap else 1
    before, after = _bytes_of(arguments.before), _bytes_of(arguments.after)
    cells = changed_cells(before[:1000 * size], after[:1000 * size], 40, size)
    for row, column in cells:
        print(f"line {row}, column {column}")
    print(f"{count_of(len(cells), 'cell')} changed")


def _colour(text):
    try:
        values = [int(part, 16) for part in (text[0:2], text[2:4], text[4:6])] if len(text) == 6 else None
    except ValueError:
        values = None
    if values is None:
        raise argparse.ArgumentTypeError(f"not a colour RRGGBB: {text}")
    return values


def make_parser():
    parser = argparse.ArgumentParser(
        prog="python3 -m c64re.screentext",
        description="Read the text of the C64's screen from memory or from a picture. Cells that match no letter are shown "
                    "as ~. Files can be given as FILE@OFFSET, the offset in hexadecimal.")
    commands = parser.add_subparsers(dest="command", required=True)

    def command(name, function, text, font=True):
        sub = commands.add_parser(name, help=text, description=text)
        sub.set_defaults(function=function)
        if font:
            sub.add_argument("--rom", metavar="FILE", help="the character ROM, from your own VICE: the C64's letters")
            sub.add_argument("--lower", action="store_true", help="its second half, with small letters")
            sub.add_argument("--font", metavar="FILE", help="a program's font: 8 bytes for each letter")
            sub.add_argument("--letters", help="the letters of --font, in order")
            sub.add_argument("--skip", default="\u00a0", help="a letter in --letters that stands for a character to leave "
                                                              "out (default: the no-break space)")
            sub.add_argument("--multicolour", action="store_true", help="the font, or the bitmap, has pairs of bits")
            sub.add_argument("--font-file", metavar="FILE", help="a font that the command learn wrote")
        return sub

    sub = command("screen", command_screen, "Read a screen of characters")
    sub.add_argument("screen", metavar="SCREEN", help="the bytes of the screen, such as a memory image @400")
    sub.add_argument("charset", metavar="CHARSET", help="the font that the chip shows: 2 KB, or the character ROM")
    sub.add_argument("--charset-half", choices=("first", "second"), default="first", help="of a 4 KB character ROM")
    sub.add_argument("--columns", type=int, default=40)
    sub.add_argument("--rows", type=positive, default=25)

    sub = command("bitmap", command_bitmap, "Read text drawn into a bitmap")
    sub.add_argument("bitmap", metavar="BITMAP", help="the bytes of the bitmap, 8 for each cell")
    sub.add_argument("--columns", type=int, default=40)
    sub.add_argument("--rows", type=positive, default=25)

    sub = command("picture", command_picture, "Read text from a PNG picture: where --x and --y say, or anywhere")
    sub.add_argument("picture", metavar="PNG")
    sub.add_argument("--x", type=int, help="the left pixel of the first cell")
    sub.add_argument("--y", type=int, default=0, help="its top line")
    sub.add_argument("--columns", type=int, default=40)
    sub.add_argument("--rows", type=positive, default=25)
    sub.add_argument("--paper", type=_colour, metavar="RRGGBB", help="the colour of the background; without it, the "
                                                                     "most common colour of each cell")
    sub.add_argument("--least", type=positive, default=3, help="without --x: the fewest letters of a line (default: 3)")

    sub = command("learn", command_learn, "Make a font from a PNG picture whose text you know", font=False)
    sub.add_argument("picture", metavar="PNG")
    sub.add_argument("text", metavar="TEXT", help="the letters that stand there, side by side")
    sub.add_argument("out", metavar="FONT", help="the font file to write")
    sub.add_argument("--x", type=int, required=True)
    sub.add_argument("--y", type=int, required=True)
    sub.add_argument("--add", metavar="FONT", help="add the letters to those of this font file")
    sub.add_argument("--overwrite", action="store_true")

    sub = command("changes", command_changes, "List the cells that differ between two screens", font=False)
    sub.add_argument("before", metavar="BEFORE")
    sub.add_argument("after", metavar="AFTER")
    sub.add_argument("--bitmap", action="store_true", help="the screens are bitmaps, 8 bytes for each cell")
    return parser


def main(argv=None):
    return run_command(make_parser(), argv)


if __name__ == "__main__":
    sys.exit(main())
