# Pictures and text

Draw what the video chip shows, and read the text on the screen. Most of this needs no emulator. Run the commands from the
repository's folder.

## Picture decoder: `c64re.pictures`

Draws what the video chip of the C64 (the VIC-II) shows, from the contents of memory and the chip's registers, and draws raw
bytes as sheets of sprites or characters, or as a bitmap.

**In:** 64 KB of RAM, the 1 KB of colour RAM, and the 47 registers `$d000-$d02e` with `$dd00`, which chooses the chip's 16 KB;
or a running `c64re.emulator`. For a split screen, a list of bands: the registers from a line on.
**Out:** a picture of colour numbers from 0 to 15, as a PNG file or in Python, and a list of what could not be drawn exactly.

The picture has the size of VICE's with its normal borders: 384 x 247 pixels in NTSC, 384 x 272 in PAL. Column c shows the X
coordinate c - 8 of the sprites; row r shows line r + 28 of the frame in NTSC (after line 262 comes line 0) and r + 16 in PAL.
The display window of 320 x 200 pixels begins at column 32, row 23 in NTSC and row 35 in PAL.

No palette and no character ROM of the C64 are included. They are read from your own VICE, with `--vice FOLDER` (the
folder that holds VICE's folder `C64`, or that folder itself), or from files with `--palette` and `--charrom`. Without a
palette, colour 0 is black, 1 white, and 2 to 15 are greys between them, lighter with the number: enough to see a font or a
sprite, not the colours of a C64. A palette file is text: 16 lines, one for each colour number from 0 to 15, each with
red, green and blue in hexadecimal from `00` to `ff`; lines that begin with `#` are left out, and so is anything after the
third number. VICE's `.vpl` files have this form, and [examples/palette.txt](../examples/palette.txt) is one with rough
colours chosen by hand. Without the character ROM, a screen that uses it is drawn with zeros there, and the result says so.

| Command | What it does |
|---|---|
| `screen RAM COLOURS REGISTERS OUT` | Draws the screen from files: 64 KB of RAM, 1 KB of colour RAM, the 47 registers. `--bank` gives `$dd00` (default `97`), `--bands FILE` several bands instead of `REGISTERS` |
| `capture CONFIG OUT` | Runs an emulator (`--snapshot`, `--disk`, `--frames`, by default 1), collects one frame and draws it, in the model of the config. `--keep NAME` also saves what it is made of, for `screen` |
| `sprites FILE OUT` | Draws bytes as sprites, 64 bytes each; `--multicolour`, `--count`, `--columns` |
| `chars FILE OUT` | Draws bytes as characters, 8 bytes each |
| `bitmap FILE OUT` | Draws bytes as a bitmap of `--width` pixels; `--layout cells` is the order of the C64, 8 bytes for each square of 8 x 8, and `rows` one line after the other |

`FILE@OFFSET` begins later in a file, at a hexadecimal offset; `--colours` gives the colour numbers for the bits, or pairs
of bits, of raw bytes: two for characters and bitmaps (by default `0,1`) and for sprites of one colour, four for
multicolour (`0,11,12,1`, and `0,11,1,12` for sprites, whose third pair is their own colour). An example with made-up
bytes:

```
$ python3 -c "open('shapes.bin', 'wb').write(bytes(range(256)) * 2)"
$ python3 -m c64re.pictures sprites shapes.bin sprites.png --multicolour
sprites.png: sprites, 201 x 23 pixels, in greys, 0 black and 1 white: give --palette for colours
$ python3 -m c64re.pictures chars shapes.bin chars.png --palette examples/palette.txt --colours 6,14
chars.png: characters, 145 x 37 pixels
$ python3 -m c64re.pictures capture emulator.ini screen.png --frames 150 --vice /usr/share/vice --keep screen
screen.ram, .colours, .bands: what it is made of, for the command screen
screen.png: the screen of ntsc, 384 x 247 pixels
$ python3 -m c64re.pictures screen screen.ram screen.colours again.png --bands screen.bands --model ntsc --vice /usr/share/vice
again.png: the screen of ntsc, 384 x 247 pixels
```

The three commands after `capture` need an emulator and VICE's own files. `--model`, `ntsc` by default as everywhere in
the toolkit, chooses the palette of `--vice`, and for `screen` whether the frame is NTSC or PAL; `capture` takes the model
of the emulator's config. Each line that cannot be drawn exactly is printed after the picture, beginning with "cannot be
drawn as it is".

In Python:

```python
from c64re.pictures import Band, Screen, collect, draw, read_palette, read_vice_files, sprite_sheet, vice_numbers
from c64re.png import write_png

ram = bytearray(65536)                  # made up: five characters at the start of the screen at $0400
ram[0x0400:0x0405] = bytes([8, 5, 12, 12, 15])
colours = bytes([1]) * 1024             # the colour RAM, $d800-$dbff: all white
registers = bytearray(47)               # $d000-$d02e: text, the screen at $0400, the characters at $1000 (the ROM)
registers[0x11], registers[0x16], registers[0x18], registers[0x20], registers[0x21] = 0x1B, 0xC8, 0x15, 14, 6
other = bytearray(registers)
other[0x21] = 0                         # from line 150 on, a black background
palette = read_palette("examples/palette.txt")
charrom = None                          # or: palette, charrom = read_vice_files("/usr/share/vice", "ntsc")
screen = Screen(ram, colours, [Band(0, registers, 0x97), Band(150, other, 0x97)], "ntsc", charrom)
picture = draw(screen)
picture.image.rows[23][32]              # a colour number: 6, the background in the first cell of the screen
picture.problems, picture.unsure        # what could not be drawn exactly, and the rows of the picture that it concerns
write_png("drawn.png", picture.image, palette)
write_png("sheet.png", sprite_sheet(bytes(range(256)) * 2, multicolour=True), palette)

# With a c64re.emulator.Emulator that stands at the end of a frame:
#     screen = collect(emulator)
#     screen.charrom = emulator.read(0xD000, 4096, "rom")
#     vice = vice_numbers(emulator.picture(kind="bmp"))     # VICE's own picture, as exact colour numbers, to compare
```

**What it draws**

- All five modes, and the three that the chip shows black, whose foreground still hides sprites behind it. Scrolling in both
  directions, the small window of 38 columns and 24 rows, the screen switched off, the 16 KB that `$dd00` chooses, and the
  character ROM in the first and third of them.
- The chip line by line, as it works: bad lines, the idle state, which shows the byte at `$3fff` above and below the rows of
  characters, and the borders, which a split can open.
- Sprites with their sizes, colours and multicolour, in their order and with their priority to the foreground. As on the
  chip, the sprite in front decides: if it is behind the foreground, the sprites behind it are hidden there too. A sprite can
  be shown again further down, as multiplexers do.
- Splits: a band gives the registers from a line and a cycle on, and its own sprite pointers. `collect()` makes a band at every
  write to the chip's registers, to `$dd00`, and to the sprite pointers.

**How sure it is**

The main test draws random screens and compares them with VICE's own pictures, pixel by pixel, as colour numbers: random memory
and colour RAM, any mode, scroll, window and bank, and eight random sprites, with and without a split made by a raster
interrupt, which may fall on any line and change any register, `$d011` included. In 600 such screens, half NTSC and half PAL,
half of them with a split, no pixel differed outside the lines that the result names; and in 180 more with a split, after
the repairs below. The test runs 120 of them; `C64RE_CASES=7500` runs 600. The comparison found and corrected these: the
pixels left of the first character when the screen scrolls sideways, which show the code of the last character drawn (VICE
shows this; in extended colours it chooses the background); sprites at X 504 to 511 in PAL, which are never shown; and the
moment at which a change of the registers reaches the sprites of the next line. Since the split may change `$d011`, it also
found the bad lines that begin or end in the middle of a line, the border that no line opens or closes, and the lower
border that closes in the middle of a line, which are now named, as below.

What it names in `problems`, and marks in `unsure`, instead of guessing:

- Registers that change in the part of a line that can be seen. That line is drawn with the registers from before.
- Memory that changed while the frame was drawn. `collect()` watches every write with `c64re.watch`, which takes a few
  seconds when a game writes much; `writes=False` is quicker, but then sees only what is different at the end.
- A change of the memory or the pointers of the sprites while the chip fetches them, and a change of the stretching of a
  sprite while it is shown. VICE then follows the exact cycle, which is not drawn.
- A sprite shown more than once in a frame, with the pointer that its band gives.
- A write to `$d011` in the visible part of a line that begins or ends a bad line there. The chip then reads only part of
  the row of characters, and shows that until the next bad line; every line until then is named. If the chip was idle
  before, the rows after it are shifted, and every line until the end of the frame is named. The first line after such
  lines that shows pixels left of the first character, which come from the line before, is named too.
- A write to `$d011` in cycles 1 to 11 of a line, before it can be seen, that begins or ends a bad line: the chip looks for
  a bad line from the first cycle on. One that ends a bad line leaves VICE showing every row after it shifted, so every line
  until the end of the frame is named; one that begins a bad line is named as one in the visible part. In a scan of such
  writes around lines 51, 100, 153 and 154, 112 cases in PAL and NTSC, no pixel differed outside the named lines.
- A write to `$d011` that makes a line the last one above the lower border after the line has begun. VICE closes the
  border there only at the left edge, after the chip has fetched the first character of the line, which the next line not
  under the border shows left of its first character. That line is named.
- A frame in which no line opens or closes the upper and lower border: whether it is open then depends on earlier frames,
  which the decoder does not see. It is drawn closed, and every line is named.
- A missing character ROM.

**What it cannot do**

- Draw changes within a line: colour bars in the border, opened side borders, FLI and other tricks that change registers on
  every line at an exact cycle. Such lines are named, but drawn only approximately.
- Know the exact cycle of a write. `collect()` takes it from the cycle counter after the instruction; a write near the end
  of a line can be one line off, and is named.
- See the light pen, the collision registers or the lines of a frame that the emulator did not draw.
- The old NTSC chip with 64 cycles in a line, and PAL-N. Only the usual NTSC (6567R8) and PAL (6569) models.
- Draw the borders in VICE's other border modes.
- Match the colours of a PNG from VICE: VICE mixes them from its palette with settings of its own, so that the palette file
  does not give them. Compare pictures as colour numbers: take VICE's picture as a BMP file, `emulator.picture(kind="bmp")`,
  whose colours VICE puts in the order of the colour numbers, and `vice_numbers()` gives the numbers exactly. For other
  pictures, `colour_numbers()` maps each pixel to the nearest colour of a palette.
- In VICE, two colour registers written by hand at the same moment, with `emulator.write()`, are not both shown: VICE delays
  such a write by a cycle and keeps only one. Let a program write them, as the tests do.

## Text reader: `c64re.screentext`

Reads the text on the screen with the font that the program itself uses: from a screen of characters, from text drawn into a
bitmap, or from a picture, such as VICE's or one that `c64re.pictures` drew. It also tells which cells of a screen changed, and
runs an emulator until the screen is still.

**In:** the bytes of a screen and its font, or of a bitmap, or a PNG file; and the font: the C64's own from the character ROM of
your VICE, a program's font from memory with a letter for each character, or one learned from a picture whose text you know.
**Out:** lines of text, one character for each cell, and the cells that match no letter, that may be several letters, or that
are inverted.

| Command | What it does |
|---|---|
| `screen SCREEN CHARSET` | Reads a screen of characters: its bytes, and the 2 KB font that the chip shows (or the character ROM; `--charset-half second` for its second half) |
| `bitmap BITMAP` | Reads text from a bitmap, 8 bytes for each cell in the order of the C64; `--columns`, `--rows` |
| `picture PNG` | Reads text anywhere in a picture, also where it does not begin on a multiple of 8 pixels; with `--x` and `--y`, at that place |
| `learn PNG TEXT FONT` | Makes a font file from a picture: the letters of `TEXT` stand side by side from `--x`, `--y` |
| `changes BEFORE AFTER` | Lists the cells of a screen that differ; `--bitmap` for bitmaps |

The font comes from `--rom FILE` (the C64's letters; `--lower` for the second half, with small letters), `--font FILE@OFFSET`
with `--letters TEXT`, a letter for each 8 bytes, `--font-file` from `learn`, or several of them. Cells that match no letter
are shown as `~`. An example with made-up data: a font of four characters, a blank and three letters drawn by hand, and
two lines of a screen that use them. The second command is given a font without its `!`:

```
$ python3 -c "open('font.bin','wb').write(bytes(8) + bytes.fromhex('6666667e66666600' '3c18181818183c00' '1818181818001800'))"
$ python3 -c "open('codes.bin','wb').write(bytes([1, 2, 3]) + bytes(37) + bytes([0, 0, 2, 1]) + bytes(36))"
$ python3 -m c64re.screentext screen codes.bin font.bin --font font.bin --letters " HI!" --rows 2
HI!
  IH
$ python3 -m c64re.screentext screen codes.bin font.bin --font font.bin --letters " HI" --rows 2
HI~
  IH
1 cell matches no letter: ~
```

With the emulator, the screen that `c64re.pictures capture --keep screen` saved above, and the C64's own letters:

```
$ python3 -m c64re.screentext screen screen.ram@400 chargen.bin --rom chargen.bin --rows 7
...
READY.

$ python3 -m c64re.screentext picture screen.png --rom chargen.bin
...
 32, 63: READY.
$ python3 -m c64re.screentext learn screen.png "READY." ready.font --x 32 --y 63
ready.font: 6 shapes
```

`chargen.bin` stands for the character ROM in VICE's folder `C64`, `chargen-901225-01.bin`. The numbers in front of a line
found in a picture are its place: the left pixel and the top line; lines and columns of `changes` count from 0.

In Python:

```python
from c64re.pictures import Band, Screen, draw
from c64re.screentext import Font, changed_cells, find_lines, read_bitmap, read_picture, read_screen, wait_until_still

shapes = bytes(8) + bytes.fromhex("6666667e66666600" "3c18181818183c00" "1818181818001800")    # the made-up font above
font = Font.from_bytes(shapes, " HI!")                          # a program's font: a letter for each 8 bytes
font = Font.from_bytes(shapes, [" ", "H", None, "!"])           # None: a character to leave out
font = Font.from_bytes(shapes, " HI!")
font.duplicates()                                               # letters with the same shape, such as "0O": none here

codes = bytes([1, 2, 3]) + bytes(37) + bytes([0, 0, 2, 1]) + bytes(36)
text = read_screen(codes, shapes, font)                         # the codes of a screen, and the font that the chip shows
text.lines, text.unknown, text.ambiguous, text.inverted
text = read_bitmap(shapes[8:], font, columns=3, rows=1)          # 8 bytes for each cell, in the order of the C64

ram = bytearray(65536)                                          # the same screen drawn by c64re.pictures
ram[0x0400:0x0400 + len(codes)], ram[0x3000:0x3000 + len(shapes)] = codes, shapes
registers = bytearray(47)
registers[0x11], registers[0x16], registers[0x18], registers[0x21] = 0x1B, 0xC8, 0x1C, 6     # screen $0400, font $3000
picture = draw(Screen(ram, bytes([1]) * 1024, [Band(0, registers)], "ntsc")).image
text = read_picture(picture, font, x=32, y=23, rows=2, paper=6)   # paper: the colour of the background in the picture
for line in find_lines(picture, font, paper=6):                 # anywhere, also between the cells
    print(line.x, line.y, line.lines[0])
font = Font.learn(picture, "HI!", x=32, y=23)                   # from a picture whose text you know

changed_cells(codes, bytes([1, 2, 0]) + codes[3:])               # [(line, column), ...]: [(0, 2)]
# Font.from_rom(charrom) gives the C64's letters, from VICE's character ROM; with a c64re.emulator.Emulator,
# wait_until_still(emulator, frames=2, most=600) runs frames until the screen stood still, or returns None.
```

A picture from `c64re.pictures` or `c64re.recording` has colour numbers, so `paper=6` is blue; one read with `read_png()` has
(red, green, blue) for each pixel, and `paper` must then be such a colour, or left out.

**How it reads**

- In memory, a letter is found by its bytes, exactly, also after an exclusive or with the masks that you give: by default
  `$00` and `$ff`, the latter for inverted letters, and for a multicolour font also `$55` and `$aa`, which is how programs draw
  text in other colours. The masks are tried in turn, and the first that gives a letter wins.
- In a picture, a letter is found by its shape: which pixels differ from the paper, whatever their colour, at the size they
  have on the screen. A pair of bits of a multicolour font is two pixels. Letters that differ only in their colours then have
  the same shape; give the four colours with `colours`, and the cells are turned back into bytes and matched exactly.
- A cell that matches no letter is never read as the most similar one: it is `~` on the command line, `UNKNOWN` in Python,
  and listed in `unknown`. A cell that may be several letters, because the font has them in the same shape, is `UNKNOWN`
  too, and `ambiguous` says which letters. `learn` and the command line say which letters of a font look the same.
- On a screen of characters, the code of a cell gives its bytes in the font, which are then matched in the same way. So a
  program's own codes need no table: only its font.

**How sure it is**

The tests read text that was put on the screen of the emulator: what BASIC prints, read from memory with the character ROM,
from VICE's picture and from the picture that `c64re.pictures` draws; and a made-up font in a bitmap, scrolled by 3 pixels
sideways and 2 lines down, read from memory and found in VICE's picture.

**What it cannot do**

- Fonts whose letters have different widths, or are wider than 8 pixels. Letters of another height than 8 lines can be read
  only from pictures.
- Read text that sprites cover, or text of sprites. In a picture, a sprite over a letter changes its shape: the cell is then
  unknown, or, rarely, another letter.
- Tell which colour is the paper by itself. Without `paper`, each cell takes its most common colour, and then no cell is said
  to be inverted. A letter with more ink than paper then looks like its complement, so a cell is read as a letter only if
  the complement of its shape is no other letter of the font; otherwise it is ambiguous. In the same way, a bitmap read with
  a font learned from a picture cannot tell a letter from its complement drawn inverted. `learn` without `paper` takes the
  colour most common at the edges of the cells, where letters keep their distance from each other.
- Read graphics characters: the character ROM's are left out, because they are no letters.
- Read text drawn at any place into a bitmap in memory. Draw the screen with `c64re.pictures` and use `find_lines()`.
