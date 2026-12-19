"""Make G64 disk images with made-up contents, for tests: sound ones, and ones with a known fault.

    from c64re.testdisk import DiskMaker
    maker = DiskMaker(title="example")
    maker.put(1, 0, bytes(range(256)))
    maker.add_file("hello", b"\\x01\\x08made-up program")
    maker.bad_checksum(1, 5)
    maker.save("example.g64")

Run "python3 -m c64re.testdisk OUT.g64" to get a small example disk with two files.

The tracks are built here from the published format and not with the code of c64re.g64, except for its GCR table, its
encoder, its checksum and its sizes, so that a mistake in one does not hide a mistake in the other.
"""
import argparse
import os
import struct
import sys
from dataclasses import dataclass, field

from c64re.g64 import DATA, HEADER, checksum, encode, run_command, save_new, usual_sectors, usual_speed

USUAL_LENGTHS = {3: 7692, 2: 7142, 1: 6666, 0: 6250}       # bytes in a track, for each speed
SYNC_BITS = "1" * 40
GAP_BITS = "01010101"
FILE_TYPES = {"del": 0x80, "seq": 0x81, "prg": 0x82, "usr": 0x83, "rel": 0x84}


@dataclass
class SectorPlan:
    """One sector as it goes on the disk, faults included."""
    number: int
    data: bytes
    label: int                                      # the track number in the header
    header_error: int = 0                           # XORed into the header's checksum
    data_error: int = 0                             # XORed into the data's checksum
    unreadable: set = field(default_factory=set)    # positions 0-255, or 256 for the checksum
    unreadable_header: set = field(default_factory=set)     # positions 0-7 in the header
    marker: int = DATA                              # the first byte of the data block
    header: bool = True
    body: bool = True                               # whether there is a data block
    middle_gap: int = 9                             # bytes between the header and the data
    tail: bytes = b"\0\0"                           # the two filler bytes after the data's checksum


@dataclass
class TrackPlan:
    sectors: list = field(default_factory=list)
    length: int = None                              # in bytes; None for the usual length
    rotation: int = 0                               # how many bits the start of the track moves
    speed: int = None
    raw: bytes = None                               # these bytes instead of any sectors
    long_gap: bool = False                          # all spare room at the end, not spread between the sectors


class DiskMaker:
    """A formatted disk. Change it with the methods, then call image() or save()."""

    def __init__(self, title="made-up disk", disk_id="md", tracks=35, fill=0, directory=True, entries=84):
        self.disk_id = disk_id.encode("ascii")[:2].ljust(2)
        self.entries = entries
        self.tracks = {}
        for track in range(1, tracks + 1):
            self.add_track(track, fill)
        self.free = {(track, sector) for track in range(1, min(tracks, 35) + 1) if track != 18
                     for sector in range(usual_sectors(track))}
        self.title, self.directory, self.files = title, directory and tracks >= 18, []
        if self.directory:
            self._write_directory()

    def add_track(self, track, fill=0, label=None):
        """Add a formatted track: past 35, or a half track such as 17.5."""
        label = int(track) if label is None else label
        self.tracks[track] = TrackPlan([SectorPlan(sector, bytes([fill]) * 256, label)
                                        for sector in range(usual_sectors(int(track)))])
        return self.tracks[track]

    def sector(self, track, sector):
        """The SectorPlan of a sector (the first one, if it exists twice), to change directly."""
        return next(plan for plan in self.tracks[track].sectors if plan.number == sector)

    def put(self, track, sector, data):
        if len(data) != 256:
            raise ValueError("a sector holds 256 bytes")
        self.sector(track, sector).data = bytes(data)
        if isinstance(track, int):
            self.free.discard((track, sector))

    # --------------------------------------------------------------------------------------------- files

    def add_file(self, name, data, kind="prg"):
        """Store an ordinary file and list it in the directory. Returns its sectors."""
        pieces = [data[at:at + 254] for at in range(0, len(data), 254)] or [b""]
        order = sorted(self.free, key=lambda place: (abs(place[0] - 18), place[0], place[1] * 11 % 23))
        if len(order) < len(pieces) or not self.directory:
            raise ValueError("no room for this file")
        places = order[:len(pieces)]
        for index, piece in enumerate(pieces):
            link = bytes(places[index + 1]) if index + 1 < len(pieces) else bytes([0, len(piece) + 1])
            self.put(*places[index], (link + piece).ljust(256, b"\0"))
        self.files.append((to_petscii(name)[:16], FILE_TYPES[kind], places[0], len(places)))
        self._write_directory()
        return places

    def _write_directory(self):
        count = max(1, (len(self.files) + 7) // 8)
        if count > 18:
            raise ValueError("no room in the directory")
        for index in range(count):
            data = bytearray(256)
            data[0:2] = (18, index + 2) if index + 1 < count else (0, 255)
            for slot, (name, kind, place, blocks) in enumerate(self.files[index * 8:index * 8 + 8]):
                at = slot * 32
                data[at + 2:at + 5] = kind, *place
                data[at + 5:at + 21] = name.ljust(16, b"\xa0")
                data[at + 30:at + 32] = struct.pack("<H", blocks)
            self.put(18, index + 1, data)
        table = bytearray(256)
        table[0:4] = 18, 1, 0x41, 0
        for track in range(1, 36):
            free = [sector for sector in range(usual_sectors(track)) if (track, sector) in self.free]
            if track == 18:
                free = list(range(count + 1, 19))
            table[4 * track] = len(free)
            table[4 * track + 1:4 * track + 4] = sum(1 << sector for sector in free).to_bytes(3, "little")
        table[0x90:0xAB] = b"\xa0" * 27
        table[0x90:0xA0] = to_petscii(self.title)[:16].ljust(16, b"\xa0")
        table[0xA2:0xA4] = to_petscii(self.disk_id.decode("ascii"))
        table[0xA5:0xA7] = b"2A"
        self.put(18, 0, table)

    def link(self, track, sector, to_track, to_sector):
        """Make a sector of a file or of the directory point somewhere else, such as back at itself."""
        self.put(track, sector, bytes([to_track, to_sector]) + self.sector(track, sector).data[2:])

    # --------------------------------------------------------------------------------------------- faults

    def remove(self, track, sector):
        self.tracks[track].sectors = [plan for plan in self.tracks[track].sectors if plan.number != sector]

    def double(self, track, sector, data=None):
        """Add a second copy of a sector at the end of the track, with the same contents or with others."""
        plan = self.sector(track, sector)
        # The usual track has no room for one more, so this one gets longer.
        self.tracks[track].sectors.append(SectorPlan(sector, plan.data if data is None else bytes(data), plan.label))
        self.tracks[track].length = self._length(track) + 360

    def bad_checksum(self, track, sector, header=False):
        plan = self.sector(track, sector)
        if header:
            plan.header_error = 0x55
        else:
            plan.data_error = 0x55

    def unreadable(self, track, sector, *positions):
        """Make these bytes of the sector (0-255, or 256 for the checksum) impossible to decode."""
        self.sector(track, sector).unreadable.update(positions)

    def mislabel(self, track, sector, label):
        self.sector(track, sector).label = label

    def all_sync(self, track):
        """Make a track of nothing but 1-bits."""
        self.raw(track, b"\xff" * self._length(track))

    def raw(self, track, data):
        self.tracks[track] = TrackPlan(raw=bytes(data))

    def rotate(self, track, bits):
        """Move the start of the track, so that another sector lies across its end."""
        self.tracks[track].rotation = bits

    def set_length(self, track, length):
        self.tracks[track].length = length

    def long_gap(self, track, middle=None):
        """Put all spare room after the last sector. With `middle`, that many bytes of it go between the last header and
        its data."""
        plan = self.tracks[track]
        plan.long_gap = True
        if middle is not None:
            plan.sectors[-1].middle_gap = middle

    # --------------------------------------------------------------------------------------------- output

    def _length(self, track):
        return self.tracks[track].length or USUAL_LENGTHS[usual_speed(int(track))]

    def _sector_bits(self, plan):
        id_1, id_2 = self.disk_id
        parts = []
        if plan.header:
            body = bytes([plan.number, plan.label, id_2, id_1])
            block = bytes([HEADER, checksum(body) ^ plan.header_error]) + body + b"\x0f\x0f"
            parts += [SYNC_BITS, unreadable_bits(block, plan.unreadable_header), GAP_BITS * plan.middle_gap]
        if plan.body:
            block = bytes([plan.marker]) + plan.data + bytes([checksum(plan.data) ^ plan.data_error]) + plan.tail
            parts += [SYNC_BITS, unreadable_bits(block, {position + 1 for position in plan.unreadable})]
        return "".join(parts)

    def track_data(self, track):
        plan = self.tracks[track]
        if plan.raw is not None:
            return plan.raw
        sectors = [self._sector_bits(sector) for sector in plan.sectors]
        spare = self._length(track) * 8 - sum(map(len, sectors))
        if spare < 0:
            raise ValueError(f"track {track:g} is too short for its sectors")
        share = 0 if plan.long_gap or not sectors else spare // 8 // len(sectors) * 8
        bits = "".join(sector + (GAP_BITS * (share // 8)) for sector in sectors)
        bits += (GAP_BITS * (spare // 8 + 1))[:self._length(track) * 8 - len(bits)]
        turn = plan.rotation % len(bits) if bits else 0
        bits = bits[turn:] + bits[:turn]
        return bytes(int(bits[at:at + 8], 2) for at in range(0, len(bits), 8))

    def image(self):
        data = {track: self.track_data(track) for track in self.tracks}
        longest = max([7928, *map(len, data.values())])
        offsets, speeds, body = [0] * self.entries, [0] * self.entries, b""
        for track in sorted(data):
            index = int(track * 2) - 2
            speed = self.tracks[track].speed
            offsets[index] = 12 + 8 * self.entries + len(body)
            speeds[index] = usual_speed(int(track)) if speed is None else speed
            body += struct.pack("<H", len(data[track])) + data[track].ljust(longest, b"\xff")
        return (b"GCR-1541" + struct.pack("<BBH", 0, self.entries, longest)
                + struct.pack(f"<{2 * self.entries}I", *offsets, *speeds) + body)

    def save(self, path):
        """Write the image to a new file; an existing one is refused."""
        with open(path, "xb") as file:
            file.write(self.image())


def unreadable_bits(block, positions):
    """Encode a block, with a pattern that is not valid GCR (and not a sync mark) at some positions."""
    return "".join("0000000000" if at in positions else encode(block[at:at + 1]) for at in range(len(block)))


def to_petscii(text):
    """Lower-case letters become unshifted ones, upper-case letters shifted ones."""
    return bytes(ord(letter) - 0x20 if letter.islower() else ord(letter) + 0x80 if letter.isupper() else ord(letter)
                 for letter in text)


def example_disk():
    maker = DiskMaker(title="example disk", disk_id="ex")
    maker.add_file("hello", b"\x01\x08" + b"A made-up program, which does nothing. " * 20)
    maker.add_file("notes", b"MADE-UP NOTES.\r", "seq")
    maker.bad_checksum(5, 3)
    return maker


def command_example(arguments):
    image = example_disk().image()
    if os.path.isfile(arguments.out) and not os.path.islink(arguments.out):
        with open(arguments.out, "rb") as file:
            if file.read(len(image) + 1) == image:
                print(f"{arguments.out}: is the example disk already")
                return
    save_new(arguments.out, image)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python3 -m c64re.testdisk",
                                     description="Make a small example disk, with one bad checksum at track 5 sector 3. "
                                                 "A file that is that disk already is left as it is; any other is refused.")
    parser.add_argument("out", help="the new G64 file")
    parser.set_defaults(function=command_example)
    return run_command(parser, argv)


if __name__ == "__main__":
    sys.exit(main())
