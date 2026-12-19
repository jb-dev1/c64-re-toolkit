"""Tests for c64re.g64, on made-up disks only."""
import argparse
import contextlib
import io
import os
import random
import struct
import tempfile
import unittest
from unittest import mock

from c64re import g64, testdisk
from c64re.g64 import Disk, G64Error, SectorError
from c64re.testdisk import DiskMaker

SMALLEST = 354          # bytes that one sector needs on a track


def random_data(source):
    return source.randbytes(256)


def filled_disk(seed=1, **options):
    """A disk with random contents in every sector, and these contents."""
    source, maker = random.Random(seed), DiskMaker(directory=False, **options)
    contents = {}
    for track, plan in maker.tracks.items():
        for sector in plan.sectors:
            contents[track, sector.number] = sector.data = random_data(source)
    return maker, contents


def one_sector_track(length=None, rotation=0, data=bytes(256)):
    """A disk with only track 1, which has only sector 0."""
    maker = DiskMaker(tracks=1, directory=False)
    maker.tracks[1].sectors = maker.tracks[1].sectors[:1]
    maker.put(1, 0, data)
    maker.set_length(1, length)
    maker.rotate(1, rotation)
    return maker


def report(maker, track):
    """The summary's lines about one track."""
    return next(entry for entry in Disk(maker.image()).summary().tracks if entry.track == track).problems


class TemporaryFolder(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name

    def path(self, name):
        return os.path.join(self.folder, name)

    def write(self, name, data):
        with open(self.path(name), "wb") as file:
            file.write(data)
        return self.path(name)

    def read(self, name):
        with open(self.path(name), "rb") as file:
            return file.read()


class Reading(unittest.TestCase):
    def assert_problem(self, maker, track, sector, text):
        with self.assertRaises(SectorError) as caught:
            Disk(maker.image()).read_sector(track, sector)
        self.assertIn(text, str(caught.exception))
        self.assertIn(f"track {track:g} sector {sector}", str(caught.exception))

    def test_known_encoding(self):
        # Published values: a header block begins with $52 on the disk, a data block with $55.
        self.assertEqual(g64.encode(b"\x08")[:8], f"{0x52:08b}")
        self.assertEqual(g64.encode(b"\x07")[:8], f"{0x55:08b}")
        self.assertEqual(len(g64.DECODE), 256)

    def test_every_sector(self):
        maker, contents = filled_disk()
        disk = Disk(maker.image())
        self.assertEqual(len(contents), 683)
        for (track, sector), data in contents.items():
            self.assertEqual(disk.read_sector(track, sector), data)
            self.assertEqual(disk.read_damaged(track, sector), (data, []))

    def test_sound_disk_has_nothing_unusual(self):
        summary = Disk(DiskMaker().image()).summary()
        self.assertEqual(summary.problems, [])
        self.assertEqual([entry.problems for entry in summary.tracks], [[]] * 35)
        self.assertEqual(sum(entry.sectors for entry in summary.tracks), 683)

    def test_missing_sector(self):
        maker = DiskMaker()
        maker.remove(3, 4)
        self.assert_problem(maker, 3, 4, "not on the disk")
        self.assertEqual(report(maker, 3), ["missing sectors: 4"])
        with self.assertRaises(SectorError):
            Disk(maker.image()).read_damaged(3, 4)

    def test_places_that_do_not_exist(self):
        maker = DiskMaker()
        for track, sector in ((0, 0), (36, 0), (17.5, 0), (-1, 0), (1, 21), (1, -1), (1000, 1000)):
            self.assert_problem(maker, track, sector, "not ")

    def test_bad_checksum(self):
        maker, contents = filled_disk()
        maker.bad_checksum(2, 7)
        self.assert_problem(maker, 2, 7, "bad checksum")
        data, problems = Disk(maker.image()).read_damaged(2, 7)
        self.assertEqual(data, contents[2, 7])
        self.assertIn("bad checksum", problems[0])
        self.assertIn("sector 7: bad checksum", report(maker, 2)[0])

    def test_bad_checksum_in_header(self):
        maker, contents = filled_disk()
        maker.bad_checksum(2, 7, header=True)
        self.assert_problem(maker, 2, 7, "bad checksum in the header")
        self.assertEqual(Disk(maker.image()).read_damaged(2, 7), (contents[2, 7], ["bad checksum in the header"]))
        self.assertEqual(report(maker, 2), ["sector 7: bad checksum in the header"])

    def test_unreadable_bytes(self):
        maker, contents = filled_disk()
        maker.unreadable(2, 7, 16, 200)
        self.assert_problem(maker, 2, 7, "2 unreadable bytes, the first at $10")
        expected = bytearray(contents[2, 7])
        expected[16] = expected[200] = 0
        self.assertEqual(Disk(maker.image()).read_damaged(2, 7)[0], expected)
        self.assertEqual(report(maker, 2), ["sector 7: 2 unreadable bytes, the first at $10"])

    def test_unreadable_zero_byte(self):
        # The checksum is right when the unreadable byte is taken as 0, and still the sector is not sound.
        maker = DiskMaker()
        maker.unreadable(2, 7, 16)
        self.assert_problem(maker, 2, 7, "1 unreadable byte, ")

    def test_unreadable_checksum(self):
        maker = DiskMaker()
        maker.unreadable(2, 7, 256)
        self.assert_problem(maker, 2, 7, "the checksum is unreadable")

    def test_unreadable_header(self):
        maker = DiskMaker()
        maker.sector(2, 7).unreadable_header = {4}
        self.assert_problem(maker, 2, 7, "unreadable bytes in the header")
        maker.sector(2, 7).unreadable_header = {2}
        self.assert_problem(maker, 2, 7, "not on the disk")
        self.assertIn("1 header with an unreadable sector number", report(maker, 2))
        self.assertIn("1 data block without a readable header before it", report(maker, 2))

    def test_header_without_data_and_data_without_header(self):
        maker = DiskMaker()
        maker.sector(2, 7).body = False
        maker.sector(3, 7).header = False
        self.assert_problem(maker, 2, 7, "no data block")
        self.assert_problem(maker, 3, 7, "not on the disk")
        self.assertIn("data block without a readable header", " ".join(report(maker, 3)))
        with self.assertRaises(SectorError):
            Disk(maker.image()).read_damaged(2, 7)

    def test_unknown_block(self):
        maker, contents = filled_disk()
        maker.sector(2, 7).marker = 0x0B
        self.assert_problem(maker, 2, 7, "starts with $0b instead of $07")
        self.assertEqual(Disk(maker.image()).read_damaged(2, 7)[0], contents[2, 7])

    def test_double_sector(self):
        maker, contents = filled_disk()
        other = bytes(255) + b"\1"
        maker.double(2, 7)
        maker.double(3, 7, other)
        self.assertEqual(Disk(maker.image()).read_sector(2, 7), contents[2, 7])
        self.assertEqual(report(maker, 2), ["sector 7 exists 2 times with the same contents"])
        self.assert_problem(maker, 3, 7, "exists 2 times with different contents")
        self.assertEqual(report(maker, 3), ["sector 7 exists 2 times with different contents"])
        self.assertEqual(Disk(maker.image()).read_damaged(3, 7)[0], contents[3, 7])
        maker.bad_checksum(3, 7)
        self.assertEqual(Disk(maker.image()).read_damaged(3, 7)[0], other)

    def test_sector_labelled_with_another_track(self):
        maker, contents = filled_disk()
        maker.mislabel(2, 7, 9)
        self.assert_problem(maker, 2, 7, "labelled as track 9")
        self.assertEqual(Disk(maker.image()).read_damaged(2, 7), (contents[2, 7], ["labelled as track 9"]))
        self.assertEqual(report(maker, 2), ["sector 7: labelled as track 9"])

    def test_wrong_label_does_not_hide_the_proper_sector(self):
        maker, contents = filled_disk()
        maker.double(2, 7, bytes(256))
        maker.tracks[2].sectors[-1].label = 9
        self.assertEqual(Disk(maker.image()).read_sector(2, 7), contents[2, 7])
        self.assertEqual(len(report(maker, 2)), 2)

    def test_half_tracks_and_tracks_past_35(self):
        maker = DiskMaker(tracks=36)
        maker.add_track(17.5, fill=3)
        maker.add_track(40, fill=4)
        maker.add_track(41, label=40)
        disk = Disk(maker.image())
        self.assertEqual(disk.read_sector(17.5, 2), bytes([3]) * 256)
        self.assertEqual(disk.read_sector(40, 16), bytes([4]) * 256)
        self.assertEqual(report(maker, 17.5), ["half track"])
        self.assertEqual(report(maker, 36), ["past track 35"])
        self.assertEqual(report(maker, 41), ["past track 35", "sectors 0-16: labelled as track 40"])

    def test_other_unusual_things(self):
        maker = DiskMaker()
        maker.tracks[2].speed = 1
        maker.tracks[3].speed = 5000
        maker.sector(4, 1).number = 30
        del maker.tracks[5]
        maker.raw(6, b"")
        maker.raw(7, b"\x55" * 7692)
        self.assertEqual(report(maker, 2), ["speed 1 (3 is usual)"])
        self.assertEqual(report(maker, 3), ["speed changes within the track"])
        self.assertEqual(report(maker, 4), ["missing sectors: 1", "sector numbers that are not usual here: 30"])
        self.assertEqual(Disk(maker.image()).summary().problems, ["missing tracks: 5"])
        self.assertIn("empty", report(maker, 6))
        self.assertIn("no sync marks", report(maker, 7))

    def test_other_disk_id(self):
        maker, other = DiskMaker(disk_id="aa"), DiskMaker(disk_id="bb")
        maker.raw(9, other.track_data(9))
        self.assertEqual(report(maker, 9), ["sectors 0-20: disk ID 6262 instead of 6161"])

    def test_track_of_nothing_but_sync(self):
        maker = DiskMaker()
        maker.all_sync(4)
        self.assertEqual(report(maker, 4)[0], "nothing but one endless sync mark")
        self.assert_problem(maker, 4, 0, "not on the disk")
        maker.raw(4, b"\xff" * 7000 + b"\xfe")      # one block, which is its own successor
        self.assertIn("1 block of an unknown kind", report(maker, 4))

    def test_one_header_alone_on_a_track(self):
        maker = one_sector_track(60)
        maker.sector(1, 0).body = False
        self.assert_problem(maker, 1, 0, "no data block")

    def test_long_gaps(self):
        for length in (7692, 8000):
            for middle in (9, 100, 300, 500):
                maker, contents = filled_disk(tracks=1)
                del maker.tracks[1].sectors[19:]
                maker.set_length(1, length)
                maker.long_gap(1, middle)
                for rotation in range(0, length * 8, 1237):
                    maker.rotate(1, rotation)
                    disk = Disk(maker.image())
                    for sector in range(19):
                        self.assertEqual(disk.read_sector(1, sector), contents[1, sector])


class LengthsAndPositions(unittest.TestCase):
    def check(self, maker, sector, data, new):
        """Read a sector, change it, and compare with a disk made with the new contents from the start."""
        disk = Disk(maker.image())
        self.assertEqual(disk.read_sector(1, sector), data)
        disk.write_sector(1, sector, new)
        self.assertEqual(disk.read_sector(1, sector), new)
        maker.put(1, sector, new)
        self.assertEqual(disk.image, maker.image())

    def test_sector_at_every_bit_position(self):
        source = random.Random(2)
        for rotation in range(SMALLEST * 8 + 8):
            data = random_data(source)
            self.check(one_sector_track(SMALLEST + 1, rotation, data), 0, data, random_data(source))

    def test_every_length_of_a_short_track(self):
        source = random.Random(3)
        for length in range(SMALLEST, SMALLEST + 400):
            data = random_data(source)
            self.check(one_sector_track(length, source.randrange(length * 8), data), 0, data, random_data(source))

    def test_every_length_of_a_full_track(self):
        source = random.Random(4)
        maker, contents = filled_disk(tracks=1)
        for length in range(21 * SMALLEST, 7929):
            maker.set_length(1, length)
            maker.rotate(1, source.randrange(length * 8))
            sector, new = source.randrange(21), random_data(source)
            self.check(maker, sector, contents[1, sector], new)
            contents[1, sector] = new

    def test_tiny_tracks(self):
        for length in range(1, 60):
            for data in (bytes(length), b"\xff" * length, b"\xff\xff\x52" * length, b"\xff\xff\x55" * length):
                maker = DiskMaker(tracks=1, directory=False)
                maker.raw(1, data[:length])
                exercise(self, maker.image())


class Writing(unittest.TestCase):
    def test_own_data_changes_nothing(self):
        maker, contents = filled_disk()
        source = random.Random(5)
        for plan in maker.tracks.values():
            for sector in plan.sectors:
                sector.tail = source.randbytes(2)       # the filler must survive
        image = maker.image()
        disk = Disk(image)
        for (track, sector), data in contents.items():
            disk.write_sector(track, sector, data)
            self.assertEqual(disk.image, image)

    def test_only_the_sector_changes(self):
        maker, contents = filled_disk(tracks=36)
        maker.add_track(17.5)
        source = random.Random(6)
        disk = Disk(maker.image())
        for track, sector in [*source.sample(sorted(contents), 60), (17.5, 3), (36, 16)]:
            new = random_data(source)
            disk.write_sector(track, sector, new)
            maker.put(track, sector, new)
            self.assertEqual(disk.image, maker.image())

    def test_wrong_size(self):
        disk = Disk(DiskMaker().image())
        for size in (0, 255, 257):
            with self.assertRaisesRegex(G64Error, "holds 256 bytes"):
                disk.write_sector(1, 0, bytes(size))

    def test_damaged_sectors_are_refused_unless_forced(self):
        new = bytes(range(256))
        for fault in ("checksum", "unreadable", "marker", "different", "label", "header"):
            with self.subTest(fault):
                maker, _ = filled_disk()
                if fault == "checksum":
                    maker.bad_checksum(2, 7)
                elif fault == "unreadable":
                    maker.unreadable(2, 7, *range(100, 120))
                elif fault == "marker":
                    maker.sector(2, 7).marker = 0x0B
                elif fault == "different":
                    maker.double(2, 7, bytes(256))
                elif fault == "label":
                    maker.mislabel(2, 7, 9)
                else:
                    maker.bad_checksum(2, 7, header=True)
                disk = Disk(maker.image())
                with self.assertRaisesRegex(SectorError, "not written"):
                    disk.write_sector(2, 7, new)
                self.assertEqual(disk.image, maker.image())
                disk.write_sector(2, 7, new, force=True)
                if fault in ("label", "header"):        # the header is not repaired
                    self.assertEqual(disk.read_damaged(2, 7)[0], new)
                    self.assertTrue(disk.read_damaged(2, 7)[1])
                else:
                    self.assertEqual(disk.read_sector(2, 7), new)

    def test_both_copies_of_a_double_sector_change(self):
        maker, _ = filled_disk()
        maker.double(2, 7)
        disk = Disk(maker.image())
        disk.write_sector(2, 7, bytes(range(256)))
        self.assertEqual(disk.read_sector(2, 7), bytes(range(256)))

    def test_force_cannot_write_what_is_not_there(self):
        maker = DiskMaker()
        maker.remove(2, 7)
        maker.sector(2, 8).body = False
        disk = Disk(maker.image())
        for track, sector in ((2, 7), (2, 8), (50, 0)):
            with self.assertRaises(SectorError):
                disk.write_sector(track, sector, bytes(256), force=True)

    def test_force_does_not_overwrite_a_neighbour(self):
        # The data block of sector 0 is cut short: the next sector begins inside it.
        maker = DiskMaker(tracks=1, directory=False)
        bits = g64.to_bits(maker.track_data(1))
        start = 40 + 80 + 72 + 40                   # sync, header, gap, sync
        second = bits.index("1" * 40, start)
        bits = bits[:start + 1000] + bits[second:]
        maker.raw(1, g64.from_bits(bits[:len(bits) // 8 * 8]))
        disk = Disk(maker.image())
        self.assertTrue(disk.read_damaged(1, 0)[1])
        with self.assertRaisesRegex(SectorError, "disturb"):
            disk.write_sector(1, 0, bytes(256), force=True)
        self.assertEqual(disk.image, maker.image())

    def test_tracks_that_share_their_data(self):
        image = bytearray(DiskMaker().image())
        image[12 + 4:12 + 8] = image[12:12 + 4]     # track 1.5 is track 1
        disk = Disk(image)
        self.assertIn("share one copy", disk.summary().problems[0])
        with self.assertRaisesRegex(SectorError, "shares the same data"):
            disk.write_sector(1, 0, bytes(256), force=True)


class Saving(TemporaryFolder):
    def setUp(self):
        super().setUp()
        self.maker, self.contents = filled_disk()
        self.original = self.maker.image()
        self.input = self.write("in.g64", self.original)
        self.disk = Disk.open(self.input)
        self.disk.write_sector(1, 2, bytes(range(256)))
        self.maker.put(1, 2, bytes(range(256)))

    def tearDown(self):
        self.assertEqual(self.read("in.g64"), self.original)
        self.assertEqual([name for name in os.listdir(self.folder) if name.endswith(".part")], [])

    def test_new_file(self):
        self.assertEqual(self.read("in.g64"), self.original)
        self.disk.save(self.path("out.g64"))
        self.assertEqual(self.read("out.g64"), self.maker.image())

    def test_existing_file(self):
        self.write("out.g64", b"precious")
        with self.assertRaisesRegex(G64Error, "already exists"):
            self.disk.save(self.path("out.g64"))
        self.assertEqual(self.read("out.g64"), b"precious")
        self.disk.save(self.path("out.g64"), overwrite=True)
        self.assertEqual(self.read("out.g64"), self.maker.image())

    def test_input_is_never_overwritten(self):
        os.symlink(self.input, self.path("link.g64"))
        os.symlink("link.g64", self.path("link2.g64"))
        os.link(self.input, self.path("hard.g64"))
        os.symlink(self.folder, self.path("folder"))
        names = ("in.g64", "link.g64", "link2.g64", "hard.g64", "folder/in.g64", "folder/./in.g64", "./in.g64")
        for name in names:
            for overwrite in (False, True):
                with self.subTest(name, overwrite=overwrite), self.assertRaises(G64Error):
                    self.disk.save(self.path(name), overwrite)

    def test_input_opened_through_a_link(self):
        os.symlink(self.input, self.path("link.g64"))
        disk = Disk.open(self.path("link.g64"))
        with self.assertRaisesRegex(G64Error, "never overwritten"):
            disk.save(self.input, overwrite=True)

    def test_relative_path(self):
        before = os.getcwd()
        self.addCleanup(os.chdir, before)
        os.chdir(self.folder)
        disk = Disk.open("in.g64")
        os.mkdir("sub")
        os.chdir("sub")
        with self.assertRaisesRegex(G64Error, "never overwritten"):
            disk.save("../in.g64", overwrite=True)

    def test_links_and_folders_are_not_overwritten(self):
        self.write("other", b"precious")
        os.symlink("other", self.path("link"))
        os.symlink("nowhere", self.path("dangling"))
        os.mkdir(self.path("sub"))
        for name in ("link", "dangling", "sub"):
            for overwrite in (False, True):
                with self.assertRaises(G64Error):
                    self.disk.save(self.path(name), overwrite)
        self.assertEqual(self.read("other"), b"precious")
        self.assertFalse(os.path.exists(self.path("nowhere")))

    def test_a_bad_save_is_noticed_and_removed(self):
        read_input = g64.read_input

        def damaged(path, limit):
            data, identity = read_input(path, limit)
            return data[:5000] + bytes([data[5000] ^ 1]) + data[5001:], identity

        self.write("old.g64", b"precious")
        with mock.patch.object(g64, "read_input", damaged):
            with self.assertRaisesRegex(G64Error, "not right"):
                self.disk.save(self.path("out.g64"))
            with self.assertRaisesRegex(G64Error, "not right"):
                self.disk.save(self.path("old.g64"), overwrite=True)
        self.assertFalse(os.path.exists(self.path("out.g64")))
        self.assertEqual(self.read("old.g64"), b"precious")

    def test_the_check_sees_any_other_change(self):
        # Damage the image in memory, as a fault in the writer would.
        for at in (9, 500, 5000, 100000, len(self.original) - 1):
            disk = Disk.open(self.input)
            disk.write_sector(1, 2, bytes(range(256)))
            disk.image = disk.image[:at] + bytes([disk.image[at] ^ 1]) + disk.image[at + 1:]
            with self.subTest(at), self.assertRaises(G64Error):
                disk.save(self.path("out.g64"))
            self.assertFalse(os.path.exists(self.path("out.g64")))

    def test_many_writes_then_save(self):
        source = random.Random(7)
        for track, sector in source.sample(sorted(self.contents), 50):
            for _ in range(2):
                new = random_data(source)
                self.disk.write_sector(track, sector, new)
            self.maker.put(track, sector, new)
        self.disk.save(self.path("out.g64"))
        self.assertEqual(self.read("out.g64"), self.maker.image())


class Files(unittest.TestCase):
    def setUp(self):
        self.maker = DiskMaker(title="title", disk_id="ab")
        self.data = random.Random(8).randbytes(3000)

    def open(self):
        return Disk(self.maker.image())

    def test_directory_and_files(self):
        sizes = (0, 1, 253, 254, 255, 508, 509, 3000, 20000, 7)
        data = {f"File {size}": random.Random(size).randbytes(size) for size in sizes}
        for name, contents in data.items():
            self.maker.add_file(name, contents, "seq" if name == "File 7" else "prg")
        disk = self.open()
        directory = disk.directory()
        self.assertEqual((directory.title, directory.disk_id, directory.problems), ("title", "ab 2a", []))
        self.assertEqual([entry.name for entry in directory.entries], list(data))
        self.assertEqual([g64.type_name(entry.type) for entry in directory.entries], ["prg"] * 9 + ["seq"])
        for entry in directory.entries:
            self.assertEqual(disk.read_file(entry.track, entry.sector), data[entry.name])
            self.assertEqual(entry.blocks, max(1, -(-len(data[entry.name]) // 254)))
        self.assertEqual(directory.free, 664 - sum(entry.blocks for entry in directory.entries))

    def test_file_that_points_back_at_itself(self):
        places = self.maker.add_file("loop", self.data)
        self.maker.link(*places[-1], *places[2])
        with self.assertRaisesRegex(G64Error, "circle"):
            self.open().read_file(*places[0])
        self.maker.link(*places[0], *places[0])
        with self.assertRaisesRegex(G64Error, "circle"):
            self.open().read_file(*places[0])

    def test_file_that_points_nowhere_or_at_damage(self):
        places = self.maker.add_file("broken", self.data)
        self.maker.bad_checksum(*places[3])
        with self.assertRaisesRegex(G64Error, "bad checksum"):
            self.open().read_file(*places[0])
        for track, sector in ((1, 21), (77, 0), (255, 255)):
            self.maker.link(*places[2], track, sector)
            with self.assertRaisesRegex(G64Error, f"points to {track}/{sector}, which cannot be read"):
                self.open().read_file(*places[0])
        with self.assertRaises(G64Error):
            self.open().read_file(0, 0)

    def test_broken_directories(self):
        for index in range(10):
            self.maker.add_file(f"file {index}", b"x")
        for target, text in (((18, 1), "circle"), ((18, 2), "circle"), ((18, 19), "not on the disk"),
                             ((99, 1), "not in the image")):
            self.maker.link(18, 2, *target)
            directory = self.open().directory()
            self.assertEqual(len(directory.entries), 10)
            self.assertIn(text, directory.problems[0])

    def test_no_directory(self):
        directory = Disk(DiskMaker(tracks=17).image()).directory()
        self.assertEqual((directory.entries, len(directory.problems)), ([], 2))

    def test_names(self):
        self.assertEqual(g64.petscii(b"AB \xc1\xda1[]\x00\xff\x5f"), "ab AZ1[]\\x00\\xff\\x5f")
        self.assertEqual([g64.type_name(kind) for kind in (0x82, 0x02, 0xC1, 0x80, 0x84, 0x87)],
                         ["prg", "*prg", "seq<", "del", "rel", "$87"])
        self.assertEqual(g64.number_list([1, 2, 3, 5, 7, 8, 17.5]), "1-3, 5, 7-8, 17.5")


def exercise(test, image):
    """Do everything with an image. Only G64Error may come out, and a write must never disturb its surroundings."""
    try:
        disk = Disk(image)
    except G64Error as error:
        test.assertTrue(str(error))
        return False
    disk.summary()
    directory = disk.directory()
    for entry in directory.entries[:10]:
        with contextlib.suppress(G64Error):
            disk.read_file(entry.track, entry.sector)
    for number, track in list(disk.tracks.items()):
        for sector in sorted({copy.number for copy in track.copies})[:3]:
            with contextlib.suppress(G64Error):
                disk.read_damaged(number, sector)
            before = disk.image
            try:
                data = disk.read_sector(number, sector)
            except SectorError:
                with contextlib.suppress(G64Error):
                    disk.write_sector(number, sector, bytes(range(256)), force=True)
                    test.assertEqual(disk.read_damaged(number, sector)[0], bytes(range(256)))
            else:
                with contextlib.suppress(SectorError):      # tracks that share their data
                    disk.write_sector(number, sector, data)
                test.assertEqual(disk.image, before)
    return True


class DamagedImages(TemporaryFolder):
    def test_not_a_g64(self):
        for data in (b"", b"GCR", b"GCR-1541", b"GCR-1571" + bytes(1000), bytes(174848), b"hello" * 100):
            with self.assertRaises(G64Error) as caught:
                Disk.open(self.write("file", data))
            self.assertRegex(str(caught.exception), "not a G64 file|cut short|1571")

    def test_not_a_file(self):
        with self.assertRaisesRegex(G64Error, "not an ordinary file"):
            Disk.open(self.folder)
        with self.assertRaises(FileNotFoundError):
            Disk.open(self.path("nothing"))
        if hasattr(os, "mkfifo"):
            os.mkfifo(self.path("pipe"))
            with self.assertRaisesRegex(G64Error, "not an ordinary file"):
                Disk.open(self.path("pipe"))

    def test_too_large(self):
        with open(self.path("huge"), "wb") as file:
            file.truncate(g64.MAX_FILE_SIZE + 1)
        with self.assertRaisesRegex(G64Error, "too large"):
            Disk.open(self.path("huge"))

    def test_cut_short_anywhere(self):
        maker = DiskMaker(tracks=2, directory=False)
        image = maker.image()
        last_track_ends = len(image) - 7928 + 7692      # what follows is unused space
        for length in [*range(700), *range(700, last_track_ends, 97), last_track_ends - 1]:
            with self.assertRaisesRegex(G64Error, "cut short|not a G64"):
                Disk(image[:length])
        self.assertEqual(Disk(image[:last_track_ends]).read_sector(2, 20), bytes(256))

    def test_damaged_table(self):
        image = DiskMaker(tracks=2, directory=False).image()
        for offset, text in ((5, "into the table"), (800, "overlap"), (len(image) - 1, "cut short"),
                             (0xFFFFFFFF, "cut short")):
            damaged = bytearray(image)
            damaged[20:24] = struct.pack("<I", offset)
            damaged[800:802] = struct.pack("<H", 100)
            with self.assertRaisesRegex(G64Error, text):
                Disk(damaged)

    def test_random_damage(self):
        source = random.Random(9)
        maker = DiskMaker(tracks=0, directory=False)
        for track in (1, 18, 35):
            maker.add_track(track)
        image, opened = maker.image(), 0
        for _ in range(250):
            damaged = bytearray(image)
            for _ in range(source.choice((1, 10, 1000))):
                damaged[source.randrange(source.choice((700, len(image))))] = source.randrange(256)
            damaged[:8] = image[:8]
            opened += exercise(self, damaged)
        self.assertGreater(opened, 50)

    def test_random_tracks(self):
        source = random.Random(10)
        pieces = ("1" * 10, "1" * 40, g64.encode(b"\x08"), g64.encode(b"\x07"), g64.encode(b"\x01"), "0", "1", "01010")
        for _ in range(150):
            bits = "".join(source.choices(pieces, k=source.randrange(1, 3000)))
            maker = DiskMaker(tracks=0, directory=False)
            maker.raw(18, g64.from_bits(bits[:len(bits) // 8 * 8] or "0" * 8))
            self.assertTrue(exercise(self, maker.image()))


class RandomDisks(unittest.TestCase):
    def test_random_disks(self):
        """A few hundred disks with random contents, lengths, positions and faults."""
        for seed in range(300):
            with self.subTest(seed=seed):
                self.check(random.Random(seed))

    def check(self, source):
        maker, bad = DiskMaker(tracks=0, directory=False), set()
        for track in source.sample([1, 17, 17.5, 18, 24, 25, 30, 31, 35, 36, 42], 2):
            plan = maker.add_track(track)
            for sector in plan.sectors:
                sector.data, sector.tail = random_data(source), source.randbytes(2)
            source.shuffle(plan.sectors)
            numbers = [sector.number for sector in plan.sectors]
            for fault in source.sample(("checksum", "header", "unreadable", "label", "missing", "double", "same"), 2):
                sector = numbers.pop()
                if fault == "checksum":
                    maker.bad_checksum(track, sector)
                elif fault == "header":
                    maker.bad_checksum(track, sector, header=True)
                elif fault == "unreadable":
                    maker.unreadable(track, sector, source.randrange(257))
                elif fault == "label":
                    maker.mislabel(track, sector, 50)
                elif fault == "missing":
                    maker.remove(track, sector)
                elif fault == "double":
                    maker.double(track, sector, random_data(source))
                else:
                    maker.double(track, sector)
                if fault != "same":
                    bad.add((track, sector))
            needed = len(plan.sectors) * SMALLEST
            maker.set_length(track, source.randrange(needed, max(needed + 1, 8200)))
            maker.rotate(track, source.randrange(60000))
            plan.long_gap = source.random() < 0.3

        disk = Disk(maker.image())
        for track, plan in maker.tracks.items():
            for sector in range(g64.usual_sectors(int(track))):
                if (track, sector) in bad:
                    with self.assertRaises(SectorError):
                        disk.read_sector(track, sector)
                    continue
                self.assertEqual(disk.read_sector(track, sector), maker.sector(track, sector).data)
                if source.random() < 0.2:
                    new = random_data(source)
                    disk.write_sector(track, sector, new)
                    for copy in plan.sectors:
                        if copy.number == sector:
                            copy.data = new
        self.assertEqual(disk.image, maker.image())


class CommandLine(TemporaryFolder):
    def setUp(self):
        super().setUp()
        self.maker = testdisk.example_disk()
        self.input = self.write("in.g64", self.maker.image())

    def run_tool(self, *arguments, status=0):
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            result = g64.main([str(argument) for argument in arguments])
        self.assertEqual(result, status, errors.getvalue())
        self.assertEqual(self.read("in.g64"), self.maker.image())
        return output.getvalue() + errors.getvalue()

    def test_summary(self):
        output = self.run_tool("summary", self.input)
        self.assertIn("682 good sectors; 1 track with something unusual", output)
        self.assertIn("sector 3: bad checksum", output)
        self.assertIn("error: ", self.run_tool("summary", self.path("nothing"), status=1))

    def test_dir(self):
        output = self.run_tool("dir", self.input)
        self.assertIn('"example disk" ex 2a', output)
        self.assertIn('prg   "hello" starts at 17/0', output)
        self.maker.link(18, 1, 18, 1)
        self.write("in.g64", self.maker.image())
        self.assertRegex(self.run_tool("dir", self.input, status=1), '(?s)"hello".*error: .*circle')

    def test_dir_of_a_disk_without_a_directory(self):
        """A disk that loads its files in its own way: no entries of rubbish, but a word that 18/1 is no directory."""
        self.maker.put(18, 1, bytes([0, 0xFF]) + random.Random(7).randbytes(254))
        self.write("in.g64", self.maker.image())
        output = self.run_tool("dir", self.input, status=1)
        self.assertIn("error: 18/1 does not look like a directory", output)
        self.assertNotIn("starts at", output)
        self.assertEqual(Disk.open(self.input).directory().entries, [])
        self.assertIn("1 block ", self.run_tool("dir", self.write("one.g64", self.one_block())))

    def one_block(self):
        maker = testdisk.DiskMaker()
        maker.add_file("short", b"x")
        return maker.image()

    def test_sector(self):
        self.assertIn("80: ", self.run_tool("sector", self.input, 18, 0))
        self.assertIn("bad checksum", self.run_tool("sector", self.input, 5, 3, status=1))
        self.assertRegex(self.run_tool("sector", self.input, 5, 3, "--damaged"), "(?s)f0: .*warning: bad checksum")
        self.run_tool("sector", self.input, 17, 0, "--out", self.path("data"))
        self.assertEqual(self.read("data"), self.maker.sector(17, 0).data)
        self.run_tool("sector", self.input, 17, 1, "--out", self.path("data"), status=1)
        self.run_tool("sector", self.input, 17, 1, "--out", self.path("data"), "--overwrite")
        self.assertEqual(self.read("data"), self.maker.sector(17, 1).data)
        self.assertEqual(g64.type_name(0x02), "*prg")              # a file that was never closed

    def test_extract(self):
        self.run_tool("extract", self.input, "notes", self.path("notes"))
        self.assertEqual(self.read("notes"), b"MADE-UP NOTES.\r")
        self.run_tool("extract", self.input, "hello", self.path("notes"), status=1)
        self.run_tool("extract", self.input, "1", self.path("notes"), "--entry", "--overwrite")
        self.assertTrue(self.read("notes").startswith(b"\x01\x08A made-up"))
        self.run_tool("extract", self.input, "nothing", self.path("new"), status=1)
        self.run_tool("extract", self.input, "hello", self.input, "--overwrite", status=1)
        self.maker.add_file("hello", b"another")
        self.write("in.g64", self.maker.image())
        self.assertIn("--entry", self.run_tool("extract", self.input, "hello", self.path("new"), status=1))

    def test_replace(self):
        new = self.write("data", bytes(range(256)))
        self.run_tool("replace", self.input, 17, 5, new, self.path("out"))
        self.assertEqual(Disk.open(self.path("out")).read_sector(17, 5), bytes(range(256)))
        self.run_tool("replace", self.input, 17, 5, new, self.path("out"), status=1)
        self.run_tool("replace", self.input, 17, 5, new, self.input, "--overwrite", status=1)
        self.run_tool("replace", self.input, 17, 5, new, new, "--overwrite", status=1)
        self.assertEqual(self.read("data"), bytes(range(256)))
        self.run_tool("replace", self.input, 5, 3, new, self.path("out2"), status=1)
        self.assertFalse(os.path.exists(self.path("out2")))
        self.run_tool("replace", self.input, 5, 3, new, self.path("out"), "--force", "--overwrite")
        self.assertEqual(Disk.open(self.path("out")).read_sector(5, 3), bytes(range(256)))
        for size in (255, 257):
            self.run_tool("replace", self.input, 17, 5, self.write("data", bytes(size)), self.path("out3"), status=1)

    def test_track_numbers(self):
        self.assertEqual([g64.track_number(text) for text in ("1", "17.5", "18.0")], [1, 17.5, 18])
        for text in ("inf", "nan", "1.2", "x", "-1", "1e9"):
            with self.assertRaisesRegex(argparse.ArgumentTypeError, "not a track number"):
                g64.track_number(text)

    def test_example_disk(self):
        """Made once; asked again, the same disk is left as it is, so that the README's commands work in any order. Any
        other file is never overwritten."""
        self.assertEqual(testdisk.main([self.path("example.g64")]), 0)
        self.assertEqual(self.read("example.g64"), self.maker.image())
        with contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(testdisk.main([self.path("example.g64")]), 0)
        self.assertIn("is the example disk already", said.getvalue())
        self.write("other.g64", b"something else")
        with contextlib.redirect_stderr(io.StringIO()) as said:
            self.assertEqual(testdisk.main([self.path("other.g64")]), 1)
        self.assertIn("already exists", said.getvalue())
        self.assertEqual(self.read("other.g64"), b"something else")

    def test_interrupted(self):
        """Ctrl-C in any command line ends with one line, not a traceback."""
        def stop(arguments):
            raise KeyboardInterrupt
        parser = argparse.ArgumentParser()
        parser.set_defaults(function=stop)
        with contextlib.redirect_stderr(io.StringIO()) as said:
            self.assertEqual(g64.run_command(parser, []), 130)
        self.assertEqual(said.getvalue(), "interrupted\n")


if __name__ == "__main__":
    unittest.main()
