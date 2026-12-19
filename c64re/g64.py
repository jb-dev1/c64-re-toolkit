"""Read, check and change single sectors of a G64 disk image.

A G64 file holds the raw bits of each track of a 1541 disk. This module finds the sectors in those bits, reports
everything unusual about them, and can replace the contents of one sector without touching anything else.

    from c64re.g64 import Disk
    disk = Disk.open("example.g64")
    data = disk.read_sector(17, 0)              # 256 bytes, or a SectorError that says what is wrong
    data, problems = disk.read_damaged(17, 0)   # whatever is there, with the reasons not to trust it
    disk.write_sector(17, 0, bytes(256))        # in memory only
    disk.save("changed.g64")                    # a new file, read back and checked

Run "python3 -m c64re.g64 --help" for the command line.

Only standard 1541 sectors are understood: 10 or more 1-bits (a sync mark), a header block that starts with $08, another
sync mark, and a data block that starts with $07. Track numbers are whole, or end in .5 for half tracks.
"""
import argparse
import os
import re
import stat
import struct
import sys
from collections import namedtuple

SIGNATURE = b"GCR-1541"
MAX_FILE_SIZE = 4 * 1024 * 1024         # several times more than 84 tracks of the usual greatest length
SECTOR_SIZE = 256
HEADER, DATA = 0x08, 0x07               # the first byte of the two kinds of block
BLOCK_BYTES = 1 + SECTOR_SIZE + 1       # $07, the contents, the checksum
BLOCK_BITS = BLOCK_BYTES * 10
USUAL_SYNC_BITS = 40

# The 1541 stores four bits as five.
GCR_CODES = (0b01010, 0b01011, 0b10010, 0b10011, 0b01110, 0b01111, 0b10110, 0b10111,
             0b01001, 0b11001, 0b11010, 0b11011, 0b01101, 0b11101, 0b11110, 0b10101)
ENCODE = [f"{GCR_CODES[value >> 4]:05b}{GCR_CODES[value & 15]:05b}" for value in range(256)]
DECODE = {bits: value for value, bits in enumerate(ENCODE)}

SYNC = re.compile("1{10,}")


class G64Error(Exception):
    """The image, a sector or a file cannot be used; the message says why."""


class SectorError(G64Error):
    """A sector cannot be read cleanly. `problems` lists the reasons."""

    def __init__(self, track, sector, problems):
        self.track, self.sector, self.problems = track, sector, list(problems)
        super().__init__(f"track {track:g} sector {sector}: {'; '.join(self.problems)}")


# position: the first bit after the sync mark. sync: the length of that mark in bits. marker: the first byte, or None.
Block = namedtuple("Block", "position sync marker")

# One header and the data block after it. position is the data block's, or None when there is none. header_problems are
# reasons why a drive would not accept the header, data_problems are about the contents.
Copy = namedtuple("Copy", "number label disk_id position data header_problems data_problems")

TrackReport = namedtuple("TrackReport", "track length speed syncs sectors problems")
Summary = namedtuple("Summary", "problems tracks")
Entry = namedtuple("Entry", "number name raw_name type track sector blocks")
Directory = namedtuple("Directory", "title disk_id free entries problems")


def usual_sectors(track):
    """How many sectors a standard disk has on this track."""
    return 21 if track < 18 else 19 if track < 25 else 18 if track < 31 else 17


def usual_speed(track):
    return 3 if track < 18 else 2 if track < 25 else 1 if track < 31 else 0


def checksum(data):
    result = 0
    for value in data:
        result ^= value
    return result


def to_bits(data):
    return bin(int.from_bytes(b"\1" + data, "big"))[3:]


def from_bits(bits):
    return int(bits, 2).to_bytes(len(bits) // 8, "big")


def encode(data):
    return "".join([ENCODE[value] for value in data])


def count_of(number, noun):
    return f"{number} {noun}{'' if number == 1 else 's'}"


class Track:
    """The bits of one track and the sectors found in them."""

    def __init__(self, number, offset, data, speed):
        self.number, self.offset, self.data, self.speed = number, offset, data, speed
        self._scan = None

    @property
    def blocks(self):
        """Every block, in the order in which it follows the first 0-bit of the track."""
        return self._scanned()[0]

    @property
    def copies(self):
        """Every header whose sector number is readable, with its data."""
        return self._scanned()[1]

    @property
    def lost_headers(self):
        """How many headers have an unreadable sector number."""
        return self._scanned()[2]

    def _scanned(self):
        if self._scan is None:
            self._scan = self._find_blocks()
        return self._scan

    def _find_blocks(self):
        bits = to_bits(self.data)
        size = len(bits)
        start = bits.find("0")
        if start < 0:                       # empty, or one endless sync mark
            return [], [], 0
        # A track is a circle. Starting at a 0-bit means that no sync mark lies across the end.
        circle = bits[start:] + bits[:start]
        syncs = [match.span() for match in SYNC.finditer(circle)]
        circle *= 2 + BLOCK_BITS // size    # so that a block can be read past the end
        blocks = [Block((start + end) % size, end - first, DECODE.get(circle[end:end + 10])) for first, end in syncs]

        copies, lost = [], 0
        for index, block in enumerate(blocks):
            if block.marker != HEADER:
                continue
            following = (index + 1) % len(blocks)
            header = self._decode(circle, syncs[index][1], 6)
            if header[2] is None:
                lost += 1
                continue
            data = None
            if blocks[following].marker != HEADER:
                data = self._decode(circle, syncs[following][1], BLOCK_BYTES)
            copies.append(self._make_copy(header, data, blocks[following].position))
        return blocks, copies, lost

    @staticmethod
    def _decode(circle, position, count):
        """`count` bytes from a bit position; None for each byte that is not valid GCR."""
        return [DECODE.get(circle[at:at + 10]) for at in range(position, position + count * 10, 10)]

    def _make_copy(self, header, block, position):
        _, _, number, label, id_2, id_1 = header
        header_problems, data_problems = [], []
        if None in header:
            header_problems.append("unreadable bytes in the header")
        elif checksum(header[1:]):
            header_problems.append("bad checksum in the header")
        if label is not None and label not in (int(self.number), int(self.number + 0.5)):
            header_problems.append(f"labelled as track {label}")
        disk_id = None if id_1 is None or id_2 is None else bytes([id_1, id_2])
        if block is None:
            data_problems.append("the header has no data block after it")
            return Copy(number, label, disk_id, None, None, header_problems, data_problems)

        if block[0] is None:
            data_problems.append("the first byte of the data block is unreadable")
        elif block[0] != DATA:
            data_problems.append(f"the data block starts with ${block[0]:02x} instead of $07")
        contents = block[1:-1]
        unreadable = [index for index, value in enumerate(contents) if value is None]
        if unreadable:
            data_problems.append(f"{count_of(len(unreadable), 'unreadable byte')}, the first at ${unreadable[0]:02x}")
        if block[-1] is None:
            data_problems.append("the checksum is unreadable")
        elif not unreadable and checksum(contents) != block[-1]:
            data_problems.append(f"bad checksum: ${block[-1]:02x} on the disk, ${checksum(contents):02x} from the data")
        data = bytes(value or 0 for value in contents)
        return Copy(number, label, disk_id, position, data, header_problems, data_problems)

    def find(self, sector):
        """(copies, problems) for one sector number. A drive skips a header that is damaged or has another track's number,
        so such a copy counts only when there is no proper one."""
        found = [copy for copy in self.copies if copy.number == sector]
        copies = [copy for copy in found if not copy.header_problems] or found
        if not copies:
            return [], ["not on the disk"]
        problems = []
        for copy in copies:
            problems += copy.header_problems + copy.data_problems
        if len({copy.data for copy in copies}) > 1:
            problems.append(f"exists {len(copies)} times with different contents")
        return copies, list(dict.fromkeys(problems))


class Disk:
    """A G64 image in memory. Nothing changes on the host's disk until save()."""

    def __init__(self, image, name="image"):
        self.name = name
        self.image = bytes(image)
        self._original = self.image
        self._source = None             # (path, identity) of the file this came from
        self._written = {}              # {track number: {position of the data block: new contents}}
        self._read_tables()

    @classmethod
    def open(cls, path):
        """Read a G64 file. Raises G64Error when it is not a whole G64 file, OSError when it cannot be opened."""
        data, identity = read_input(path, MAX_FILE_SIZE)
        disk = cls(data, os.fspath(path))
        disk._source = (os.path.realpath(path), identity)
        return disk

    def _read_tables(self):
        image = self.image
        if image[:8] != SIGNATURE:
            if image[:8] == b"GCR-1571":
                raise G64Error(f"{self.name}: this is an image of a double-sided 1571 disk, which this tool cannot read")
            if image and SIGNATURE.startswith(image[:8]):
                raise G64Error(f"{self.name}: the file is cut short: it ends inside the header")
            raise G64Error(f"{self.name}: not a G64 file")
        if len(image) < 12:
            raise G64Error(f"{self.name}: the file is cut short: it ends inside the header")
        self.version, self.entries, self.longest = struct.unpack_from("<BBH", image, 8)
        tables_end = 12 + 8 * self.entries
        if len(image) < tables_end:
            raise G64Error(f"{self.name}: the file is cut short: it ends inside the track table")
        offsets = struct.unpack_from(f"<{self.entries}I", image, 12)
        speeds = struct.unpack_from(f"<{self.entries}I", image, 12 + 4 * self.entries)

        self.tracks, areas = {}, {}
        for index, (offset, speed) in enumerate(zip(offsets, speeds)):
            if not offset:
                continue
            number = index // 2 + 1 + (0.5 if index % 2 else 0)
            if offset < tables_end:
                raise G64Error(f"{self.name}: damaged track table: track {number:g} points into the table itself")
            end = offset + 2
            if end <= len(image):
                end += struct.unpack_from("<H", image, offset)[0]
            if end > len(image):
                raise G64Error(f"{self.name}: the file is cut short: track {number:g} should end at byte {end}, "
                               f"but the file has {len(image)}")
            self.tracks[number] = Track(number, offset + 2, image[offset + 2:end], speed)
            areas[offset] = (end, number)
        last_end, last_number = 0, None
        for offset, (end, number) in sorted(areas.items()):
            if offset < last_end:
                raise G64Error(f"{self.name}: damaged track table: tracks {last_number:g} and {number:g} overlap")
            last_end, last_number = end, number

    # ------------------------------------------------------------------------------------------------ reading

    def _find(self, track, sector):
        if track not in self.tracks:
            return [], ["the track is not in the image"]
        return self.tracks[track].find(sector)

    def read_sector(self, track, sector):
        """The 256 bytes of a sector. Raises SectorError when it is missing, has a bad checksum or unreadable bytes, has
        another track's number, or exists more than once with different contents."""
        copies, problems = self._find(track, sector)
        if problems:
            raise SectorError(track, sector, problems)
        return copies[0].data

    def read_damaged(self, track, sector):
        """(data, problems): the contents even when they cannot be trusted, with the reasons. No problems means a clean
        read. Unreadable bytes are returned as 0. Of several copies, the first with sound contents is returned. Raises
        SectorError when there is nothing at all to return."""
        copies, problems = self._find(track, sector)
        copies = [copy for copy in copies if copy.data is not None]
        if not copies:
            raise SectorError(track, sector, problems)
        best = next((copy for copy in copies if not copy.data_problems), copies[0])
        return best.data, problems

    def summary(self):
        """Everything unusual about the disk, as a Summary of text lines: for the whole disk and for each track."""
        problems = []
        if self.version:
            problems.append(f"G64 version {self.version} (0 is usual)")
        absent = [track for track in range(1, 36) if track not in self.tracks]
        if absent:
            problems.append(f"missing tracks: {number_list(absent)}")
        shared = {}
        for track in self.tracks.values():
            shared.setdefault(track.offset, []).append(track.number)
        for numbers in shared.values():
            if len(numbers) > 1:
                problems.append(f"tracks {number_list(numbers)} share one copy of the data")
        ids = [copy.disk_id for number in (18, *self.tracks) if number in self.tracks
               for copy in self.tracks[number].copies if copy.disk_id and not copy.header_problems]
        disk_id = ids[0] if ids else None
        return Summary(problems, [self._report(track, disk_id) for track in self.tracks.values()])

    def _report(self, track, disk_id):
        number, problems = track.number, []
        half = number != int(number)
        if half:
            problems.append("half track")
        elif number > 35:
            problems.append("past track 35")
        if track.speed > 3:
            problems.append("speed changes within the track")
        elif track.speed != usual_speed(int(number)):
            problems.append(f"speed {track.speed} ({usual_speed(int(number))} is usual)")
        if len(track.data) > self.longest:
            problems.append(f"longer than the {self.longest} bytes that the file header allows")
        if not track.data:
            problems.append("empty")
        elif not track.blocks:
            problems.append("nothing but one endless sync mark" if set(track.data) == {0xFF} else "no sync marks")

        numbers = sorted({copy.number for copy in track.copies})
        usual = range(0 if half else usual_sectors(number))
        # A track past 35 without any sectors was never formatted; that is not worth 17 complaints.
        if numbers or number <= 35:
            missing = [sector for sector in usual if sector not in numbers]
            if missing:
                problems.append(f"missing sectors: {number_list(missing)}")
        extra = [sector for sector in numbers if sector not in usual]
        if extra and not half:
            problems.append(f"sector numbers that are not usual here: {number_list(extra)}")

        sound = 0
        for sector in numbers:
            copies = [copy for copy in track.copies if copy.number == sector]
            sound += not track.find(sector)[1]
            if len(copies) > 1:
                same = len({copy.data for copy in copies}) == 1
                problems.append(f"sector {sector} exists {len(copies)} times with "
                                f"{'the same' if same else 'different'} contents")
        faults = {}                     # the same fault in many sectors makes one line
        for copy in track.copies:
            for fault in copy.header_problems + copy.data_problems:
                faults.setdefault(fault, set()).add(copy.number)
            if copy.disk_id and not copy.header_problems and copy.disk_id != disk_id:
                faults.setdefault(f"disk ID {copy.disk_id.hex()} instead of {disk_id.hex()}", set()).add(copy.number)
        for fault, sectors in faults.items():
            problems.append(f"sector{'s' if len(sectors) > 1 else ''} {number_list(sorted(sectors))}: {fault}")

        if track.lost_headers:
            problems.append(f"{count_of(track.lost_headers, 'header')} with an unreadable sector number")
        used = {copy.position for copy in track.copies}
        stray = [block for block in track.blocks if block.marker != HEADER and block.position not in used]
        stray_data = sum(block.marker == DATA for block in stray)
        if stray_data:
            problems.append(f"{count_of(stray_data, 'data block')} without a readable header before it")
        if len(stray) > stray_data:
            problems.append(f"{count_of(len(stray) - stray_data, 'block')} of an unknown kind")
        longest = max((block.sync for block in track.blocks), default=0)
        if longest > 2 * USUAL_SYNC_BITS:
            problems.append(f"a sync mark of {longest} bits ({USUAL_SYNC_BITS} is usual)")
        return TrackReport(number, len(track.data), track.speed, len(track.blocks), sound, problems)

    # ------------------------------------------------------------------------------------------------ files

    def chain(self, track, sector):
        """Follow the links in the first two bytes of each sector. Yields (track, sector, data); raises G64Error on a
        circle or on a sector that cannot be read."""
        seen, previous = set(), "the start"
        while True:
            if (track, sector) in seen:
                raise G64Error(f"goes round in a circle: {previous} points back to {track}/{sector}")
            seen.add((track, sector))
            try:
                data = self.read_sector(track, sector)
            except SectorError as error:
                raise G64Error(f"{previous} points to {track}/{sector}, which cannot be read: "
                               f"{'; '.join(error.problems)}") from error
            yield track, sector, data
            if not data[0]:
                return
            previous, track, sector = f"{track}/{sector}", data[0], data[1]

    def directory(self):
        """The directory of an ordinary disk. Whatever stops it from being read completely is in `problems`."""
        title, disk_id, free, entries, problems = b"", b"", None, [], []
        try:
            first = self.read_sector(18, 0)
            title, disk_id = first[0x90:0xA0], first[0xA2:0xA7]
            free = sum(first[4 * track] for track in range(1, 36) if track != 18)
        except SectorError as error:
            problems.append(f"no disk name: {error}")
        try:
            for track, sector, data in self.chain(18, 1):       # where a 1541 starts, whatever 18/0 says
                if not looks_like_directory(data):
                    problems.append(f"{track}/{sector} does not look like a directory, so what it says about files was "
                                    "not used; this disk may load its files in a way of its own")
                    break
                for at in range(0, SECTOR_SIZE, 32):
                    kind, track, sector = data[at + 2:at + 5]
                    if kind:
                        raw_name = data[at + 5:at + 21].rstrip(b"\xa0")
                        entries.append(Entry(len(entries) + 1, petscii(raw_name), raw_name, kind, track, sector,
                                             data[at + 30] | data[at + 31] << 8))
        except G64Error as error:
            problems.append(f"the directory is not complete: {error}")
        return Directory(petscii(title.rstrip(b"\xa0")), petscii(disk_id.replace(b"\xa0", b" ")), free, entries, problems)

    def read_file(self, track, sector):
        """The contents of the ordinary file that starts at this sector. A program begins with its two-byte load
        address."""
        parts = []
        try:
            for _, _, data in self.chain(track, sector):
                # In the last sector the second byte is the position of the last byte in use.
                parts.append(data[2:] if data[0] else data[2:data[1] + 1])
        except G64Error as error:
            raise G64Error(f"the file at {track}/{sector} is not complete: {error}") from error
        return b"".join(parts)

    # ------------------------------------------------------------------------------------------------ writing

    def write_sector(self, track, sector, data, force=False):
        """Replace the contents of a sector, in memory. Only its 256 bytes and their checksum change.

        A sector that cannot be read cleanly is refused, unless `force` is given; its header is never repaired. When a
        sector exists more than once, every copy gets the new contents. A write that would disturb anything else on the
        track is always refused."""
        data = bytes(data)
        if len(data) != SECTOR_SIZE:
            raise G64Error(f"a sector holds {SECTOR_SIZE} bytes, not {len(data)}")
        copies, problems = self._find(track, sector)
        if problems and not force:
            raise SectorError(track, sector, ["not written", *problems])
        copies = [copy for copy in copies if copy.position is not None]
        if not copies:
            raise SectorError(track, sector, ["not written", *problems])
        if len(copies) > 1 and copies[0].header_problems:
            raise SectorError(track, sector, ["not written", "several damaged headers have this number", *problems])
        old = self.tracks[track]
        sharing = [other.number for other in self.tracks.values() if other.offset == old.offset and other is not old]
        if sharing:
            raise SectorError(track, sector, [f"not written: track {number_list(sharing)} shares the same data"])

        new_bits = encode(bytes([DATA]) + data + bytes([checksum(data)]))
        bits, written = to_bits(old.data), {}
        for copy in copies:
            bits = overlay(bits, copy.position, new_bits)
            written[copy.position] = data
        new = Track(old.number, old.offset, from_bits(bits), old.speed)
        if not only_these_changed(old, new, written):
            raise SectorError(track, sector, ["not written: that would disturb other data on the track"])
        self.tracks[old.number] = new
        self.image = self.image[:old.offset] + new.data + self.image[old.offset + len(new.data):]
        self._written.setdefault(old.number, {}).update(written)

    def save(self, path, overwrite=False, inputs=()):
        """Write the image to a new file, read that back and check it. An existing file is refused, unless `overwrite` is
        given. The file that the image was opened from is always refused, and so are other `inputs` (see save_new)."""
        own = [self._source] if self._source else []
        save_new(path, self.image, overwrite, [*own, *inputs], self._check_saved)

    def _check_saved(self, path):
        data, _ = read_input(path, MAX_FILE_SIZE)
        if data != self.image or not self._only_writes_changed(Disk(self._original), Disk(data)):
            raise G64Error("the saved file is not right when read back, so it was removed")

    def _only_writes_changed(self, original, saved):
        """Compare two images: the sectors written must hold the new contents, and all else must be as it was."""
        if len(original.image) != len(saved.image):
            return False
        position = 0
        for number in sorted(self._written, key=lambda number: original.tracks[number].offset):
            before, after = original.tracks[number], saved.tracks[number]
            if not only_these_changed(before, after, self._written[number]):
                return False
            if original.image[position:before.offset] != saved.image[position:before.offset]:
                return False
            position = before.offset + len(before.data)
        return original.image[position:] == saved.image[position:]


def overlay(bits, position, new_bits):
    """Put new_bits over a circle of bits, starting at a position."""
    if len(new_bits) > len(bits):
        return bits
    past = max(0, position + len(new_bits) - len(bits))
    inside = len(new_bits) - past
    return new_bits[inside:] + bits[past:position] + new_bits[:inside] + bits[position + inside:]


def only_these_changed(before, after, written):
    """Whether two versions of a track differ only in the data blocks at the positions in `written`, and these hold the
    contents given there and are sound."""
    old_bits, new_bits = to_bits(before.data), to_bits(after.data)
    blank = "0" * BLOCK_BITS
    for position in written:
        old_bits, new_bits = overlay(old_bits, position, blank), overlay(new_bits, position, blank)
    if old_bits != new_bits:
        return False

    size = len(new_bits)

    def elsewhere(track):
        blocks = [(block.position, block.marker) for block in track.blocks
                  if all((block.position - position) % size >= BLOCK_BITS for position in written)]
        return sorted(blocks), sorted((copy for copy in track.copies if copy.position not in written), key=repr)

    if elsewhere(before) != elsewhere(after):
        return False
    found = {copy.position: copy for copy in after.copies if copy.position in written}
    return all(position in found and found[position].data == data and not found[position].data_problems
               for position, data in written.items())


# ---------------------------------------------------------------------------------------------------- host files

def read_input(path, limit):
    """(contents, identity) of an ordinary file. The identity recognises the file again under another name."""
    if not stat.S_ISREG(os.stat(path).st_mode):
        raise G64Error(f"{path}: not an ordinary file")
    with open(path, "rb") as file:
        status = os.fstat(file.fileno())
        data = file.read(limit + 1)
    if len(data) > limit:
        raise G64Error(f"{path}: the file is too large: more than {limit} bytes")
    return data, (status.st_dev, status.st_ino)


def save_new(path, data, overwrite=False, inputs=(), check=None):
    """Write a new file. `inputs` are (path, identity) pairs of files that must never be overwritten, also not through a
    link. check(path) may raise G64Error, and then no file is left behind."""
    path = os.fspath(path)
    if os.path.lexists(path):
        for input_path, identity in inputs:
            same = os.path.exists(path) and file_identity(path) in (identity, file_identity(input_path))
            if same or os.path.realpath(path) == input_path:
                raise G64Error(f"{path}: this is the input file, which is never overwritten")
        if not overwrite:
            raise G64Error(f"{path}: already exists")
        if os.path.islink(path) or not os.path.isfile(path):
            raise G64Error(f"{path}: not an ordinary file, so it is not overwritten")
    # An existing file is replaced only when the new one is complete and checked.
    target = f"{path}.{os.getpid()}.part" if overwrite else path
    try:
        file = open(target, "xb")
    except FileExistsError:
        raise G64Error(f"{target}: already exists") from None
    try:
        with file:
            file.write(data)
        if check:
            check(target)
        if overwrite:
            os.replace(target, path)
    except BaseException:
        os.unlink(target)
        raise


def file_identity(path):
    try:
        status = os.stat(path)
    except OSError:
        return None
    return status.st_dev, status.st_ino


# ---------------------------------------------------------------------------------------------------- text

def petscii(data, unknown=None):
    """PETSCII as plain ASCII text, with unshifted letters in lower case. Other characters become \\xNN, or `unknown`."""
    result = []
    for value in data:
        if 0x41 <= value <= 0x5A:
            result.append(chr(value + 0x20))
        elif 0xC1 <= value <= 0xDA:
            result.append(chr(value - 0x80))
        elif 0x20 <= value <= 0x40 or value in (0x5B, 0x5D):
            result.append(chr(value))
        else:
            result.append(unknown or f"\\x{value:02x}")
    return "".join(result)


def number_list(numbers):
    """[1, 2, 3, 5] -> "1-3, 5"."""
    runs = []
    for number in numbers:
        if runs and number == runs[-1][1] + 1 and number == int(number):
            runs[-1][1] = number
        else:
            runs.append([number, number])
    return ", ".join(f"{first:g}" if first == last else f"{first:g}-{last:g}" for first, last in runs)


def hex_dump(data, first=0, digits=2):
    """Rows of 16 bytes. `first` is the address of the first byte."""
    return "\n".join(f"{first + at:0{digits}x}: {data[at:at + 16].hex(' '):47}  {petscii(data[at:at + 16], '.')}"
                     for at in range(0, len(data), 16))


def type_name(kind):
    """As a 1541 lists it: "*prg" for a file that was never closed, "prg<" for one that is locked."""
    name = ("del", "seq", "prg", "usr", "rel")[kind & 7] if kind & 7 < 5 else f"${kind:02x}"
    return ("" if kind & 0x80 else "*") + name + ("<" if kind & 0x40 else "")


def looks_like_directory(data):
    """Whether a sector could be one of a directory: each of its 8 entries has a type that a 1541 writes, or none."""
    return all(data[at] & 0x18 == 0 and data[at] & 7 < 5 for at in range(2, SECTOR_SIZE, 32))


# ---------------------------------------------------------------------------------------------------- command line

def command_summary(arguments):
    disk = Disk.open(arguments.image)
    summary = disk.summary()
    print("track length speed syncs good  unusual")
    for report in summary.tracks:
        speed = report.speed if report.speed < 4 else "map"
        print(f"{report.track:5g} {report.length:6} {speed:>5} {report.syncs:5} {report.sectors:4}  "
              f"{'; '.join(report.problems)}".rstrip())
    for problem in summary.problems:
        print(f"whole disk: {problem}")
    unusual = sum(bool(report.problems) for report in summary.tracks)
    print(f"{count_of(sum(report.sectors for report in summary.tracks), 'good sector')}; "
          f"{count_of(unusual, 'track')} with something unusual")


def command_dir(arguments):
    directory = Disk.open(arguments.image).directory()
    print(f'  0 "{directory.title}" {directory.disk_id}')
    for entry in directory.entries:
        print(f'{entry.number:3} {entry.blocks:5} {"block " if entry.blocks == 1 else "blocks"}  '
              f'{type_name(entry.type):5} "{entry.name}" starts at {entry.track}/{entry.sector}')
    if directory.free is not None:
        print(f"{count_of(directory.free, 'block')} free")
    if directory.problems:
        raise G64Error("; ".join(directory.problems))


def command_sector(arguments):
    disk = Disk.open(arguments.image)
    if arguments.damaged:
        data, problems = disk.read_damaged(arguments.track, arguments.sector)
        for problem in problems:
            print(f"warning: {problem}", file=sys.stderr)
    else:
        data = disk.read_sector(arguments.track, arguments.sector)
    if arguments.out:
        save_new(arguments.out, data, arguments.overwrite, [disk._source])
    else:
        print(hex_dump(data))


def command_extract(arguments):
    disk = Disk.open(arguments.image)
    directory = disk.directory()
    found = [entry for entry in directory.entries
             if (str(entry.number) if arguments.entry else entry.name) == arguments.name]
    if not found:
        raise G64Error("; ".join([f"no such file: {arguments.name}", *directory.problems]))
    if len(found) > 1:
        raise G64Error(f"{len(found)} files have this name; give the number from the directory, with --entry")
    for problem in directory.problems:
        print(f"warning: {problem}", file=sys.stderr)
    data = disk.read_file(found[0].track, found[0].sector)
    save_new(arguments.out, data, arguments.overwrite, [disk._source])
    print(f"{arguments.out}: {count_of(len(data), 'byte')}")


def command_replace(arguments):
    disk = Disk.open(arguments.image)
    data, identity = read_input(arguments.data, SECTOR_SIZE)
    disk.write_sector(arguments.track, arguments.sector, data, arguments.force)
    disk.save(arguments.out, arguments.overwrite, [(os.path.realpath(arguments.data), identity)])
    print(f"{arguments.out}: track {arguments.track:g} sector {arguments.sector} replaced and checked")


def track_number(text):
    if not re.fullmatch(r"[0-9]{1,3}(\.[05])?", text):
        raise argparse.ArgumentTypeError(f"not a track number: {text}")
    number = float(text)
    return int(number) if number == int(number) else number


def make_parser():
    parser = argparse.ArgumentParser(prog="python3 -m c64re.g64", description="Read, check and change G64 disk images.")
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def command(name, function, text):
        result = commands.add_parser(name, help=text, description=text)
        result.set_defaults(function=function)
        result.add_argument("image", help="the G64 file; it is never changed")
        return result

    def place(result):
        result.add_argument("track", type=track_number, help="1 and up; 17.5 is the half track after 17")
        result.add_argument("sector", type=int, help="0 and up")

    command("summary", command_summary, "Show every track and everything unusual about it.")
    command("dir", command_dir, "List the directory. Exit status 1 if it cannot be read completely.")
    sector = command("sector", command_sector, "Show one sector.")
    place(sector)
    sector.add_argument("--damaged", action="store_true", help="show it even if it cannot be read cleanly")
    sector.add_argument("--out", help="save the 256 bytes to this new file instead")
    sector.add_argument("--overwrite", action="store_true", help="replace OUT if it exists")
    extract = command("extract", command_extract, "Extract a file.")
    extract.add_argument("name", help="the name as the directory shows it, or its number with --entry")
    extract.add_argument("out", help="the new file")
    extract.add_argument("--entry", action="store_true", help="NAME is the number that the directory shows")
    extract.add_argument("--overwrite", action="store_true", help="replace OUT if it exists")
    replace = command("replace", command_replace, "Copy the image with one sector replaced.")
    place(replace)
    replace.add_argument("data", help="a file with the 256 new bytes")
    replace.add_argument("out", help="the new image")
    replace.add_argument("--force", action="store_true", help="replace a sector that cannot be read cleanly")
    replace.add_argument("--overwrite", action="store_true", help="replace OUT if it exists")
    return parser


def run_command(parser, argv=None):
    """Run the function that the parser chose; all tools here use this. Returns the exit status."""
    arguments = parser.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")
    try:
        arguments.function(arguments)
        sys.stdout.flush()
    except BrokenPipeError:                 # the reader, such as "head", has seen enough
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 1
    except (G64Error, OSError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:               # Ctrl-C: one line, not a traceback; what the tool started is ended already
        print("interrupted", file=sys.stderr)
        return 130
    return 0


def main(argv=None):
    return run_command(make_parser(), argv)


if __name__ == "__main__":
    sys.exit(main())
