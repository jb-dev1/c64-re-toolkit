"""Tests for c64re.disksearch, on made-up disks only."""
import contextlib
import io
import os
import random
import unittest

from c64re import disksearch, testdisk
from c64re.disksearch import ENCODINGS, Search, SearchError, looks_like_text, read_known, runs, sector_map
from c64re.g64 import Disk
from c64re.opcodes import OPCODES
from c64re.testdisk import DiskMaker
from tests.test_g64 import TemporaryFolder

KNOWN = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "examples", "sectors.txt")
HELLO = {"ascii": b"Hello", "petscii": b"\xc8\x45\x4c\x4c\x4f", "screen": b"\x48\x05\x0c\x0c\x0f",
         "reversed": b"\xc8\x85\x8c\x8c\x8f"}


def put(maker, track, sector, offset, data):
    """Put bytes on a made-up disk. What goes past the end of the sector goes into the next one."""
    contents = bytearray(maker.sector(track, sector).data)
    contents[offset:offset + len(data)] = data[:256 - offset]
    maker.put(track, sector, contents)
    if offset + len(data) > 256:
        following = (track, sector + 1) if sector + 1 < len(maker.tracks[track].sectors) else (track + 1, 0)
        put(maker, *following, 0, data[256 - offset:])


def search(maker):
    return Search(Disk(maker.image()))


def starts(hits):
    return [tuple(hit.places[0]) for hit in hits]


class FindingText(unittest.TestCase):
    def test_every_encoding(self):
        for encoding, data in HELLO.items():
            maker = DiskMaker(fill=0xFF)
            put(maker, 3, 4, 0x20, data)
            for wanted in ("hello", "HELLO", "Hello"):
                hits = search(maker).find_text(wanted)
                self.assertEqual([(starts(hits), hit.encodings, hit.text) for hit in hits],
                                 [([(3, 4, 0x20)], [encoding], "Hello")], encoding)
            others = tuple(set(ENCODINGS) - {encoding})
            self.assertEqual(search(maker).find_text("hello", others), [])

    def test_the_encoding_tables(self):
        # From the tables of the C64's manual: PETSCII and screen codes of the set with lower-case letters.
        for encoding, letters in (("petscii", {0x41: "a", 0x5A: "z", 0xC1: "A", 0xDA: "Z", 0x30: "0", 0x20: " "}),
                                  ("screen", {0x00: "@", 0x01: "a", 0x1A: "z", 0x41: "A", 0x5A: "Z", 0x39: "9", 0x3F: "?"}),
                                  ("reversed", {0x81: "a", 0xC1: "A", 0xB0: "0", 0xA0: " "})):
            for code, letter in letters.items():
                self.assertEqual(ENCODINGS[encoding][code], letter)
        self.assertEqual(ENCODINGS["ascii"], {code: chr(code) for code in range(0x20, 0x7F)})

    def test_one_place_in_several_encodings_is_one_hit(self):
        maker = DiskMaker()
        put(maker, 3, 4, 0, b"CAVE 12")                 # capital letters in ASCII are small ones in PETSCII
        hits = search(maker).find_text("cave 12")
        self.assertEqual([(hit.encodings, hit.text) for hit in hits], [(["ascii", "petscii", "screen"], "CAVE 12")])

    def test_overlapping_places(self):
        maker = DiskMaker()
        put(maker, 3, 4, 0, b"anana")
        self.assertEqual(starts(search(maker).find_text("ana", ("ascii",))), [(3, 4, 0), (3, 4, 2)])

    def test_signs_are_not_patterns(self):
        maker = DiskMaker()
        put(maker, 3, 4, 0, b"[a-z]* abc")
        self.assertEqual(starts(search(maker).find_text("[a-z]*")), [(3, 4, 0)])

    def test_what_cannot_be_found(self):
        self.assertEqual(search(DiskMaker()).find_text("cave"), [])
        for wanted in ("", "caf\xe9"):
            with self.assertRaises(SearchError):
                search(DiskMaker()).find_text(wanted)
        with self.assertRaises(SearchError):
            search(DiskMaker()).find_text("a", ("ebcdic",))


class AcrossSectors(unittest.TestCase):
    def test_plain_order(self):
        for track, sector, following in ((3, 4, (3, 5)), (3, 20, (4, 0)), (17, 20, (18, 0)), (24, 18, (25, 0))):
            maker = DiskMaker(directory=False)
            put(maker, track, sector, 253, b"HELLO")
            hits = search(maker).find_text("hello", ("ascii",))
            self.assertEqual([tuple(place) for place in hits[0].places],
                             [(track, sector, 253), (track, sector, 254), (track, sector, 255), (*following, 0), (*following, 1)])
            self.assertEqual([hit.text for hit in search(maker).texts(5, ("ascii",))], ["HELLO"])

    def test_along_a_file(self):
        maker = DiskMaker()
        data = bytearray(700)
        data[0:2] = b"\x00\x10"
        data[251:256] = b"HELLO"                        # 254 bytes fit into the first sector
        data[507:510] = b"\x8d\x20\xd0"                 # and as many into the second
        places = maker.add_file("game", bytes(data))
        self.assertNotEqual(places[1], (places[0][0], places[0][1] + 1))
        found = search(maker)
        hit, = found.find_text("hello", ("ascii",))
        self.assertEqual([tuple(place) for place in hit.places], [(*places[0], 253), (*places[0], 254), (*places[0], 255),
                                                                  (*places[1], 2), (*places[1], 3)])
        self.assertEqual((hit.file, hit.address), ("game", 0x1000 + 249))
        hit, = found.uses(0xD020)
        self.assertEqual((tuple(hit.places[0]), tuple(hit.places[2])), ((*places[1], 255), (*places[2], 3)))
        self.assertEqual((hit.file, hit.address, hit.text, hit.use), ("game", 0x1000 + 505, "sta $d020", "write"))
        self.assertEqual([hit.text for hit in found.texts(5, ("ascii",))], ["HELLO", "MADE-UP DISK"])

    def test_the_rest_of_the_last_sector_is_not_the_file(self):
        maker = DiskMaker()
        place, = maker.add_file("game", b"\x00\x10HEL")
        contents = bytearray(maker.sector(*place).data)
        contents[7:9] = b"LO"
        maker.put(*place, contents)
        hit, = search(maker).find_text("hello", ("ascii",))        # found in the sector, but not as part of the file
        self.assertIsNone(hit.address)

    def test_only_programs_have_an_address(self):
        maker = DiskMaker()
        maker.add_file("notes", b"\x00\x10HELLO", "seq")
        hit, = search(maker).find_text("hello", ("ascii",))
        self.assertEqual((hit.file, hit.address), ("notes", None))
        maker = DiskMaker()
        maker.add_file("game", b"\x00\x10HELLO")
        self.assertEqual(search(maker).find_text("hello", ("ascii",))[0].address, 0x1000)
        maker = DiskMaker()
        maker.add_file("game", b"ABHELLO")                          # the text begins with the two bytes of the address
        self.assertEqual([hit.address for hit in search(maker).find_text("abhello", ("ascii",))], [None])
        maker = DiskMaker()
        maker.add_file("game", b"\xfe\xff..HELLO")                  # would be past $ffff
        self.assertIsNone(search(maker).find_text("hello", ("ascii",))[0].address)

    def test_not_across_a_gap(self):
        for fault in (lambda maker: maker.remove(3, 5), lambda maker: maker.bad_checksum(3, 5)):
            maker = DiskMaker()
            put(maker, 3, 4, 254, b"HE")
            put(maker, 3, 5, 0, b"L")
            put(maker, 3, 6, 0, b"LO")
            fault(maker)
            self.assertEqual(search(maker).find_text("helo"), [])
            self.assertEqual(search(maker).find_text("he", ("ascii",))[0].text, "HE")


class ListingTexts(unittest.TestCase):
    def found(self, data, *arguments, **options):
        maker = DiskMaker(directory=False)
        put(maker, 3, 4, 10, data)
        return [(hit.encodings, hit.text) for hit in search(maker).texts(*arguments, **options)]

    def test_shortest_text(self):
        self.assertEqual(self.found(b"cavern\xffcave\xff", 6), [(["ascii"], "cavern")])
        self.assertEqual(self.found(b"cavern\xffcave\xff", 4), [(["ascii"], "cavern"), (["ascii"], "cave")])
        with self.assertRaises(SearchError):
            self.found(b"", 0)

    def test_every_encoding(self):
        self.assertEqual(self.found(b"\xcfPEN DOOR", encodings=("petscii",)), [(["petscii"], "Open door")])
        self.assertEqual(self.found(b"\xcfPEN DOOR"), [(["petscii"], "Open door"), (["ascii", "screen"], "PEN DOOR")])
        self.assertEqual(self.found(b"\x4f\x10\x05\x0e\x20\x04\x0f\x0f\x12"), [(["screen"], "Open door")])
        self.assertEqual(self.found(b"OPEN DOOR"), [(["ascii", "petscii", "screen"], "OPEN DOOR")])
        self.assertEqual(self.found(b"\x8f\x90\x85\x8e\xa0\x84\x8f\x8f\x92", encodings=("reversed",)),
                         [(["reversed"], "open door")])

    def test_returns_are_part_of_a_text(self):
        self.assertEqual(self.found(b"go\reast", encodings=("ascii",)), [(["ascii"], "go\\reast")])

    def test_what_does_not_look_like_text(self):
        self.assertEqual(self.found(b"12345678 xyz"), [])
        self.assertEqual(self.found(b"12345678 xyz", encodings=("ascii",), everything=True), [(["ascii"], "12345678 xyz")])
        self.assertTrue(looks_like_text("a cave"))
        self.assertFalse(looks_like_text("\\r\\r\\r a b"))       # the r of a return is not a letter
        self.assertFalse(looks_like_text("rhythm"))

    def test_a_longer_reading_hides_only_its_own_encodings(self):
        # A return is the letter m in screen codes, and an $10 the letter p.
        self.assertEqual(self.found(b"\x10OPEN\r"), [(["screen"], "pOPENm")])
        self.assertEqual(self.found(b"\x10OPEN IT\r"), [(["screen"], "pOPEN ITm"), (["ascii", "petscii"], "OPEN IT\\r")])


class FindingInstructions(unittest.TestCase):
    def test_every_opcode(self):
        maker, expected = DiskMaker(directory=False, fill=0xFF), []
        for code in range(256):
            put(maker, 1 + code // 60, 0, code % 60 * 4, bytes([code, 0x34, 0x12]))
            if code in OPCODES and OPCODES[code].length == 3:
                expected.append((1 + code // 60, 0, code % 60 * 4))
        self.assertEqual(len(expected), 48)
        self.assertEqual(starts(search(maker).uses(0x1234)), expected)

    def test_every_opcode_for_page_zero(self):
        maker, expected = DiskMaker(directory=False, fill=0xFF), []
        for code in range(256):
            put(maker, 1 + code // 60, 0, code % 60 * 4, bytes([code, 0x34]))
            if code in OPCODES and OPCODES[code].mode in ("zp", "zpx", "zpy", "izx", "izy"):
                expected.append((1 + code // 60, 0, code % 60 * 4))
        self.assertEqual(len(expected), 151 - 48 - 29 - 11 - 8)     # not those with no operand, a value or a branch
        self.assertEqual(starts(search(maker).uses(0x34)), expected)

    def test_kinds_of_use(self):
        maker = DiskMaker(directory=False, fill=0xFF)
        put(maker, 3, 4, 4, bytes.fromhex("ad0020 8d0020 ee0020 4c0020 200020 6c0020 bd0020 b1fb"))
        hits = search(maker).uses(0x2000)
        self.assertEqual([hit.use for hit in hits], ["read", "write", "modify", "jump", "call", "pointer", "read"])
        self.assertEqual((hits[0].text, hits[0].before, hits[0].data, hits[0].after),
                         ("lda $2000", b"\xff" * 4, b"\xad\x00\x20", b"\x8d\x00\x20\xee"))
        self.assertEqual([hit.text for hit in search(maker).uses(0xFC)], ["lda ($fb),y"])

    def test_ranges_and_indexes(self):
        maker = DiskMaker(directory=False, fill=0xFF)
        put(maker, 3, 4, 0, bytes.fromhex("bd0020 ff ad8020"))
        found = search(maker)
        self.assertEqual(starts(found.uses(0x2080)), [(3, 4, 4)])
        self.assertEqual([(hit.text, hit.certain) for hit in found.uses(0x2080, indexed=True)],
                         [("lda $2000,x", False), ("lda $2080", True)])
        self.assertEqual(len(found.uses(0x2000, 0x20FF)), 2)
        self.assertEqual(found.uses(0x3000), [])

    def test_the_end_of_the_disk(self):
        maker = DiskMaker(directory=False)
        put(maker, 35, 16, 254, b"\xad\x00")
        self.assertEqual([hit for hit in search(maker).uses(0) if hit.places[0].offset == 254], [])


class DamagedDisks(unittest.TestCase):
    def test_every_fault_is_reported_and_not_searched(self):
        for fault, reason in ((lambda maker: maker.bad_checksum(3, 4), "bad checksum"),
                              (lambda maker: maker.bad_checksum(3, 4, header=True), "bad checksum in the header"),
                              (lambda maker: maker.unreadable(3, 4, 200), "unreadable byte"),
                              (lambda maker: maker.mislabel(3, 4, 9), "labelled as track 9"),
                              (lambda maker: maker.double(3, 4, bytes(256)), "different contents"),
                              (lambda maker: maker.remove(3, 4), "not on the disk")):
            maker = DiskMaker()
            put(maker, 3, 4, 0, b"HELLO \xad\x34\x12")
            fault(maker)
            found = search(maker)
            self.assertEqual((found.find_text("hello"), found.uses(0x1234)), ([], []), reason)
            self.assertEqual(list(found.skipped), [(3, 4)])
            self.assertIn(reason, found.skipped[3, 4][0])

    def test_missing_and_extra_tracks(self):
        maker = DiskMaker(tracks=34)
        maker.add_track(36)
        put(maker, 36, 2, 0, b"HELLO")
        maker.add_track(17.5)
        found = search(maker)
        self.assertEqual(list(found.skipped), [(35, sector) for sector in range(17)])
        self.assertEqual(starts(found.find_text("hello", ("ascii",))), [(36, 2, 0)])
        self.assertEqual(found.problems, ["half track 17.5 has sectors, which are not searched"])

    def test_a_damaged_file(self):
        maker = DiskMaker()
        places = maker.add_file("game", b"\x00\x10" + b"HELLO " * 150)
        maker.bad_checksum(*places[1])
        found = search(maker)
        self.assertEqual(list(found.files[0].sectors), places[:1])
        self.assertIn('the file "game" is not complete', found.problems[0])
        self.assertEqual({hit.places[0][:2] for hit in found.find_text("hello", ("ascii",))}, set(places) - {places[1]})

    def test_a_file_that_goes_round_in_a_circle(self):
        maker = DiskMaker()
        places = maker.add_file("game", bytes(600))
        maker.link(*places[2], *places[0])
        found = search(maker)
        self.assertEqual(list(found.files[0].sectors), places)
        self.assertIn("circle", found.problems[0])

    def test_a_directory_that_is_none(self):
        maker = DiskMaker()
        maker.add_file("game", b"HELLO")
        for contents in (random.Random(3).randbytes(256), b"\x00\xff\x0a\x11" * 64, b"\x00\xff\x07\x11" * 64):
            maker.put(18, 1, contents)
            found = search(maker)
            self.assertEqual((found.files, list(found.system)), ([], [(18, 0)]))
            self.assertIn("18/1 does not look like a directory", found.problems[0])

    def test_a_disk_without_a_directory(self):
        maker = DiskMaker(directory=False)
        maker.put(18, 0, bytes(range(256)))
        states = sector_map(search(maker))
        self.assertEqual((states[18, 0].kind, states[18, 1].kind), ("unexplained", "blank"))

    def test_the_second_sector_of_the_directory(self):
        maker = DiskMaker()
        for number in range(9):
            maker.add_file(f"file {number}", b"HELLO")
        found = search(maker)
        self.assertEqual((len(found.files), sorted(found.system)), (9, [(18, 0), (18, 1), (18, 2)]))
        maker.put(18, 2, b"\xff" * 256)
        found = search(maker)
        self.assertEqual((len(found.files), sorted(found.system)), (8, [(18, 0), (18, 1)]))
        self.assertIn("18/2 does not look like a directory", found.problems[0])


class Map(TemporaryFolder):
    def test_every_kind(self):
        maker = DiskMaker()
        place, = maker.add_file("game", b"HELLO")
        maker.put(1, 0, bytes(range(256)))
        maker.put(1, 1, bytes(range(256)))
        maker.put(1, 2, bytes(range(256)))
        maker.put(1, 3, b"\x4b" + b"\x01" * 255)                # as a 1541 leaves it
        maker.put(1, 4, b"\x00" * 255 + b"\x01")
        maker.bad_checksum(1, 5)
        maker.bad_checksum(1, 6)
        states = sector_map(search(maker), {(1, 0): ["picture"], (1, 6): ["music"], place: ["notes"]})
        self.assertEqual([states[1, sector].kind for sector in range(8)],
                         ["known", "unexplained", "unexplained", "blank", "unexplained", "damaged", "damaged", "blank"])
        self.assertEqual((states[1, 0].name, states[place].name), ("picture", "game AND notes"))
        self.assertTrue(states[1, 6].name.startswith("music: bad checksum"))
        self.assertEqual((states[18, 0].kind, states[18, 1].name), ("system", "directory"))
        self.assertEqual(len(states), 683)

    def test_neighbours_are_one_range(self):
        maker = DiskMaker()
        for sector in (19, 20):
            maker.put(1, sector, bytes(range(256)))
        maker.put(2, 0, bytes(range(256)))
        found = runs(sector_map(search(maker)))
        self.assertEqual([(first, last, count, state.kind) for first, last, count, state in found],
                         [((1, 0), (1, 18), 19, "blank"), ((1, 19), (2, 0), 3, "unexplained"),
                          ((2, 1), (17, 20), 335, "blank"), ((18, 0), (18, 0), 1, "system"),
                          ((18, 1), (18, 1), 1, "system"), ((18, 2), (35, 16), 324, "blank")])
        self.assertEqual(sum(run[2] for run in found), 683)

    def test_the_list_of_known_sectors(self):
        known = read_known(KNOWN)
        self.assertEqual(len(known), 21 + 1 + 14 + 4 + 1)
        self.assertEqual((known[1, 20], known[20, 5], known[20, 18], known[21, 3], known[22, 0]),
                         (["title picture"], ["music"], ["music"], ["music"], ["music"]))
        self.assertNotIn((21, 4), known)
        states = sector_map(search(DiskMaker()), known)
        self.assertEqual(sum(state.kind == "known" for state in states.values()), 41)
        known = read_known(self.write("list", b"1/0 one\n1/0-1/1 two\n"))
        self.assertEqual(sector_map(search(DiskMaker()), known)[1, 0].name, "one AND two")

    def test_errors_in_the_list(self):
        for line in (b"1/0", b"1-2 name", b"1/5-1/4 name", b"x/1 name", b"1/0, 1/1 name", b"1/0 - 2/0 x"):
            with self.assertRaisesRegex(SearchError, "line 2"):
                read_known(self.write("list", b"# made up\n" + line + b"\n"))
        with self.assertRaises(SearchError):
            read_known(self.write("list", b"\xff"))
        for place in ((1, 21), (36, 0), (0, 0)):
            with self.assertRaises(SearchError):
                sector_map(search(DiskMaker()), {place: ["name"]})


class CommandLine(TemporaryFolder):
    def run_tool(self, *arguments):
        out, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(errors):
            status = disksearch.main([str(argument) for argument in arguments])
        return status, out.getvalue(), errors.getvalue()

    def setUp(self):
        super().setUp()
        self.image = self.path("example.g64")
        testdisk.example_disk().save(self.image)

    def test_text(self):
        status, out, errors = self.run_tool("text", self.image, "notes")
        self.assertEqual(status, 0)
        self.assertIn('17/13+$0a "notes"  ascii/petscii/screen: NOTES', out)
        self.assertIn("2 places with this text", out)
        self.assertIn("not searched: track 5 sector 3: bad checksum", errors)
        self.assertIn("0 places", self.run_tool("text", self.image, "notes", "--encoding", "reversed")[1])

    def test_texts(self):
        status, out, _ = self.run_tool("texts", self.image, "--encoding", "ascii", "--min", "12")
        self.assertEqual(status, 0)
        self.assertIn('17/0+$04 into 17/19, 17/17, 17/15 "hello" $0801  ascii: A made-up program', out)
        self.assertIn("ascii: MADE-UP NOTES.\\r", out)

    def test_uses(self):
        status, out, _ = self.run_tool("uses", self.image, "2041")
        self.assertEqual(status, 0)
        self.assertIn('17/0+$2a "hello" $0827', out)
        self.assertIn("jsr $2041", out)
        self.assertIn("[204120]", out)

    def test_map(self):
        known = self.write("known", b"5/3 the bad one\n17/13 read these\n")
        status, out, _ = self.run_tool("map", self.image, "--known", known)
        self.assertEqual(status, 0)
        for text in ("1/0-5/2          87  blank", "damaged      the bad one: bad checksum", "notes AND read these",
                     "683 sectors:", "     5 in files of the directory", "     1 damaged or missing"):
            self.assertIn(text, out)
        out = self.run_tool("map", self.image, "--only", "system")[1]
        self.assertEqual(out.split("683 sectors")[0].count("\n"), 2)

    def test_errors(self):
        for arguments in (["text", self.path("none"), "a"], ["text", self.image, ""], ["texts", self.image, "--min", "0"],
                          ["map", self.image, "--known", self.path("none")]):
            status, _, errors = self.run_tool(*arguments)
            self.assertEqual((status, "error: " in errors), (1, True))


if __name__ == "__main__":
    unittest.main()
