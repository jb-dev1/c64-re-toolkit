"""A stand-in for the emulator behind c64re.fairplay's gate, which serves only what was recorded for it, and refuses the rest.

    emulator = FakeEmulator(ENTRIES)            # what the screen and memory hold from which frame on
    emulator.read(0xC000, 1, "ram")             # served only inside a recorded range, at the frame where it stands
    emulator.write(...)                         # NotRecorded: anything else, so a test shows what was tried

The pictures are made up: lines of text in made-up letters, drawn into a BMP file as VICE writes it.
"""
import random
import struct

from c64re.emulator import Ended

LETTERS = "ABCDEHIKLMNORSTUWY0123456789: "
GLYPHS = bytearray()
_random = random.Random(64)
while len(GLYPHS) < 8 * (len(LETTERS) - 1):          # different made-up letters, none the complement of another
    glyph = bytes(_random.randrange(256) for _ in range(8))
    known = [bytes(GLYPHS[at:at + 8]) for at in range(0, len(GLYPHS), 8)]
    if glyph not in known and bytes(255 - value for value in glyph) not in known and 12 < sum(map(int.bit_count, glyph)) < 52:
        GLYPHS += glyph
GLYPHS = bytes(GLYPHS) + bytes(8)                    # the space is empty
WIDTH, HEIGHT, X, Y, PAPER, INK = 336, 216, 8, 8, 6, 14
PALETTE = [(number * 16, 255 - number * 16, number * 3) for number in range(16)]


class NotRecorded(KeyError):
    """The gate asked for something that the stand-in does not serve."""


def screen(*lines):
    """The colour numbers of a picture with these lines of made-up letters, 40 cells wide, from X, Y."""
    pixels = bytearray([PAPER]) * (WIDTH * HEIGHT)
    for row, line in enumerate(lines):
        for column, letter in enumerate(line):
            glyph = GLYPHS[LETTERS.index(letter) * 8:][:8]
            for y in range(8):
                for bit in range(8):
                    if glyph[y] >> (7 - bit) & 1:
                        pixels[(Y + row * 8 + y) * WIDTH + X + column * 8 + bit] = INK
    return bytes(pixels)


def bmp(pixels, width=WIDTH, height=HEIGHT):
    """A BMP file of 8 bits a pixel, bottom row first, as VICE writes one."""
    stride = (width + 3) // 4 * 4
    data = b"".join(pixels[row * width:(row + 1) * width].ljust(stride, b"\0") for row in range(height - 1, -1, -1))
    table = b"".join(bytes([blue, green, red, 0]) for red, green, blue in PALETTE) + bytes(4 * 240)
    start = 54 + len(table)
    return (b"BM" + struct.pack("<IHHI", start + len(data), 0, 0, start) +
            struct.pack("<IiiHHIIiiII", 40, width, height, 1, 8, 0, len(data), 0, 0, 256, 256) + table + data)


class FakeEmulator:
    """`entries` is a list of (frame, lines of the screen, {(bank, address): bytes}), from frame 0 on. What an entry holds
    stands until the next entry. `calls` lists every call that was served."""

    def __init__(self, entries):
        self.entries, self.frame, self.calls = sorted(entries, key=lambda entry: entry[0]), 0, []
        self._pictures = {}

    def _now(self):
        return [entry for entry in self.entries if entry[0] <= self.frame][-1]

    def run(self, frames=1):
        self.calls.append(("run", frames))
        self.frame += frames
        return Ended("frames", frames, 0xC000)

    def press(self, *keys):
        self.calls.append(("press", keys))

    def release(self, *keys):
        self.calls.append(("release", keys))

    def joystick(self, *directions, port=2):
        self.calls.append(("joystick", port, directions))

    def attach(self, path, unit=8):
        self.calls.append(("attach", path, unit))

    def detach(self, unit=8):
        self.calls.append(("detach", unit))

    def picture(self, path=None, overwrite=False, kind="png"):
        if path is not None or kind != "bmp":
            raise NotRecorded(f"only a BMP picture in bytes is served, not {kind}")
        frame, lines, _ = self._now()
        self.calls.append(("picture", self.frame))
        if frame not in self._pictures:
            self._pictures[frame] = bmp(screen(*lines))
        return self._pictures[frame]

    def read(self, address, size=1, bank="cpu"):
        _, _, memory = self._now()
        for (where, start), data in memory.items():
            if where == bank and start <= address and address + size <= start + len(data):
                self.calls.append(("read", bank, address, size))
                return data[address - start:address - start + size]
        raise NotRecorded(f"${address:04x}+{size} in {bank} is not recorded at frame {self.frame}")

    def __getattr__(self, name):
        raise NotRecorded(f"{name} is not served by the stand-in")
