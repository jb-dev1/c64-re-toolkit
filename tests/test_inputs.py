"""c64re.inputs, against the stand-in for VICE in tests/fakevice.py, and against the real one if its path is given."""
import contextlib
import hashlib
import io
import os
import unittest
from unittest import mock

from c64re import inputs as module
from c64re.emulator import EmulatorError
from c64re.inputs import Replay, ReplayError, Script, check, fingerprints
from c64re.testdisk import example_disk
from tests.fakevice import config
from tests.test_emulator import ROOT, WithFolder
from tests.test_vice import WithVice, state

EXAMPLE = os.path.join(ROOT, "examples", "inputs.txt")
# The machine's own program counts in $fb and $fc. This one, for $c000, counts in $2000 how often the A key is seen:
# lda #$fd, sta $dc00, lda $dc01, cmp #$fb, bne +3, inc $2000, jmp $c000
KEY_LOOP = bytes.fromhex("a9fd 8d00dc ad01dc c9fb d003 ee0020 4c00c0")
# Waits about 19 frames in NTSC and then jams the processor: lda #255, sta $fb, ldx #0, dex, bne -3, dec $fb, bne -9, and $02
JAMMING = bytes.fromhex("a9ff 85fb a200 ca d0fd c6fb d0f7 02")


def frame_of_the_jam(replay):
    """Play frame after frame, until the processor stands on the opcode $02."""
    emulator = replay.emulator
    while emulator.read(emulator.registers().pc) != b"\x02":
        replay.play_to(replay.frame + 1)
    return replay.frame


def script_of(last=200, **entries):
    script = Script(**entries)
    script.end(last)
    return script


class Scripts(WithFolder):
    def test_made_in_python(self):
        disk = self.path("one.g64", b"made up")
        digest = hashlib.sha256(b"made up").hexdigest()
        script = Script("pal")
        script.disk("side-1", disk)
        script.insert(0, "side-1")
        self.assertEqual(script.type(150, '?"a\n'), 174)
        self.assertEqual(script.tap(200, "f1", hold=10, after=5), 215)
        script.joystick(190, "up", "fire")                          # frames can come in any order
        script.joystick(195, port=1)
        script.insert(190, "side-1", 9)
        script.eject(191)
        script.end(300)
        expected = ("c64re-inputs 1\nmodel pal\nstart power-on\n" f"disk side-1 {digest}\n" "0 insert side-1\n"
                    "150 press LSHIFT /\n153 release LSHIFT /\n156 press LSHIFT 2\n159 release LSHIFT 2\n162 press A\n"
                    "165 release A\n168 press RETURN\n171 release RETURN\n190 joystick 2 up fire\n190 insert side-1 9\n"
                    "191 eject\n195 joystick 1\n200 press F1\n210 release F1\n300 end\n")
        self.assertEqual(script.text(), expected)
        script.save(self.path("script.txt"))
        again = Script.load(self.path("script.txt"))
        self.assertEqual((again.text(), again.events, again.model), (expected, script.events, "pal"))
        with self.assertRaisesRegex(Exception, "already exists"):
            script.save(self.path("script.txt"))

    def test_from_a_snapshot(self):
        script = script_of(snapshot=self.path("a.vsf", b"made up"))
        self.assertIn(f"start snapshot {hashlib.sha256(b'made up').hexdigest()}\n", script.text())
        self.assertEqual(Script.parse(script.text()).snapshot, script.snapshot)

    def test_mistakes_in_python(self):
        script = Script()
        for wrong, message in ((lambda: script.press(-1, "A"), "not a frame"), (lambda: script.press(1.5, "A"), "not a frame"),
                               (lambda: script.press(1, "F2"), "no key 'F2'"), (lambda: script.press(1), "no key is given"),
                               (lambda: script.insert(1, "x"), "no disk with the name 'x'"),
                               (lambda: script.eject(1, 7), "not a drive"),
                               (lambda: script.joystick(1, "away"), "not a joystick"),
                               (lambda: script.tap(1, "A", hold=0), "cannot hold"),
                               (lambda: script.type(1, "ä"), "cannot type"),
                               (lambda: script.type(1, "AA", hold=1, after=0), "a key typed twice"),
                               (lambda: script.add(1, "jump"), "not one of"),
                               (lambda: script.disk("a b", EXAMPLE), "cannot be the name"),
                               (lambda: script.end(0), "not a frame for the end"), (script.text, "no end"),
                               (lambda: Script("c128"), "not one of ntsc, pal")):
            with self.subTest(message), self.assertRaisesRegex(EmulatorError, message):
                wrong()
        script.press(50, "A")
        with self.assertRaisesRegex(ReplayError, "frame 50 is after the end"):
            script.end(49)
        for wrong in ("x", None, 2.0):
            with self.assertRaisesRegex(ReplayError, "not a frame for the end"):
                script.end(wrong)
        script.end(50)
        with self.assertRaisesRegex(ReplayError, "after the end, at frame 50"):
            script.release(51, "A")

    def test_mistakes_in_a_file(self):
        digest = "0" * 64
        start = "c64re-inputs 1\nmodel ntsc\nstart power-on\n"
        for text, message in (
                ("", "must start with"), ("c64re-inputs 2\n", "must start with"),
                (start, "missing: end"), ("c64re-inputs 1\n5 end\n", "missing: model, start"),
                (start + "start power-on\n", "line 4: a second line for \"start\""),
                (start + "5 end\n6 end\n", "line 5: a second line for \"end\""),
                (start + "5 end\n6 press A\n", "line 5: press at frame 6 is after the end"),
                (start + "5 press a\n", "line 4: there is no key 'a'"), (start + "\n5\n", "line 5: '' is not one of"),
                (start + "x end\n", "not a frame: x"), (start + "-5 press A\n", "cannot understand"),
                (start + "disk one 1234\n", "cannot understand"), (start + "0 insert one\n", "no disk with the name"),
                (start + f"disk one {digest}\ndisk one {digest}\n", "two disks with the name one"),
                (start.replace("power-on", "later"), "line 3: cannot understand"),
                (start.replace("ntsc", "c128"), "line 2: cannot understand")):
            with self.subTest(text), self.assertRaisesRegex(ReplayError, message):
                Script.load(self.path("bad.txt", text.encode()))
        with self.assertRaisesRegex(ReplayError, "not a script"):
            Script.load(self.path("bad.txt", b"\xff\x00"))

    def test_the_example(self):
        script = Script.load(EXAMPLE)
        self.assertEqual((script.model, script.last, len(script.events)), ("ntsc", 520, 31))
        example_disk().save(self.path("example.g64"))
        with open(self.path("example.g64"), "rb") as file:
            self.assertEqual(script.disks, {"example": hashlib.sha256(file.read()).hexdigest()})
        same = Script()
        same.disk("example", self.path("example.g64"))
        same.insert(0, "example")
        same.end(same.type(same.type(150, 'LOAD"$",8\n') + 250, "LIST\n") + 30)
        self.assertEqual(same.text(), script.text())


class Playing(WithFolder):
    def start_from(self, code=KEY_LOOP):
        """A snapshot of a machine that runs a made-up loop."""
        emulator = self.start()
        emulator.run(3)
        self.loop(emulator, code)
        emulator.save(self.path("loop.vsf"), overwrite=True)
        emulator.stop()
        return self.path("loop.vsf")

    def test_at_the_right_frames(self):
        """The same as by hand, and the number of times that the key is seen shows that it was held for 20 frames."""
        snapshot = self.start_from()
        script = Script(snapshot=snapshot)
        script.tap(10, "A", hold=20)
        script.end(50)
        with Replay(config(), script, snapshot=snapshot) as replay:
            seen = []
            replay.play(every=5, look=lambda r: seen.append((r.frame, r.emulator.read(0x2000)[0])))
            self.assertEqual([frame for frame, _ in seen], list(range(0, 51, 5)))
            counts = [count for _, count in seen]
            self.assertEqual((counts[:3], len(set(counts[2:7])), len(set(counts[7:]))), ([0, 0, 0], 5, 1))
            self.assertEqual(replay.emulator.frame, 53)
            by_hand = self.start()
            by_hand.load(snapshot)
            by_hand.run(10)
            by_hand.press("A")
            by_hand.run(20)
            by_hand.release("A")
            by_hand.run(20)
            self.assertEqual((by_hand.memory(), by_hand.cycles()), (replay.emulator.memory(), replay.emulator.cycles()))
            self.assertEqual(fingerprints(by_hand), fingerprints(replay.emulator))

    def test_disks_and_joystick(self):
        one, two = self.path("one.g64", b"one"), self.path("two.g64", b"two")
        script = Script("pal")
        script.disk("one", one)
        script.disk("two", two)
        script.insert(0, "one")
        script.insert(0, "two", 9)
        script.insert(20, "two")
        script.eject(30, 9)
        script.joystick(30, "left", "fire")
        script.end(30)                                              # what is written for the last frame happens too
        with Replay(config(), script, {"one": one, "two": two}) as replay:
            emulator = replay.emulator
            self.assertEqual((emulator.config.model, sorted(emulator.disks)), ("pal", [8]))     # there at power-on
            replay.play_to(10)
            self.assertEqual(sorted(emulator.disks), [8, 9])
            replay.play()
            self.assertEqual(sorted(emulator.disks), [8])
            with open(emulator.disks[8], "rb") as file:
                self.assertEqual(file.read(), b"two")
            emulator.save(self.path("end.vsf"))
            with open(self.path("end.vsf.json"), encoding="utf-8") as file:
                self.assertIn('"joystick 2: left fire"', file.read())

    def test_the_wrong_files(self):
        disk, other = self.path("one.g64", b"one"), self.path("other.g64", b"other")
        script = Script()
        script.disk("one", disk)
        script.insert(0, "one")
        script.end(5)
        log = self.path("log")
        for files, message in ((({"one": other},), "is not the disk one that the script was made with"),
                               (({},), "no file was given for the disk one"),
                               (({"one": disk, "two": disk},), "no disk with the name two"),
                               (({"one": disk}, other), "starts at power-on, not from a snapshot")):
            with self.subTest(message), self.assertRaisesRegex(ReplayError, message):
                Replay(config(log=log), script, *files)
        self.assertFalse(os.path.exists(log))                       # no emulator was started
        with Replay(config(), script, {"one": other}, other_files=True) as replay:
            replay.play()
            self.assertEqual(replay.frame, 5)
        snapshot = self.start_from()
        script = script_of(5, snapshot=snapshot)
        with self.assertRaisesRegex(ReplayError, "starts from a snapshot, and none was given"):
            Replay(config(), script)
        self.path("bad.vsf", b"made up")
        with self.assertRaisesRegex(ReplayError, "is not the snapshot"):
            Replay(config(), script, snapshot=self.path("bad.vsf"))
        with self.assertRaisesRegex(EmulatorError, "vice_snapshot_load"):       # insisting does not make it a snapshot
            Replay(config(folder=self.path("work")), script, snapshot=self.path("bad.vsf"), other_files=True)
        self.assertEqual(os.listdir(self.path("work")), [])
        with self.assertRaisesRegex(ReplayError, "no end"):
            Replay(config(), Script())

    def test_an_early_end(self):
        with Replay(config(), script_of(50)) as replay:
            replay.play_to(10)
            replay.emulator.breakpoint(0xFCE6)
            with self.assertRaisesRegex(ReplayError, r"a breakpoint ended the replay in frame 10 of 50, at \$fce6"):
                replay.play()
        with Replay(config(time_limit=0), script_of(5000)) as replay:
            with self.assertRaisesRegex(ReplayError, "the time limit ended the replay in frame 100 of 5000"):
                replay.play()
        with Replay(config("die:vice_frame_advance"), script_of(50)) as replay:
            with self.assertRaisesRegex(EmulatorError, "ended during vice_frame_advance"):
                replay.play()
        with Replay(config(), script_of(50)) as replay:
            for wrong in (51, -1):
                with self.assertRaisesRegex(ReplayError, "cannot play from frame 0"):
                    replay.play_to(wrong)


class Checking(WithFolder):
    def test_the_same(self):
        disk = self.path("one.g64", b"one")
        script = Script()
        script.disk("one", disk)
        script.insert(0, "one")
        script.tap(20, "A")
        script.end(130)
        result = check(config(), script, {"one": disk}, runs=3)
        self.assertEqual((result.passed, result.frames, result.runs), (True, (0, 60, 120, 130), 3))
        text = str(result)
        for part in ("3 runs of 130 frames are the same", "compared, at 4 frames: the 64 KB of RAM", "the disks as they are",
                     "not compared: the memory and the processor of the drive"):
            self.assertIn(part, text)
        self.assertTrue(text.endswith("\npassed"))
        self.assertEqual(sorted(result.fingerprints), ["memory", "picture"])

    def test_a_difference_is_found_at_the_right_frame(self):
        result = check(config("differ:137"), script_of())
        self.assertFalse(result.passed)
        found = result.difference
        self.assertEqual((found.run, found.frame, found.same, found.what, found.exact), (2, 137, 136, ("memory",), True))
        self.assertRegex(str(result), r"run 2 differs from run 1 at frame 137: memory at \$000[23](-\$0003)?\n")
        self.assertTrue(str(result).endswith("\nFAILED"))

    def test_at_a_frame_that_is_compared_anyway(self):
        for frame, same in ((1, 0), (61, 60), (90, 89)):
            with self.subTest(frame):
                found = check(config(f"differ:{frame}"), script_of(90)).difference
                self.assertEqual((found.frame, found.same), (frame, same))

    def test_different_from_the_start(self):
        found = check([config(), config(model="pal")], script_of(model="pal")).difference
        self.assertIsNone(found)                                    # the script decides about the model
        with mock.patch.object(module, "_state", self.changed(0, everything=True)):
            found = check(config(), script_of()).difference
        self.assertEqual((found.frame, found.same, found.what),
                         (0, None, ("memory", "chips", "registers", "cycles", "picture", "disks")))
        self.assertRegex(found.details, r"registers a \$0\d and \$0\d; cycles [\d,]+ and [\d,]+; the picture; the disks")

    def changed(self, first, times=99, everything=False):
        """A module._state in which every second run differs from a frame on, so many times."""
        original, numbers, seen = module._state, {}, []

        def changed_state(replay, at_the_end):
            result = original(replay, at_the_end)
            number = numbers.setdefault(id(replay), replay.emulator.port)
            if replay.frame >= first and number == max(numbers.values()) and len(numbers) > 1 and len(seen) < times:
                seen.append(number)
                result["memory"] = b"\1" + result["memory"][1:]
                if everything:
                    result.update(chips=b"\1" + result["chips"][1:], registers=result["registers"]._replace(a=1),
                                  cycles=1000, picture=b"", disks=((8, ""),))
            return result
        return changed_state

    def test_a_difference_that_does_not_come_again(self):
        """Only the first pair of runs differs."""
        original, starts = module.Replay, []

        def start(config_of_run, script, *files):
            starts.append(1)
            return original(config("differ:100") if len(starts) <= 2 else config_of_run, script, *files)

        with mock.patch.object(module, "Replay", start):
            result = check(config(), script_of())
        found = result.difference
        self.assertEqual((found.frame, found.same, found.exact, result.passed), (120, 60, False, False))
        self.assertIn("does not come at the same frame every time", str(result))

    def test_a_run_that_ends_early(self):
        result = check([config(), config("die:vice_display_screenshot")], script_of())
        self.assertFalse(result.passed)
        self.assertRegex(result.errors[0], "run 2 did not get to the end: the emulator ended during")
        result = check(config(time_limit=0), script_of(5000), every=3000)
        self.assertEqual(len(result.errors), 2)
        self.assertIn("run 1 did not get to the end: the time limit ended the replay in frame 100 of 5000", str(result))
        self.assertTrue(str(result).endswith("FAILED"))

    def test_a_processor_that_jams(self):
        snapshot = Playing.start_from(self, JAMMING)
        script = script_of(100, snapshot=snapshot)
        with Replay(config(), script, snapshot=snapshot) as replay:
            frame = frame_of_the_jam(replay)
        result = check(config(), script, snapshot=snapshot, runs=3)
        self.assertFalse(result.passed)
        self.assertIsNone(result.difference)
        self.assertEqual(result.jam, (1, frame, frame - 1, 0xC00D, 2))
        self.assertEqual(result.errors, (f"run 1: the processor jammed in frame {frame}, on the opcode $02 at $c00d",))
        self.assertTrue(str(result).endswith("FAILED"))
        self.assertIn("so also whether that processor has jammed", str(result))
        snapshot = Playing.start_from(self, b"\x02")
        os.unlink(snapshot + ".json")
        result = check(config(), script_of(10, snapshot=snapshot), snapshot=snapshot)
        self.assertEqual(result.errors, ("run 1: the processor jammed at the start, on the opcode $02 at $c000",))

    def test_mistakes(self):
        for entries in ({"runs": 1}, {"every": 0}):
            with self.subTest(entries), self.assertRaisesRegex(ReplayError, "at least two runs"):
                check(config(), script_of(), **entries)
        with self.assertRaises(FileNotFoundError):
            script = Script()
            script.disk("one", self.path("one.g64", b"one"))
            script.end(5)
            check(config(), script, {"one": self.path("missing.g64")})


class CommandLine(WithFolder):
    def run_it(self, command, *words, arguments=""):
        self.path("test.ini", f"[emulator]\nprogram = {ROOT}/tests/fakevice.py\ndisplay = none\n"
                              f"arguments = {arguments}\n".encode())
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            status = module.main([command, self.path("test.ini"), *words])
        return status, output.getvalue(), errors.getvalue()

    def test_play(self):
        example_disk().save(self.path("example.g64"))
        files = [EXAMPLE, "--disk", "example=" + self.path("example.g64")]
        status, output, errors = self.run_it("play", *files, "--picture", self.path("a.png"), "--save", self.path("a.vsf"))
        self.assertEqual((status, errors), (0, ""))
        self.assertRegex(output, r"played to its end, frame 520\nsha256 of the memory: \w{64}\nsha256 of the picture: \w{64}\n$")
        self.assertTrue(os.path.exists(self.path("a.png")) and os.path.exists(self.path("a.vsf.json")))
        self.path("example.g64", b"another")
        status, output, errors = self.run_it("play", *files)
        self.assertEqual((status, output), (1, ""))
        self.assertIn("is not the disk example", errors)
        self.assertEqual(self.run_it("play", *files, "--other-files")[0], 0)
        for wrong in ("example", "example="):
            self.assertEqual(self.run_it("play", EXAMPLE, "--disk", wrong)[0], 1)

    def test_check(self):
        script_of(90).save(self.path("script.txt"))
        status, output, errors = self.run_it("check", self.path("script.txt"), "--every", "40")
        self.assertEqual((status, errors), (0, ""))
        self.assertIn("2 runs of 90 frames are the same\ncompared, at 4 frames", output)
        status, output, errors = self.run_it("check", self.path("script.txt"), arguments="-fakefault differ:33")
        self.assertEqual((status, errors), (1, "error: the replay is not the same every time\n"))
        self.assertIn("at frame 33: memory", output)
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            self.run_it("check", self.path("script.txt"), "--runs", "1")

    def test_check_gives_the_reason(self):
        one, other = self.path("one.g64", b"one"), self.path("other.g64", b"other")
        script = Script()
        script.disk("one", one)
        script.insert(0, "one")
        script.end(20)
        script.save(self.path("script.txt"))
        status, output, errors = self.run_it("check", self.path("script.txt"), "--disk", f"one={other}")
        self.assertEqual((status, output), (1, ""))
        self.assertEqual(errors, f"error: {other} is not the disk one that the script was made with: its sha256 is "
                                 "different\n")
        snapshot = Playing.start_from(self, JAMMING)
        script_of(60, snapshot=snapshot).save(self.path("jam.txt"))
        status, output, errors = self.run_it("check", self.path("jam.txt"), "--snapshot", snapshot)
        self.assertEqual(status, 1)
        self.assertRegex(errors, r"^error: run 1: the processor jammed in frame \d+, on the opcode \$02 at \$c00d\n$")
        self.assertIn("FAILED", output)


class WithTheRealEmulator(WithVice):
    def example(self):
        example_disk().save(self.path("example.g64"))
        return Script.load(EXAMPLE), {"example": self.path("example.g64")}

    def config(self, **entries):
        from c64re.emulator import Config
        from tests.test_vice import VICE
        return Config(**{"program": VICE, "speed_up": self.speed_up, "folder": self.work, "ports": (6800, 6899), **entries})

    def test_the_example(self):
        script, disks = self.example()
        result = check([self.config(), self.config(speed_up="")], script, disks)
        self.assertTrue(result.passed, str(result))
        with Replay(self.config(), script, disks) as replay:
            replay.play()
            screen = replay.emulator.read(0x0400, 1000)
            self.assertIn(b"\"\x08\x05\x0c\x0c\x0f\"", screen)   # "hello" in screen codes, from the directory
            expected = state(replay.emulator)
        with self.start(disks["example"]) as by_hand:
            by_hand.run(150)
            by_hand.type('LOAD"$",8\n')
            by_hand.run(250)
            by_hand.type("LIST\n")
            by_hand.run(30)
            self.assertEqual(state(by_hand), expected)

    def test_from_a_snapshot_while_the_drive_is_busy(self):
        script, disks = self.example()
        with Replay(self.config(), script, disks) as replay:
            replay.play_to(260)
            replay.emulator.save(self.path("a.vsf"))
        later = Script(snapshot=self.path("a.vsf"))
        later.end(later.type(200, "LIST\n") + 30)
        result = check(self.config(), later, snapshot=self.path("a.vsf"), every=50, runs=3)
        self.assertTrue(result.passed, str(result))

    def test_a_processor_that_jams(self):
        emulator = self.start()
        emulator.run(150)
        emulator.write(0xC000, b"\x78" + JAMMING)                  # sei first, so that interrupts do not take longer
        emulator.set_registers(pc=0xC000)
        emulator.save(self.path("a.vsf"))
        emulator.stop()
        script = script_of(100, snapshot=self.path("a.vsf"))
        with Replay(self.config(), script, snapshot=self.path("a.vsf")) as replay:
            frame = frame_of_the_jam(replay)
            replay.play_to(frame + 5)
            self.assertEqual(replay.emulator.registers().pc, 0xC00E)    # it stays there
        result = check(self.config(), script, snapshot=self.path("a.vsf"))
        self.assertEqual(result.jam, (1, frame, frame - 1, 0xC00E, 2))
        self.assertFalse(result.passed)

    def test_a_deliberate_difference(self):
        """One run of a program that copies $2000 to $2001 in every frame gets another byte at frame 137."""
        emulator = self.start()
        emulator.run(150)
        # sei; wait for line 255 and then line 0; lda $2000, sta $2001; again
        emulator.write(0xC000, bytes.fromhex("78 ad12d0 c9ff d0f9 ad12d0 d0fb ad0020 8d0120 4c01c0"))
        emulator.set_registers(pc=0xC000)
        emulator.run(2)
        emulator.save(self.path("a.vsf"))
        emulator.stop()

        class Changed(Replay):
            made = []

            def __init__(self, *arguments):
                super().__init__(*arguments)
                self.made.append(self)
                self.other = len(self.made) % 2 == 0

            def play_to(self, frame, run=None):
                if self.other and self.frame <= 136 < frame:
                    super().play_to(136)
                    self.emulator.write(0x2000, b"\x55")
                super().play_to(frame, run)

        with mock.patch.object(module, "Replay", Changed):
            result = check(self.config(), script_of(snapshot=self.path("a.vsf")), snapshot=self.path("a.vsf"))
        found = result.difference
        self.assertEqual((found.run, found.frame, found.same), (2, 137, 136), str(result))
        self.assertIn("memory at $2000-$2001", found.details)


if __name__ == "__main__":
    unittest.main()
