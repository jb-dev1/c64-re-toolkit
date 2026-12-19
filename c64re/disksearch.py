r"""Search a whole disk for text, or for instructions that use an address, and show which sectors nothing explains yet.

    from c64re.disksearch import Search, read_known, sector_map
    from c64re.g64 import Disk
    search = Search(Disk.open("example.g64"))
    for hit in search.find_text("game over"):   # in ASCII, PETSCII and screen codes
        print(hit.places[0], hit.encodings, hit.text)
    for hit in search.uses(0xD020):
        print(hit.places[0], hit.text)
    search.skipped                              # the sectors that could not be searched, with the reasons

Run "python3 -m c64re.disksearch --help" for the command line.

The sectors are searched in two orders: plain, from track 1 sector 0 on, and along the chain of every file in the
directory. So text and instructions that run from one sector into the next are found in both cases.
"""
import argparse
import re
import sys
from collections import namedtuple

from c64re.disasm import instruction_text, Instruction
from c64re.g64 import (Disk, G64Error, SectorError, count_of, looks_like_directory, number_list, read_input, run_command,
                       usual_sectors)
from c64re.memory import address_range, range_text
from c64re.opcodes import OPCODES, operand_value, reach

KNOWN_LIMIT = 4 * 1024 * 1024
MINIMUM = 6                                     # letters in a text, unless told otherwise
DOS_MARK = 0x41                                 # in byte 2 of sector 18/0 of every disk that a 1541 formatted
SURROUNDINGS = 4                                # bytes shown before and after an instruction


class SearchError(G64Error):
    """The request makes no sense; the message says why."""


class Place(namedtuple("Place", "track sector offset")):
    """One byte on the disk."""
    __slots__ = ()

    def __str__(self):
        return f"{self.track}/{self.sector}+${self.offset:02x}"


# places: the Place of every byte. encodings: the names of those that fit. file: the directory's name for the file that
# this is in, or None. address: where the first byte is in memory, if the file is a program loaded at its own address.
Hit = namedtuple("Hit", "places text encodings file address")

# The same for an instruction. use and certain as in c64re.disasm.Reference. before, data, after: bytes.
CodeHit = namedtuple("CodeHit", "places text use certain file address before data after")


# ------------------------------------------------------------------------------------------------ kinds of text

def _table(*runs):
    table = {}
    for first, letters in runs:
        table.update(zip(range(first, first + len(letters)), letters))
    return table


_LOWER, _UPPER = "abcdefghijklmnopqrstuvwxyz", "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
_SIGNS = "".join(map(chr, range(0x20, 0x40)))   # space, digits and punctuation are the same in all of them

# What each byte means. Letters are shown as in the C64's character set with lower-case letters.
ENCODINGS = {
    "ascii": _table((0x20, _SIGNS), (0x40, "@"), (0x41, _UPPER), (0x5B, "[\\]^_`"), (0x61, _LOWER), (0x7B, "{|}~")),
    "petscii": _table((0x20, _SIGNS), (0x40, "@"), (0x41, _LOWER), (0x5B, "["), (0x5D, "]"), (0xC1, _UPPER)),
    "screen": _table((0x00, "@"), (0x01, _LOWER), (0x1B, "["), (0x1D, "]"), (0x20, _SIGNS), (0x41, _UPPER)),
}
ENCODINGS["reversed"] = {code | 0x80: letter for code, letter in ENCODINGS["screen"].items()}   # screen codes, inverted
USUAL = ("ascii", "petscii", "screen")          # for texts that are not known beforehand
_IN_TEXT = set(_LOWER + _UPPER + "0123456789 ,.!?'\"-:;()/&")


def _text_pattern(encoding, minimum):
    """Runs of letters, digits, spaces and the usual punctuation, which may contain returns."""
    codes = {code for code, letter in ENCODINGS[encoding].items() if letter in _IN_TEXT}
    if encoding in ("ascii", "petscii"):
        codes.add(0x0D)
    return re.compile(_any_of(sorted(codes)) + b"{%d,}" % minimum)


def _any_of(codes):
    """A pattern for one byte out of these."""
    return b"[" + b"".join(b"\\x%02x" % code for code in codes) + b"]"


def _decoded(data, encoding):
    return "".join("\\r" if code == 0x0D and encoding in ("ascii", "petscii") else ENCODINGS[encoding][code]
                   for code in data)


def looks_like_text(text, minimum=MINIMUM):
    """One letter is a vowel, and there are enough letters: 6 in 10 of the shortest text wanted."""
    letters = text.replace("\\r", " ")
    return sum(map(str.isalpha, letters)) >= 0.6 * minimum and re.search("[aeiou]", letters, re.IGNORECASE) is not None


# ------------------------------------------------------------------------------------------------ searching

class _Stream:
    """Bytes in the order in which they are searched, and where each one is on the disk."""

    def __init__(self, file=None, address=None):
        self.data, self.sources, self.starts = bytearray(), [], []
        self.file, self.address = file, address     # address: of the first byte

    def add(self, track, sector, offset, data):
        self.starts.append(len(self.data))
        self.sources.append((track, sector, offset))
        self.data += data

    def places(self, first, count):
        result = []
        low = _last_at_most(self.starts, first)
        for position in range(first, first + count):
            while low + 1 < len(self.starts) and self.starts[low + 1] <= position:
                low += 1
            track, sector, offset = self.sources[low]
            result.append(Place(track, sector, offset + position - self.starts[low]))
        return tuple(result)


def _last_at_most(numbers, value):
    low, high = 0, len(numbers)
    while high - low > 1:
        middle = (low + high) // 2
        low, high = (middle, high) if numbers[middle] <= value else (low, middle)
    return low


class Search:
    """A disk, ready to be searched.

    sectors: {(track, sector): its 256 bytes}, of the sound ones. skipped: {(track, sector): the reasons} of the others,
    which are not searched. files: a FileChain for each file. system: {(track, sector): what the disk itself keeps there}.
    problems: what else is not as it should be."""

    def __init__(self, disk):
        self.disk = disk
        self.sectors, self.skipped, self.problems = {}, {}, []
        self._read_sectors()
        self.files, self.system = [], {}
        self._read_files()
        self._streams = [*self._plain_streams(), *self._file_streams()]
        self._owners = {}
        for file in self.files:
            for place in file.sectors:
                self._owners.setdefault(place, file)

    def _read_sectors(self):
        for track in range(1, 36):
            if track not in self.disk.tracks:
                for sector in range(usual_sectors(track)):
                    self.skipped[track, sector] = ["the track is not in the image"]
        for number, track in sorted(self.disk.tracks.items()):
            found = {copy.number for copy in track.copies}
            if number != int(number):
                if found:
                    self.problems.append(f"half track {number:g} has sectors, which are not searched")
                continue
            if track.lost_headers:
                self.problems.append(f"track {number}: {count_of(track.lost_headers, 'header')} with an unreadable sector "
                                     f"number")
            for sector in sorted(found | set(range(usual_sectors(number) if number <= 35 else 0))):
                try:
                    self.sectors[number, sector] = self.disk.read_sector(number, sector)
                except SectorError as error:
                    self.skipped[number, sector] = error.problems
        self.sectors = dict(sorted(self.sectors.items()))

    def _read_files(self):
        """Find the files. A disk with a format of its own may have anything where an ordinary one has its directory, so
        the directory is used only as far as it looks like one."""
        directory, first = self.disk.directory(), self.sectors.get((18, 0))
        ordinary = first is not None and first[2] == DOS_MARK
        if ordinary:
            self.system[18, 0] = "disk name and free blocks"
        sectors, count, wrong = [], 0, None
        for track, sector, data in self._chain("the directory", 18, 1, False):      # directory() reports where it ends
            kinds = [data[at] for at in range(2, 256, 32)]
            if not looks_like_directory(data):
                wrong = f"{track}/{sector} does not look like a directory, so what it says about files was not used"
                break
            sectors.append((track, sector))
            count += sum(map(bool, kinds))
        self.problems += [wrong] if wrong else directory.problems
        if ordinary or count:
            self.system.update(dict.fromkeys(sectors, "directory"))
        for entry in directory.entries[:count]:
            parts = list(self._chain(f'the file "{entry.name}"', entry.track, entry.sector))
            self.files.append(FileChain(entry, {(track, sector): data for track, sector, data in parts}))

    def _chain(self, what, track, sector, report=True):
        """The sound part of a chain of sectors. What ends it too early goes to the problems."""
        try:
            yield from self.disk.chain(track, sector)
        except G64Error as error:
            if report:
                self.problems.append(f"{what} is not complete: {error}")

    def _plain_streams(self):
        """All sound sectors in plain order. What cannot be read is a gap that nothing runs across."""
        stream, previous = _Stream(), None
        for track, sector in sorted([*self.sectors, *self.skipped]):
            data = self.sectors.get((track, sector))
            if data is None or previous and not _neighbours(previous, (track, sector)):
                if stream.data:
                    yield stream
                stream = _Stream()
            if data is not None:
                stream.add(track, sector, 0, data)
            previous = track, sector
        if stream.data:
            yield stream

    def _file_streams(self):
        """The contents of each file, without the two bytes in each sector that point to the next one."""
        for file in self.files:
            stream = _Stream(file)
            for (track, sector), data in file.sectors.items():
                stream.add(track, sector, 2, data[2:] if data[0] else data[2:data[1] + 1])
            if len(stream.data) > 2 and file.entry.type & 7 == 2:      # a program
                stream.address = (stream.data[0] | stream.data[1] << 8) - 2
            if stream.data:
                yield stream

    def _found(self, matches):
        """The (stream, first, count, more) matches as (stream, first, places, more), without doubles, in the order of the
        disk. A match along a file is preferred to the same one in plain order, because it knows the file."""
        found = {}
        for stream, first, count, more in sorted(matches, key=lambda match: match[0].file is None):
            places = stream.places(first, count)
            found.setdefault((places, more), (stream, first, places, more))
        return sorted(found.values(), key=lambda entry: (entry[2][0], len(entry[2])))

    def _describe(self, stream, first, places):
        """(file name, memory address) of a match."""
        if stream.file:
            address = None
            if stream.address is not None and first >= 2 and stream.address + first <= 0xFFFF:
                address = stream.address + first
            return stream.file.entry.name, address
        owners = {self._owners.get((place.track, place.sector)) for place in places}
        owner = owners.pop() if len(owners) == 1 else None
        return owner and owner.entry.name, None

    def find_text(self, wanted, encodings=tuple(ENCODINGS)):
        """Every place where this text is, in any of the encodings. Capital and small letters count as the same."""
        if not wanted:
            raise SearchError("there is no text to look for")
        matches, possible = [], False
        for encoding in encodings:
            codes = [[code for code, meaning in _encoding(encoding).items() if meaning.lower() == letter.lower()]
                     for letter in wanted]
            if all(codes):                      # this encoding has all the letters
                possible = True
                pattern = re.compile(b"(?=" + b"".join(map(_any_of, codes)) + b")")
                matches += [(stream, match.start(), len(wanted), encoding) for stream in self._streams
                            for match in pattern.finditer(stream.data)]
        if not possible:
            raise SearchError(f"this text has a character that the encodings do not have: {wanted}")
        return self._text_hits(matches)

    def texts(self, minimum=MINIMUM, encodings=USUAL, everything=False):
        """Everything that looks like text: at least `minimum` letters, digits, spaces or punctuation in a row. Of these,
        only what looks_like_text() is returned, unless you ask for everything."""
        if minimum < 1:
            raise SearchError("the minimum must be at least 1")
        matches = []
        for encoding in encodings:
            _encoding(encoding)
            pattern = _text_pattern(encoding, minimum)
            for stream in self._streams:
                for match in pattern.finditer(stream.data):
                    if everything or looks_like_text(_decoded(match.group(), encoding), minimum):
                        matches.append((stream, match.start(), len(match.group()), encoding))
        return _without_parts(self._text_hits(matches))

    def _text_hits(self, matches):
        hits = {}
        for stream, first, places, encoding in self._found(matches):
            data = stream.data[first:first + len(places)]
            if places in hits:
                hits[places].encodings.append(encoding)
            else:
                hits[places] = Hit(places, _decoded(data, encoding), [encoding], *self._describe(stream, first, places))
        return list(hits.values())

    def uses(self, first, last=None, indexed=False):
        """Every place whose bytes are an instruction that names an address from `first` to `last`. Whether it really is
        one, or data that looks like it, cannot be told from the bytes. With `indexed` also those that can get there only
        with their index register."""
        last = first if last is None else last
        matches = []
        for stream in self._streams:
            data = stream.data
            for position, code in enumerate(data):
                opcode = OPCODES.get(code)
                if opcode is None or opcode.use in (None, "branch") or position + opcode.length > len(data):
                    continue
                operand = operand_value(opcode, 0, data[position:position + opcode.length])
                how = reach(opcode, operand, first, last)
                if how == "exact" or how and indexed:
                    matches.append((stream, position, opcode.length, how == "exact"))
        hits = []
        for stream, position, places, certain in self._found(matches):
            data = stream.data[position:position + len(places)]
            opcode = OPCODES[data[0]]
            text = instruction_text(Instruction(0, data, opcode, operand_value(opcode, 0, data), None))
            use = "pointer" if opcode.mode in ("ind", "izx", "izy") else opcode.use
            end = position + len(places)
            hits.append(CodeHit(places, text, use, certain, *self._describe(stream, position, places),
                                bytes(stream.data[max(0, position - SURROUNDINGS):position]), bytes(data),
                                bytes(stream.data[end:end + SURROUNDINGS])))
        return hits


class FileChain(namedtuple("FileChain", "entry sectors")):
    """A file of the directory: its entry, and {(track, sector): data} of its sound sectors in their order."""
    __slots__ = ()
    __hash__ = object.__hash__


def _encoding(name):
    if name not in ENCODINGS:
        raise SearchError(f"not an encoding: {name}")
    return ENCODINGS[name]


def _neighbours(first, second):
    """Whether a sector comes right after another in plain order."""
    if first[0] == second[0]:
        return second[1] == first[1] + 1
    return second == (first[0] + 1, 0) and first[1] >= usual_sectors(first[0]) - 1


def _without_parts(hits):
    """Leave out every text that is only a part of a longer one in the same encodings."""
    result, holders = [], {}
    for hit in sorted(hits, key=lambda hit: -len(hit.places)):
        around = set.intersection(*(holders.get(place, set()) for place in (hit.places[0], hit.places[-1])))
        if not any(set(hit.encodings) <= set(result[index].encodings) and set(hit.places) <= set(result[index].places)
                   for index in around):
            for place in hit.places:
                holders.setdefault(place, set()).add(len(result))
            result.append(hit)
    return sorted(result, key=lambda hit: (hit.places[0], len(hit.places)))


# ------------------------------------------------------------------------------------------------ the map

# kind is "file", "system", "known", "blank", "unexplained" or "damaged". name: which file, or what the user wrote.
SectorState = namedtuple("SectorState", "kind name")
KINDS = {"file": "in files of the directory", "system": "used by the disk itself", "known": "explained in your file",
         "blank": "blank", "unexplained": "explained by nothing", "damaged": "damaged or missing, not looked at"}


def is_blank(data):
    """All bytes are the same, or all after the first, which is how a 1541 formats a sector."""
    return len(set(data[1:])) == 1


def sector_map(search, known=None):
    """{(track, sector): SectorState} for the whole disk. known: {(track, sector): [names]}, see read_known."""
    names = {}
    for place, what in search.system.items():
        names.setdefault(place, []).append(("system", what))
    for file in search.files:
        for place in file.sectors:
            names.setdefault(place, []).append(("file", file.entry.name))
    for place, texts in (known or {}).items():
        if place not in search.sectors and place not in search.skipped:
            raise SearchError(f"there is no sector {place[0]}/{place[1]} on this disk")
        names.setdefault(place, []).extend(("known", text) for text in texts)
    result = {}
    for place in sorted([*search.sectors, *search.skipped]):
        claims = names.get(place, [])
        name = " AND ".join(dict.fromkeys(text for _, text in claims))
        if place in search.skipped:
            reasons = "; ".join(search.skipped[place])
            result[place] = SectorState("damaged", f"{name}: {reasons}" if name else reasons)
        elif claims:
            result[place] = SectorState(claims[0][0], name)
        else:
            result[place] = SectorState("blank" if is_blank(search.sectors[place]) else "unexplained", "")
    return result


def runs(states):
    """(first, last, number of sectors, SectorState) for each range of neighbours in the same state."""
    result = []
    for place, state in sorted(states.items()):
        if result and result[-1][3] == state and _neighbours(result[-1][1], place):
            result[-1][1] = place
            result[-1][2] += 1
        else:
            result.append([place, place, 1, state])
    return [tuple(run) for run in result]


def read_known(path):
    """Read the user's list of explained sectors: on each line one or more places, with commas and no spaces between them,
    and then what is there. A place is TRACK/SECTOR, or a range of neighbours TRACK/SECTOR-TRACK/SECTOR. See
    examples/sectors.txt. Returns {(track, sector): [names]}."""
    data, _ = read_input(path, KNOWN_LIMIT)
    try:
        lines = data.decode("utf-8").splitlines()
    except UnicodeDecodeError:
        raise SearchError(f"{path}: not a text file in UTF-8") from None
    known = {}
    for number, line in enumerate(lines, 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        where, _, name = line.strip().partition(" ")
        if not name.strip():
            raise SearchError(f"{path}, line {number}: what is there is missing after {where}")
        if name.startswith("-"):
            raise SearchError(f"{path}, line {number}: a range has no spaces: TRACK/SECTOR-TRACK/SECTOR")
        for part in where.split(","):
            match = re.fullmatch(r"([0-9]{1,3})/([0-9]{1,3})(?:-([0-9]{1,3})/([0-9]{1,3}))?", part)
            if not match:
                raise SearchError(f"{path}, line {number}: not TRACK/SECTOR or TRACK/SECTOR-TRACK/SECTOR: {part}")
            first = int(match[1]), int(match[2])
            last = (int(match[3]), int(match[4])) if match[3] else first
            if last < first:
                raise SearchError(f"{path}, line {number}: the end is before the start: {part}")
            for place in _between(first, last):
                known.setdefault(place, []).append(name.strip())
    return known


def _between(first, last):
    """All places from one to another in plain order, with the usual number of sectors on the tracks before the last."""
    for track in range(first[0], last[0] + 1):
        low = first[1] if track == first[0] else 0
        high = last[1] if track == last[0] else max(usual_sectors(track) - 1, low)
        for sector in range(low, high + 1):
            yield track, sector


# ------------------------------------------------------------------------------------------------ command line

def place_text(hit):
    """Where a hit is: its first byte, the other sectors it runs into, and what is known about the file."""
    first = hit.places[0]
    sectors = list(dict.fromkeys((place.track, place.sector) for place in hit.places))
    text = str(first)
    if len(sectors) > 1:
        text += " into " + ", ".join(f"{track}/{sector}" for track, sector in sectors[1:])
    if hit.file is not None:
        text += f' "{hit.file}"'
    if hit.address is not None:
        text += f" ${hit.address:04x}"
    return text


def print_skipped(search):
    """Say on the error output what was not searched, with neighbours in one line."""
    tracks = {}
    for (track, sector), reasons in sorted(search.skipped.items()):
        tracks.setdefault((track, "; ".join(reasons)), []).append(sector)
    for (track, reason), sectors in tracks.items():
        print(f"not searched: track {track} sector{'s' if len(sectors) > 1 else ''} {number_list(sectors)}: {reason}",
              file=sys.stderr)
    for problem in search.problems:
        print(f"warning: {problem}", file=sys.stderr)


def open_search(arguments):
    search = Search(Disk.open(arguments.image))
    print_skipped(search)
    return search


def print_texts(hits):
    for hit in hits:
        print(f"{place_text(hit)}  {'/'.join(hit.encodings)}: {hit.text}")


def command_text(arguments):
    search = open_search(arguments)
    hits = search.find_text(arguments.text, arguments.encoding or tuple(ENCODINGS))
    print_texts(hits)
    print(f"{count_of(len(hits), 'place')} with this text")


def command_texts(arguments):
    search = open_search(arguments)
    hits = search.texts(arguments.min, arguments.encoding or USUAL, arguments.all)
    print_texts(hits)
    print(count_of(len(hits), "text"))


def command_uses(arguments):
    search = open_search(arguments)
    first, last = arguments.range
    hits = search.uses(first, last, arguments.indexed)
    for hit in hits:
        print(f"{place_text(hit):32} {hit.text:14} {hit.use:8}{'' if hit.certain else ' if its index reaches that far '}"
              f" {hit.before.hex()} [{hit.data.hex()}] {hit.after.hex()}")
    print(f"{count_of(len(hits), 'place')} that {'looks' if len(hits) == 1 else 'look'} like an instruction using "
          f"{range_text(first, last)}")


def command_map(arguments):
    search = Search(Disk.open(arguments.image))
    for problem in search.problems:
        print(f"warning: {problem}", file=sys.stderr)
    states = sector_map(search, read_known(arguments.known) if arguments.known else None)
    for first, last, count, state in runs(states):
        if arguments.only and state.kind not in arguments.only:
            continue
        place = f"{first[0]}/{first[1]}" + (f"-{last[0]}/{last[1]}" if count > 1 else "")
        print(f"{place:14} {count:4}  {state.kind:12} {state.name}".rstrip())
    print(f"{count_of(len(states), 'sector')}:")
    for kind, text in KINDS.items():
        print(f"{sum(state.kind == kind for state in states.values()):6} {text}")


def make_parser():
    parser = argparse.ArgumentParser(prog="python3 -m c64re.disksearch",
                                     description="Search a G64 disk image, and show which sectors nothing explains.")
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def command(name, function, text):
        result = commands.add_parser(name, help=text, description=text)
        result.set_defaults(function=function)
        result.add_argument("image", help="the G64 file; it is never changed")
        return result

    def encodings(result, usual):
        result.add_argument("--encoding", action="append", choices=list(ENCODINGS),
                            help=f"only this one; can be given more than once (default: {', '.join(usual)})")

    text = command("text", command_text, "Find a text. Capital and small letters count as the same.")
    text.add_argument("text")
    encodings(text, ENCODINGS)
    texts = command("texts", command_texts, "List everything that looks like text.")
    texts.add_argument("--min", type=int, default=MINIMUM, help="the shortest one to list (default: %(default)s)")
    texts.add_argument("--all", action="store_true", help="also those with few letters or without a vowel")
    encodings(texts, USUAL)
    uses = command("uses", command_uses, "Find bytes that look like an instruction using an address.")
    uses.add_argument("range", type=address_range, metavar="FIRST-LAST", help="the address, or a range; hexadecimal")
    uses.add_argument("--indexed", action="store_true", help="also instructions that can get there only with an index")
    maps = command("map", command_map, "Show what each part of the disk belongs to.")
    maps.add_argument("--known", metavar="FILE", help="your own list of explained sectors")
    maps.add_argument("--only", action="append", choices=list(KINDS), help="show only these; can be given more than once")
    return parser


def main(argv=None):
    return run_command(make_parser(), argv)


if __name__ == "__main__":
    sys.exit(main())
