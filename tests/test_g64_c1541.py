"""Compare c64re.g64 with c1541, the disk tool of the VICE emulator, which shares no code with it.

Optional. Give the path to the program to run these tests:

    C64RE_C1541=/path/to/c1541 python3 -m unittest
"""
import os
import random
import subprocess
import tempfile
import unittest

from c64re import g64
from c64re.g64 import Disk, G64Error
from c64re.testdisk import DiskMaker

C1541 = os.environ.get("C64RE_C1541")


def run_c1541(image, *commands):
    return subprocess.run([os.path.abspath(C1541), "-attach", image, *map(str, commands)], cwd=os.path.dirname(image),
                          stdin=subprocess.DEVNULL, capture_output=True, timeout=120).stdout.decode("latin-1")


def c1541_sectors(image, places):
    """{(track, sector): contents}, with None for what c1541 cannot read."""
    result, folder = {}, os.path.dirname(image)

    def read(some):
        run_c1541(image, *(word for track, sector in some
                           for word in ("-bread", f"out-{track}-{sector}", track, sector)))
        for track, sector in some:
            path = os.path.join(folder, f"out-{track}-{sector}")
            if os.path.exists(path):
                with open(path, "rb") as file:
                    result[track, sector] = file.read()
                os.unlink(path)

    for at in range(0, len(places), 50):
        read(places[at:at + 50])
    # c1541 stops at the first sector that it cannot read, so ask for each of the others alone.
    for place in places:
        if place not in result:
            read([place])
            result.setdefault(place, None)
    return result


@unittest.skipUnless(C1541, "set C64RE_C1541 to the path of c1541")
class AgainstC1541(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = os.path.realpath(folder.name)

    def compare(self, path):
        disk = Disk.open(path)
        places = [(track, sector) for track in range(1, 36) for sector in range(g64.usual_sectors(track))]
        theirs, ours = c1541_sectors(path, places), {}
        for place in places:
            try:
                ours[place] = disk.read_sector(*place)
            except G64Error:
                ours[place] = None
        self.assertEqual([place for place in places if ours[place] != theirs[place]], [])
        return ours

    def test_every_sector_before_and_after_writing(self):
        for seed in range(6):
            with self.subTest(seed=seed):
                source, maker = random.Random(seed), DiskMaker(directory=False)
                for track, plan in maker.tracks.items():
                    for sector in plan.sectors:
                        sector.data = source.randbytes(256)
                    if seed:
                        maker.rotate(track, source.randrange(60000))
                        maker.set_length(track, source.randrange(len(plan.sectors) * 354, 7929))
                missing, bad = (source.randrange(1, 18), 5), (source.randrange(18, 36), 6)
                maker.remove(*missing)
                maker.bad_checksum(*bad)
                before, after = os.path.join(self.folder, f"a{seed}.g64"), os.path.join(self.folder, f"b{seed}.g64")
                maker.save(before)
                contents = self.compare(before)
                self.assertEqual({place for place, data in contents.items() if data is None}, {missing, bad})

                disk = Disk.open(before)
                for place in source.sample(sorted(set(contents) - {missing, bad}), 200):
                    contents[place] = source.randbytes(256)
                    disk.write_sector(*place, contents[place])
                disk.save(after)
                self.assertEqual(self.compare(after), contents)

    def test_directory_and_files(self):
        maker = DiskMaker(title="files")
        files = {f"file {size}": random.Random(size).randbytes(size) for size in (1, 253, 254, 255, 508, 5000, 30000)}
        for name, data in files.items():
            maker.add_file(name, data)
        path = os.path.join(self.folder, "files.g64")
        maker.save(path)
        self.compare(path)
        disk = Disk.open(path)
        directory, listing = disk.directory(), run_c1541(path, "-list")
        self.assertIn(f"{directory.free} blocks free", listing)
        for number, entry in enumerate(directory.entries):
            self.assertRegex(listing, rf'(?m)^{entry.blocks} +"{entry.name}" +prg')
            run_c1541(path, "-read", entry.name, f"file-{number}")
            with open(os.path.join(self.folder, f"file-{number}"), "rb") as file:
                self.assertEqual(file.read(), disk.read_file(entry.track, entry.sector))


if __name__ == "__main__":
    unittest.main()
