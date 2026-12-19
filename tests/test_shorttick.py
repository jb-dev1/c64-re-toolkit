"""The speed-up library c64re/shorttick.c alone, without an emulator. Needs Linux and a C compiler."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

SOURCE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "c64re", "shorttick.c")
# Calls the three sleeping functions of the C library, and prints how many milliseconds each call took.
PROGRAM = """
import ctypes, json, time
class Time(ctypes.Structure):
    _fields_ = [("seconds", ctypes.c_long), ("nanoseconds", ctypes.c_long)]
library = ctypes.CDLL(None)
def took(function, *arguments):
    times = []
    for _ in range(5):
        start = time.perf_counter()
        assert function(*arguments) == 0
        times.append((time.perf_counter() - start) * 1000)
    return min(times)
def wait(nanoseconds):
    return ctypes.byref(Time(0, nanoseconds))
def until():                                # an absolute time, 16666 microseconds from now
    now = time.clock_gettime_ns(time.CLOCK_MONOTONIC) + 16666000
    return library.clock_nanosleep(time.CLOCK_MONOTONIC, 1, ctypes.byref(Time(*divmod(now, 10 ** 9))), None)
print(json.dumps({
    "clock_nanosleep": took(library.clock_nanosleep, time.CLOCK_MONOTONIC, 0, wait(16666000), None),
    "nanosleep": took(library.nanosleep, wait(16666000), None),
    "usleep": took(library.usleep, 16666),
    "other clock_nanosleep": took(library.clock_nanosleep, time.CLOCK_MONOTONIC, 0, wait(16667000), None),
    "other nanosleep": took(library.nanosleep, wait(16665000), None),
    "other usleep": took(library.usleep, 16667),
    "absolute": took(until)}))
"""


@unittest.skipUnless(sys.platform == "linux" and shutil.which("cc"), "needs Linux and a C compiler, cc")
class ShortTick(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.library = os.path.join(folder.name, "shorttick.so")
        with open(SOURCE, encoding="ascii") as file:
            build = next(line.partition("Build, on Linux:")[2].split() for line in file if "Build, on Linux:" in line)
        command = [{"shorttick.so": cls.library, "shorttick.c": SOURCE}.get(word, word) for word in build]
        done = subprocess.run([*command, "-Wall", "-Wextra"], capture_output=True, text=True)
        if done.returncode or done.stderr:
            raise AssertionError(done.stderr)

    def times(self, **environment):
        done = subprocess.run([sys.executable, "-c", PROGRAM], env={**os.environ, **environment}, capture_output=True,
                              text=True, check=True)
        self.assertEqual(done.stderr, "")
        return json.loads(done.stdout)

    def test_only_that_sleep_is_shorter(self):
        for name, time in self.times(LD_PRELOAD=self.library).items():
            with self.subTest(name):
                if name.startswith(("other", "absolute")):
                    self.assertGreater(time, 16)
                else:
                    self.assertLess(time, 8)
                    self.assertGreater(time, 0.15)

    def test_without_it(self):
        self.assertGreater(min(self.times().values()), 16)

    def test_length(self):
        self.assertGreater(self.times(LD_PRELOAD=self.library, C64RE_TICK_NS="9000000")["nanosleep"], 8.9)
        for wrong in ("0", "-5", "soon", "99999999999"):
            with self.subTest(wrong):
                self.assertLess(self.times(LD_PRELOAD=self.library, C64RE_TICK_NS=wrong)["nanosleep"], 8)


if __name__ == "__main__":
    unittest.main()
