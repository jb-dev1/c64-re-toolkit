"""c64re.clues, on made-up clues, screen logs, step logs and recordings."""
import contextlib
import gzip
import io
import json
import os
import random

from c64re import clues as module
from c64re import recording
from c64re.clues import Clues, ClueError, audit, check, read_screens, read_steps, screens_from_recording
from c64re.png import Image, write_png
from c64re.screentext import Font
from tests.fakevice import PALETTE
from tests.test_emulator import WithFolder
from tests.test_vice import WithVice

WIDTH, HEIGHT = 96, 40
LETTERS = "ABCDEO "
GLYPHS = random.Random(13).randbytes(8 * (len(LETTERS) - 1)) + bytes(8)       # made-up letters, and an empty space

CLUES = {
    "clues": [{"id": "code", "text": "the code is 4711"},
              {"id": "word", "pattern": "PASS(WORD)?: [A-Z]+"},
              {"id": "late", "text": "too late"},
              {"id": "nowhere", "text": "never shown"}],
    "needs": [{"action": "open door", "clues": ["code"]},
              {"step": 3, "action": "log in", "clues": ["word", "code"], "note": "made up"},
              {"action": "jump", "clues": ["late"]},
              {"action": "fly", "clues": ["code"]}],
    "free": ["walk"]}
SCREENS = [(0, "READY."), (100, "THE CODE IS 4711"), (150, "OK"), (250, "PASS: SECRET"), (300, "TOO LATE")]
STEPS = [{"step": 1, "action": "walk", "frame": 50}, {"step": 2, "action": "open door", "frame": 200},
         {"step": 3, "action": "log in", "frame": 251}, {"step": 4, "action": "jump", "frame": 280},
         {"step": 5, "action": "open door", "frame": 400}]


def draw(text, x=8, y=8, width=WIDTH, height=HEIGHT, paper=6, ink=1):
    """Colour numbers of a frame with a line of the made-up letters."""
    pixels = bytearray([paper]) * (width * height)
    for number, letter in enumerate(text):
        glyph = GLYPHS[LETTERS.index(letter) * 8:][:8]
        for row in range(8):
            for bit in range(8):
                if glyph[row] >> (7 - bit) & 1:
                    pixels[(y + row) * width + x + number * 8 + bit] = ink
    return bytes(pixels)


def made_recording(folder, frames, width=WIDTH, height=HEIGHT):
    """A folder of c64re.recording with these frames, made without an emulator."""
    os.makedirs(folder)
    writer = recording._Writer(folder)
    for number, pixels in enumerate(frames, 1):
        writer.add(number, recording.Frame(width, height, pixels, tuple(PALETTE)))
    entry = writer.close()
    recording._write_record(folder, {"format": recording.FORMAT, "script": {"model": "ntsc"}, "emulator": {},
                                     "frames": entry, "video": {"file": None, "why": "made up"}, "error": None})
    return folder


class Base(WithFolder):
    def json_lines(self, name, entries):
        return self.path(name, "".join(json.dumps(entry) + "\n" for entry in entries).encode())

    def clues(self, document=None):
        return Clues.load(self.path("clues.json", json.dumps(CLUES if document is None else document).encode()))

    def screens(self, entries=SCREENS):
        return read_screens(self.json_lines("screens.jsonl", [{"frame": f, "text": [t]} for f, t in entries]))

    def steps(self, entries=STEPS):
        return read_steps(self.json_lines("steps.jsonl", entries))


class Checking(Base):
    def test_the_report(self):
        report = check(self.clues(), self.steps(), self.screens())
        found = [(use.step.step, use.frame, use.seen, use.missing(1)) for use in report.uses]
        self.assertEqual(found, [(2, 200, {"code": 100}, []),
                                 (3, 251, {"word": 250, "code": 100}, []),
                                 (4, 280, {"late": 300}, ["late"]),
                                 (5, 400, {"code": 100}, [])])
        self.assertEqual([need.action for need in report.not_played], ["fly"])
        self.assertEqual((report.never_seen, report.unaccounted, report.passed), (["nowhere"], [], False))
        text = str(report)
        self.assertIn("step 4 'jump' uses at frame 280: FAILED\n    late: NOT SEEN before; first at frame 300", text)
        self.assertIn("step 2 'open door' uses at frame 200: ok\n    code: first seen at frame 100", text)
        self.assertIn("not played: 'fly'", text)
        self.assertIn("never on the screen: nowhere, the text 'never shown'", text)
        self.assertTrue(text.endswith("4 steps need clues, 1 without them; FAILED"))
        self.assertEqual(json.loads(json.dumps(report.to_json()))["uses"][2]["missing"], ["late"])

    def test_how_many_frames_before(self):
        """Seen at 250 and used at 251 is enough by default; with least=2 it is not, and the same frame never is."""
        steps = [step for step in STEPS if step["step"] != 4]
        self.assertTrue(check(self.clues(), self.steps(steps), self.screens()).passed)
        report = check(self.clues(), self.steps(steps), self.screens(), least=2)
        self.assertEqual([use.step.step for use in report.failed], [3])
        same = [dict(step, frame=250) if step["step"] == 3 else step for step in steps]
        self.assertEqual([use.step.step for use in check(self.clues(), self.steps(same), self.screens()).failed], [3])

    def test_a_clue_that_is_never_seen(self):
        document = dict(CLUES, needs=[{"action": "walk", "clues": ["nowhere"]}])
        report = check(self.clues(document), self.steps(), self.screens())
        self.assertIn("    nowhere: NOT SEEN, never on the screen", str(report))
        self.assertEqual([use.step.step for use in report.failed], [1])

    def test_text_over_two_lines(self):
        """Case does not count, and a space matches a line end, or nothing where the line wrapped."""
        clues = self.clues(dict(CLUES, needs=[{"action": "open door", "clues": ["code"]}], free=None))
        for lines in (["  the code", "is 4711  "], ["THE CODE I", "S 4711"], ["THECODEIS4711"]):
            screens = read_screens(self.json_lines("s.jsonl", [{"frame": 10, "text": lines}]))
            self.assertEqual(module.first_frames(clues, screens, names=["code"]), {"code": 10}, lines)
        screens = read_screens(self.json_lines("s.jsonl", [{"frame": 10, "text": "THE CODE IS 471"}]))
        self.assertEqual(module.first_frames(clues, screens, names=["code"]), {"code": None})

    def test_whole_words(self):
        """A text is not found inside a longer word or number, unless "whole" is false; a line end ends a word."""
        document = {"clues": [{"id": "code", "text": "the code is 4711"}, {"id": "plum", "text": "password plum"},
                              {"id": "part", "text": "plum", "whole": False}, {"id": "sign", "text": "-> exit <-"}]}
        clues = self.clues(document)
        found = lambda *lines: module.first_frames(clues, read_screens(self.json_lines(
            "s.jsonl", [{"frame": 10, "text": list(lines)}])))
        self.assertEqual(found("THE CODE IS 47112", "PASSWORD PLUMTREE", "-> EXIT <-"),
                         {"code": None, "plum": None, "part": 10, "sign": 10})
        self.assertEqual(found("ATHE CODE IS 4711", "PASSWORD PLUM."), {"code": None, "plum": 10, "part": 10, "sign": None})
        self.assertEqual(found("SAY THE CODE IS 4711", "X"), {"code": 10, "plum": None, "part": None, "sign": None})
        with self.assertRaisesRegex(ClueError, '"whole" is true or false, for a text'):
            self.clues({"clues": [{"id": "a", "pattern": "a", "whole": False}]})

    def test_used_at_on_the_screen_at_the_start(self):
        """A text already on the screen when the step begins places the use at the step's frame, not at its next showing."""
        document = {"clues": [{"id": "pw", "pattern": "(?i)password: [a-z]+"}],
                    "needs": [{"action": "login", "clues": ["pw"], "used_at": "enter password"}]}
        screens = [(800, ("ENTER PASSWORD",)), (910, ("A NOTE: PASSWORD: PLUMTREE",)), (930, ("ENTER PASSWORD",))]
        report = check(self.clues(document), [module.Step(1, "login", 900, 1100)], screens)
        self.assertEqual((report.uses[0].frame, report.uses[0].missing(1), report.passed), (900, ["pw"], False))
        report = check(self.clues(document), [module.Step(1, "login", 920, 1100)], screens)
        self.assertEqual((report.uses[0].frame, report.passed), (930, True))

    def test_a_need_for_one_step_covers_only_it(self):
        document = {"clues": [{"id": "pw", "text": "plum"}], "needs": [{"step": 4, "action": "login", "clues": ["pw"]}],
                    "free": ["walk"]}
        steps = [module.Step(4, "login", 900), module.Step(7, "login", 50), module.Step(8, "walk", 60)]
        report = check(self.clues(document), steps, [(0, ("READY",)), (800, ("PLUM",))])
        self.assertEqual(([step.step for step in report.unaccounted], report.passed), ([7], False))

    def test_a_step_written_otherwise(self):
        """A need for step "4" when the log has step 4 is refused, not skipped."""
        document = {"clues": [{"id": "pw", "text": "plum"}], "needs": [{"step": "4", "action": "login", "clues": ["pw"]}],
                    "free": []}
        with self.assertRaisesRegex(ClueError, "the need for step '4' does not match the step 4 of the log"):
            check(self.clues(document), [module.Step(4, "login", 900)], [(1000, ("PLUM",))])
        document["needs"][0]["step"] = 4
        self.assertFalse(check(self.clues(document), [module.Step(4, "login", 900)], [(1000, ("PLUM",))]).passed)
        for step in (True, None, 4.0):
            with self.subTest(step), self.assertRaisesRegex(ClueError, '"step" must be a number or a text'):
                self.clues(dict(document, needs=[dict(document["needs"][0], step=step)]))

    def test_used_at(self):
        """The step uses its clue where a text is first on the screen inside it."""
        document = dict(CLUES, needs=[{"step": 3, "action": "log in", "clues": ["word"], "used_at": "too late"}])
        steps = [dict(step, frame=240, end=320) if step["step"] == 3 else step for step in STEPS]
        report = check(self.clues(document), self.steps(steps), self.screens())
        self.assertEqual((report.uses[0].frame, report.passed), (300, False))         # step 1 is free, 2 4 5 are not
        self.assertEqual(report.uses[0].missing(1), [])
        document["free"] = ["walk", "open door", "jump"]
        self.assertTrue(check(self.clues(document), self.steps(steps), self.screens()).passed)
        steps = [dict(step, end=260) if step["step"] == 3 else step for step in steps]
        report = check(self.clues(document), self.steps(steps), self.screens())
        self.assertEqual((report.uses[0].frame, report.passed), (240, False))
        self.assertIn("'too late' is not on the screen in the step: its first frame is taken", str(report))

    def test_every_step_accounted_for(self):
        steps = STEPS + [{"step": 6, "action": "swim", "frame": 500}]
        report = check(self.clues(), self.steps(steps), self.screens())
        self.assertEqual([step.step for step in report.unaccounted], [6])
        self.assertIn("FAILED: step 6 'swim' at frame 500 is neither in a need nor free", str(report))
        document = {key: value for key, value in CLUES.items() if key != "free"}
        self.assertEqual(check(self.clues(document), self.steps(steps), self.screens()).unaccounted, [])

    def test_a_picture(self):
        frames = [draw("     "), draw("AB   "), draw("AODE "), draw("     "), draw("  ODE", y=20)]
        folder = made_recording(self.path("run"), frames)
        image = Image(24, 8)
        image.rows = [list(draw("ODE", x=0, y=0, width=24, height=8)[row * 24:(row + 1) * 24]) for row in range(8)]
        write_png(self.path("ode.png"), image, PALETTE)
        document = {"clues": [{"id": "anywhere", "picture": "ode.png"},
                              {"id": "there", "picture": "ode.png", "x": 16, "y": 8},
                              {"id": "elsewhere", "picture": "ode.png", "x": 0, "y": 0}],
                    "needs": [{"action": "use", "clues": ["anywhere", "there"]}]}
        steps = self.steps([{"step": "a", "action": "use", "frame": 4}])
        report = check(self.clues(document), steps, recording=folder)
        self.assertEqual(report.uses[0].seen, {"anywhere": 3, "there": 3})
        self.assertTrue(report.passed)
        self.assertEqual(report.never_seen, ["elsewhere"])
        self.assertEqual(module.first_frames(self.clues(document), recording=folder, names=["anywhere"]), {"anywhere": 3})
        write_png(self.path("ode.png"), image, [(1, 2, 3)] * 16, overwrite=True)
        with self.assertRaisesRegex(ClueError, "not in the colours of the recording"):
            check(self.clues(document), steps, recording=folder)

    def test_a_gzip_log(self):
        with gzip.open(self.path("screens.jsonl.gz"), "wt", encoding="utf-8") as file:
            file.write(json.dumps({"format": module.SCREENS}) + "\n" + json.dumps({"frame": 5, "text": "HI"}) + "\n")
        self.assertEqual(read_screens(self.path("screens.jsonl.gz")), [(5, ("HI",))])


class Mistakes(Base):
    def test_the_clues_file(self):
        def wrong(document, message):
            with self.subTest(message), self.assertRaisesRegex(ClueError, message):
                self.clues(document)
        wrong([], 'an object with a list "clues"')
        wrong({"clues": [{"text": "x"}]}, 'clue 1: must be an object with an "id"')
        wrong({"clues": [{"id": "a", "text": "x", "picture": "a.png"}]}, "exactly one of")
        wrong({"clues": [{"id": "a", "pattern": "(x"}]}, "not a regular expression")
        wrong({"clues": [{"id": "a", "text": "  "}]}, "must not be empty")
        wrong({"clues": [{"id": "a", "text": "x", "x": 3, "y": 4}]}, '"x" and "y" are for a picture')
        wrong({"clues": [{"id": "a", "text": "x", "colour": 3}]}, "unknown entries: colour")
        wrong({"clues": [{"id": "a", "picture": ""}]}, "the name of its picture must not be empty")
        wrong({"clues": [{"id": "a", "picture": "p.png", "source": "s.txt"}]}, '"source" is for a text or a pattern')
        wrong({"clues": [{"id": "a", "text": "x"}, {"id": "a", "text": "y"}]}, "'a' is there twice")
        wrong({"clues": [{"id": "a", "text": "x"}], "needs": [{"action": "b", "clues": ["c"]}]},
              "names clues that are not there: c")
        wrong({"clues": [], "needs": [{"action": "b", "clues": []}]}, "names no clue")
        wrong({"clues": [], "free": "walk"}, '"free" must be a list')
        with self.assertRaisesRegex(ClueError, "clues.json: not JSON"):
            Clues.load(self.path("clues.json", b"{"))

    def test_the_logs(self):
        def wrong(reader, lines, message):
            with self.subTest(message), self.assertRaisesRegex(ClueError, message):
                reader(self.path("log", lines.encode()))
        wrong(read_screens, '{"frame": 1, "text": "a"}\n{"frame"\n', "line 2 is not JSON")
        wrong(read_screens, '{"frame": 5, "text": "a"}\n{"frame": 5, "text": "b"}\n', "frame 5 does not come after")
        wrong(read_screens, '{"frame": 1, "text": 7}\n', '"text" must be a text or a list')
        wrong(read_screens, '{"text": "a"}\n', 'line 1 is not {"frame": N')
        wrong(read_steps, '{"step": 1, "frame": 3}\n', 'line 1 is not {"step"')
        wrong(read_steps, '{"step": 1, "action": "a", "frame": 3, "end": 3}\n', '"end" must be a frame after')
        wrong(read_steps, '{"step": 1, "action": "a", "frame": 3}\n{"step": 1, "action": "b", "frame": 4}\n',
              "the step 1 is there twice, in lines 1 and 2")
        wrong(read_screens, "\x89PNG", "line 1 is not JSON")
        wrong(read_screens, '{"frame": true, "text": "a"}\n', 'line 1 is not {"frame": N')
        wrong(read_steps, '{"step": 1, "action": "a", "frame": true}\n', 'line 1 is not {"step"')
        wrong(read_steps, '{"step": 1, "action": "a", "frame": 0, "end": true}\n', '"end" must be a frame after')

    def test_what_is_missing(self):
        with self.assertRaisesRegex(ClueError, "text clues need a screen log"):
            check(self.clues(), self.steps())
        document = {"clues": [{"id": "p", "picture": "p.png"}], "needs": []}
        with self.assertRaisesRegex(ClueError, "picture clues need a recording"):
            check(self.clues(document), self.steps(), self.screens())
        document = dict(CLUES, needs=[{"step": 2, "action": "jump", "clues": ["code"]}])
        with self.assertRaisesRegex(ClueError, "names the action 'jump', the step is 'open door'"):
            check(self.clues(document), self.steps(), self.screens())
        document = dict(CLUES, needs=[{"step": 2, "action": "open door", "clues": ["code"], "used_at": "OK"}])
        with self.assertRaisesRegex(ClueError, 'step 2: "used_at" needs the "end" of the step'):
            check(self.clues(document), self.steps(), self.screens())


class Sources(Base):
    def test_audit(self):
        self.path("texts.json", json.dumps({"signs": ["Welcome", "The code is\n4711, do not tell"]}).encode())
        self.path("notes.txt", b"nothing here")
        document = {"clues": [{"id": "code", "text": "the code is 4711", "source": {"file": "texts.json", "path": "signs/1"}},
                              {"id": "wrong", "text": "keep out", "source": "notes.txt"},
                              {"id": "plain", "text": "ok"}]}
        clues = self.clues(document)
        rows = audit(clues, [self.screens(), self.screens(SCREENS[:2])])
        self.assertEqual(rows, [("code", True, [100, 100]), ("wrong", False, [None, None]), ("plain", None, [150, None])])
        document["clues"][0]["source"]["path"] = "signs/5"
        with self.assertRaisesRegex(ClueError, "texts.json: has no 'signs/5'"):
            audit(self.clues(document))


class FromARecording(Base):
    def font(self):
        return Font.from_bytes(GLYPHS, LETTERS)

    def test_screens(self):
        frames = [draw("     "), draw("     "), draw("ABC  "), draw("ABC  "), draw("ABC  ", ink=2), draw("DOE  ")]
        folder = made_recording(self.path("run"), frames)
        entries = list(screens_from_recording(folder, self.font(), 8, 8, 5, 1, 6))
        self.assertEqual(entries[0]["format"], module.SCREENS)
        self.assertEqual(entries[1:], [{"frame": 1, "text": ["     "]}, {"frame": 3, "text": ["ABC  "]},
                                       {"frame": 6, "text": ["DOE  "]}])
        found = list(screens_from_recording(folder, self.font(), paper=6, least=2))
        self.assertEqual(found[1:], [{"frame": 1, "text": []}, {"frame": 3, "text": ["ABC"]}, {"frame": 6, "text": ["DOE"]}])

    def run_it(self, *words):
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            status = module.main(list(words))
        return status, output.getvalue(), errors.getvalue()

    def test_the_log_of_another_recording(self):
        """A screen log names the frames of its recording, and is refused with another one."""
        folder = made_recording(self.path("run"), [draw("ABC  "), draw("DOE  ")])
        other = made_recording(self.path("other"), [draw("ABC  "), draw("ABC  ")])
        lines = [json.dumps(entry) + "\n" for entry in screens_from_recording(folder, self.font(), 8, 8, 5, 1, 6)]
        screens = read_screens(self.path("screens.jsonl", "".join(lines).encode()))
        document = {"clues": [{"id": "p", "picture": "p.png"}, {"id": "doe", "text": "doe"}],
                    "needs": [{"action": "go", "clues": ["doe"]}]}
        image = Image(8, 8)
        image.rows = [list(draw("A", x=0, y=0, width=8, height=8)[row * 8:(row + 1) * 8]) for row in range(8)]
        write_png(self.path("p.png"), image, PALETTE)
        steps = [module.Step(1, "go", 3)]
        self.assertTrue(check(self.clues(document), steps, screens, folder).passed)
        with self.assertRaisesRegex(ClueError, "the screen log was read from another recording than"):
            check(self.clues(document), steps, screens, other)

    def test_command_line(self):
        frames = [draw("     ")] * 3 + [draw("DECODE"[:5])] * 3 + [draw("ABBA ")] * 4
        folder = made_recording(self.path("run"), frames)
        self.path("font.txt", self.font().to_text().encode())
        status, output, errors = self.run_it("screens", folder, self.path("screens.jsonl"), "--font-file",
                                             self.path("font.txt"), "--x", "8", "--y", "8", "--columns", "5", "--rows", "1",
                                             "--paper", "6")
        self.assertEqual((status, output, errors), (0, f"{self.path('screens.jsonl')}: 3 screens\n", ""))
        self.path("clues.json", json.dumps({"clues": [{"id": "deco", "text": "deco", "whole": False}, {"id": "abba", "text": "abba"}],
                                            "needs": [{"action": "dance", "clues": ["abba"]}]}).encode())
        self.json_lines("steps.jsonl", [{"step": 1, "action": "dance", "frame": 8}])
        status, output, errors = self.run_it("check", self.path("clues.json"), self.path("steps.jsonl"), "--screens",
                                             self.path("screens.jsonl"), "--json", self.path("report.json"))
        self.assertEqual((status, errors), (0, ""))
        self.assertEqual(output, "step 1 'dance' uses at frame 8: ok\n    abba: first seen at frame 7\n"
                                 "1 step needs clues, 0 without them; passed\n")
        with open(self.path("report.json"), encoding="utf-8") as file:
            self.assertTrue(json.load(file)["passed"])
        self.json_lines("steps.jsonl", [{"step": 1, "action": "dance", "frame": 7}])
        status, output, errors = self.run_it("check", self.path("clues.json"), self.path("steps.jsonl"), "--screens",
                                             self.path("screens.jsonl"))
        self.assertEqual((status, errors), (1, "error: a step came before its clue\n"))
        self.assertIn("abba: NOT SEEN before; first at frame 7", output)
        status, output, _ = self.run_it("audit", self.path("clues.json"), "--screens", self.path("screens.jsonl"))
        self.assertEqual((status, output), (0, f"deco: the text 'deco'\n    {self.path('screens.jsonl')}: first at frame 4\n"
                                               f"abba: the text 'abba'\n    {self.path('screens.jsonl')}: first at frame 7\n"))
        status, _, errors = self.run_it("screens", folder, self.path("other.jsonl"), "--font-file", self.path("font.txt"),
                                        "--x", "8")
        self.assertEqual((status, errors), (1, "error: give both --x and --y, or neither\n"))


class TheExample(Base):
    def test_the_example(self):
        from tests.test_emulator import ROOT
        examples = os.path.join(ROOT, "examples")
        clues = Clues.load(os.path.join(examples, "clues.json"))
        screens = read_screens(os.path.join(examples, "screens.jsonl"))
        report = check(clues, read_steps(os.path.join(examples, "steps.jsonl")), screens)
        self.assertEqual([(use.step.step, use.frame, use.missing(1)) for use in report.failed], [(4, 900, ["password"])])
        self.assertEqual(([need.action for need in report.not_played], report.never_seen), (["swim"], ["keep out"]))
        self.assertEqual(audit(clues, [screens]), [("door code", True, [300]), ("password", None, [1000]),
                                                   ("keep out", True, [None])])


class WithTheRealEmulator(WithVice):
    def test_a_recording_of_basic(self):
        """What is typed shows before what BASIC answers, and a step at the frame of the answer comes too early."""
        from c64re.emulator import Config
        from c64re.inputs import Script
        from c64re.recording import record
        from tests.test_vice import VICE
        emulator = self.start()
        rom = emulator.read(0xD000, 4096, "rom")
        emulator.stop()
        script = Script()
        typed = script.type(150, "PRINT 6*7\n")
        script.end(typed + 30)
        folder = self.path("run")
        record(Config(program=VICE, speed_up=self.speed_up, folder=self.work, ports=(6800, 6899)), script, folder,
               video=False)
        screens = [(entry["frame"], tuple(entry["text"])) for entry in
                   screens_from_recording(folder, Font.from_rom(rom), 32, 23, 40, 25, 6) if "frame" in entry]
        clues = Clues.parse({"clues": [{"id": "typed", "text": "print 6*7"}, {"id": "answer", "pattern": r"(^|\s)42(\s|$)"}],
                             "needs": [{"action": "use", "clues": ["typed", "answer"]}]})
        first = module.first_frames(clues, [(frame, lines) for frame, lines in screens])
        self.assertLess(150, first["typed"])
        self.assertLess(first["typed"], first["answer"])
        self.assertLessEqual(first["answer"], typed)
        answer = [lines for frame, lines in screens if frame == first["answer"]][0]
        self.assertIn(" 42", [line.rstrip() for line in answer])
        for frame, passed in ((first["answer"], False), (first["answer"] + 1, True)):
            steps = [module.Step(1, "use", frame)]
            self.assertEqual(check(clues, steps, screens).passed, passed, frame)
