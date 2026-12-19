"""c64re.emulator, c64re.vice and c64re.keeper, against the stand-in for VICE in tests/fakevice.py."""
import contextlib
import io
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from c64re import emulator as module
from c64re.emulator import KEYS, Config, Emulator, EmulatorError, NoAnswer
from c64re.vice import SETTINGS, Vice
from tests.fakevice import PROGRAM, RESET, FakeVice, Refused, config

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# inc $d020, lda $fb, sta $2000, jmp $c000
LOOP = bytes.fromhex("ee20d0 a5fb 8d0020 4c00c0")
# ldy #30, ldx #0, dex, bne, dey, bne, jmp $c000: takes a little more than two frames
SLOW_LOOP = bytes.fromhex("a01e a200 ca d0fd 88 d0f8 4c00c0")


def is_running(pid):
    """Whether a process is there and not just waiting to be cleared away."""
    try:
        with open(f"/proc/{pid}/stat", encoding="ascii", errors="replace") as file:
            return file.read().rpartition(")")[2].split()[0] != "Z"
    except OSError:
        return False


def wait_for(condition, seconds=10):
    end = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > end:
            return False
        time.sleep(0.01)
    return True


def breakpoint_where_it_stands(test, machine):
    """The instruction where the machine stands runs first: a breakpoint on it counts only when the program gets there again,
    also after a stop by frames, by time, by a step or by hand. VICE itself stops there at once only sometimes; the stand-ins
    always do. `machine` is an Emulator or a c64re.monitor.Monitor."""
    machine.write(0xC000, LOOP)                                     # inc $d020 at $c000, and back again
    number = machine.breakpoint(0xC000)
    plain = hasattr(machine, "resume")

    def border():
        return machine.read(0xD020, bank="io")[0] & 15

    for way in ("by hand", "frames", "step", "time", "breakpoint"):
        with test.subTest(way):
            machine.set_registers(pc=0xC000, i=1)
            before = border()
            test.assertEqual(machine.run(5), ("breakpoint", 0, 0xC000, (number,)))
            if plain:
                test.assertEqual(machine.resume(), ("breakpoint", 0, 0xC000, (number,)))
            test.assertEqual(machine.run_to(0xC000), ("address", 0, 0xC000, (number,)))
            test.assertEqual(machine.step().pc, 0xC003)
            test.assertEqual(border(), before + 3 + plain & 15)
            machine.remove_breakpoint(number)
            {"by hand": lambda: None, "frames": lambda: machine.run(1), "step": machine.step,
             "time": lambda: machine.resume(0.05) if plain else machine.run(1000, seconds=0.05),
             "breakpoint": lambda: machine.run_to(0xC003)}[way]()
            number = machine.breakpoint(0xC000)
    write = machine.breakpoint(0xD020, on="write")                  # one on memory, in the first instruction
    machine.set_registers(pc=0xC000)
    test.assertEqual(machine.run(5), ("breakpoint", 0, 0xC003, (write,)))
    if plain:
        machine.set_registers(pc=0xC000)
        test.assertEqual(machine.resume(), ("breakpoint", 0, 0xC003, (write,)))
    else:
        machine.set_registers(pc=0xC000)
        with test.assertRaisesRegex(EmulatorError, "stopped at \\$c003"):
            machine.step(2)
    for one in (number, write):
        machine.remove_breakpoint(one)


def steps_after_any_stop(test, machine):
    """A step runs the instruction where the machine stands, after any stop, also while there are breakpoints. VICE runs
    nothing after some of them."""
    machine.write(0xC000, LOOP)                                     # inc $d020, lda $fb, sta $2000, jmp $c000
    number = machine.breakpoint(0x8000)
    plain = hasattr(machine, "resume")
    for way in ("frames", "time", "step", "breakpoint", "by hand"):
        with test.subTest(way):
            machine.set_registers(pc=0xC000, i=1)
            {"by hand": lambda: None, "frames": lambda: machine.run(1), "step": machine.step,
             "time": lambda: machine.resume(0.05) if plain else machine.run(1000, seconds=0.05),
             "breakpoint": lambda: machine.run_to(0xC000)}[way]()
            machine.set_registers(pc=0xC000)
            test.assertEqual(machine.step().pc, 0xC003)
            test.assertEqual(machine.step(2).pc, 0xC008)
    machine.remove_breakpoint(number)


class WithFolder(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = os.path.realpath(folder.name)

    def path(self, name, contents=None):
        path = os.path.join(self.folder, name)
        if contents is not None:
            with open(path, "wb") as file:
                file.write(contents)
        return path

    def start(self, disk=None, **entries):
        emulator = Emulator(config(**entries), disk)
        self.addCleanup(emulator.stop)
        return emulator

    def loop(self, emulator, code=LOOP):
        """Let the machine run a made-up loop at $c000."""
        emulator.write(0xC000, code)
        emulator.set_registers(pc=0xC000)


class Settings(WithFolder):
    def load(self, text):
        return Config.load(self.path("test.ini", text.encode()))

    def test_example(self):
        example = Config.load(os.path.join(ROOT, "examples", "emulator.ini"))
        self.assertEqual(example.program, os.path.join(ROOT, "examples", "vice-mcp", "bin", "x64sc"))
        self.assertEqual((example.model, example.ports, example.warp, example.display, example.arguments, example.time_limit),
                         ("ntsc", (6600, 6699), True, "virtual", (), 600))

    def test_entries(self):
        result = self.load("[emulator]\nprogram = ~/x64sc\nmodel = pal\nports = 7000\nwarp = no\ndisplay = none\n"
                           "arguments = -a 'b c'\nspeed_up = fast.so\n")
        self.assertEqual(result.program, os.path.expanduser("~/x64sc"))
        self.assertEqual((result.model, result.ports, result.warp, result.arguments, result.speed_up),
                         ("pal", (7000, 7000), False, ("-a", "b c"), self.path("fast.so")))

    def test_wrong_entries(self):
        for text, message in (
                ("", "must have one section"), ("program = x", "no section"), ("[emulator]", "\"program\" is missing"),
                ("[emulator]\nprogram = x\nport = 5", "unknown entry: port"),
                ("[emulator]\nprogram = x\nmodel = c128", "not one of ntsc, pal"),
                ("[emulator]\nprogram = x\nports = many", "ports: cannot use 'many'"),
                ("[emulator]\nprogram = x\nports = 80-90", "between 1024 and 65535"),
                ("[emulator]\nprogram = x\nwarp = perhaps", "warp: cannot use"),
                ("[emulator]\nprogram = x\ndisplay = big", "display"),
                ("[emulator]\nprogram = x\narguments = -mcpserverport 6510", "set by this module")):
            with self.subTest(text), self.assertRaisesRegex(EmulatorError, message):
                self.load(text)

    def test_command_line(self):
        data = self.path("share")
        os.mkdir(data)
        words = Config("/x/bin/x64sc", data=data, model="pal", arguments=("-model", "c64c")).command(6601, "word", "d.g64")
        self.assertEqual(words[0], "/x/bin/x64sc")
        self.assertEqual(words[-2:], ["-model", "c64c"])            # last, so that it wins
        self.assertIn("pepto-pal.vpl", words)
        for setting, reason in SETTINGS:
            self.assertTrue(reason)
            self.assertIn(setting.split()[0], words)
        for pair in (["-mcpserverport", "6601"], ["-mcpservertoken", "word"], ["-mcpserverhost", "127.0.0.1"],
                     ["-directory", data], ["-8", "d.g64"]):
            self.assertEqual(words[words.index(pair[0]) + 1], pair[1])
        self.assertIn("-warp", words)
        self.assertNotIn("-warp", Config("x", warp=False).command(6601, "word"))
        with self.assertRaisesRegex(EmulatorError, "no such folder"):
            Config("x", data=self.path("missing")).command(6601, "word")


class StartAndStop(WithFolder):
    def test_nothing_is_left(self):
        with Emulator(config(folder=self.folder)) as emulator:
            pid, keeper = emulator.pid, emulator._keeper.pid
            self.assertTrue(is_running(pid) and is_running(keeper))
            self.assertEqual(len(os.listdir(self.folder)), 1)
        self.assertFalse(is_running(pid) or is_running(keeper))
        self.assertEqual(os.listdir(self.folder), [])
        emulator.stop()                                             # again does nothing
        with self.assertRaisesRegex(EmulatorError, "it was stopped"):
            emulator.registers()

    def test_nothing_is_left_after_an_error(self):
        with self.assertRaises(ZeroDivisionError), Emulator(config(folder=self.folder)) as emulator:
            1 / 0
        self.assertFalse(is_running(emulator.pid))
        self.assertEqual(os.listdir(self.folder), [])

    def program(self, *lines):
        """Start a program that has an emulator, and return the program and the number of the emulator's process."""
        text = "\n".join(["from c64re.emulator import Emulator", "from tests.fakevice import config", "import os, time",
                          f"emulator = Emulator(config(folder={self.folder!r}))", "print(emulator.pid, flush=True)", *lines])
        program = subprocess.Popen([sys.executable, "-c", text], cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(lambda: (program.poll() is None and program.kill(), program.communicate()))
        return program, int(program.stdout.readline())

    def test_nothing_is_left_when_the_program_ends_in_any_way(self):
        for lines, number in (([], None), (["time.sleep(60)"], signal.SIGINT), (["time.sleep(60)"], signal.SIGTERM),
                              (["time.sleep(60)"], signal.SIGKILL),
                              (["while True: emulator.run(50)"], signal.SIGINT)):
            with self.subTest(number=number):
                program, pid = self.program(*lines)
                if number:
                    self.assertTrue(is_running(pid))
                    time.sleep(0.2)
                    program.send_signal(number)
                program.wait(20)
                self.assertTrue(wait_for(lambda: not is_running(pid)))
                self.assertTrue(wait_for(lambda: os.listdir(self.folder) == []))

    def test_nothing_is_left_when_a_forked_copy_lives_on(self):
        """A forked copy of the program, such as a worker of multiprocessing, holds no part of the emulator: after kill -9
        of the program the emulator ends at once, and stop() does not wait for the copy."""
        program, pid = self.program("child = os.fork()", "if not child:", "    time.sleep(30)", "    os._exit(0)",
                                    "print(child, flush=True)", "time.sleep(60)")
        child = int(program.stdout.readline())
        self.addCleanup(lambda: is_running(child) and os.kill(child, signal.SIGKILL))
        program.send_signal(signal.SIGKILL)
        program.wait(20)
        self.assertTrue(wait_for(lambda: not is_running(pid)))
        self.assertTrue(wait_for(lambda: os.listdir(self.folder) == []))
        self.assertTrue(is_running(child))
        program, pid = self.program("child = os.fork()", "if not child:", "    time.sleep(30)", "    os._exit(0)",
                                    "began = time.monotonic()", "emulator.stop()", "print(time.monotonic() - began)",
                                    "os.kill(child, 9)")
        self.assertLess(float(program.stdout.readline()), 5)

    def test_a_folder_that_cannot_be_made(self):
        """The error names the folder, and the port that was taken for the emulator is free again."""
        from c64re import vice
        for _ in range(3):
            with self.assertRaisesRegex(EmulatorError, "folder: .*cannot be made"):
                Emulator(config(ports=(6790, 6792), folder="/proc/cannot/be/made"))
        self.assertFalse(vice._reserved & {6790, 6791, 6792})

    def test_the_keeper_dies(self):
        emulator = self.start(folder=self.folder)
        os.kill(emulator._keeper.pid, signal.SIGKILL)
        with self.assertRaisesRegex(EmulatorError, "ended"):
            while True:
                emulator.registers()
        emulator.stop()
        self.assertTrue(wait_for(lambda: not is_running(emulator.pid)))
        self.assertEqual(os.listdir(self.folder), [])

    def test_a_forked_copy_does_not_stop_it(self):
        emulator = self.start()
        child = os.fork()
        if not child:
            emulator.stop()
            os._exit(0)
        os.waitpid(child, 0)
        self.assertEqual(emulator.registers().pc, RESET)

    def test_many_at_once(self):
        emulators, errors = [], []

        def work(number):
            try:
                with Emulator(config()) as emulator:
                    emulators.append(emulator.port)
                    emulator.write(0x2000, bytes([number]) * 100)
                    emulator.run(2)
                    if emulator.read(0x2000, 100) != bytes([number]) * 100:
                        errors.append(number)
            except Exception as error:
                errors.append(error)

        threads = [threading.Thread(target=work, args=(number,)) for number in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(set(emulators)), 8)

    def test_taken_port(self):
        with socket.socket() as other:
            other.bind(("127.0.0.1", 0))
            other.listen()
            port = other.getsockname()[1]
            with self.assertRaisesRegex(EmulatorError, f"port {port} is taken"):
                Emulator(config(ports=(port, port)))
        first = self.start()
        second = self.start()
        self.assertNotEqual(first.port, second.port)

    def test_someone_elses_emulator(self):
        """Another program takes the port at the last moment: an emulator with a password, one without, or something else."""
        servers = {"password": [os.path.join(ROOT, "tests", "fakevice.py"), "-mcpservertoken", "another"],
                   "open": ["-c", OPEN_SERVER], "something else": ["-c", OTHER_SERVER]}
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        for kind, words in servers.items():
            with self.subTest(kind):
                log = self.path(f"log {kind}", b"")
                process = subprocess.Popen([sys.executable, *words, "-mcpserverport", str(port), "-fakelog", log], cwd=ROOT)
                try:
                    self.assertTrue(wait_for(lambda: is_listening(port)))
                    with mock.patch("c64re.vice._is_free", lambda port: True):
                        with self.assertRaisesRegex(EmulatorError, f"port {port} is taken"):
                            Emulator(config("deaf", ports=(port, port)))
                    self.assertTrue(process.poll() is None)             # it was left alone
                    with open(log, encoding="utf-8") as file:           # and heard only the question whether it is there
                        self.assertLessEqual(set(file.read().split()), {"vice_ping"})
                finally:
                    process.kill()
                    process.wait()

    def test_it_does_not_start(self):
        for fault, entries, message in (
                ("nostart", {}, "status 1; its last messages:\n  made-up reason"),
                ("deaf", {"start_limit": 0.5}, "did not answer on port"),
                ("old", {}, "does not know vice_frame_advance"),
                (None, {"program": self.path("missing")}, "no such program"),
                (None, {"program": self.path("text", b"not a program")}, "did not start"),
                (None, {"speed_up": self.path("missing.so")}, "missing.so")):
            with self.subTest(fault=fault, entries=entries):
                with self.assertRaisesRegex((EmulatorError, OSError), message):
                    Emulator(config(fault, folder=self.path("work"), **entries))
                self.assertFalse(os.path.exists(self.path("work")) and os.listdir(self.path("work")))

    def test_speed_up_that_cannot_be_loaded(self):
        with self.assertRaisesRegex(EmulatorError, "speed_up"):
            Emulator(config(speed_up=self.path("bad.so", b"not a library")))

    def test_proxies_are_not_used(self):
        kept = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(kept)))
        os.environ["http_proxy"] = os.environ["HTTP_PROXY"] = "http://127.0.0.1:9"
        self.assertEqual(self.start().registers().pc, RESET)

    def test_the_client_alone(self):
        with Vice(config()) as vice:
            self.assertEqual(vice.call("vice_registers_get")["PC"], RESET)


OTHER_SERVER = """
import socket, sys
with socket.create_server(("127.0.0.1", int(sys.argv[2]))) as server:
    while True:
        connection = server.accept()[0]
        connection.recv(1000)
        connection.sendall(b"220 hello\\r\\n")
        connection.close()
"""
OPEN_SERVER = """
import http.server, json, sys
class Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        with open(sys.argv[4], "a") as file:
            file.write(request["params"].get("name", request["method"]) + "\\n")
        body = b'{"result": {"content": [{"type": "text", "text": "{\\\\"execution\\\\": \\\\"paused\\\\"}"}]}}'
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *_): pass
http.server.HTTPServer(("127.0.0.1", int(sys.argv[2])), Handler).serve_forever()
"""


def is_listening(port):
    with socket.socket() as probe:
        return probe.connect_ex(("127.0.0.1", port)) == 0


class Faults(WithFolder):
    def commands(self):
        with open(self.path("log"), encoding="utf-8") as file:
            return file.read().split()

    def test_no_answer(self):
        emulator = self.start(fault="hang:vice_memory_write", log=self.path("log"), answer_limit=0.5)
        with self.assertRaisesRegex(NoAnswer, "not known whether it was carried out"):
            emulator.write(0xC000, b"\1")
        self.assertEqual(self.commands().count("vice_memory_write"), 1)     # sent once, never again
        count = len(self.commands())
        with self.assertRaisesRegex(EmulatorError, "cannot be used any more"):
            emulator.read(0xC000)
        self.assertEqual(len(self.commands()), count)
        emulator.stop()
        self.assertFalse(is_running(emulator.pid))

    def test_no_answer_to_a_run(self):
        emulator = self.start(fault="hang:vice_frame_advance", log=self.path("log"), answer_limit=0.5)
        with self.assertRaises(NoAnswer):
            emulator.run_to(0xC000, frames=1)
        self.assertEqual(self.commands().count("vice_frame_advance"), 1)
        self.assertEqual(self.commands()[-1], "vice_frame_advance")         # no attempt to tidy up afterwards

    def test_an_error(self):
        emulator = self.start(fault="refuse:vice_memory_write", log=self.path("log"))
        with self.assertRaisesRegex(EmulatorError, "vice_memory_write: made-up refusal") as caught:
            emulator.write(0xC000, b"\1")
        self.assertNotIsInstance(caught.exception, NoAnswer)
        self.assertEqual(self.commands().count("vice_memory_write"), 1)
        self.assertEqual(emulator.read(0xC000), b"\0")                      # and it goes on

    def test_nonsense(self):
        emulator = self.start(fault="garbage:vice_memory_write")
        with self.assertRaisesRegex(NoAnswer, "makes no sense"):
            emulator.write(0xC000, b"\1")
        with self.assertRaisesRegex(EmulatorError, "cannot be used any more"):
            emulator.registers()

    def test_it_dies(self):
        emulator = self.start(fault="die:vice_memory_write")
        with self.assertRaisesRegex(EmulatorError, "ended during vice_memory_write, with status 3"):
            emulator.write(0xC000, b"\1")
        with self.assertRaisesRegex(EmulatorError, "ended by itself, with status 3"):
            emulator.registers()

    def test_it_dies_between_commands(self):
        emulator = self.start()
        os.kill(emulator.pid, signal.SIGKILL)
        wait_for(lambda: not is_running(emulator.pid))
        time.sleep(0.1)
        with self.assertRaisesRegex(EmulatorError, "ended before vice_registers_get"):
            emulator.registers()

    def test_a_frame_that_does_not_end(self):
        ended = self.start(fault="slow:vice_frame_advance").run(5)
        self.assertEqual((ended.reason, ended.frames, ended.pc), ("time", 0, RESET))


class Running(WithFolder):
    def test_frames(self):
        emulator = self.start()
        self.assertEqual(emulator.registers(), (RESET, 0, 0, 0, 0, 0, 0, 0, 1, 0, 0))
        self.assertEqual(emulator.frame, 0)
        ended = emulator.run(250)
        self.assertEqual((ended.reason, ended.frames, ended.breakpoints, emulator.frame), ("frames", 250, (), 250))
        self.assertEqual(ended.pc, emulator.registers().pc)
        self.assertEqual(emulator.cycles() // 17095, 250)
        self.assertEqual(self.start(model="pal").run().frames, 1)
        for wrong in (0, -1, 1.5):
            with self.assertRaises(EmulatorError):
                emulator.run(wrong)

    def test_the_same_in_pieces(self):
        whole, pieces = self.start(), self.start()
        whole.run(230)
        for count in (1, 1, 28, 200):
            pieces.run(count)
        self.assertEqual((whole.memory(), whole.registers(), whole.cycles()),
                         (pieces.memory(), pieces.registers(), pieces.cycles()))

    def test_time_limit(self):
        emulator = self.start()
        ended = emulator.run(100000, seconds=0.3)
        self.assertEqual(ended.reason, "time")
        self.assertEqual(ended.frames, emulator.frame)
        self.assertLess(ended.frames, 100000)

    def test_run_to(self):
        emulator = self.start()
        self.assertEqual(emulator.run_to(RESET + 6), ("address", 0, RESET + 6, ()))
        self.loop(emulator, SLOW_LOOP)
        self.assertEqual(emulator.run_to(0xC000), ("address", 2, 0xC000, ()))   # the next time, not at once
        self.assertEqual(emulator.run_to(0xC000, frames=1)[:2], ("frames", 1))  # it would take longer
        self.assertEqual(emulator.run_to(RESET, frames=3)[:2], ("frames", 3))
        self.assertEqual(emulator.run(1).reason, "frames")          # no breakpoint is left behind

    def test_breakpoints(self):
        emulator = self.start()
        self.loop(emulator)
        run, read, write, both = (emulator.breakpoint(0xC003), emulator.breakpoint(0xFB, on="read"),
                                  emulator.breakpoint(0x1F00, 0x20FF, on="write"),
                                  emulator.breakpoint(0x2000, on="read write"))
        self.assertEqual(emulator.run(5), ("breakpoint", 0, 0xC003, (run,)))
        self.assertEqual(emulator.run(5), ("breakpoint", 0, 0xC005, (read,)))
        self.assertEqual(emulator.run(5), ("breakpoint", 0, 0xC008, (write, both)))
        for number in (read, write, both):
            emulator.remove_breakpoint(number)
        self.assertEqual(emulator.run(5), ("breakpoint", 0, 0xC003, (run,)))
        self.assertEqual(emulator.run_to(0xC003), ("address", 0, 0xC003, (run,)))
        self.assertEqual(emulator.run_to(0xC008), ("address", 0, 0xC008, ()))
        emulator.remove_breakpoint(run)
        self.assertEqual(emulator.run(5)[:2], ("frames", 5))
        with self.assertRaisesRegex(EmulatorError, "no breakpoint"):
            emulator.remove_breakpoint(run)
        for wrong in ({"address": 0x10000}, {"address": 5, "last": 4}, {"address": 5, "on": "jump"}, {"address": 5, "on": ""}):
            with self.subTest(wrong), self.assertRaises(EmulatorError):
                emulator.breakpoint(**wrong)
        with self.assertRaisesRegex(EmulatorError, "conditions"):
            emulator.breakpoint(0xC003, condition="A == $05")
        self.assertEqual(emulator.run(5).reason, "frames")          # the one without its condition was removed

    def test_frames_after_a_breakpoint_end_with_the_same_picture(self):
        one, other = self.start(), self.start()
        for emulator in (one, other):
            self.loop(emulator, SLOW_LOOP)
        one.run(3)
        other.run_to(0xC000)
        self.assertEqual(other.frame, 2)
        other.run(1)
        self.assertEqual((one.memory(), one.cycles()), (other.memory(), other.cycles()))

    def test_a_write_by_hand_sets_off_no_breakpoint(self):
        emulator = self.start()
        number = emulator.breakpoint(0x2000, on="write")
        emulator.write(0x1FFF, b"\1\2\3")
        self.assertEqual(emulator.run(1).reason, "frames")
        self.loop(emulator)
        self.assertEqual(emulator.run(1).breakpoints, (number,))    # but the program's own writes still do
        emulator.write(0x2000, b"\1", "ram")
        emulator.write(0xD020, b"\1", "io")
        emulator.remove_breakpoint(number)                          # it still has the same number

    def test_steps(self):
        emulator = self.start()
        self.assertEqual(emulator.step().pc, RESET + 2)
        self.assertEqual(emulator.step(2)[:5], (RESET + 4, 0, 0xFF, 0, 0xFF))
        emulator.breakpoint(RESET + 6)
        with self.assertRaisesRegex(EmulatorError, "stopped at"):
            emulator.step(5)
        with self.assertRaises(EmulatorError):
            emulator.step(0)

    def test_a_breakpoint_where_it_stands(self):
        emulator = self.start()
        emulator.run(1)
        breakpoint_where_it_stands(self, emulator)

    def test_steps_after_any_stop(self):
        emulator = self.start()
        emulator.run(1)
        steps_after_any_stop(self, emulator)

    def test_a_frame_that_ends_in_the_first_instruction(self):
        """If the frame ends with the instruction that runs first, that frame counts."""
        one, other = self.start(), self.start()
        for emulator in (one, other):
            emulator.run(1)
            emulator.write(0x0800, b"\xea" * 9000 + bytes.fromhex("4c282b"))     # nop, longer than a frame; jmp *
        for frames in (1, 3):
            with self.subTest(frames=frames):
                for emulator in (one, other):
                    emulator.set_registers(pc=0x0800)
                    cycles, frame, end = emulator.cycles(), 17095, 12 * 65         # frames end at line 12
                    emulator.step(((cycles - end) // frame * frame + frame + end - cycles - 1) // 2)
                self.assertNotEqual(one._line(), module.FRAME_END["ntsc"])
                number = one.breakpoint(one.registers().pc)
                self.assertEqual(one.run(frames), other.run(frames))
                self.assertEqual(one._line(), module.FRAME_END["ntsc"])
                self.assertEqual((one.cycles(), one.frame), (other.cycles(), other.frame))
                one.remove_breakpoint(number)

    def test_something_else_stops_it(self):
        emulator = self.start()
        emulator.call("vice_checkpoint_add", start=RESET + 2)       # a breakpoint that this module does not know
        self.assertEqual(emulator.run(1), ("breakpoint", 0, RESET + 2, ()))


class MemoryAndRegisters(WithFolder):
    def test_memory(self):
        emulator = self.start()
        data = bytes(range(256)) * 300
        emulator.write(0x0400, data[:0x9000])
        self.assertEqual(emulator.read(0x0400, 0x9000), data[:0x9000])
        self.assertEqual(len(emulator.memory()), 65536)
        self.assertEqual(emulator.memory()[0x0400:0x9400], data[:0x9000])
        for address, size in ((-1, 1), (0x10000, 1), (0xFFFF, 2), (5, 0)):
            with self.subTest(address=address), self.assertRaises(EmulatorError):
                emulator.read(address, size)
        with self.assertRaises(EmulatorError):
            emulator.write(0xFFFF, b"\1\2")
        with self.assertRaises(EmulatorError):
            emulator.write(5, b"")

    def test_banks(self):
        emulator = self.start()
        emulator.write(0xCFFF, b"\1\2\3", "ram")
        emulator.write(0xD000, b"\x55\x66", "io")
        self.assertEqual(emulator.read(0xCFFF, 3, "ram"), b"\1\2\3")
        self.assertEqual(emulator.read(0xCFFF, 3), b"\1\x55\x66")
        self.assertEqual(emulator.read(1), b"\x37")                 # the memory switch is back as it was
        emulator.write(1, b"\x34")                                  # now only RAM is visible
        self.assertEqual(emulator.read(0xD000, 2), b"\2\3")
        emulator.write(0xD000, b"\x77", "io")
        self.assertEqual((emulator.read(0xD000), emulator.read(0xD000, bank="io")), (b"\2", b"\x77"))
        emulator.write(1, b"\x37")
        emulator.write(0xA000, b"\x11")
        self.assertEqual([emulator.read(0xA000, bank=bank) for bank in ("cpu", "ram", "rom")], [b"\xea", b"\x11", b"\xea"])
        for address, bank in ((0xCFFF, "io"), (1, "ram"), (0xA000, "rom"), (0xA000, "disk")):
            with self.subTest(bank), self.assertRaises(EmulatorError):
                emulator.write(address, b"\1", bank)
        with self.assertRaises(EmulatorError):
            emulator.read(0, bank="disk")

    def test_banks_when_the_switch_is_made_of_inputs(self):
        """A program can make the lowest bits of $01 inputs at $00; they then read as 1, and the chips are visible. A write to
        the RAM by hand reaches the RAM even so, and $00 and $01 are as they were."""
        emulator = self.start()
        emulator.write(0, b"\x28")
        emulator.write(1, b"\x30")
        emulator.write(0xD021, b"\x07", "ram")
        emulator.write(0xD022, b"\x08", "io")
        self.assertEqual([emulator.read(address, 2, bank) for address, bank in ((0xD021, "ram"), (0xD021, "io"), (0, "cpu"))],
                         [b"\x07\x00", b"\x00\x08", b"\x28\x37"])
        emulator.write(0, b"\x2f")
        self.assertEqual(emulator.read(1), b"\x30")                 # what was written to $01 before is still there

    def test_registers(self):
        emulator = self.start()
        emulator.set_registers(pc=0xC000, a=1, x=2, y=3, sp=4, n=1, v=1, d=1, i=0, z=1, c=1)
        self.assertEqual(emulator.registers(), (0xC000, 1, 2, 3, 4, 1, 1, 1, 0, 1, 1))
        for wrong in ({"a": 256}, {"c": 2}, {"pc": -1}, {"b": 1}):
            with self.subTest(wrong), self.assertRaises(EmulatorError):
                emulator.set_registers(**wrong)


class Input(WithFolder):
    # Reads the keyboard: $dc00 is the row, $dc01 the columns. sta $dc00, lda $dc01, sta $2000,x, jmp to itself
    READ = bytes.fromhex("8d00dc ad01dc 9d0020 4c09c0")

    def seen(self, emulator, row):
        emulator.write(0xC000, self.READ)
        emulator.set_registers(pc=0xC000, a=0xFF & ~(1 << row), x=row)
        emulator.run(1)
        return emulator.read(0x2000 + row)[0]

    def test_keys(self):
        emulator = self.start()
        emulator.press("a", "LSHIFT")
        self.assertEqual(self.seen(emulator, 1), 0xFF & ~(1 << 2 | 1 << 7))
        self.assertEqual(self.seen(emulator, 2), 0xFF)
        emulator.release("A")
        self.assertEqual(self.seen(emulator, 1), 0x7F)
        emulator.release()
        self.assertEqual(self.seen(emulator, 1), 0xFF)
        emulator.press("RESTORE")
        with self.assertRaisesRegex(EmulatorError, "no key"):
            emulator.press("A", "ENTER")

    def test_all_keys_have_a_place(self):
        self.assertEqual(sorted(KEYS.values()), [(row, column) for row in range(8) for column in range(8)])
        self.assertEqual([KEYS[key] for key in ("RETURN", "SPACE", "STOP", "A", "0", "ARROWLEFT")],
                         [(0, 1), (7, 4), (7, 7), (1, 2), (4, 3), (7, 1)])      # from the C64's own table

    def test_tap_and_type(self):
        emulator = self.start(log=self.path("log"))
        emulator.tap("SPACE", hold=2, after=4)
        self.assertEqual(emulator.frame, 6)
        emulator.type('A"\n')
        self.assertEqual(emulator.frame, 24)
        with self.assertRaisesRegex(EmulatorError, "cannot type"):
            emulator.type("A\t")
        self.assertEqual(emulator.frame, 24)                        # nothing was typed then
        emulator.breakpoint(RESET + 6)
        with self.assertRaisesRegex(EmulatorError, "SPACE was pressed and is still held"):
            emulator.tap("SPACE")

    def test_joystick(self):
        emulator = self.start()
        emulator.write(0xDC00, b"\xff")
        emulator.joystick("up", "fire")
        self.assertEqual(emulator.read(0xDC00), b"\xee")
        emulator.joystick("left", port=1)
        self.assertEqual(emulator.read(0xDC01), b"\xfb")
        emulator.joystick()
        self.assertEqual(emulator.read(0xDC00), b"\xff")
        for wrong in ({"port": 3}, {"directions": ["forward"]}):
            with self.subTest(wrong), self.assertRaises(EmulatorError):
                emulator.joystick(*wrong.get("directions", ()), port=wrong.get("port", 2))


class DisksAndSnapshots(WithFolder):
    def test_disks_are_copies(self):
        original = self.path("game.G64", b"made-up disk")
        emulator = self.start(original)
        copy = emulator.disks[8]
        self.assertNotEqual(copy, original)
        self.assertTrue(copy.endswith(".g64"))
        with open(copy, "ab") as file:                              # as if the game had written to it
            file.write(b", changed")
        emulator.detach(save=self.path("saved.g64"))
        with open(self.path("saved.g64"), "rb") as file:
            self.assertEqual(file.read(), b"made-up disk, changed")
        with open(original, "rb") as file:
            self.assertEqual(file.read(), b"made-up disk")
        with self.assertRaisesRegex(EmulatorError, "no disk"):
            emulator.detach()
        emulator.attach(original)
        self.assertNotEqual(emulator.disks[8], copy)
        with self.assertRaises(OSError):
            emulator.attach(self.path("missing.g64"))

    def note(self, name):
        with open(self.path(name + ".json"), encoding="utf-8") as file:
            return json.load(file)

    def test_snapshot(self):
        emulator = self.start(self.path("game.g64", b"made-up disk"))
        emulator.run(3)
        emulator.run(4)
        emulator.press("A")
        emulator.joystick("up")
        emulator.save(self.path("one.vsf"), "before the door")
        note = self.note("one.vsf")
        self.assertEqual((note["comment"], note["frame"], note["changed_by_hand"], note["model"]),
                         ("before the door", 7, False, "ntsc"))
        self.assertEqual((note["keys_held"], note["joysticks"]), (["A"], {"2": ["up"]}))
        self.assertEqual([step.split(",")[0] for step in note["steps"]],
                         ["power on", "disk in drive 8: game.g64", "run 7 frames", "press A", "joystick 2: up"])
        self.assertNotIn(self.folder, json.dumps(note))             # no folder names, which may be private
        state = emulator.memory(), emulator.registers(), emulator.cycles()
        emulator.run(5)
        later = emulator.memory(), emulator.registers(), emulator.cycles()

        for target in (emulator, self.start()):
            target.run(1)
            target.press("B")
            target.joystick("fire", port=1)
            self.assertEqual(target.load(self.path("one.vsf")), note)
            self.assertEqual((target.memory(), target.registers(), target.cycles()), state)
            self.assertEqual((target.frame, target.changed_by_hand), (7, False))
            target.write(0xDC00, b"\x00")
            self.assertEqual(target.read(0xDC01), b"\xfb")          # A is held again, and B is not
            target.load(self.path("one.vsf"))
            target.run(5)
            self.assertEqual((target.memory(), target.registers(), target.cycles()), later)

    def test_changed_by_hand(self):
        emulator = self.start()
        emulator.set_registers(a=1)
        emulator.save(self.path("a.vsf"))
        other = self.start()
        other.command("vice_ping")
        other.save(self.path("b.vsf"))
        other.load(self.path("a.vsf"))
        other.run(1)
        other.save(self.path("c.vsf"))                              # what it was made from was changed
        self.assertEqual([self.note(f"{name}.vsf")["changed_by_hand"] for name in "abc"], [True, None, True])
        self.assertIn("load snapshot a.vsf", self.note("c.vsf")["steps"][0])
        os.unlink(self.path("a.vsf.json"))
        self.assertIsNone(other.load(self.path("a.vsf")))
        self.assertIsNone(other.changed_by_hand)
        other.write(5, b"\1")
        self.assertIs(other.changed_by_hand, True)

    def test_snapshots_that_do_not_fit(self):
        emulator = self.start()
        emulator.save(self.path("a.vsf"))
        with self.assertRaisesRegex(EmulatorError, "already exists"):
            emulator.save(self.path("a.vsf"))
        emulator.save(self.path("a.vsf"), overwrite=True)
        with self.assertRaisesRegex(EmulatorError, "model ntsc"):
            self.start(model="pal").load(self.path("a.vsf"))
        shutil.copyfile(self.path("a.vsf.json"), self.path("b.vsf.json"))
        self.path("b.vsf", b"another file")
        with self.assertRaisesRegex(EmulatorError, "written for another file"):
            emulator.load(self.path("b.vsf"))
        for contents in (b"{}", b"[1]", b"\xff"):
            self.path("b.vsf.json", contents)
            with self.subTest(contents), self.assertRaisesRegex(EmulatorError, "not a note"):
                emulator.load(self.path("b.vsf"))
        self.assertEqual(emulator.run(1).reason, "frames")

    def test_long_history(self):
        emulator = self.start()
        for number in range(module.STEPS + 50):
            emulator._step(f"made-up step {number}")
        emulator.save(self.path("a.vsf"))
        note = self.note("a.vsf")
        self.assertEqual((len(note["steps"]), note["earlier_steps_left_out"]), (module.STEPS, 51))

    def test_picture(self):
        emulator = self.start()
        data = emulator.picture(self.path("a.png"))
        self.assertTrue(data.startswith(b"\x89PNG"))
        with open(self.path("a.png"), "rb") as file:
            self.assertEqual(file.read(), data)
        with self.assertRaisesRegex(Exception, "already exists"):
            emulator.picture(self.path("a.png"))
        emulator.write(0xD020, b"\5")
        self.assertNotEqual(emulator.picture(), data)


class CommandLine(WithFolder):
    def run_it(self, *words):
        self.path("test.ini", f"[emulator]\nprogram = {ROOT}/tests/fakevice.py\ndisplay = none\n".encode())
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            status = module.main([self.path("test.ini"), *words])
        return status, output.getvalue(), errors.getvalue()

    def test_in_the_order_given(self):
        snapshot, picture = self.path("a.vsf"), self.path("a.png")
        status, output, errors = self.run_it("--frames", "5", "--until", "fce8", "--save", snapshot, "--frames", "2",
                                             "--picture", picture, "--show", "fce2-fce4", "--load", snapshot)
        self.assertEqual((status, errors), (0, ""))
        lines = output.splitlines()
        self.assertRegex(lines[0], r"^5 frames, ended by: frames, at \$fce[68]$")
        self.assertRegex(lines[1], r"^\d frames?, ended by: address, at \$fce8$")
        self.assertEqual(lines[5][:15], "fce2: a2 ff 78 ")
        self.assertIn("changed by hand: no", lines[6])
        self.assertTrue(lines[7].startswith("pc=fce8 a=00 x=ff "))
        self.assertTrue(os.path.exists(picture))

    def test_errors(self):
        status, output, errors = self.run_it("--most", "3", "--until", "c000", "--frames", "5")
        self.assertEqual((status, errors), (1, "error: the program did not get to $c000\n"))
        self.assertEqual(len(output.splitlines()), 1)
        self.assertEqual(self.run_it("--disk", self.path("missing.g64"))[0], 1)
        with self.assertRaises(SystemExit):
            self.run_it("--frames", "0")


class TheStandIn(unittest.TestCase):
    """The machine alone, as other tests may use it."""

    def test_in_one_process(self):
        fake = FakeVice()
        seen = []
        fake.on_frame = lambda machine: seen.append(machine.frame)
        self.assertEqual(fake("vice_frame_advance", frames=3)["frames"], 3)
        self.assertEqual(seen, [1, 2, 3])
        self.assertEqual(fake("vice_memory_read", address=RESET, size=3)["data_hex"], PROGRAM[:3].hex())
        with self.assertRaises(Refused):
            fake("vice_autostart")


if __name__ == "__main__":
    unittest.main()
