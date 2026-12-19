"""Tests for c64re.memory."""
import argparse
import os

from c64re.memory import LoadError, Memory, address_range, file_argument, hexadecimal, positive, range_text, ranges
from tests.test_g64 import TemporaryFolder


class Loading(TemporaryFolder):
    def test_bytes(self):
        memory = Memory()
        self.assertEqual(memory.load(0xC000, b"\1\2\3"), [])
        self.assertEqual(memory.data[0xBFFF:0xC004], b"\0\1\2\3\0")
        self.assertTrue(memory.is_loaded(0xC000, 3))
        self.assertFalse(memory.is_loaded(0xC000, 4))
        self.assertFalse(memory.is_loaded(0xBFFF))
        self.assertFalse(memory.is_loaded(0xFFFF, 2))
        self.assertEqual(memory.parts, [("data", 0xC000, 0xC002)])

    def test_later_bytes_replace_earlier_ones_and_say_so(self):
        memory = Memory()
        memory.load(0x1000, bytes(16), "one")
        self.assertEqual(memory.load(0x1010, b"\1", "two"), [])
        self.assertEqual(memory.load(0x100F, b"\2\2", "three"), ["one", "two"])
        self.assertEqual(memory.data[0x100F:0x1011], b"\2\2")

    def test_what_does_not_fit(self):
        memory = Memory()
        memory.load(0xFFFF, b"\1")
        for address, data in ((0xFFFF, b"\1\2"), (0x10000, b"\1"), (-1, b"\1"), (0x1000, b"")):
            with self.assertRaises(LoadError):
                memory.load(address, data)

    def test_files(self):
        memory = Memory()
        memory.load_file(self.write("program", b"\x01\x08\xaa\xbb"))
        memory.load_file(self.write("plain", b"\x01\x08\xaa\xbb"), 0x2000)
        self.assertEqual(memory.data[0x0801:0x0804], b"\xaa\xbb\0")
        self.assertEqual(memory.data[0x2000:0x2005], b"\x01\x08\xaa\xbb\0")
        for name, data, address in (("short", b"\x01\x08", None), ("empty", b"", 0x1000), ("big", bytes(0x10001), 0),
                                    ("huge", bytes(0x20000), 0)):
            with self.assertRaises(Exception) as caught:
                memory.load_file(self.write(name, data), address)
            self.assertIn(name, str(caught.exception))
        memory.load_file(self.write("all", bytes(0x10000)), 0)


class Arguments(TemporaryFolder):
    def test_numbers(self):
        self.assertEqual([hexadecimal(text) for text in ("0", "c000", "$C000", "0xffff")], [0, 0xC000, 0xC000, 0xFFFF])
        self.assertEqual(address_range("c000-c0ff"), (0xC000, 0xC0FF))
        self.assertEqual(address_range("$fb"), (0xFB, 0xFB))
        for text in ("", "-1", "10000", "g", "c000-", "-c000", "c001-c000", "1_0", "0x"):
            with self.assertRaises(argparse.ArgumentTypeError):
                address_range(text)

    def test_positive(self):
        self.assertEqual(positive("7"), 7)
        for text in ("0", "-5", "x", "1.5", ""):
            with self.assertRaises(argparse.ArgumentTypeError):
                positive(text)

    def test_files(self):
        self.assertEqual(file_argument("a.prg"), ("a.prg", None))
        self.assertEqual(file_argument("a.bin@c000"), ("a.bin", 0xC000))
        self.assertEqual(file_argument(os.path.join("x@y", "a.prg")), (os.path.join("x@y", "a.prg"), None))
        self.assertEqual(file_argument("@c000"), ("@c000", None))

    def test_ranges(self):
        self.assertEqual(ranges([5, 1, 2, 3, 2]), [(1, 3), (5, 5)])
        self.assertEqual(ranges([]), [])
        self.assertEqual((range_text(1, 1), range_text(1, 0xFFFF)), ("$0001", "$0001-$ffff"))
