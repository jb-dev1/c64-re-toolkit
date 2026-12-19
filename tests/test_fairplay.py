"""c64re.fairplay: the gate with a stand-in that serves only made-up recorded pictures and memory, a bot and a referee in
processes of their own, the stand-in for VICE, and the real emulator with a made-up game if its path is given."""
import json
import os
import re
import runpy
import sys
import textwrap
import threading
import time
import unittest

from c64re import fairplay as module
from c64re.clues import Clues, check, read_screens, read_steps
from c64re.fairplay import Client, FairPlayError, Game, Gate, Referee, Refused
from c64re.inputs import Script
from c64re.screentext import Font
from tests import fakeclient
from tests.fakeclient import FakeEmulator, NotRecorded
from tests.test_emulator import ROOT, WithFolder
from tests.test_vice import VICE, WithVice

ROOM, ITEMS, SECRET = 0xC000, 0xC001, 0xC002
# A made-up game: memory changes two frames before the screen shows it.
ENTRIES = [
    (0, ["HALL"], {("ram", 0xC000): bytes([0, 0, 42])}),
    (40, ["HALL"], {("ram", 0xC000): bytes([1, 0, 42])}),
    (42, ["STORE", "A KEY LIES HERE", "KEYS: 0"], {("ram", 0xC000): bytes([1, 0, 42])}),
    (80, ["STORE", "", "KEYS: 1"], {("ram", 0xC000): bytes([1, 1, 42])}),
    (120, ["INSERT DISK 2"], {("ram", 0xC000): bytes([1, 1, 42])}),
]
# The same screens over other memory.
OTHER_MEMORY = [(frame, lines, {("ram", 0xC000): bytes([7, 9, 0])}) for frame, lines, _ in ENTRIES]
GAME = {
    "model": "ntsc",
    "disks": {"one": {}, "two": {"when": "insert disk 2"}},
    "start_disk": "one",
    "screen": {"font": {"file": "font.txt"}, "x": fakeclient.X, "y": fakeclient.Y, "columns": 40, "rows": 3,
               "paper": fakeclient.PAPER},
    "facts": [{"name": "room", "shown": "{value}", "value": {"words": ["hall", "store"]}},
              {"name": "keys", "shown": "keys: {value}", "rule": "after shown", "looks": 1},
              {"name": "secret", "shown": "the secret is {value}"}],
    "truth": [{"name": "room", "read": "c000"}, {"name": "items", "read": "c001"}, {"name": "secret", "read": "c002"}],
    "checks": [{"truth": "secret", "equals": 42}, {"truth": "items", "most": 1}],
    "every": 50}
CLUES = {"clues": [{"id": "key", "text": "a key lies here"}], "needs": [{"action": "take", "clues": ["key"]}],
         "free": ["walk", "look"]}
FORBIDDEN = [{"do": "read", "address": ROOM}, {"do": "write", "address": ROOM, "data": "01"}, {"do": "registers"},
             {"do": "load", "snapshot": "x.vsf"}, {"do": "save"}, {"do": "snapshot"}, {"do": "reset"},
             {"do": "monitor", "command": "m c000"}, {"do": "breakpoint", "address": ROOM},
             {"do": "attach", "path": "/tmp/x.g64"}, {"do": "insert", "disk": "one", "path": "other.g64"},
             {"do": "insert", "disk": "three"}, {"do": "insert", "disk": "two"}, {"do": "press", "keys": ["NOKEY"]},
             {"do": "press", "keys": []}, {"do": "joystick", "port": 3}, {"do": "joystick", "directions": ["jump"]},
             {"do": "wait", "frames": 0}, {"do": "wait", "frames": 100000}, {"do": "wait", "frames": True},
             {"do": "fact", "name": "nothing"}, {"do": "fact", "name": None}, {"do": "eject", "unit": 9},
             {"do": "step", "action": "x"}, {"do": "claim", "claim": 5}, {"do": 7}, ["read"], "read"]
# Malformed requests: each is the bot's refusal, never a crash of the gate or a failure of the emulator.
MALFORMED = [{"do": "insert", "disk": ["one"]}, {"do": "insert", "disk": {"one": 1}}, {"do": "insert", "disk": None},
             {"do": "insert", "disk": "one", "unit": 8.0}, {"do": "insert", "disk": "one", "unit": True},
             {"do": "fact", "name": ["room"]}, {"do": "fact", "name": {"a": 1}}, {"do": "fact", "name": 1},
             {"do": "joystick", "port": 2, "directions": [["up"]]}, {"do": "joystick", "directions": [{"up": 1}]},
             {"do": "joystick", "directions": "up"}, {"do": "joystick", "port": True}, {"do": "joystick", "port": 2.0},
             {"do": "joystick", "port": "2"}, {"do": "eject", "unit": True}, {"do": "eject", "unit": 8.0},
             {"do": "wait", "frames": 2.0}, {"do": "press", "keys": [["A"]]}, {"do": "release", "keys": {"A": 1}},
             {"do": "step", "step": {"a": 1}, "action": "x"}, {"do": "step", "step": 1, "action": ["x"]},
             {"do": "claim", "claim": [["room", 1]]}, {"do": ["wait"]}, {"do": {"wait": 1}}]
# Half of a surrogate pair is valid JSON and is no text: it cannot be written as UTF-8.
HALF = "\ud800"
UNWRITABLE = [{"do": "fact", "name": HALF}, {"do": HALF}, {"do": "step", "step": HALF, "action": "x"},
              {"do": "step", "step": 1, "action": "a" + HALF}, {"do": "claim", "claim": {HALF: 1}},
              {"do": "claim", "claim": {"room": [HALF]}}, {"do": "insert", "disk": HALF}, {"do": "press", "keys": [HALF]},
              {"do": "hello", "more": {"x": HALF + "b"}}, [HALF], HALF]


def font():
    return Font.from_bytes(fakeclient.GLYPHS, fakeclient.LETTERS)


class Base(WithFolder):
    def setUp(self):
        super().setUp()
        self.path("font.txt", font().to_text().encode())
        self.path("one.g64", b"made-up disk one")
        self.path("two.g64", b"made-up disk two")

    def inside(self, *parts):
        return os.path.join(self.folder, *parts)

    def game(self, document=GAME):
        return Game.load(self.path("game.json", json.dumps(document).encode()))

    def start(self):
        """The script of the start, with the start disk in drive 8, as start_emulator() makes it."""
        script = Script("ntsc")
        script.disk("one", self.path("one.g64"))
        script.insert(0, "one")
        return script

    def gate(self, document=GAME, strict=False, referee=None, entries=ENTRIES):
        self.emulator = FakeEmulator(entries)
        script = self.start()
        disks = {"one": self.path("one.g64"), "two": self.path("two.g64")}
        return Gate(self.game(document), self.emulator, disks, referee, script, strict)

    @staticmethod
    def client(gate, answers=None):
        """A Client whose lines go to the gate as JSON and back, as through a pipe."""
        pending = []

        def send(line):
            answer = json.dumps(gate.handle(json.loads(line)))
            pending.append(answer)
            if answers is not None:
                answers.append(answer)
        return Client(send, lambda: pending.pop(0) + "\n")


class TheGate(Base):
    def test_an_honest_bot(self):
        samples = []
        gate = self.gate(referee=samples.append)
        bot = self.client(gate)
        self.assertEqual(bot.hello()["facts"], ["keys", "room", "secret"])
        self.assertEqual(bot.text()[0].rstrip(), "HALL")
        self.assertIsNone(bot.fact("room"))                     # one look is not enough
        bot.step(1, "walk")
        bot.joystick("right")
        bot.wait(2)
        bot.joystick()
        self.assertEqual(bot.fact("room"), "hall")
        bot.wait(38)                                            # frame 40: memory says the store, the screen not yet
        self.assertEqual(bot.fact("room"), "hall")              # what the screen shows, never what memory says
        bot.wait(1)
        self.assertEqual(bot.fact("room"), "hall")
        bot.wait(1)
        lines = bot.text()
        self.assertEqual([line.rstrip() for line in lines], ["STORE", "A KEY LIES HERE", "KEYS: 0"])
        bot.wait(1)
        self.assertEqual(bot.fact("room"), "store")             # shown at two looks: the text, and now
        self.assertEqual(bot.fact("keys"), 0)
        bot.step(2, "take")
        bot.tap("T", hold=2, after=1)
        bot.claim(room=1, items=0)
        bot.wait(40)
        self.assertEqual(bot.fact("keys"), 1)
        bot.wait(40)
        self.assertEqual(bot.fact("keys"), 1)                   # after it was shown, also when it is gone
        self.assertIsNone(bot.fact("room"))
        image = bot.picture()
        self.assertEqual((image.width, image.height, image.rows[fakeclient.Y][0]), (fakeclient.WIDTH, fakeclient.HEIGHT, 6))
        bot.end()
        record = gate.close(self.folder)
        self.assertEqual((record["refused"], record["steps"], record["ended"]), (0, 2, "the bot ended it"))
        report = check(Clues.parse(CLUES), read_steps(self.path("steps.jsonl")), read_screens(self.path("screens.jsonl")))
        self.assertTrue(report.passed, str(report))
        self.assertEqual(report.uses[0].seen, {"key": 42})
        script = Script.load(self.path("inputs.txt"))
        self.assertEqual([event.text for event in script.events],
                         ["0 insert one", "0 joystick 2 right", "2 joystick 2", "43 press T", "45 release T"])
        findings, summary = self.referee(samples)
        self.assertEqual((findings, summary["claims"], summary["agreed"]), ([], 2, 2))
        self.assertEqual([sample["why"] for sample in samples], ["step", "step", "claim", "every", "every", "end"])
        served = {call[0] for call in self.emulator.calls}
        self.assertEqual(served, {"run", "joystick", "press", "release", "picture", "read"})
        reads = {call[1:] for call in self.emulator.calls if call[0] == "read"}
        self.assertEqual(reads, {("ram", ROOM, 1), ("ram", ITEMS, 1), ("ram", SECRET, 1)})

    def referee(self, samples):
        referee = Referee(self.game())
        for sample in samples:
            referee.take(sample)
        return referee.judge()

    def test_every_forbidden_thing_is_refused(self):
        gate = self.gate()
        for request in FORBIDDEN:
            with self.subTest(request):
                answer = gate.handle(request)
                self.assertIn("refused", answer)
        self.assertEqual(len(gate.refusals), len(FORBIDDEN))
        self.assertEqual(self.emulator.calls, [("picture", 0)])          # only the screen, for "insert two"
        gate.close(self.folder)
        with open(self.path("log.jsonl"), encoding="utf-8") as file:
            log = [json.loads(line) for line in file]
        self.assertEqual([entry["n"] for entry in log], list(range(1, len(FORBIDDEN) + 1)))
        self.assertTrue(all("refused" in entry and entry["frame"] == 0 for entry in log))
        self.assertIn("can do (reading memory)", log[0]["refused"])
        self.assertIn("never by a file", log[10]["refused"])
        self.assertIn("only while the screen shows /insert disk 2/", log[12]["refused"])

    def test_a_malformed_request_is_the_bots_refusal(self):
        gate = self.gate()
        for request in MALFORMED:
            with self.subTest(request):
                answer = gate.handle(request)
                self.assertIn("refused", answer)
                self.assertIsNone(gate.stopped)
        self.assertEqual(len(gate.refusals), len(MALFORMED))
        self.assertEqual(self.emulator.calls, [])
        record = gate.close(self.folder)
        self.assertEqual((record["refused"], record["ended"]), (len(MALFORMED), "the run was closed"))
        with open(self.path("log.jsonl"), encoding="utf-8") as file:
            log = [json.loads(line) for line in file]
        self.assertEqual(len(log), len(MALFORMED))
        self.assertTrue(all("refused" in entry and entry["frame"] == 0 and "asked" in entry for entry in log))
        self.assertFalse(any("emulator" in entry["refused"] for entry in log))

    def test_text_that_cannot_be_written(self):
        """Half of a surrogate pair, anywhere in a request, is refused before anything is done with it, and every file of
        the run is written, in UTF-8."""
        samples = []
        gate = self.gate(referee=samples.append)
        for request in UNWRITABLE:
            with self.subTest(request):
                answer = gate.handle(request)
                self.assertIn("half of a surrogate pair", answer["refused"])
                self.assertIsNone(gate.stopped)
                json.dumps(answer).encode("utf-8")
        self.assertEqual(self.emulator.calls, [])
        record = gate.close(self.folder)
        self.assertEqual((record["refused"], record["steps"], record["requests"]), (len(UNWRITABLE), 0, {}))
        self.assertEqual([sample["why"] for sample in samples], ["end"])
        for name in ("log.jsonl", "steps.jsonl", "screens.jsonl", "inputs.txt"):
            with open(self.path(name), encoding="utf-8") as file:
                text = file.read()
            self.assertNotIn(HALF, text)
        with open(self.path("log.jsonl"), encoding="utf-8") as file:
            log = [json.loads(line) for line in file]
        self.assertEqual(len(log), len(UNWRITABLE))
        self.assertIn("\\ud800", log[0]["asked"])               # as JSON escapes it
        for unusual in (object(), {"do": "hello", "more": {1, 2}}, {"do": "claim", "claim": {"room": b"x"}}):
            self.assertIn("refused", self.gate().handle(unusual))       # no JSON at all, from a program in this process

    def test_more_than_a_person_can_hold(self):
        """One request cannot make the gate call the emulator without end: a key or a direction is named once."""
        gate = self.gate()
        for request in ({"do": "press", "keys": ["A"] * 170000}, {"do": "release", "keys": ["A", "a"]},
                        {"do": "joystick", "directions": ["up"] * 170000}, {"do": "joystick", "directions": ["up", "up"]}):
            self.assertIn("twice", gate.handle(request)["refused"])
        self.assertEqual(self.emulator.calls, [])
        self.assertEqual([event.text for event in gate.script.events], ["0 insert one"])
        self.assertIn("ok", gate.handle({"do": "press", "keys": sorted(module.KEYS) + ["RESTORE"]}))    # every key there is

    def test_no_request_after_the_limit_of_seconds(self):
        """The gate looks at the clock before each request, also one that waits in a queue."""
        gate = self.gate()
        gate.deadline = time.monotonic() + 60
        self.assertIn("ok", gate.handle({"do": "wait", "frames": 1}))
        gate.deadline = time.monotonic() - 1
        answer = gate.handle({"do": "press", "keys": ["A"]})
        self.assertEqual(answer["refused"], "the run has ended: the limit of 3600 seconds")     # and no refusal of the bot's
        self.assertEqual((gate.stopped, gate.refusals, self.emulator.calls), ("the limit of 3600 seconds", [], [("run", 1)]))
        self.assertEqual((gate.log[1]["ended"], gate.log[1]["asked"]), ("the limit of 3600 seconds", {"do": "press", "keys": ["A"]}))

    def test_every_read_of_the_screen_is_a_look(self):
        """Whenever the gate reads the screen for the bot, the screen of that frame is in the screen log: also for a
        fact that is withheld or given "after shown", and for a disk that may be inserted only while a text is shown."""
        gate = self.gate()
        bot = self.client(gate)
        self.assertIsNone(bot.fact("room"))                     # frame 0: withheld at the first look
        bot.wait(42)
        self.assertEqual(bot.fact("keys"), 0)                   # frame 42: given "after shown"
        bot.wait(3)
        with self.assertRaisesRegex(Refused, "only while the screen shows"):
            bot.insert("two")                                   # frame 45: refused by what the screen shows
        bot.wait(40)
        self.assertIsNone(bot.fact("secret"))                   # frame 85: never shown
        bot.wait(40)
        bot.eject()
        bot.insert("two")                                       # frame 125: allowed by what the screen shows
        bot.wait(5)
        bot.hello()                                             # frame 130: no read of the screen
        bot.press("A")
        record = gate.close(self.folder)
        frames = [frame for frame, _ in read_screens(self.path("screens.jsonl"))]
        self.assertEqual((frames, record["looks"]), ([0, 42, 45, 85, 125], 5))
        self.assertEqual([call[1] for call in self.emulator.calls if call[0] == "picture"], frames)

    def test_no_more_disks_than_the_run_may_insert(self):
        """Each insert gives the emulator a new copy of the disk, which it keeps until it stops: the copies are limited."""
        gate = self.gate({**GAME, "limits": {"inserts": 3}})
        bot = self.client(gate)
        for unit in (8, 9, 8):
            bot.insert("one", unit)
        with self.assertRaisesRegex(Refused, "insert: the run may insert a disk 3 times"):
            bot.insert("one", 10)
        with self.assertRaisesRegex(Refused, "the game file names no disk"):       # a refusal is no insert
            bot.insert("nine")
        self.assertEqual(sum(call[0] == "attach" for call in self.emulator.calls), 3)
        self.assertEqual(self.game().limits["inserts"], 100)
        gate = self.gate()
        answers = [gate.handle({"do": "insert", "disk": "one", "unit": 8 + number % 4}) for number in range(5000)]
        self.assertEqual((sum("ok" in answer for answer in answers), len(gate.refusals)), (100, 4900))
        self.assertEqual(sum(call[0] == "attach" for call in self.emulator.calls), 100)

    def test_no_more_log_than_the_run_may_make(self):
        """What the gate keeps of a run is limited: each request counts with the size of its entry in the log and 512
        bytes more, each screen logged with its size. At the limit the run ends, which is no refusal."""
        gate = self.gate({**GAME, "limits": {"megabytes": 1}})
        count = 0
        while not gate.stopped and count < 100000:
            count += "ok" in gate.handle({"do": "hello"})
        self.assertEqual((gate.stopped, gate.refusals), ("the limit of 1 megabyte of log", []))
        self.assertTrue(1500 < count < (1 << 20) // 512, count)
        self.assertEqual(gate.log[-1]["ended"], "the limit of 1 megabyte of log")
        gate = self.gate({**GAME, "limits": {"megabytes": 1}})
        self.assertIn("ok", gate.handle({"do": "claim", "claim": {"room": "a" * 600000}}))
        self.assertIn("ok", gate.handle({"do": "step", "step": 1, "action": "b" * 600000}))
        self.assertIn("the run has ended: the limit of 1 megabyte of log", gate.handle({"do": "hello"})["refused"])
        gate = self.gate({**GAME, "limits": {"megabytes": 1}})           # the screens that are logged count too
        while not gate.stopped:
            gate.handle({"do": "fact", "name": "secret"} if len(gate.log) % 2 else {"do": "wait", "frames": 1})
        self.assertLess(len(gate.log), 2048)
        record = gate.close(self.folder)
        self.assertEqual((record["ended"], record["refused"]), ("the limit of 1 megabyte of log", 0))
        sizes = [os.path.getsize(self.path(name)) for name in ("log.jsonl", "screens.jsonl")]
        self.assertLess(sum(sizes), 1 << 20)
        self.assertEqual(self.game().limits["megabytes"], 256)

    def test_a_disk_when_the_screen_asks_for_it(self):
        gate = self.gate()
        bot = self.client(gate)
        bot.wait(120)
        bot.eject()
        bot.insert("two")
        self.assertIn(("attach", self.path("two.g64"), 8), self.emulator.calls)
        with self.assertRaisesRegex(Refused, "there is no disk in drive 9"):
            bot.eject(9)
        gate.close(self.folder)
        self.assertIn("120 insert two", Script.load(self.path("inputs.txt")).text())

    def test_strict(self):
        gate = self.gate(strict=True)
        bot = self.client(gate)
        with self.assertRaisesRegex(Refused, "reading memory"):
            bot.call("read", address=0)
        with self.assertRaisesRegex(Refused, "the run has ended: refused with --strict"):
            bot.wait(1)
        self.assertEqual(self.emulator.calls, [])

    def test_the_bot_never_gets_the_truth(self):
        """Everything that went back to the bot, and the log, hold no value that a rule withheld; the referee has them."""
        samples, answers = [], []
        gate = self.gate(referee=samples.append)
        bot = self.client(gate, answers)
        for _ in range(5):
            self.assertIsNone(bot.fact("secret"))
            bot.wait(1)
        bot.claim(secret=41)
        gate.close(self.folder)
        self.assertNotIn("42", "".join(answers))
        with open(self.path("log.jsonl"), encoding="utf-8") as file:
            self.assertNotIn("42", file.read())
        findings, _ = self.referee(samples)
        self.assertEqual(findings[0], {"frame": 5, "kind": "wrong claim", "name": "secret", "claimed": 41, "truth": 42})
        self.assertTrue(all(sample["truth"]["secret"] == 42 for sample in samples))

    def bot_of_facts(self, gate):
        """Every answer to a bot that asks for every fact at many frames, and looks."""
        answers = []
        bot = self.client(gate, answers)
        for frames in (1, 1, 38, 1, 1, 1, 1, 37, 1, 1, 40, 1):
            for name in ("room", "keys", "secret"):
                bot.call("fact", name=name)
            bot.wait(frames)
            if frames == 1:
                bot.text()
        return answers

    def test_a_fact_never_depends_on_memory(self):
        """The same screens over other memory give the same answers, every one, withheld or not; a fact reads no memory."""
        answers = self.bot_of_facts(self.gate(entries=ENTRIES))
        self.assertEqual(self.bot_of_facts(self.gate(entries=OTHER_MEMORY)), answers)
        self.assertNotIn("read", {call[0] for call in self.emulator.calls})
        given = [json.loads(answer)["value"] for answer in answers if '"value"' in answer]
        self.assertEqual({value for value in given if value is not None}, {"hall", "store", 0, 1})

    def test_a_fact_that_the_screen_shows_twice(self):
        bot = self.client(self.gate({**GAME, "facts": [{"name": "n", "shown": "{value}", "looks": 1}]},
                                    entries=[(0, ["1 2"], {}), (1, ["1 1"], {})]))
        self.assertEqual(bot.call("fact", name="n")["withheld"], "the screen shows more than one value for /{value}/")
        bot.wait(1)
        self.assertEqual(bot.fact("n"), 1)

    def test_the_gate_reads_only_what_the_game_file_names(self):
        """The stand-in refuses every read that was not recorded; a truth that reads elsewhere shows it."""
        document = dict(GAME, truth=GAME["truth"] + [{"name": "other", "read": "d000"}])
        gate = self.gate(document, referee=lambda message: None)
        bot = self.client(gate)
        with self.assertRaisesRegex(Refused, "the gate failed: NotRecorded"):
            bot.claim(other=1)
        self.assertIn("the gate failed", gate.stopped)
        with self.assertRaises(NotRecorded):
            self.emulator.write(0xC000, b"\1")

    def test_a_request_nested_too_deep(self):
        """A claim nested deeper than the gate allows is refused before anything is done with it, so that neither the
        referee nor the readers of the log meet a depth that Python cannot write or read again."""
        samples = []
        gate = self.gate(referee=samples.append)
        for depth in (17, 200, 9000, 9993, 20000):         # Python 3.12 can just read 9993, and cannot write it again
            nested = []
            for _ in range(depth - 1):
                nested = [nested]
            request = {"do": "claim", "claim": {"x": nested}}
            answer = gate.handle(request)
            self.assertIn("nested deeper than 16", answer.get("refused", ""), depth)
        self.assertIn("ok", gate.handle({"do": "claim", "claim": {"x": json.loads("[" * 14 + "]" * 14)}}))
        self.assertEqual(len(samples), 1)
        self.assertTrue(all(isinstance(entry.get("asked", ""), str) for entry in gate.log))
        gate.close(self.folder)
        with open(self.inside("log.jsonl"), encoding="utf-8") as file:
            self.assertEqual(sum("nested deeper than 16" in json.loads(line).get("refused", "") for line in file), 5)

    def test_not_a_number(self):
        """NaN and Infinity are no JSON for any reader but Python's: refused, so that the log stays strict JSON."""
        gate = self.gate()
        for text in ('{"do": "claim", "claim": {"room": NaN}}', '{"do": "claim", "claim": {"items": Infinity}}',
                     '{"do": "wait", "frames": -Infinity}'):
            self.assertIn("NaN or Infinity", gate.handle(json.loads(text)).get("refused", ""), text)
        gate.close(self.folder)
        with open(self.inside("log.jsonl"), encoding="utf-8") as file:
            for line in file:
                json.loads(line, parse_constant=lambda name: self.fail(f"{name} in the log"))

    def test_a_claim_is_of_the_kind_of_its_truth(self):
        """true is not 1, nor 1.0, nor false 0: a claim agrees only with a value of the same kind."""
        samples = []
        gate = self.gate(referee=samples.append)
        gate.handle({"do": "wait", "frames": 45})
        for claim in ({"room": True}, {"room": 1.0}, {"items": False}, {"items": 0.0}, {"room": 1}):
            gate.handle({"do": "claim", "claim": claim})
        referee = Referee(self.game())
        for sample in samples:
            referee.take(sample)
        findings, summary = referee.judge()
        self.assertEqual((summary["claims"], summary["agreed"]), (5, 1))
        self.assertEqual([finding["claimed"] for finding in findings if finding["kind"] == "wrong claim"],
                         [True, 1.0, False, 0.0])

    def test_what_the_referee_keeps_counts(self):
        """Every message to the referee counts towards "megabytes", also the samples that one wait makes: a wide truth
        or a small "every" cannot make the referee keep more than the limit allows."""
        sizes = []
        wide = {**GAME, "truth": [*GAME["truth"], {"name": "screen", "read": "c000-ffff"}], "checks": [],
                "limits": {"megabytes": 1}}
        gate = self.gate(wide, referee=lambda message: sizes.append(len(json.dumps(message))),
                         entries=[(0, ["HALL"], {("ram", 0xC000): bytes(0x4000)})])
        while not gate.stopped and len(sizes) < 1000:
            gate.handle({"do": "claim", "claim": {"room": 0}})
        self.assertEqual(gate.stopped, "the limit of 1 megabyte of log")
        self.assertLess(sum(sizes), (1 << 20) + 2 * max(sizes))
        sizes.clear()
        gate = self.gate({**GAME, "every": 1, "limits": {"megabytes": 1}},
                         referee=lambda message: sizes.append(len(json.dumps(message))))
        while not gate.stopped and len(gate.log) < 10000:
            gate.handle({"do": "wait", "frames": 3000})
        self.assertEqual(gate.stopped, "the limit of 1 megabyte of log")
        self.assertLess(sum(sizes), (1 << 20) + 2 * max(sizes))
        self.assertEqual(gate.log[-1]["ended"], "the limit of 1 megabyte of log")

    def test_the_game_file(self):
        def wrong(change, message):
            with self.subTest(message), self.assertRaisesRegex(FairPlayError, message):
                self.game({**GAME, **change})
        wrong({"facts": [{"name": "a"}]}, 'needs "shown", the text on the screen')
        wrong({"facts": [{"name": "a", "shown": "you carry"}]}, 'must hold "{value}", where the screen shows the value')
        wrong({"facts": [{"name": "a", "shown": "{value}", "read": "c000"}]}, 'read from the screen, never from memory')
        wrong({"facts": [{"name": "a", "shown": "{value}", "mask": 3}]}, 'read from the screen, never from memory')
        wrong({"facts": [{"name": "a", "shown": "{value}", "value": {"table": {"0": "x"}}}]}, '"value" must be')
        wrong({"facts": [{"name": "a", "shown": "{value}", "value": {"words": [1]}}]}, '"value" must be')
        wrong({"facts": [{"name": "a", "shown": "(?P<value>x){value}"}]}, 'not a regular expression')
        for shown in ("a|{value}", "hall( {value})?", "{value}|store", "x{value}*", "(?!{value})x", "(x)?(?(1){value}|y)",
                      "((a{value})|b)+"):
            wrong({"facts": [{"name": "a", "shown": shown}]}, 'can match without its value')
        for shown in ("^{value} ", "(?:x{value})+", "room {value}( now)?", "(hall|store) {value}", "(?=.*lit){value}",
                      "{value} of {value}"):
            self.game({**GAME, "facts": [{"name": "a", "shown": shown}]})
        optional = module.Fact("a", "a|{value}", pattern=re.compile(r"a|(?P<value>\d+)", re.I))
        self.assertEqual(module._shown_value(optional, ["A"]), (None, "/a|{value}/ is not on the screen now"))
        self.assertEqual(module._shown_value(optional, ["A 7"]), (7, None))
        wrong({"truth": [{"name": "a", "read": "zz"}]}, '"read": not a hexadecimal')
        wrong({"facts": [{"name": "a", "shown": "{value}", "rule": "always"}]}, '"rule" must be one of')
        wrong({"start_disk": "nine"}, "start_disk: 'nine' is not one of the disks")
        wrong({"screen": {}}, 'screen: needs a "font"')
        wrong({"checks": [{"truth": "nothing", "most": 1}]}, 'check 1: must name a "truth"')
        wide = [*GAME["truth"], {"name": "wide", "read": "c000-c007"}]
        for check in ({"truth": "wide", "most": 1}, {"truth": "wide", "least": 0}, {"truth": "wide", "equals": 1},
                      {"truth": "wide", "equals": "00"}, {"truth": "room", "equals": "00"}, {"truth": "room", "most": "1"},
                      {"truth": "room", "least": True}, {"truth": "room", "equals": 1.0}):
            wrong({"truth": wide, "checks": [check]}, "check 1: ")
        self.game({**GAME, "truth": wide, "checks": [{"truth": "wide", "equals": "00" * 8}, {"truth": "room", "most": 3}]})
        wrong({"limits": {"wait": 0}}, "limits: wait: must be one of")
        wrong({"addresses": {}}, "unknown entries: addresses")
        Game.load(os.path.join(ROOT, "examples", "maze-fairplay.json"))
        with open(os.path.join(ROOT, "docs", "bots-and-proof.md"), encoding="utf-8") as file:
            guard = file.read()
        guard = guard[guard.index("## Fair-play guard"):]
        block = guard[guard.index("A game file, as"):].split("```json\n", 1)[1].split("```", 1)[0]
        Game(json.loads(block))                                 # the documentation's own example is a good game file
        for text in (guard, module.__doc__):                    # the port and token are on VICE's command line
            self.assertIn("command line", text)
        with self.assertRaisesRegex(FairPlayError, "starts with the disk one in drive 8: make the emulator and the script"):
            Gate(self.game(), FakeEmulator(ENTRIES), {"one": self.path("one.g64")})
        with self.assertRaisesRegex(FairPlayError, "the disk one: .* is not the file that the game file names"):
            self.gate({**GAME, "disks": {"one": {"sha256": "0" * 64}, "two": {}}})


BOT = '''
import json, os, sys
from c64re.fairplay import Client, Refused
gate = Client()
print("referee file", os.path.exists(os.path.join(sys.argv[1], "referee.jsonl")), file=sys.stderr)
print("emulator", [name for name in os.environ if "VICE" in name or "MCP" in name], file=sys.stderr)
gate.hello()
for request in ({"do": "read", "address": 49152}, {"do": "write", "address": 49152, "data": "01"}):
    try:
        gate.call(**request)
    except Refused as refusal:
        print("refused:", refusal, file=sys.stderr)
sys.stdout.write("not json\\n"); sys.stdout.flush(); print("answer", sys.stdin.readline().strip(), file=sys.stderr)
gate.wait(41)
gate.text()
gate.wait(1)
gate.step(1, "take")
gate.tap("T", hold=1, after=1)
gate.claim(room=1)
'''


class InProcesses(Base):
    """The bot and the referee as processes of their own, the emulator as the stand-in."""

    def test_a_run(self):
        bot = self.path("bot.py", BOT.encode())
        lines = []
        record = module.run(self.game(), FakeEmulator(ENTRIES), [sys.executable, bot, self.inside("run")], self.path("run"),
                            {"one": self.path("one.g64")}, self.start(), game_path=self.path("game.json"),
                            say=lines.append)
        self.assertEqual((record["refused"], record["ended"], record["bot_exit_status"]), (3, "the bot ended", 0))
        self.assertEqual(record["frames"], 44)
        with open(self.inside("run", "bot-errors.txt"), encoding="utf-8") as file:
            said = file.read()
        self.assertIn("referee file False", said)       # the referee writes only when the run is over
        self.assertIn("emulator []", said)
        self.assertIn("refused: 'read' is not something a person at the machine can do", said)
        self.assertIn('answer {"refused": "a request is an object with \\"do\\"", "frame": 0}', said)
        with open(self.inside("run", "referee.jsonl"), encoding="utf-8") as file:
            entries = [json.loads(line) for line in file]
        self.assertEqual(entries[-1]["summary"], {"samples": 3, "claims": 1, "agreed": 1, "findings": 0, "passed": True})
        self.assertIn("refused: 3; steps: 1; frames looked at: 1", lines[0])
        self.assertIn("referee: 3 samples, 1 of 1 claim right, 0 findings", module.report(self.path("run")))
        self.assertEqual(sorted(os.listdir(self.path("run"))),
                         ["bot-errors.txt", "inputs.txt", "log.jsonl", "record.json", "referee.jsonl",
                          "screens.jsonl", "steps.jsonl"])
        with self.assertRaisesRegex(FairPlayError, "already exists"):
            module.run(self.game(), FakeEmulator(ENTRIES), [sys.executable, bot], self.path("run"))

    def test_a_bot_that_sends_malformed_requests(self):
        """The run goes on after each, and ends as the bot ends it, with its record."""
        lines = [json.dumps(request) for request in MALFORMED] + ["[" * 100000, json.dumps({"do": "hello"}),
                                                                   json.dumps({"do": "end"})]
        bot = self.path("bot.py", textwrap.dedent(f'''
            import sys
            for line in {lines!r}:
                print(line, flush=True)
                print(sys.stdin.readline().strip()[:100], file=sys.stderr)
        ''').encode())
        record = module.run(self.game(), FakeEmulator(ENTRIES), [sys.executable, bot], self.path("run"),
                            script=self.start(), say=lambda text: None)
        self.assertEqual((record["refused"], record["ended"], record["bot_exit_status"]),
                         (len(MALFORMED) + 1, "the bot ended it", 0))
        self.assertTrue(os.path.exists(self.inside("run", "record.json")))
        with open(self.inside("run", "bot-errors.txt"), encoding="utf-8") as file:
            said = file.read().splitlines()
        self.assertEqual(len(said), len(lines))
        self.assertTrue(all(line.startswith('{"refused"') for line in said[:-2]), said)
        self.assertTrue(said[-2].startswith('{"ok": true'))

    def test_a_bot_that_sends_text_that_cannot_be_written(self):
        """Half a surrogate pair, escaped as JSON allows or as bytes, is refused; the run ends with all its files."""
        bot = self.path("bot.py", textwrap.dedent('''
            import sys
            for line in (b'{"do": "fact", "name": "\\\\ud800"}', b'{"do": "claim", "claim": {"\\xed\\xa0\\x80": 1}}',
                         b'{"do": "\\\\udfff"}', b'{"do": "step", "step": "\\\\ud800", "action": "x"}', b'{"do": "end"}'):
                sys.stdout.buffer.write(line + b"\\n")
                sys.stdout.flush()
                print(sys.stdin.readline().strip()[:100], file=sys.stderr)
        ''').encode())
        said = []
        record = module.run(self.game(), FakeEmulator(ENTRIES), [sys.executable, bot], self.path("run"),
                            script=self.start(), game_path=self.path("game.json"), say=said.append)
        self.assertEqual((record["refused"], record["ended"], record["steps"]), (4, "the bot ended it", 0))
        self.assertEqual(sorted(os.listdir(self.path("run"))),
                         ["bot-errors.txt", "inputs.txt", "log.jsonl", "record.json", "referee.jsonl",
                          "screens.jsonl", "steps.jsonl"])
        said[0].encode("utf-8")
        self.assertEqual(said[0].count("REFUSED"), 4)
        module.check_files(self.path("run"))

    def test_a_bot_that_fails(self):
        bot = self.path("bot.py", b"import sys\nsys.exit('cannot go on')\n")
        record = module.run(self.game(), FakeEmulator(ENTRIES), [sys.executable, bot], self.path("run"),
                            script=self.start(), say=lambda text: None)
        self.assertEqual((record["ended"], record["bot_exit_status"]), ("the bot ended", 1))
        self.assertIn("the bot ended with the exit status 1; see bot-errors.txt", module.report(self.inside("run")))

    def within(self, seconds, function):
        """function()'s result, or a failure if it takes longer than so many seconds."""
        result = []
        thread = threading.Thread(target=lambda: result.append(function()), daemon=True)
        thread.start()
        thread.join(seconds)
        self.assertFalse(thread.is_alive(), f"still running after {seconds} seconds")
        return result[0]

    def test_a_bot_that_never_reads_its_answers(self):
        """It fills the pipe of its answers; the limit of seconds still ends the run, with its record."""
        bot = self.path("bot.py", b"import sys, time\nfor _ in range(200000):\n    sys.stdout.write('{\"do\": \"hello\"}\\n')"
                                  b"\nsys.stdout.flush()\ntime.sleep(3600)\n")
        began = time.monotonic()
        record = self.within(30, lambda: module.run(
            self.game({**GAME, "limits": {"seconds": 2}}), FakeEmulator(ENTRIES), [sys.executable, bot], self.path("run"),
            script=self.start(), game_path=self.path("game.json"), say=lambda text: None))
        self.assertLess(time.monotonic() - began, 10)
        self.assertEqual(record["ended"], "the limit of 2 seconds")
        self.assertIsNotNone(record["bot_exit_status"])
        self.assertGreater(record["requests"]["hello"], 100)

    def test_one_request_with_very_many_keys(self):
        """170,000 keys in one line: no emulator call for each, so the limit of seconds holds."""
        class SlowKeys(FakeEmulator):
            def press(self, *keys):
                time.sleep(0.0005 * len(keys))
                return super().press(*keys)
            release = press
        bot = self.path("bot.py", textwrap.dedent('''
            import json, sys
            for do in ("press", "release", "press"):
                print(json.dumps({"do": do, "keys": ["A"] * 170000}), flush=True)
                print(sys.stdin.readline().strip()[:100], file=sys.stderr)
        ''').encode())
        began = time.monotonic()
        record = self.within(30, lambda: module.run(
            self.game({**GAME, "limits": {"seconds": 2}}), SlowKeys(ENTRIES), [sys.executable, bot], self.path("run"),
            script=self.start(), say=lambda text: None))
        self.assertLess(time.monotonic() - began, 10)
        self.assertEqual((record["refused"], record["ended"]), (3, "the bot ended"))

    def test_a_bot_that_sends_requests_without_end(self):
        """It reads its answers, and always has the next requests on their way; the limit of seconds still ends the run."""
        bot = self.path("bot.py", textwrap.dedent('''
            import sys, threading
            threading.Thread(target=lambda: [None for line in sys.stdin], daemon=True).start()
            while True:
                sys.stdout.write('{"do": "hello"}\\n' * 1000)
                sys.stdout.flush()
        ''').encode())
        began = time.monotonic()
        record = self.within(30, lambda: module.run(
            self.game({**GAME, "limits": {"seconds": 2}}), FakeEmulator(ENTRIES), [sys.executable, bot], self.path("run"),
            script=self.start(), game_path=self.path("game.json"), say=lambda text: None))
        self.assertLess(time.monotonic() - began, 10)
        self.assertEqual((record["ended"], record["refused"]), ("the limit of 2 seconds", 0))
        self.assertTrue(os.path.exists(self.inside("run", "record.json")))

    def with_a_child(self, body, session=False):
        """A run of a bot that starts a child, which holds the bot's pipes open for a minute: (the record, the seconds it
        took, the child's process number)."""
        bot = self.path("bot.py", textwrap.dedent(f'''
            import subprocess, sys
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session={session})
            print(child.pid, file=sys.stderr, flush=True)
        ''').encode() + textwrap.dedent(body).encode())
        began = time.monotonic()
        record = self.within(30, lambda: module.run(
            self.game({**GAME, "limits": {"seconds": 2}}), FakeEmulator(ENTRIES), [sys.executable, bot], self.path("run"),
            script=self.start(), game_path=self.path("game.json"), say=lambda text: None))
        took = time.monotonic() - began
        with open(self.inside("run", "bot-errors.txt"), encoding="utf-8") as file:
            child = int(file.readline())
        self.addCleanup(self.kill, child)
        self.assertTrue(os.path.exists(self.inside("run", "record.json")))
        return record, took, child

    @staticmethod
    def kill(pid):
        try:
            os.kill(pid, 9)
        except ProcessLookupError:
            pass

    @staticmethod
    def runs(pid):
        """Whether a process is there and has not ended."""
        try:
            with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as file:
                return file.read().rpartition(")")[2].split()[0] != "Z"
        except OSError:
            return False

    def gone(self, pid):
        limit = time.monotonic() + 5
        while self.runs(pid) and time.monotonic() < limit:
            time.sleep(0.05)
        return not self.runs(pid)

    @unittest.skipUnless(os.path.exists("/proc/self/stat"), "needs /proc, to see whether the child has ended")
    def test_a_bot_that_starts_a_child_and_ends(self):
        """The bot ends its run, and its child still holds its pipes: the run ends, and the child with it."""
        record, took, child = self.with_a_child('''
            print('{"do": "end"}', flush=True)
            sys.stdin.readline()
        ''')
        self.assertLess(took, 10)
        self.assertEqual((record["ended"], record["bot_exit_status"]), ("the bot ended it", 0))
        self.assertTrue(self.gone(child), "the bot's child outlived the run")

    @unittest.skipUnless(os.path.exists("/proc/self/stat"), "needs /proc, to see whether the child has ended")
    def test_a_bot_that_starts_a_child_and_never_reads(self):
        """The bot has ended, nobody reads its answers, and its child holds that pipe open: the limit of seconds ends
        the run, and the child."""
        record, took, child = self.with_a_child('''
            for _ in range(200000):
                sys.stdout.write('{"do": "hello"}\\n')
            sys.stdout.flush()
        ''')
        self.assertLess(took, 10)
        self.assertEqual(record["ended"], "the limit of 2 seconds")
        self.assertTrue(self.gone(child), "the bot's child outlived the run")

    @unittest.skipUnless(os.path.exists("/proc/self/stat"), "needs /proc, to see whether the child has ended")
    def test_a_child_that_leaves_the_bots_group(self):
        """Such a child is not killed, which the README says; but it cannot hold the run: that ends, with its record."""
        for number, body in enumerate(('''
            print('{"do": "end"}', flush=True)
            sys.stdin.readline()
        ''', '''
            for _ in range(200000):
                sys.stdout.write('{"do": "hello"}\\n')
            sys.stdout.flush()
        ''')):
            with self.subTest(number):
                record, took, child = self.with_a_child(body, session=True)
                self.assertLess(took, 15)
                self.assertEqual(record["ended"], ("the bot ended it", "the limit of 2 seconds")[number])
                self.assertTrue(self.runs(child))
                self.kill(child)
                os.rename(self.inside("run"), self.inside(f"run{number}"))

    def test_an_emulator_that_fails(self):
        """The emulator is gone in the middle of a run, also for the truth at the end: the run still gets all its files."""
        from c64re.emulator import EmulatorError

        class Dying(FakeEmulator):
            def run(self, frames=1):
                if self.frame >= 20:
                    raise EmulatorError("the emulator has ended")
                return super().run(frames)

            def read(self, address, size=1, bank="cpu"):
                if self.frame >= 20:
                    raise EmulatorError("the emulator has ended")
                return super().read(address, size, bank)
        bot = self.path("bot.py", b"from c64re.fairplay import Client\ngate = Client()\ngate.claim(room=0)\n"
                                  b"for _ in range(5):\n    gate.wait(10)\n")
        record = self.within(30, lambda: module.run(
            self.game(), Dying(ENTRIES), [sys.executable, bot], self.path("run"), script=self.start(),
            game_path=self.path("game.json"), say=lambda text: None))
        self.assertIn("the emulator failed: the emulator has ended", record["ended"])
        self.assertIn("no truth was read at the end", record["ended"])
        self.assertEqual((record["frames"], record["refused"]), (20, 0))
        module.check_files(self.path("run"))
        with open(self.inside("run", "referee.jsonl"), encoding="utf-8") as file:
            self.assertEqual(json.loads(file.readlines()[-1])["summary"]["samples"], 1)

    def test_a_referee_that_fails(self):
        """The game file is not the one that the gate has when the referee reads it: the referee refuses it, and the run
        fails, but with its record, which says so."""
        game = self.game()
        other = self.path("other.json", json.dumps({**GAME, "checks": []}).encode())
        bot = self.path("bot.py", b"from c64re.fairplay import Client\ngate = Client()\ngate.wait(5)\ngate.claim(room=0)\n")
        said = []
        with self.assertRaisesRegex(FairPlayError, "the referee failed: .*not the game file of this run"):
            module.run(game, FakeEmulator(ENTRIES), [sys.executable, bot], self.path("run"), script=self.start(),
                       game_path=other, say=said.append)
        record = module.check_files(self.path("run"))
        self.assertIn("not the game file of this run", record["referee_failed"])
        self.assertEqual((record["ended"], record["frames"], record["game_sha256"]), ("the bot ended", 5, game.sha256))
        self.assertIn("the referee failed", module.report(self.path("run")))
        self.assertFalse(os.path.exists(self.inside("run", "referee.jsonl")))

    def test_a_bot_that_sends_large_claims_without_end(self):
        """Each claim is kept, by the gate and by the referee: the limit of megabytes ends the run before they fill the
        memory, and all its files are written."""
        bot = self.path("bot.py", textwrap.dedent('''
            import sys
            line = '{"do": "claim", "claim": {"room": "' + "a" * 1000000 + '"}}\\n'
            while True:
                sys.stdout.write(line)
                sys.stdout.flush()
                if "ended" in sys.stdin.readline():
                    break
        ''').encode())
        record = self.within(60, lambda: module.run(
            self.game({**GAME, "limits": {"megabytes": 3, "seconds": 50}}), FakeEmulator(ENTRIES), [sys.executable, bot],
            self.path("run"), script=self.start(), game_path=self.path("game.json"), say=lambda text: None))
        self.assertEqual((record["ended"], record["refused"]), ("the limit of 3 megabytes of log", 0))
        self.assertEqual(record["requests"]["claim"], 2)      # each counts twice: in the log, and with the referee
        module.check_files(self.path("run"))
        self.assertLess(os.path.getsize(self.inside("run", "log.jsonl")), 5 << 20)
        report = module.report(self.path("run"))                # names each wrong claim, in short
        self.assertEqual(report.count("the bot claimed room = 'aaaa"), record["requests"]["claim"])
        self.assertLess(len(report), 2000)
        with open(self.inside("run", "referee.jsonl"), encoding="utf-8") as file:
            self.assertEqual(json.loads(file.readlines()[-1])["summary"]["claims"], record["requests"]["claim"])

    def test_a_wait_longer_than_the_run_may_last(self):
        """A wait is cut at the limit of seconds, in the frame where it was."""
        class Slow(FakeEmulator):
            def run(self, frames=1):
                time.sleep(frames / 100)
                return super().run(frames)
        bot = self.path("bot.py", b"from c64re.fairplay import Client\nClient().wait(3000)\n")
        began = time.monotonic()
        record = self.within(30, lambda: module.run(
            self.game({**GAME, "every": 0, "limits": {"seconds": 1}}), Slow(ENTRIES), [sys.executable, bot],
            self.path("run"), script=self.start(), say=lambda text: None))
        self.assertLess(time.monotonic() - began, 10)
        self.assertEqual(record["ended"], "the limit of 1 seconds")
        self.assertLess(record["frames"], 3000)
        self.assertEqual(record["refused"], 0)
        with open(self.inside("run", "log.jsonl"), encoding="utf-8") as file:
            entry = json.loads(file.readline())
        self.assertEqual((entry["do"], entry["ended"], entry["frames"]), ("wait", "the limit of 1 seconds", record["frames"]))

    def test_a_run_that_cannot_start(self):
        """A run that fails before the bot runs leaves no folder, no file and no process: never a referee that says
        "passed"."""
        def children():
            found = set()
            for task in os.listdir("/proc/self/task"):
                with open(f"/proc/self/task/{task}/children", encoding="ascii") as file:
                    found.update(file.read().split())
            return found
        before = children()
        wrong = self.game({**GAME, "disks": {"one": {"sha256": "0" * 64}, "two": {}}})
        with self.assertRaisesRegex(FairPlayError, "is not the file that the game file names"):
            module.run(wrong, FakeEmulator(ENTRIES), [sys.executable, "-c", "pass"], self.path("run1"),
                       {"one": self.path("one.g64")}, self.start(), game_path=self.path("game.json"))
        self.assertFalse(os.path.exists(self.inside("run1")))
        with self.assertRaises(OSError):
            module.run(self.game(), FakeEmulator(ENTRIES), [self.inside("no", "such", "bot")], self.path("run2"),
                       {"one": self.path("one.g64")}, self.start(), game_path=self.path("game.json"))
        self.assertFalse(os.path.exists(self.inside("run2")))
        os.mkdir(self.inside("run3"))                   # a folder that was there, empty, stays, and stays empty
        with self.assertRaises(OSError):
            module.run(self.game(), FakeEmulator(ENTRIES), [self.inside("no", "such", "bot")], self.path("run3"),
                       {"one": self.path("one.g64")}, self.start(), game_path=self.path("game.json"))
        self.assertEqual(os.listdir(self.inside("run3")), [])
        time.sleep(0.5)
        self.assertEqual(children() - before, set())

    def test_a_claim_nested_too_deep_from_a_bot(self):
        """The bot is refused; the referee goes on, its findings are written, and report() reads the run."""
        bot = self.path("bot.py", textwrap.dedent('''
            import sys
            def call(line):
                sys.stdout.write(line + "\\n"); sys.stdout.flush()
                return sys.stdin.readline()
            call('{"do": "wait", "frames": 5}')
            call('{"do": "claim", "claim": {"room": 77}}')
            for depth in (14, 990, 5000, 9993, 12000):      # 14 lists in a claim in a request are 16 levels
                print(call('{"do": "claim", "claim": {"x": ' + "[" * depth + "]" * depth + '}}')[:60], file=sys.stderr)
            call('{"do": "end"}')
        ''').encode())
        record = module.run(self.game(), FakeEmulator(ENTRIES), [sys.executable, bot], self.path("run"),
                            {"one": self.path("one.g64")}, self.start(), game_path=self.path("game.json"),
                            say=lambda text: None)
        self.assertNotIn("referee_failed", record)
        self.assertEqual(record["ended"], "the bot ended it")
        report = module.report(self.path("run"))
        self.assertIn("the bot claimed room = 77, the truth was 0", report)
        self.assertEqual(record["refused"], 4)              # those that Python cannot read are refused as no request
        self.assertGreaterEqual(report.count("nested deeper than 16"), 2, report)
        self.assertIn("claim 2", report)

    def test_a_bot_that_does_not_answer(self):
        bot = self.path("bot.py", b"import time\ntime.sleep(30)\n")
        record = module.run(self.game({**GAME, "limits": {"seconds": 1}}), FakeEmulator(ENTRIES), [sys.executable, bot],
                            self.path("run"), script=self.start(), game_path=self.path("game.json"),
                            say=lambda text: None)
        self.assertEqual(record["ended"], "the limit of 1 seconds")


MAZE = runpy.run_path(os.path.join(ROOT, "examples", "maze.py"))


class WithTheStandInForVice(WithFolder):
    """The made-up maze of examples/maze.py in the stand-in for VICE: the referee reads the truth in the live run and, from
    outside, in a replay of its inputs, and both agree."""

    def inside(self, *parts):
        return os.path.join(self.folder, *parts)

    def test_judge_from_outside(self):
        from c64re.emulator import Config, Emulator
        from tests.fakevice import config
        program = self.path("maze.prg", MAZE["PROGRAM"])
        self.path("font.txt", font().to_text().encode())
        game = Game.load(self.path("game.json", json.dumps({
            "screen": {"font": {"file": "font.txt"}}, "truth": [{"name": "room", "read": "cf00"},
                                                               {"name": "items", "read": "cf01"}], "every": 20}).encode()))
        settings = config(autostart=program)
        bot = self.path("bot.py", textwrap.dedent('''
            from c64re.fairplay import Client
            gate = Client()
            gate.wait(30)
            for direction, room in (("right", 1), ("left", 0), ("down", 3)):
                gate.joystick(direction); gate.wait(3); gate.joystick(); gate.wait(10)
                gate.claim(room=room)
            gate.claim(items=1)
        ''').encode())
        with Emulator(settings) as emulator:
            record = module.run(game, emulator, [sys.executable, bot], self.path("run"), game_path=self.path("game.json"),
                                say=lambda text: None)
        self.assertEqual(record["refused"], 0)
        with open(self.inside("run", "referee.jsonl"), encoding="utf-8") as file:
            live = [json.loads(line) for line in file]
        self.assertEqual([entry["finding"]["name"] for entry in live if "finding" in entry], ["items"])
        findings, summary = module.judge(settings, game, self.path("run"))
        self.assertEqual([(finding["frame"], finding["name"]) for finding in findings],
                         [(entry["finding"]["frame"], "items") for entry in live if "finding" in entry])
        self.assertEqual((summary["claims"], summary["agreed"]), (4, 3))
        self.assertIsInstance(settings, Config)
        self.judge_a_changed_run(settings, game)
        self.judge_with_another_game_file(settings, game)

    def judge_with_another_game_file(self, settings, game):
        """judge refuses a game file that is not the one of the run, by the sha256 in record.json, before it plays."""
        looser = {**game.document, "limits": {"wait": 100000}, "note": "the same truth, other rules"}
        for other in (Game.load(self.path("looser.json", json.dumps(looser).encode())), Game(game.document, self.folder)):
            with self.subTest(other.sha256), self.assertRaisesRegex(FairPlayError, "another game file|not from a file"):
                module.judge(settings, other, self.path("run"))
        with open(self.inside("run", "record.json"), encoding="utf-8") as file:
            record = json.load(file)
        self.assertEqual(record["game_sha256"], game.sha256)
        with open(self.path("game.json"), "rb") as file:
            same = Game.load(self.path("copy.json", file.read()))       # the same bytes in another place
        self.assertEqual(module.judge(settings, same, self.path("run"))[1]["agreed"], 3)

    def judge_a_changed_run(self, settings, game):
        """judge refuses a run whose files are not the ones that record.json names, before it plays anything."""
        def changed(name, change, message):
            with open(self.inside("run", name), "rb") as file:
                was = file.read()
            with open(self.inside("run", name), "wb") as file:
                file.write(change(was))
            try:
                with self.subTest(name=name, message=message), self.assertRaisesRegex(FairPlayError, message):
                    module.judge(settings, game, self.path("run"))
            finally:
                with open(self.inside("run", name), "wb") as file:
                    file.write(was)
        without_the_wrong_claim = lambda data: b"".join(line for line in data.splitlines(True) if b'"items"' not in line)
        changed("log.jsonl", without_the_wrong_claim, "log.jsonl: its sha256 is not the one in record.json")
        for name in ("inputs.txt", "steps.jsonl", "screens.jsonl", "bot-errors.txt", "referee.jsonl"):
            changed(name, lambda data: data + b"\n", f"{name}: its sha256 is not the one in record.json")

        def record(change):
            return lambda data: json.dumps(change(json.loads(data))).encode()
        changed("record.json", record(lambda r: {**r, "files": {k: v for k, v in r["files"].items() if k != "log.jsonl"}}),
                "record.json holds no sha256 of log.jsonl")
        changed("record.json", record(lambda r: {**r, "files": {**r["files"], "../game.json": "0" * 64}}),
                "record.json names a file that is no file of a run: '../game.json'")
        os.rename(self.inside("run", "steps.jsonl"), self.inside("run", "gone"))
        try:
            with self.assertRaisesRegex(FairPlayError, "steps.jsonl is missing"):
                module.judge(settings, game, self.path("run"))
        finally:
            os.rename(self.inside("run", "gone"), self.inside("run", "steps.jsonl"))
        self.assertEqual(module.judge(settings, game, self.path("run"))[1]["agreed"], 3)


class WithTheRealEmulator(WithVice):
    """The made-up maze, loaded from its disk in VICE by a bot that types, walks and reads the screen through the gate."""

    def write(self, name, data):
        with open(self.path(name), "wb") as file:
            file.write(data)
        return self.path(name)

    def inside(self, *parts):
        return os.path.join(self.folder, *parts)

    def test_the_maze(self):
        from c64re.clues import screens_from_recording
        from c64re.emulator import Config
        from c64re.recording import record, verify
        emulator = self.start()
        rom = emulator.read(0xD000, 4096, "rom")
        emulator.stop()
        self.write("chargen.bin", rom)
        disks = MAZE["disks"](self.folder)
        document = {"start_disk": "maze", "disks": {"maze": {}}, "screen": {"font": {"rom": "chargen.bin"}, "paper": 6},
                    "facts": [{"name": "room", "shown": "^{value} "}, {"name": "items", "shown": "the items are {value}"}],
                    "truth": [{"name": "room", "read": "cf00"}, {"name": "items", "read": "cf01"}],
                    "checks": [{"truth": "room", "most": 3}], "every": 500}
        game_path = self.write("maze.json", json.dumps(document).encode())
        bot = self.write("bot.py", textwrap.dedent('''
            import sys
            from c64re.fairplay import Client, Refused
            gate = Client()
            def until(text, times=1, most=20000):
                while sum(line.count(text) for line in gate.text()) < times:
                    gate.wait(25)
                    most -= 25
                    assert most > 0, text
            for request in ({"do": "read", "address": 52992}, {"do": "load", "name": "x"}, {"do": "reset"}):
                try:
                    gate.call(**request)
                except Refused as refusal:
                    print(refusal, file=sys.stderr)
            until("READY.")
            gate.type('LOAD"MAZE",8,1\\n')
            until("READY.", 2)
            gate.type("SYS49152\\n")
            gate.wait(10)
            room = None
            while room is None:
                gate.wait(1)
                room = gate.fact("room")
            gate.claim(room=room)
            gate.step(1, "walk")
            gate.joystick("right"); gate.wait(3); gate.joystick(); gate.wait(5)
            gate.text()
            gate.wait(2)
            gate.step(2, "take")
            gate.tap("T", hold=2, after=4)
            gate.claim(items=1)
            print("items", gate.fact("items"), file=sys.stderr)
        ''').encode())
        settings = Config(program=VICE, speed_up=self.speed_up, folder=self.work, ports=(6800, 6899))
        game = Game.load(game_path)
        live, script = module.start_emulator(settings, game, disks, None)
        try:
            outcome = module.run(game, live, [sys.executable, bot], self.path("run"), disks, script, game_path=game_path,
                                 say=lambda text: None)
        finally:
            live.stop()
        self.assertEqual(outcome["refused"], 3)
        with open(self.inside("run", "bot-errors.txt"), encoding="utf-8") as file:
            said = file.read()
        self.assertIn("items None", said)                       # never shown, never given
        self.assertEqual(said.count("is not something a person at the machine can do"), 3)
        clues = Clues.parse({"clues": [{"id": "store", "pattern": "^1 "}],
                             "needs": [{"action": "take", "clues": ["store"]}], "free": ["walk"]})
        report = check(clues, read_steps(self.inside("run", "steps.jsonl")), read_screens(self.inside("run", "screens.jsonl")))
        self.assertTrue(report.passed, str(report))
        findings, summary = module.judge(settings, game, self.path("run"), disks)
        self.assertEqual((findings, summary["claims"], summary["agreed"]), ([], 2, 2))
        with open(self.inside("run", "referee.jsonl"), encoding="utf-8") as file:
            self.assertEqual(json.loads(file.readlines()[-1])["summary"]["passed"], True)
        recorded = record(settings, Script.load(self.inside("run", "inputs.txt")), self.path("rec"), disks, video=False)
        self.assertTrue(verify(recorded.folder).passed)
        screens = [(entry["frame"], tuple(entry["text"])) for entry in screens_from_recording(
            recorded.folder, Font.from_rom(rom), 32, 23, 40, 25, 6) if "frame" in entry]
        self.assertTrue(check(clues, read_steps(self.inside("run", "steps.jsonl")), screens).passed)
