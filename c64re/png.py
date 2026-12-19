"""Read and write PNG images with the standard library alone, for the pictures of c64re.pictures and c64re.screentext.

    from c64re.png import Image, read_png, write_png
    image = Image(320, 200)                     # every pixel is 0
    image.rows[10][20] = 5
    write_png("out.png", image, palette)        # palette: 16 (red, green, blue); without it, GREYS
    image = read_png("screen.png")              # pixels are (red, green, blue) then
"""
import struct
import zlib

from c64re.g64 import G64Error, read_input, save_new

SIGNATURE = b"\x89PNG\r\n\x1a\n"
LIMIT = 64 << 20                                # the largest file that is read
MOST_PIXELS = 1 << 22                           # in a picture that is read; a C64 screen with its borders has 104,448
MOST_SIDE = 1 << 13                             # in its width and height: each row takes memory of its own


class PngError(G64Error):
    """A picture cannot be read or written; the message says why."""


class Image:
    """A picture as rows of pixels: `rows[y][x]`. A pixel is a number, such as a colour of the C64, or a tuple."""

    def __init__(self, width, height, fill=0):
        if width < 1 or height < 1:
            raise PngError(f"a picture of {width} x {height} pixels has no pixels")
        self.width, self.height = width, height
        self.rows = [[fill] * width for _ in range(height)]

    def crop(self, x, y, width, height):
        result = Image(width, height)
        result.rows = [row[x:x + width] for row in self.rows[y:y + height]]
        if len(result.rows) != height or any(len(row) != width for row in result.rows):
            raise PngError(f"{width} x {height} pixels at {x}, {y} are not all inside a picture of {self.width} x "
                           f"{self.height}")
        return result

    def __eq__(self, other):
        return isinstance(other, Image) and self.rows == other.rows

    def __repr__(self):
        return f"Image({self.width}, {self.height})"


def _chunk(kind, data):
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


# Without a palette: colour 0 black, 1 white, so that the two colours of a font or a sprite can be told apart, and 2 to 15
# greys between them, darker to lighter in the order of their numbers. Not the brightness of the colours on a C64.
GREYS = [(0, 0, 0), (255, 255, 255)] + [(40 + round(number * 175 / 13),) * 3 for number in range(14)]


def encode_png(image, palette=None):
    """The bytes of a PNG file. Each pixel is a number from 0 to 15, a colour of the C64. With a palette, a list of 16
    (red, green, blue), it gets that colour; without one, the grey of GREYS."""
    if palette is not None and len(palette) < 16:
        raise PngError(f"a palette needs 16 colours, not {len(palette)}")
    if palette is not None and not all(len(colour) == 3 and all(type(value) is int and 0 <= value <= 255 for value in colour)
                                       for colour in palette[:16]):
        raise PngError("each colour of a palette is (red, green, blue), each from 0 to 255")
    raw = bytearray()
    for row in image.rows:
        raw.append(0)
        for value in row:
            if not isinstance(value, int) or not 0 <= value <= 15:
                raise PngError(f"not a colour of the C64: {value!r}")
        raw += bytes(row)
    colours = palette[:16] if palette else GREYS
    header = struct.pack(">IIBBBBB", image.width, image.height, 8, 3, 0, 0, 0)
    return (SIGNATURE + _chunk(b"IHDR", header) + _chunk(b"PLTE", b"".join(bytes(colour) for colour in colours))
            + _chunk(b"IDAT", zlib.compress(bytes(raw), 9)) + _chunk(b"IEND", b""))


def write_png(path, image, palette=None, overwrite=False):
    """Save a picture of colour numbers as a PNG file; see encode_png()."""
    save_new(path, encode_png(image, palette), overwrite)


def read_png(path):
    """A PNG file as an Image of (red, green, blue). Only 8 bits a sample, and no interlacing, which is what VICE and most
    programs write."""
    data, _ = read_input(path, LIMIT)
    return decode_png(data, path)


def decode_png(data, name="the picture"):
    if not data.startswith(SIGNATURE):
        raise PngError(f"{name}: not a PNG file")
    at, header, palette, compressed = len(SIGNATURE), None, None, bytearray()
    while at + 12 <= len(data):
        length, kind = struct.unpack(">I4s", data[at:at + 8])
        body = data[at + 8:at + 8 + length]
        if len(body) != length or data[at + 8 + length:at + 12 + length] != struct.pack(">I", zlib.crc32(kind + body)):
            raise PngError(f"{name}: the part {kind.decode('latin-1')!r} is damaged")
        if kind == b"IHDR":
            if length != 13:
                raise PngError(f"{name}: its header is damaged")
            header = struct.unpack(">IIBBBBB", body)
        elif kind == b"PLTE":
            palette = [tuple(body[at:at + 3]) for at in range(0, len(body) - 2, 3)]
        elif kind == b"IDAT":
            compressed += body
        elif kind == b"IEND":
            break
        at += 12 + length
    if header is None:
        raise PngError(f"{name}: has no header")
    width, height, depth, kind, _, _, interlace = header
    samples = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(kind)
    if depth != 8 or samples is None or interlace or (kind == 3 and palette is None) or not width or not height:
        raise PngError(f"{name}: only PNG files with 8 bits a sample and without interlacing can be read")
    if width * height > MOST_PIXELS or max(width, height) > MOST_SIDE:
        raise PngError(f"{name}: {width} x {height} pixels is more than this reads, {MOST_PIXELS:,} pixels and {MOST_SIDE:,} "
                       f"on a side")
    stride = width * samples
    try:                                        # no more than the pixels need, whatever the file holds
        raw = zlib.decompressobj().decompress(bytes(compressed), height * (stride + 1))
    except zlib.error as error:
        raise PngError(f"{name}: its pixels cannot be unpacked: {error}") from None
    if len(raw) < height * (stride + 1):
        raise PngError(f"{name}: has too few pixels")
    image, previous = Image(width, height), bytearray(stride)
    for y in range(height):
        start = y * (stride + 1)
        line = _unfilter(raw[start], bytearray(raw[start + 1:start + 1 + stride]), previous, samples, name)
        if kind == 3:
            pixels = [palette[index] if index < len(palette) else (0, 0, 0) for index in line]
        elif kind in (0, 4):
            pixels = [(value,) * 3 for value in line[::samples]]
        else:
            pixels = [tuple(line[at:at + 3]) for at in range(0, stride, samples)]
        image.rows[y] = pixels
        previous = line
    return image


def _unfilter(kind, line, previous, step, name):
    if kind == 0:
        return line
    for at in range(len(line)):
        left = line[at - step] if at >= step else 0
        up = previous[at]
        if kind == 1:
            line[at] = line[at] + left & 0xFF
        elif kind == 2:
            line[at] = line[at] + up & 0xFF
        elif kind == 3:
            line[at] = line[at] + (left + up >> 1) & 0xFF
        elif kind == 4:
            corner = previous[at - step] if at >= step else 0
            guess = left + up - corner
            near = min((abs(guess - left), 0, left), (abs(guess - up), 1, up), (abs(guess - corner), 2, corner))[2]
            line[at] = line[at] + near & 0xFF
        else:
            raise PngError(f"{name}: unknown filter {kind}")
    return line
