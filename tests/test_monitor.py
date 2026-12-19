"""c64re.monitor, against the stand-in in tests/fakemonitor.py, and against real ones if their paths are given.

    C64RE_VICE=/path/to/vice-mcp/x64sc C64RE_PLAIN_VICE=/path/to/bin/x64sc python3 -m unittest

The real tests run only when C64RE_VICE, the VICE with the add-on, is given: they compare the two, and use that one as an
ordinary VICE too. C64RE_PLAIN_VICE is an ordinary VICE, which may be without a window.
"""
import contextlib
import io
import os
import signal
import socket
import struct
import subprocess
import sys
import time
import unittest
from unittest import mock

from c64re import monitor as module
from c64re.emulator import Emulator
from c64re.monitor import Config, EmulatorError, Monitor, NoAnswer
from tests.fakemonitor import config
from tests.fakevice import PROGRAM, RESET
from tests.fakevice import config as emulator_config
from tests.test_emulator import (ROOT, SLOW_LOOP, WithFolder, breakpoint_where_it_stands, is_listening, is_running,
                                 steps_after_any_stop, wait_for)
from tests.test_vice import VICE, WithVice

PLAIN_VICE = os.environ.get("C64RE_PLAIN_VICE")


class WithMonitor(WithFolder):
    def start(self, disk=None, **entries):
        monitor = Monitor.start(config(**entries), disk)
        self.addCleanup(monitor.close)
        return monitor

    def own(self, *words):
        """A stand-in that the user started. Returns its port and its process."""
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        process = subprocess.Popen([sys.executable, os.path.join(ROOT, "tests", "fakemonitor.py"), "-binarymonitoraddress",
                                    f"ip4://127.0.0.1:{port}", *words])
        self.addCleanup(lambda: (process.kill(), process.wait()))
        self.assertTrue(wait_for(lambda: is_listening(port)))
        return port, process


class StartAndStop(WithMonitor):
    def test_a_private_one(self):
        with Monitor.start(config(folder=self.folder)) as monitor:
            self.assertEqual(monitor.registers(), (RESET + 2, 0, 0xFF, 0, 0, 1, 0, 0, 1, 0, 0))
            pid = monitor.pid
            self.assertTrue(is_running(pid))
            self.assertEqual(len(os.listdir(self.folder)), 1)
        self.assertFalse(is_running(pid))
        self.assertEqual(os.listdir(self.folder), [])
        monitor.close()
        with self.assertRaisesRegex(EmulatorError, "cannot be used any more"):
            monitor.registers()

    def test_it_does_not_start(self):
        work = self.path("work")
        for fault, entries, message in (
                ("nostart", {}, "status 1; its last messages:\n  made-up reason"),
                ("deaf", {"start_limit": 0.5}, "did not answer on port"),
                ("stranger", {"ports": (6790, 6790)}, "port 6790 is taken by another program"),
                ("garbage:51", {"ports": (6790, 6790)}, "port 6790 is taken by another program"),
                ("die:51", {}, "ended at the start, with status 3"),
                ("refuse:83", {}, "command \\$83: VICE refused it: it failed"),
                ("dierun", {}, None),
                (None, {"program": self.path("missing")}, "no such program")):
            with self.subTest(fault=fault, entries=entries):
                if message is None:
                    with self.assertRaisesRegex(EmulatorError, "the emulator ended by itself, with status 3"):
                        with Monitor.start(config(fault, folder=work)) as monitor:
                            monitor.run(50)
                else:
                    with self.assertRaisesRegex(EmulatorError, message):
                        if "program" in entries:
                            Monitor.start(Config(**entries))
                        Monitor.start(config(fault, folder=work, **entries))
                self.assertFalse(os.path.exists(work) and os.listdir(work))

    def test_one_that_you_started(self):
        port, process = self.own()
        with Monitor(port) as monitor:
            self.assertIsNone(monitor.pid)
            monitor.breakpoint(RESET + 6)
            self.assertEqual(monitor.run(3).reason, "breakpoint")
        self.assertIsNone(process.poll())                           # it goes on, and nothing is left behind in it
        with Monitor(port) as monitor:
            self.assertGreater(int.from_bytes(monitor.read(0xFB, 2), "little"), 0)
            self.assertEqual(monitor.run(2).reason, "frames")
        with self.assertRaisesRegex(EmulatorError, "cannot be used any more"):
            monitor.read(0)

    def there(self, port):
        """The breakpoints in a VICE: where each begins, and whether it is switched on."""
        connection = module._Connection(port, 10)
        try:
            entries = connection.call(module.LIST)
            connection.call(module.GO_ON)
            return [(int.from_bytes(entry[5:7], "little"), bool(entry[10])) for entry in entries]
        finally:
            connection.close()

    def leave_nothing(self, port):
        """Nothing that a Monitor made is left in a VICE, however the `with` block ends."""
        connection = module._Connection(port, 10)                   # the user's own breakpoint, which stays
        connection.call(module.ADD, struct.pack("<HHBBBBB", 0xC123, 0xC123, True, True, 4, False, 0))
        connection.call(module.GO_ON)
        connection.close()
        with Monitor(port) as monitor:                              # line breakpoints, and then others
            monitor.run(1)
            monitor.breakpoint(0xC200)
            removed = monitor.breakpoint(0xC300)
            monitor.run_to(0xC400, frames=1)
            monitor.remove_breakpoint(removed)
        self.assertEqual(self.there(port), [(0xC123, True)])

        def ctrl_c(*_):
            raise KeyboardInterrupt

        self.addCleanup(signal.signal, signal.SIGALRM, signal.signal(signal.SIGALRM, ctrl_c))
        for run in (lambda monitor: monitor.run(10 ** 8), lambda monitor: monitor.run_to(0xC400, 10 ** 8),
                    lambda monitor: monitor.resume()):
            with self.assertRaises(KeyboardInterrupt), Monitor(port) as monitor:
                monitor.breakpoint(0xC200)
                signal.setitimer(signal.ITIMER_REAL, 0.3)
                run(monitor)
            self.assertEqual(self.there(port), [(0xC123, True)])
        original = module._Connection.call

        def interrupted(connection, command, *rest):                # Ctrl-C before the number of a new one is known
            answer = original(connection, command, *rest)
            if command == module.ADD:
                connection._lost = "it was interrupted"
                raise KeyboardInterrupt
            return answer

        with self.assertRaises(KeyboardInterrupt), mock.patch.object(module._Connection, "call", interrupted):
            with Monitor(port) as monitor:
                monitor.breakpoint(0xC123)                          # at the same place as the user's
        self.assertEqual(self.there(port), [(0xC123, True)])
        with Monitor(port) as monitor:
            self.assertEqual(monitor.run(2).reason, "frames")

    def test_nothing_is_left_in_one_that_you_started(self):
        port, process = self.own()
        self.leave_nothing(port)
        self.assertIsNone(process.poll())

    def test_it_hangs_after_ctrl_c(self):
        """If the breakpoints cannot be taken out, Ctrl-C still arrives, with a warning."""
        port, _ = self.own("-fakefault", "hang:13")
        with mock.patch.object(module, "LAST_LIMIT", 0.2), self.assertWarnsRegex(RuntimeWarning, "may be left in your VICE"):
            with self.assertRaises(KeyboardInterrupt), Monitor(port) as monitor:
                monitor.breakpoint(0xC200)
                monitor._connection._lost = "a run was interrupted"
                raise KeyboardInterrupt

    def test_nobody_or_somebody_else_is_there(self):
        with socket.socket() as other:
            other.bind(("127.0.0.1", 0))
            port = other.getsockname()[1]
            with self.assertRaisesRegex(EmulatorError, f"no VICE with a binary monitor on port {port}"):
                Monitor(port)
            other.listen()
            with mock.patch.object(module, "ANSWER_LIMIT", 0.2), self.assertRaisesRegex(NoAnswer, "nothing came within"):
                Monitor(port)

    def test_another_model(self):
        port, _ = self.own("-fakeother")
        with Monitor(port) as monitor:
            with self.assertRaisesRegex(EmulatorError, "frames of this model cannot be counted"):
                monitor.run()
            self.assertEqual(monitor.resume(0.05).reason, "time")
            monitor.step()


class Faults(WithMonitor):
    def test_no_answer(self):
        monitor = self.start(fault="hang:02", answer_limit=0.5)
        with self.assertRaisesRegex(NoAnswer, "no answer to writing: nothing came.*not known whether it was carried out"):
            monitor.write(0xC000, b"\1")
        with self.assertRaisesRegex(EmulatorError, "cannot be used any more: there was no answer to writing"):
            monitor.read(0xC000)

    def test_nonsense(self):
        with self.assertRaisesRegex(NoAnswer, "not the binary monitor"):
            self.start(fault="garbage:02").write(0xC000, b"\1")

    def test_an_error(self):
        monitor = self.start(fault="refuse:02")
        with self.assertRaisesRegex(EmulatorError, "writing: VICE refused it: it failed") as caught:
            monitor.write(0xC000, b"\1")
        self.assertNotIsInstance(caught.exception, NoAnswer)
        self.assertEqual(monitor.read(0xC000), b"\0")               # and it goes on

    def test_it_dies(self):
        with self.assertRaisesRegex(EmulatorError, "ended by itself, with status 3"):
            self.start(fault="die:02").write(0xC000, b"\1")
        monitor = self.start()
        os.kill(monitor.pid, signal.SIGKILL)
        with self.assertRaisesRegex(EmulatorError, "ended by itself"):
            monitor.resume(5)
        port, process = self.own()
        monitor = Monitor(port)
        process.kill()
        with self.assertRaises(EmulatorError):
            monitor.run(5)
        monitor.close()                                             # no error


class Using(WithMonitor):
    def test_frames_are_those_of_the_emulator(self):
        for model in ("ntsc", "pal"):
            with self.subTest(model), Emulator(emulator_config(model=model)) as emulator:
                monitor = self.start(model=model)
                for frames in (1, 1, 7, 40):
                    self.assertEqual(monitor.run(frames)[:3], emulator.run(frames)[:3])
                    self.assertEqual((monitor.registers(), monitor.memory()), (emulator.registers(), emulator.memory()))
                for machine in (monitor, emulator):
                    self.loop(machine, SLOW_LOOP)
                for address, frames in ((0xC000, 10), (0xC000, 1), (0xC000, 1), (RESET, 2)):
                    self.assertEqual(monitor.run_to(address, frames), emulator.run_to(address, frames))
                self.assertEqual((monitor.run(1), monitor.memory()), (emulator.run(1), emulator.memory()))

    def test_breakpoints(self):
        monitor = self.start()
        self.loop(monitor)
        run, read = monitor.breakpoint(0xC003), monitor.breakpoint(0xFB, on="read")
        write, both = monitor.breakpoint(0x1F00, 0x20FF, on="write"), monitor.breakpoint(0x2000, on="read write")
        self.assertEqual(monitor.run(5), ("breakpoint", 0, 0xC003, (run,)))
        self.assertEqual(monitor.resume(), ("breakpoint", 0, 0xC005, (read,)))
        self.assertEqual(monitor.run(5), ("breakpoint", 0, 0xC008, (write, both)))
        self.assertEqual(monitor.step(3).pc, 0xC005)                # past two breakpoints
        for number in (read, write, both):
            monitor.remove_breakpoint(number)
        self.assertEqual(monitor.run_to(0xC003), ("address", 0, 0xC003, (run,)))
        monitor.remove_breakpoint(run)
        self.assertEqual(monitor.run(5)[:2], ("frames", 5))
        number = monitor.breakpoint(0xC003, condition="RL == $20")
        self.assertEqual(monitor.run(5).breakpoints, (number,))
        for wrong, message in (({"address": 5, "last": 4}, "not a range"), ({"address": 5, "on": "jump"}, "is not made of"),
                               ({"address": 5, "condition": "?"}, "the condition '\\?'"),
                               ({"address": 5, "condition": "A" * 300}, "too long")):
            with self.subTest(wrong), self.assertRaisesRegex(EmulatorError, message):
                monitor.breakpoint(**wrong)
        with self.assertRaisesRegex(EmulatorError, "no breakpoint 99"):
            monitor.remove_breakpoint(99)

    def test_a_breakpoint_where_it_stands(self):
        """As in c64re.emulator: the instruction where the machine stands runs first, whatever stopped it there."""
        monitor = self.start()
        monitor.run(1)
        breakpoint_where_it_stands(self, monitor)

    def test_steps_after_any_stop(self):
        monitor = self.start()
        monitor.run(1)
        steps_after_any_stop(self, monitor)

    def test_a_frame_that_ends_in_the_first_instruction(self):
        """And the frame counts if it ends with that instruction."""
        with Emulator(emulator_config()) as emulator:
            monitor = self.start()
            for machine in (monitor, emulator):
                machine.run(1)
                machine.write(0x0800, b"\xea" * 9000 + bytes.fromhex("4c282b"))     # nop, longer than a frame; jmp *
            for frames in (1, 3):
                with self.subTest(frames=frames):
                    for machine in (monitor, emulator):
                        machine.set_registers(pc=0x0800)
                    cycles, frame, end = emulator.cycles(), 17095, 12 * 65         # frames end at line 12
                    steps = ((cycles - end) // frame * frame + frame + end - cycles - 1) // 2
                    for machine in (monitor, emulator):
                        self.assertEqual(machine.run_to(0x0800 + steps).reason, "address")
                    number = monitor.breakpoint(monitor.registers().pc)
                    self.assertEqual(monitor.run(frames), emulator.run(frames))
                    self.assertEqual(monitor.registers(), emulator.registers())
                    monitor.remove_breakpoint(number)

    def test_time_limit(self):
        monitor = self.start()
        ended = monitor.run(100000, seconds=0.3)
        self.assertEqual(ended.reason, "time")
        self.assertTrue(0 < ended.frames < 100000)
        self.assertEqual(monitor.resume(0.1).reason, "time")
        self.assertEqual(monitor.run(2).reason, "frames")
        for wrong in (0, 1.5):
            with self.assertRaises(EmulatorError):
                monitor.run(wrong)
            with self.assertRaises(EmulatorError):
                monitor.step(wrong)

    def test_memory_and_registers(self):
        monitor = self.start()
        monitor.write(0xCFFE, b"\1\2\3\4")
        self.assertEqual((monitor.read(0xCFFE, 4), monitor.read(0xCFFE, 4, "ram")), (b"\1\2\3\4", b"\1\2\0\0"))
        monitor.write(0xD000, b"\5", "ram")
        self.assertEqual((monitor.read(0xD000), monitor.memory()[0xD000]), (b"\3", 5))
        self.assertEqual(monitor.read(RESET, len(PROGRAM), "rom"), PROGRAM)
        self.assertEqual(len(monitor.memory()), 65536)
        for wrong in (lambda: monitor.read(0xFFFF, 2), lambda: monitor.read(0, 0), lambda: monitor.read(0, 1, "disk"),
                      lambda: monitor.write(0xE000, b"\1", "rom"), lambda: monitor.write(0, b"")):
            with self.assertRaises(EmulatorError):
                wrong()
        monitor.set_registers(pc=0xC123, a=1, x=2, y=3, sp=4, n=0, v=1, d=1, i=0, z=1, c=1)
        self.assertEqual(monitor.registers(), (0xC123, 1, 2, 3, 4, 0, 1, 1, 0, 1, 1))
        monitor.set_registers(z=0)
        self.assertEqual(monitor.registers(), (0xC123, 1, 2, 3, 4, 0, 1, 1, 0, 0, 1))
        for wrong in ({"b": 1}, {"a": 256}, {"c": 2}):
            with self.subTest(wrong), self.assertRaises(EmulatorError):
                monitor.set_registers(**wrong)
        monitor.reset()
        self.assertEqual((monitor.registers().pc, monitor.read(0xCFFE)), (RESET + 2, b"\0"))
        monitor.type("run\n")
        self.assertEqual(monitor.read(0x0277, 4), b"RUN\r")
        for wrong in ("", "ä", "a" * 256):
            with self.assertRaises(EmulatorError):
                monitor.type(wrong)


class CommandLine(WithMonitor):
    def run_it(self, *words):
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            status = module.main(list(words))
        return status, output.getvalue(), errors.getvalue()

    def test_private_and_own(self):
        ini = self.path("test.ini", f"[emulator]\nprogram = {ROOT}/tests/fakemonitor.py\ndisplay = none\n".encode())
        status, output, errors = self.run_it("--config", ini, "--frames", "3", "--show", "fce2-fce4", "--save",
                                             self.path("ram.bin"))
        self.assertEqual((status, errors), (0, ""))
        lines = output.splitlines()
        self.assertRegex(lines[0], r"^3 frames, ended by: frames, at \$fce")
        self.assertEqual(lines[1][:15], "fce2: a2 ff 78 ")
        self.assertTrue(lines[3].startswith("pc=fce"))
        self.assertEqual(os.path.getsize(self.path("ram.bin")), 65536)
        port, process = self.own()
        status, output, _ = self.run_it("--port", str(port), "--until", "fce8")
        self.assertEqual((status, output.splitlines()[-1][:7]), (0, "pc=fce8"))
        status, _, errors = self.run_it("--port", str(port), "--until", "c000", "--frames", "2")
        self.assertEqual((status, errors), (1, "error: the program did not get to $c000\n"))
        self.assertEqual(self.run_it("--disk", "x.g64")[0], 1)
        for frames in ("0", "-5", "x"):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                self.run_it("--port", str(port), "--frames", frames)
        self.assertIsNone(process.poll())


class WithRealOnes(WithVice):
    """An ordinary VICE against the one with the add-on, after the same programs."""

    def compare(self, program, display):
        code = bytes.fromhex("ee2004 d0fb ee2104 a5a2 8d2204 48 68 4c00c0")     # counts on the screen, with interrupts on
        for model in ("ntsc", "pal"):
            disk = self.disk(f"{model}.g64")
            settings = Config(program, model=model, display=display, folder=self.work, ports=(6900, 6999))
            with self.subTest(model), Monitor.start(settings, disk) as monitor, self.start(disk, model=model) as emulator:
                def same(step):
                    self.assertEqual(monitor.registers(), emulator.registers(), step)
                    self.assertEqual(monitor.memory(), emulator.memory(), step)
                    for bank in ("cpu", "io", "rom"):
                        self.assertEqual(monitor.read(0xA000, 0x6000, bank), emulator.read(0xA000, 0x6000, bank), step)

                for frames in (1, 1, 148):
                    self.assertEqual(monitor.run(frames), emulator.run(frames))
                    same(f"{frames} frames")
                for machine in (monitor, emulator):
                    machine.write(0xC000, code)
                    machine.write(0xD020, b"\3")
                    machine.write(0xD020, b"\7", "ram")
                    machine.write(0xE000, b"\x55")
                    machine.set_registers(pc=0xC000, a=1, c=1)
                self.assertEqual(monitor.run(37), emulator.run(37))
                same("a program")
                self.assertEqual(monitor.run_to(0xC008), emulator.run_to(0xC008))
                self.assertEqual(monitor.step(7), emulator.step(7))
                for address, on in ((0xA2, "write"), (0x0421, "read"), (0xEA31, "run")):
                    one, other = monitor.breakpoint(address, on=on), emulator.breakpoint(address, on=on)
                    self.assertEqual(monitor.run(3)[:3], emulator.run(3)[:3])
                    same(on)
                    monitor.remove_breakpoint(one)
                    emulator.remove_breakpoint(other)
                self.assertEqual(monitor.run(2), emulator.run(2))
                same("the end of the same picture")
                number = monitor.breakpoint(0xC000, 0xC010, condition="(A == $05) && (RL > $80)")
                self.assertEqual(monitor.run(300).breakpoints, (number,))
                self.assertEqual(monitor.registers().a, 5)
                monitor.remove_breakpoint(number)
                monitor.reset()
                monitor.run(150)
                monitor.type('load"long",8,1\n')
                monitor.run(400)
                self.assertNotEqual(monitor.read(0x2000, 256), bytes(256))
                self.assertEqual(monitor.resume(0.2).reason, "time")

    @unittest.skipUnless(PLAIN_VICE, "set C64RE_PLAIN_VICE to the path of an ordinary x64sc")
    def test_an_ordinary_one(self):
        self.compare(PLAIN_VICE, os.environ.get("C64RE_PLAIN_DISPLAY", "virtual"))

    def test_the_other_one_as_an_ordinary_one(self):
        self.compare(VICE, "virtual")

    def test_nothing_is_left_in_one_that_you_started(self):
        for program in filter(None, (PLAIN_VICE, VICE)):
            with self.subTest(program):
                # A private one, but used like one that somebody else started
                display = os.environ.get("C64RE_PLAIN_DISPLAY", "virtual") if program == PLAIN_VICE else "virtual"
                vice = module._PlainVice(Config(program, display=display, folder=self.work, ports=(6900, 6999)), None)
                try:
                    vice.connection.call(module.GO_ON)
                    vice.connection.close()
                    StartAndStop.leave_nothing(self, vice.port)
                finally:
                    vice.stop()

    there = StartAndStop.there

    def test_a_breakpoint_where_it_stands(self):
        for program in filter(None, (PLAIN_VICE, VICE)):
            display = os.environ.get("C64RE_PLAIN_DISPLAY", "virtual") if program == PLAIN_VICE else "virtual"
            with self.subTest(program), Monitor.start(Config(program, display=display, folder=self.work,
                                                             ports=(6900, 6999))) as monitor:
                monitor.run(150)
                breakpoint_where_it_stands(self, monitor)
                steps_after_any_stop(self, monitor)

    def test_writes_to_the_ram_when_the_switch_is_made_of_inputs(self):
        """VICE's own banks reach the RAM and the chips, whatever $00 and $01 hold."""
        for program in filter(None, (PLAIN_VICE, VICE)):
            display = os.environ.get("C64RE_PLAIN_DISPLAY", "virtual") if program == PLAIN_VICE else "virtual"
            with self.subTest(program), Monitor.start(Config(program, display=display, folder=self.work,
                                                             ports=(6900, 6999))) as monitor:
                monitor.run(150)
                monitor.write(0, b"\x28")
                monitor.write(1, b"\x30")
                ram, io = monitor.read(0xD021, 2, "ram"), monitor.read(0xD021, 2, "io")
                monitor.write(0xD021, b"\x07", "ram")
                monitor.write(0xD022, b"\x08", "io")
                self.assertEqual(monitor.read(0xD021, 2, "ram"), b"\x07" + ram[1:])
                self.assertEqual(monitor.read(0xD021, 2, "io")[0] & 15, io[0] & 15)
                self.assertEqual(monitor.read(0xD022, 1, "io")[0] & 15, 8)
                self.assertEqual(monitor.read(0, 2), b"\x28\x37")

    def test_it_dies(self):
        with Monitor.start(Config(VICE, folder=self.work, ports=(6900, 6999))) as monitor:
            os.kill(monitor.pid, signal.SIGKILL)
            time.sleep(0.1)
            with self.assertRaisesRegex(EmulatorError, "ended"):
                monitor.run(100)


if __name__ == "__main__":
    unittest.main()
