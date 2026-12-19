r"""The 64 KB of memory that the simulator and the disassembler work on, and the reading of files into it.

    from c64re.memory import Memory
    memory = Memory()
    memory.load(0xC000, b"\x01\x02\x03")
    memory.load_file("game.prg")                # a program: its first two bytes say where it goes
    memory.load_file("level.bin", 0x6000)       # plain bytes, without an address in front
    memory.data[0xC001], memory.is_loaded(0xC003)
"""
import argparse
import re
import sys

from c64re.g64 import G64Error, count_of, read_input

SIZE = 0x10000


class LoadError(G64Error):
    """Bytes cannot be put into memory; the message says why."""


class Memory:
    """`data` holds all 65536 bytes, 0 where nothing was loaded. `parts` lists what was loaded: (name, first, last)."""

    def __init__(self):
        self.data = bytearray(SIZE)
        self.parts = []
        self._loaded = bytearray(SIZE)

    def load(self, address, data, name="data"):
        """Put bytes at an address. Later ones replace earlier ones. Returns the names of the parts they lie over."""
        if not 0 <= address < SIZE:
            raise LoadError(f"{name}: not an address: {address}")
        if not data:
            raise LoadError(f"{name}: there are no bytes to load")
        last = address + len(data) - 1
        if last >= SIZE:
            raise LoadError(f"{name}: {count_of(len(data), 'byte')} at ${address:04x} would go past $ffff")
        covered = [part for part, first, end in self.parts if first <= last and end >= address]
        self.data[address:last + 1] = data
        self._loaded[address:last + 1] = b"\1" * len(data)
        self.parts.append((name, address, last))
        return covered

    def load_file(self, path, address=None):
        """Load a file: plain bytes if you give an address, or else a program, whose first two bytes are the address."""
        data, _ = read_input(path, SIZE + 2)
        if address is None:
            if len(data) < 3:
                raise LoadError(f"{path}: too short for a program, which starts with a two-byte address")
            address, data = data[0] | data[1] << 8, data[2:]
        return self.load(address, data, path)

    def is_loaded(self, address, length=1):
        return 0 <= address and address + length <= SIZE and all(self._loaded[address:address + length])


def ranges(addresses):
    """Neighbouring addresses as (first, last) pairs."""
    result = []
    for address in sorted(set(addresses)):
        if result and address == result[-1][1] + 1:
            result[-1][1] = address
        else:
            result.append([address, address])
    return [tuple(pair) for pair in result]


def range_text(first, last):
    return f"${first:04x}" if first == last else f"${first:04x}-${last:04x}"


# ---------------------------------------------------------------------------------------------------- command line

def hexadecimal(text, digits=4):
    if not re.fullmatch(r"(?:\$|0x)?[0-9a-fA-F]{1,%d}" % digits, text):
        raise argparse.ArgumentTypeError(f"not a hexadecimal number of up to {digits} digits: {text}")
    return int(text.replace("$", "").removeprefix("0x"), 16)


def positive(text):
    """A whole number from 1, for an argument such as a count or a limit."""
    if not text.isdecimal() or int(text) < 1:
        raise argparse.ArgumentTypeError(f"not a whole number from 1: {text}")
    return int(text)


def address_range(text):
    """"c000-c0ff" -> (0xC000, 0xC0FF); a single address is a range too."""
    first, dash, last = text.partition("-")
    first = hexadecimal(first)
    last = hexadecimal(last) if dash else first
    if last < first:
        raise argparse.ArgumentTypeError(f"the end is before the start: {text}")
    return first, last


def file_argument(text):
    """"name.prg" -> ("name.prg", None); "name.bin@c000" -> ("name.bin", 0xC000)"""
    path, at, address = text.rpartition("@")
    if at and path and re.fullmatch(r"(?:\$|0x)?[0-9a-fA-F]{1,4}", address):
        return path, hexadecimal(address)
    return text, None


def add_files(parser):
    parser.add_argument("files", nargs="+", type=file_argument, metavar="FILE",
                        help="a program, which starts with its two-byte address, or FILE@ADDRESS for plain bytes")


def load_files(files):
    """Load the files of a command line, and say what went where."""
    memory = Memory()
    for path, address in files:
        covered = memory.load_file(path, address)
        _, first, last = memory.parts[-1]
        print(f"{path}: {range_text(first, last)}")
        for name in covered:
            print(f"warning: {path} replaces bytes of {name}", file=sys.stderr)
    return memory
