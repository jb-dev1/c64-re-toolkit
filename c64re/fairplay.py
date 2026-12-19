r"""Let a bot play a game in the emulator only through what a person could do and see, log everything it saw and did, and
let a referee in a process of its own, which answers the bot nothing, check the truth.

    python3 -m c64re.fairplay run emulator.ini game.json run1 --disk maze=maze.g64 -- python3 mybot.py
    python3 -m c64re.fairplay report run1
    python3 -m c64re.clues check clues.json run1/steps.jsonl --screens run1/screens.jsonl
    python3 -m c64re.recording record emulator.ini run1/inputs.txt run1.rec --disk maze=maze.g64

The bot is a program of its own, in any language. It gets the gate on its standard input and output, one line of JSON for
each request and one for each answer, and nothing else. It is not given the emulator, its port or its token; but as the
same user it could find both on VICE's command line, so run it as another user where that matters: the guard is a referee
for a bot, not a security sandbox. In Python:

    from c64re.fairplay import Client
    gate = Client()                             # stdin and stdout; print anything else to stderr
    gate.press("T"); gate.wait(3); gate.release("T")
    gate.joystick("up", port=2); gate.wait(2); gate.joystick()
    picture = gate.picture()                    # an Image of colour numbers, as the screen shows them now
    lines = gate.text()                         # the text on the screen, read with the font of the game file
    gate.fact("room")                           # a fact that the game file allows, or None while its rule withholds it
    gate.step(1, "take"); gate.claim(room=1); gate.end()

The gate serves a fixed list of requests and refuses everything else: reading or changing memory or registers,
snapshots, a reset, a disk that the game file does not name or that is not the very file, and anything it does not know. Each refusal is logged; with --strict the first one ends the run. Every look is logged with its frame: whenever
the gate reads the screen for the bot, for the picture, the text, a fact, or a disk that depends on the screen, the text of
that screen goes into the screen log.

The game file, JSON, holds everything about one game; the code knows nothing about any:

    {"model": "ntsc",
     "disks": {"maze": {"sha256": "...", "when": "insert disk"}},     # the bot may insert it only while this is shown
     "start_disk": "maze",                                             # in drive 8 at power-on
     "screen": {"font": {"rom": "chargen.bin"}, "x": 32, "y": 23, "columns": 40, "rows": 25, "paper": 6},
     "facts": [{"name": "room", "shown": "^{value} ", "rule": "while shown", "looks": 2}],
     "truth": [{"name": "room", "read": "cf00"}, {"name": "door", "read": "cf02"}],
     "every": 50,
     "checks": [{"truth": "door", "most": 1}],
     "limits": {"frames": 100000, "seconds": 600}}
                # by default "wait" 3000, "frames" 1000000, "seconds" 3600, "inserts" 100, "megabytes" 256; "every" 0

A fact is read by the gate from the text of the screen, never from memory, so that no answer, given or withheld, depends on
memory. The pattern "shown" must hold "{value}", where the screen shows the value: "value" is "number", decimal digits
(default), "hex", hexadecimal digits, or {"words": ["hall", ...]}, one of these texts. The fact is given under its rule:
"while shown", while the screen shows it now; or "after shown", the value that the screen showed last. With "looks", the
screen must have shown the same value at so many reads in different frames in a row (default 2), because a screen that is
being drawn can show a value in part. A fact without "{value}", or with "read", "bank" or "mask", is refused: memory is
for "truth".

The referee is a process of its own. The gate sends it the "truth" read from the emulator every "every" frames, at each step,
at each claim of the bot and at the end, and the claims. It answers nothing: its output goes to a file, written when the run
is over. It compares each claim with the truth of the same name, and checks the truth against "checks": "least", "most" or
"equals". The command judge is the same referee from outside any player: it plays the inputs of a run again in an emulator
of its own and reads the truth there.

A run is a folder:

    record.json     the sha256 of the game file and of the font, the emulator, the start and the end, counts, refusals,
                    the sha256 of each file
    log.jsonl       every request of the bot, with its frame and what it got, or why it was refused
    inputs.txt      everything pressed, as a script of c64re.inputs, from power-on: c64re.recording records it again
    steps.jsonl     the bot's steps, for c64re.clues
    screens.jsonl   the text of the screen at each frame where the gate read it for the bot: a look at the picture or the
                    text, a request for a fact, given or withheld, or an insert that depends on the screen; for c64re.clues
    referee.jsonl   the referee's samples, findings and summary
    bot-errors.txt  what the bot wrote to its standard error

The bot runs in the current folder, with no more of the environment than PATH, HOME, LANG, LC_ALL and PYTHONPATH, in a
process group of its own, which is killed when the run ends. Whatever it sends, the run ends within the limits of the game
file, "seconds" and "megabytes" of log among them, and all these files are written.

Run "python3 -m c64re.fairplay --help" for the command line.
"""
import argparse
import base64
import dataclasses
import hashlib
import json
import os
import queue
import re
import signal
import subprocess
import sys
import threading
import time

from c64re.emulator import JOYSTICK, KEYS, EmulatorError
from c64re.g64 import G64Error, count_of, read_input, run_command, save_new
from c64re.inputs import Script
from c64re.memory import address_range

__all__ = ["Client", "FairPlayError", "Fact", "Game", "Gate", "Refused", "Referee", "check_files", "judge", "report",
           "run", "start_emulator"]

FORMAT = "c64re-fairplay 1"
SCREENS = "c64re-screens 1"
LONGEST = 1 << 20                       # bytes in a game file
ALLOWED = ("hello", "wait", "press", "release", "joystick", "insert", "eject", "picture", "text", "fact", "step", "claim",
           "end")
FORBIDDEN = {"read": "reading memory", "write": "changing memory", "registers": "the registers of the processor",
             "snapshot": "snapshots", "load": "snapshots", "save": "snapshots", "reset": "a reset", "monitor": "the monitor",
             "breakpoint": "breakpoints", "attach": "a disk by its file", "step_instruction": "running single instructions"}
RULES = ("while shown", "after shown")
BANKS = ("ram", "io", "rom", "cpu")
DEFAULT_LIMITS = {"wait": 3000, "frames": 1_000_000, "seconds": 3600, "inserts": 100, "megabytes": 256}
LONGEST_LINE = 1 << 20                  # bytes in one request of the bot
DEEPEST = 16                            # lists and objects inside each other in one request
PART = 50                               # the most frames run at once, between looks at the clock, when there is a deadline
WAITING = 64                            # requests of the bot read ahead of the gate
EACH = 512                              # bytes that a request counts for, besides its entry in the log


class FairPlayError(G64Error):
    """A game file, a run or a request cannot be used; the message says why."""


class Refused(FairPlayError):
    """What the gate answered to a request that it refused, as the bot's Client raises it."""


class _OutOfTime(Exception):
    """The run reached its limit of seconds, before or in the middle of a request, or its limit of megabytes."""


# ---------------------------------------------------------------------------------------------------- the game file

@dataclasses.dataclass
class Fact:
    """A fact that a bot may ask for: the text on the screen that shows it, with "{value}" where its value stands, what
    the value can be, and the rule under which it is given. It is read from the screen, never from memory."""
    name: str
    shown: str
    value: object = "number"
    rule: str = "while shown"
    looks: int = 2
    pattern: object = None


@dataclasses.dataclass
class Truth:
    name: str
    first: int
    size: int
    bank: str = "ram"


class Game:
    """The game file: what the gate may give and what the referee reads. `folder` is where the files it names are."""

    def __init__(self, document, folder="."):
        if not isinstance(document, dict):
            raise FairPlayError("it must be an object")
        known = {"format", "game", "note", "model", "disks", "start_disk", "screen", "facts", "truth", "every", "checks",
                 "limits"}
        unknown = set(document) - known
        if unknown:
            raise FairPlayError(f"unknown entries: {', '.join(sorted(unknown))}")
        self.document, self.folder = document, folder
        self.model = document.get("model", "ntsc")
        if self.model not in ("ntsc", "pal"):
            raise FairPlayError(f"model: {self.model!r} is not ntsc or pal")
        self.disks = {}
        for name, entry in _object(document.get("disks", {}), "disks").items():
            entry = _object(entry, f"disk {name}")
            if not set(entry) <= {"sha256", "when", "note"}:
                raise FairPlayError(f"disk {name}: unknown entries: {', '.join(sorted(set(entry) - {'sha256', 'when'}))}")
            if "sha256" in entry and not re.fullmatch("[0-9a-f]{64}", str(entry["sha256"])):
                raise FairPlayError(f"disk {name}: \"sha256\" must be 64 small hexadecimal digits")
            self.disks[name] = {"sha256": entry.get("sha256"), "when": _pattern(entry, "when", f"disk {name}")}
        self.start_disk = document.get("start_disk")
        if self.start_disk is not None and self.start_disk not in self.disks:
            raise FairPlayError(f"start_disk: {self.start_disk!r} is not one of the disks")
        self.screen = _object(document.get("screen"), "screen")
        if "font" not in self.screen:
            raise FairPlayError("screen: needs a \"font\"")
        unknown = set(self.screen) - {"font", "x", "y", "columns", "rows", "paper"}
        if unknown:
            raise FairPlayError(f"screen: unknown entries: {', '.join(sorted(unknown))}")
        for name in ("x", "y", "columns", "rows", "paper"):
            if name in self.screen and not _whole(self.screen[name]):
                raise FairPlayError(f"screen: \"{name}\" must be a whole number from 0")
        self.facts = {}
        for number, entry in enumerate(_list(document.get("facts", []), "facts"), 1):
            fact = _fact(entry, number)
            if fact.name in self.facts:
                raise FairPlayError(f"the fact {fact.name!r} is there twice")
            self.facts[fact.name] = fact
        self.truth = {}
        for number, entry in enumerate(_list(document.get("truth", []), "truth"), 1):
            entry = _object(entry, f"truth {number}")
            if not isinstance(entry.get("name"), str) or set(entry) - {"name", "read", "bank", "note"}:
                raise FairPlayError(f"truth {number}: must have a \"name\" and \"read\", and may have \"bank\"")
            first, size, bank = _read(entry, f"truth {entry['name']!r}")
            self.truth[entry["name"]] = Truth(entry["name"], first, size, bank)
        self.every = document.get("every", 0)
        if not _whole(self.every):
            raise FairPlayError("every: must be a whole number of frames from 0")
        self.checks = []
        for number, entry in enumerate(_list(document.get("checks", []), "checks"), 1):
            entry = _object(entry, f"check {number}")
            if entry.get("truth") not in self.truth or not set(entry) - {"truth", "note"} or \
                    set(entry) - {"truth", "least", "most", "equals", "note"}:
                raise FairPlayError(f"check {number}: must name a \"truth\" and give \"least\", \"most\" or \"equals\"")
            why = _unfit(entry, self.truth[entry["truth"]])
            if why:
                raise FairPlayError(f"check {number}: {why}")
            self.checks.append(entry)
        self.limits = dict(DEFAULT_LIMITS)
        for name, value in _object(document.get("limits", {}), "limits").items():
            if name not in DEFAULT_LIMITS or not _whole(value) or value < 1:
                raise FairPlayError(f"limits: {name}: must be one of {', '.join(DEFAULT_LIMITS)}, a whole number from 1")
            self.limits[name] = value
        self._font = None

    @classmethod
    def load(cls, path):
        data, _ = read_input(path, LONGEST)
        try:
            document = json.loads(data)
        except (ValueError, UnicodeDecodeError) as error:
            raise FairPlayError(f"{path}: not JSON: {error}") from None
        try:
            game = cls(document, os.path.dirname(os.path.abspath(path)))
        except FairPlayError as error:
            raise FairPlayError(f"{path}: {error}") from None
        game.sha256 = hashlib.sha256(data).hexdigest()
        return game

    sha256 = None

    def font(self, rom=None):
        """The font of the screen, from the file that "font" names beside the game file: {"file": a font of
        c64re.screentext learn}, {"rom": the character ROM, "lower": true or false}, or {"bytes": FILE@OFFSET in
        hexadecimal, "letters": ...}. `rom` is a ROM file given instead of the one in the game file."""
        if self._font is None:
            from c64re.screentext import Font
            entry = _object(self.screen["font"], "screen: font")
            path = lambda name: os.path.join(self.folder, name)
            if "rom" in entry or rom:
                data, _ = read_input(rom or path(entry["rom"]), 1 << 16)
                self._font = Font.from_rom(data, bool(entry.get("lower")))
            elif "file" in entry:
                data, _ = read_input(path(entry["file"]), LONGEST)
                self._font = Font.from_text(data.decode("utf-8"))
            elif "bytes" in entry and isinstance(entry.get("letters"), str):
                name, at, offset = str(entry["bytes"]).rpartition("@")
                data, _ = read_input(path(name if at else offset), 1 << 20)
                start = int(offset, 16) if at else 0
                self._font = Font.from_bytes(data[start:start + 8 * len(entry["letters"])], entry["letters"])
            else:
                raise FairPlayError("screen: font: needs \"file\", \"rom\", or \"bytes\" with \"letters\"")
        return self._font


def _object(value, what):
    if not isinstance(value, dict):
        raise FairPlayError(f"{what}: must be an object")
    return value


def _list(value, what):
    if not isinstance(value, list):
        raise FairPlayError(f"{what}: must be a list")
    return value


def _unfit(check, truth):
    """Why a check cannot be made on its truth, or None. A truth of up to 4 bytes is a whole number, a longer one a text of
    hexadecimal digits, which can only be equal or not."""
    if truth.size > 4:
        if "least" in check or "most" in check:
            return f"the truth {truth.name!r} is {truth.size} bytes, a text of hexadecimal digits: only \"equals\" can check it"
        if "equals" in check and not (isinstance(check["equals"], str) and re.fullmatch(f"[0-9a-f]{{{2 * truth.size}}}",
                                                                                         check["equals"])):
            return f"\"equals\" must be {2 * truth.size} small hexadecimal digits, as the truth {truth.name!r} is read"
        return None
    for name in ("least", "most", "equals"):
        if name in check and not _whole(check[name]):
            return f"\"{name}\" must be a whole number from 0, as the truth {truth.name!r} is read"
    return None


def _whole(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _pattern(entry, name, what):
    if entry.get(name) is None:
        return None
    try:
        return re.compile(str(entry[name]), re.I)
    except re.error as error:
        raise FairPlayError(f"{what}: \"{name}\" is not a regular expression: {error}") from None


def _read(entry, what):
    """(first address, size, bank) of "read": "cf00" or "cf00-cf03", and "bank"."""
    try:
        first, last = address_range(str(entry.get("read", "")))
    except argparse.ArgumentTypeError as error:
        raise FairPlayError(f"{what}: \"read\": {error}") from None
    bank = entry.get("bank", "ram")
    if bank not in BANKS:
        raise FairPlayError(f"{what}: \"bank\" must be one of {', '.join(BANKS)}")
    return first, last - first + 1, bank


def _fact(entry, number):
    entry = _object(entry, f"fact {number}")
    if not isinstance(entry.get("name"), str):
        raise FairPlayError(f"fact {number}: needs a \"name\"")
    what = f"fact {entry['name']!r}"
    memory = sorted(set(entry) & {"read", "bank", "mask"})
    if memory:
        raise FairPlayError(f"{what}: a fact is read from the screen, never from memory: \"{memory[0]}\" belongs in "
                            "\"truth\", for the referee")
    unknown = set(entry) - {"name", "value", "shown", "rule", "looks", "note"}
    if unknown:
        raise FairPlayError(f"{what}: unknown entries: {', '.join(sorted(unknown))}")
    if "shown" not in entry:
        raise FairPlayError(f"{what}: needs \"shown\", the text on the screen that it is tied to")
    shown = entry["shown"]
    if not isinstance(shown, str) or "{value}" not in shown:
        raise FairPlayError(f"{what}: \"shown\" must hold \"{{value}}\", where the screen shows the value: a fact that "
                            "the screen does not show cannot be given")
    value = entry.get("value", "number")
    if value not in ("number", "hex") and not (isinstance(value, dict) and set(value) == {"words"} and
                                               isinstance(value["words"], list) and value["words"] and
                                               all(isinstance(word, str) and word for word in value["words"])):
        raise FairPlayError(f"{what}: \"value\" must be \"number\", \"hex\" or {{\"words\": [texts]}}")
    if entry.get("rule", "while shown") not in RULES:
        raise FairPlayError(f"{what}: \"rule\" must be one of: {', '.join(RULES)}")
    if not _whole(entry.get("looks", 2)) or entry.get("looks", 2) < 1:
        raise FairPlayError(f"{what}: \"looks\" must be a whole number from 1")
    if value == "number":
        found = r"\d+"
    elif value == "hex":
        found = "[0-9a-f]+"
    else:
        found = "|".join(re.escape(word) for word in sorted(value["words"], key=len, reverse=True))
    first, _, rest = shown.partition("{value}")
    pattern = _pattern({"shown": f"{first}(?P<value>{found}){rest.replace('{value}', '(?P=value)')}"}, "shown", what)
    if not _always_set(pattern, pattern.groupindex["value"]):
        raise FairPlayError(f"{what}: \"shown\" can match without its value, because \"{{value}}\" stands in an "
                            "alternative, in something optional or in what must not follow: wherever the screen shows "
                            "the fact, it must show the value")
    return Fact(entry["name"], shown, value, entry.get("rule", "while shown"), entry.get("looks", 2), pattern)


def _always_set(pattern, group):
    """Whether every match of a compiled pattern sets this group: whether it stands outside every alternative, everything
    optional and every "must not follow". Python's own parser of patterns is asked; if it cannot be, the answer is yes,
    and _shown_value() takes a match without the value as nothing shown."""
    try:
        try:
            from re import _parser as parser    # Python 3.11 and later
        except ImportError:
            import sre_parse as parser

        def inside(items):
            for kind, value in items:
                kind = getattr(kind, "name", str(kind))
                if kind == "SUBPATTERN" and (value[0] == group or inside(value[3])) or \
                        kind in ("MAX_REPEAT", "MIN_REPEAT", "POSSESSIVE_REPEAT") and value[0] >= 1 and inside(value[2]) or \
                        kind == "ASSERT" and inside(value[1]) or kind == "ATOMIC_GROUP" and inside(value):
                    return True
            return False
        return inside(parser.parse(pattern.pattern, pattern.flags))
    except (ImportError, AttributeError, TypeError, ValueError, IndexError, re.error):
        return True


def _shown_value(fact, lines):
    """(the value of a fact as the screen shows it in these lines, or None; why not). Nothing but the screen counts."""
    for text in (" ".join(lines), "".join(lines) if len(lines) > 1 else None):
        if text is None:
            continue
        values = {_decoded(fact, match.group("value")) for match in fact.pattern.finditer(text)
                  if match.group("value") is not None}
        if len(values) > 1:
            return None, f"the screen shows more than one value for /{fact.shown}/"
        if values:
            return values.pop(), None
    return None, f"/{fact.shown}/ is not on the screen now"


def _decoded(fact, text):
    """A value as the screen shows it, as the fact gives it."""
    if fact.value == "number":
        return int(text)
    if fact.value == "hex":
        return text.lower()
    return next((word for word in fact.value["words"] if word.lower() == text.lower()), text)


def _value(data, size):
    """Bytes read from memory as the value of a truth."""
    return data.hex() if size > 4 else int.from_bytes(data, "little")


# ---------------------------------------------------------------------------------------------------- the gate

class Gate:
    """The only door between a bot and the emulator that the guard gives. handle() takes one request, a dict as the bot sent it, and returns the
    answer; nothing else is for the bot.

    `emulator` is a c64re.emulator.Emulator, or anything with the same run(), press(), release(), joystick(), attach(),
    detach(), picture(kind="bmp") and read(): the gate uses nothing else of it. It must stand at the start of the run.
    `disks` gives the file of each disk of the game file. `referee` is called with each message for the referee, or None.
    `script` is the c64re.inputs Script of the start, with its disks and snapshot; the gate adds what the bot does."""

    def __init__(self, game, emulator, disks=None, referee=None, script=None, strict=False, rom=None):
        self.game, self._emulator, self._referee, self.strict = game, emulator, referee, strict
        self.frame, self.ended, self.stopped = 0, False, None
        self.deadline = None                    # time.monotonic() at which the run ends, also in the middle of a wait
        self.disk_files = dict(disks or {})
        self.script = script or Script(game.model)
        if game.start_disk and not self.script.snapshot and not any(
                event.frame == 0 and event.action == "insert" for event in self.script.events):
            raise FairPlayError(f"the game starts with the disk {game.start_disk} in drive 8: make the emulator and the "
                                "script with start_emulator()")
        for name in game.disks:
            if name not in self.disk_files:
                continue
            if name not in self.script.disks:
                self.script.disk(name, self.disk_files[name])
            want = game.disks[name]["sha256"]
            if want and self.script.disks[name] != want:
                raise FairPlayError(f"the disk {name}: {self.disk_files[name]} is not the file that the game file names")
        unknown = set(self.disk_files) - set(game.disks)
        if unknown:
            raise FairPlayError(f"the game file names no disk {', '.join(sorted(unknown))}")
        self.font = game.font(rom)
        self.log, self.steps, self.screens, self.counts, self.refusals = [], [], {}, {}, []
        self._seen_picture, self._seen_text = None, None
        self._facts = {name: {"value": None, "why": None, "looks": 0, "given": None} for name in game.facts}
        self._units = {8} if any(event.action == "insert" for event in self.script.events) else set()
        self._inserts, self._kept = 0, 0

    # ------------------------------------------------------------------------------------------------ the door

    def handle(self, request):
        """Answer one request, and log it. An answer is {"ok": true, ...} or {"refused": "why"}."""
        entry = {"n": len(self.log) + 1, "frame": self.frame}
        try:
            if self.stopped:
                raise Refused(f"the run has ended: {self.stopped}")
            if self.deadline is not None and time.monotonic() >= self.deadline:
                self.stopped = self.out_of_time()       # before each request, also one that waited in a queue
                raise _OutOfTime(self.stopped)
            self._check_kept()
            why = _unwritable(request)
            if why:                             # before anything is done with it, or kept of it
                raise Refused(f"a request must be JSON that can be written: {why}")
            if not isinstance(request, dict) or not isinstance(request.get("do"), str):
                raise Refused("a request is an object with \"do\"")
            entry["do"] = request["do"]
            if request["do"] not in ALLOWED:
                what = FORBIDDEN.get(request["do"])
                raise Refused(f"{request['do']!r} is not something a person at the machine can do" +
                              (f" ({what})" if what else f"; the requests are: {', '.join(ALLOWED)}"))
            self.counts[request["do"]] = self.counts.get(request["do"], 0) + 1
            answer = getattr(self, "_" + request["do"])(request, entry)
            answer = {"ok": True, "frame": self.frame, **(answer or {})}
        except _OutOfTime as stop:              # the bot's time is up: no refusal, the run is over
            entry["ended"] = str(stop)
            if "do" not in entry:
                entry["asked"] = _short(request)
            self._keep(entry)
            return {"refused": f"the run has ended: {stop}", "frame": self.frame}
        except EmulatorError as error:          # not the bot's doing: the run cannot go on
            self.stopped = f"the emulator failed: {error}"
            entry["refused"] = self.stopped
            self._keep(entry)
            return {"refused": self.stopped, "frame": self.frame}
        except Refused as refusal:
            entry["refused"] = str(refusal)
            entry.setdefault("asked", _short(request))
            self.refusals.append(entry)
            if self.strict and not self.stopped:
                self.stopped = f"refused with --strict: {refusal}"
            answer = {"refused": str(refusal), "frame": self.frame}
        except Exception as error:              # a fault of the gate itself: the run ends, with its record
            self.stopped = f"the gate failed: {type(error).__name__}: {error}"
            entry["refused"] = self.stopped
            entry.setdefault("asked", _short(request))
            self._keep(entry)
            return {"refused": self.stopped, "frame": self.frame}
        self._keep(entry)
        return answer

    def _check_kept(self):
        """End the run when the gate and the referee keep as much as the limit "megabytes" allows."""
        if self._kept >= self.game.limits["megabytes"] << 20:
            self.stopped = f"the limit of {count_of(self.game.limits['megabytes'], 'megabyte')} of log"
            raise _OutOfTime(self.stopped)

    def _keep(self, entry):
        """Put an entry into the log, and count what the run keeps: the gate holds the log until the run is over, and the
        referee every sample (counted in _sample()), so both are limited, by "megabytes"."""
        self.log.append(entry)
        self._kept += EACH + _size(entry)

    def _hello(self, request, entry):
        return {"model": self.game.model, "facts": sorted(self.game.facts), "disks": sorted(self.game.disks),
                "requests": list(ALLOWED), "screen": {"columns": self.game.screen.get("columns", 40),
                                                       "rows": self.game.screen.get("rows", 25)}}

    def _wait(self, request, entry):
        frames = request.get("frames", 1)
        if not _whole(frames) or not 1 <= frames <= self.game.limits["wait"]:
            raise Refused(f"wait: \"frames\" must be a whole number from 1 to {self.game.limits['wait']}")
        if self.frame + frames > self.game.limits["frames"]:
            raise Refused(f"wait: the run may last {count_of(self.game.limits['frames'], 'frame')}")
        entry["frames"], ran = frames, 0
        while frames:
            part = frames if not self.game.every else min(frames, self.game.every - self.frame % self.game.every)
            if self.deadline is not None:
                part = min(part, PART)
            ended = self._emulator.run(part)
            self.frame += ended.frames
            frames -= ended.frames
            ran += ended.frames
            self._seen_picture = self._seen_text = None
            if ended.reason != "frames":
                self.stopped = f"the emulator stopped in frame {self.frame}, by a {ended.reason}"
                raise Refused(self.stopped)
            if self.game.every and self.frame % self.game.every == 0:
                self._sample("every")
                if frames:
                    try:
                        self._check_kept()
                    except _OutOfTime:
                        entry["frames"] = ran
                        raise
            if frames and self.deadline is not None and time.monotonic() >= self.deadline:
                entry["frames"] = ran
                self.stopped = self.out_of_time()
                raise _OutOfTime(self.stopped)
        return {}

    def out_of_time(self):
        return f"the limit of {self.game.limits['seconds']} seconds"

    def _keys(self, request, entry):
        keys = request.get("keys")
        if isinstance(keys, str):
            keys = [keys]
        if not isinstance(keys, list) or not keys or not all(type(key) is str for key in keys):
            raise Refused(f"{request['do']}: \"keys\" must be a list of keys")
        keys = [key.upper() for key in keys]
        wrong = [key for key in keys if key not in KEYS and key != "RESTORE"]
        if wrong:
            raise Refused(f"{request['do']}: the C64 has no key {wrong[0]!r}")
        if len(set(keys)) < len(keys):          # the emulator is called for each key: no more calls than keys there are
            raise Refused(f"{request['do']}: \"keys\" names a key twice")
        entry["keys"] = keys
        return keys

    def _press(self, request, entry):
        keys = self._keys(request, entry)
        self.script.press(self.frame, *keys)
        self._emulator.press(*keys)

    def _release(self, request, entry):
        keys = self._keys(request, entry)
        self.script.release(self.frame, *keys)
        self._emulator.release(*keys)

    def _joystick(self, request, entry):
        port, directions = request.get("port", 2), request.get("directions", [])
        if not _one_of(port, (1, 2)) or type(directions) is not list or \
                not all(type(direction) is str and direction in JOYSTICK for direction in directions):
            raise Refused(f"joystick: \"port\" is 1 or 2, \"directions\" a list of any of {', '.join(JOYSTICK)}")
        if len(set(directions)) < len(directions):
            raise Refused("joystick: \"directions\" names a direction twice")
        entry.update(port=port, directions=directions)
        self.script.joystick(self.frame, *directions, port=port)
        self._emulator.joystick(*directions, port=port)

    def _unit(self, request):
        unit = request.get("unit", 8)
        if not _one_of(unit, (8, 9, 10, 11)):
            raise Refused("\"unit\" must be a drive from 8 to 11")
        return unit

    def _insert(self, request, entry):
        name, unit = request.get("disk"), self._unit(request)
        if "path" in request or "file" in request:
            raise Refused("insert: a disk is named as the game file names it, never by a file")
        if type(name) is not str:
            raise Refused("insert: \"disk\" must be the name of a disk of the game file")
        if name not in self.game.disks:
            raise Refused(f"insert: the game file names no disk {name!r}")
        if name not in self.disk_files:
            raise Refused(f"insert: no file was given for the disk {name}")
        if self._inserts >= self.game.limits["inserts"]:        # the emulator keeps a copy of each until it stops
            raise Refused(f"insert: the run may insert a disk {count_of(self.game.limits['inserts'], 'time')}")
        when = self.game.disks[name]["when"]
        if when and not _found(when, self._read_text()):
            raise Refused(f"insert: the disk {name} may be inserted only while the screen shows /{when.pattern}/")
        entry.update(disk=name, unit=unit)
        self.script.insert(self.frame, name, unit)
        self._inserts += 1
        self._emulator.attach(self.disk_files[name], unit)
        self._units.add(unit)

    def _eject(self, request, entry):
        unit = self._unit(request)
        if unit not in self._units:
            raise Refused(f"eject: there is no disk in drive {unit}")
        entry["unit"] = unit
        self.script.eject(self.frame, unit)
        self._emulator.detach(unit)
        self._units.discard(unit)

    def _picture_now(self):
        if self._seen_picture is None:
            from c64re.recording import read_bmp
            self._seen_picture = read_bmp(self._emulator.picture(kind="bmp"), f"the picture of frame {self.frame}")
        return self._seen_picture

    def _read_text(self):
        """The text on the screen now, read by the gate as the bot would read it. Every read is for a request of the bot,
        and its answer depends on it, given, withheld or refused: so each is a look, and goes into the screen log."""
        if self._seen_text is None:
            from c64re.png import Image
            from c64re.screentext import read_picture
            picture, screen = self._picture_now(), self.game.screen
            image = Image(picture.width, picture.height)
            image.rows = [picture.pixels[row * picture.width:(row + 1) * picture.width] for row in range(picture.height)]
            self._seen_text = read_picture(image, self.font, screen.get("x", 32), screen.get("y", 35 if self.game.model ==
                                      "pal" else 23), screen.get("columns", 40), screen.get("rows", 25),
                                      screen.get("paper")).lines
            for name, fact in self.game.facts.items():          # every read of the screen is a look at each fact
                state = self._facts[name]
                value, why = _shown_value(fact, self._seen_text)
                if value is None or value != state["value"]:
                    state.update(value=value, looks=0)
                state["why"] = why
                state["looks"] += value is not None
                if value is not None and state["looks"] >= fact.looks:
                    state["given"] = value
        if self.frame not in self.screens:
            self.screens[self.frame] = self._seen_text
            self._kept += _size(self._seen_text)
        return self._seen_text

    def _looked(self, entry):
        """The bot saw the whole screen of this frame, or a fact that is on it: the log says what was there."""
        entry["text"] = self._read_text()

    def _picture(self, request, entry):
        picture = self._picture_now()
        entry["sha256"] = hashlib.sha256(picture.pixels).hexdigest()
        self._looked(entry)
        return {"width": picture.width, "height": picture.height, "palette": [list(colour) for colour in picture.palette],
                "pixels": base64.b64encode(picture.pixels).decode("ascii")}

    def _text(self, request, entry):
        self._looked(entry)
        return {"lines": entry["text"]}

    def _fact(self, request, entry):
        name = request.get("name")
        if type(name) is not str:
            raise Refused("fact: \"name\" must be the name of a fact of the game file")
        fact = self.game.facts.get(name)
        if fact is None:
            raise Refused(f"fact: the game file allows no fact {name!r}")
        entry["name"] = name
        self._read_text()
        state, value, why = self._facts[name], None, None
        if fact.rule == "after shown":
            value = state["given"]
            if value is None:
                why = f"/{fact.shown}/ has not been on the screen at {count_of(fact.looks, 'look')} in a row"
        elif state["value"] is None:
            why = state["why"]
        elif state["looks"] < fact.looks:
            why = f"not yet shown the same at {fact.looks} looks in different frames"
        else:
            value = state["value"]
        if why:
            entry["withheld"] = why
            return {"value": None, "withheld": why}
        entry["value"] = value
        if fact.rule == "while shown":          # what the bot was told was on this screen
            self._looked(entry)
        return {"value": value}

    def _step(self, request, entry):
        if type(request.get("step")) not in (int, str) or type(request.get("action")) is not str:
            raise Refused("step: needs \"step\", a number or a text, and \"action\"")
        if any(step["step"] == request["step"] for step in self.steps):
            raise Refused(f"step: the step {request['step']!r} was there before")
        self._close_step()
        self.steps.append({"step": request["step"], "action": request["action"], "frame": self.frame})
        entry.update(step=request["step"], action=request["action"])
        self._sample("step", step=request["step"])

    def _close_step(self):
        if self.steps and "end" not in self.steps[-1]:
            self.steps[-1]["end"] = max(self.frame, self.steps[-1]["frame"] + 1)

    def _claim(self, request, entry):
        claim = request.get("claim")
        if not isinstance(claim, dict) or not claim:
            raise Refused("claim: \"claim\" must be an object of names and values")
        entry["claim"] = claim
        self._sample("claim", claim=claim)

    def _end(self, request, entry):
        self.stopped = "the bot ended it"

    # ------------------------------------------------------------------------------------------------ the referee

    def _sample(self, why, **more):
        """Send the referee the truth now. Nothing comes back, and nothing of it is kept here."""
        if self._referee is None or not self.game.truth:
            return
        truth = {name: _value(self._emulator.read(entry.first, entry.size, entry.bank), entry.size)
                 for name, entry in self.game.truth.items()}
        message = {"frame": self.frame, "why": why, "truth": truth, **more}
        self._kept += _size(message)            # the referee keeps it until the run is over
        self._referee(message)

    # ------------------------------------------------------------------------------------------------ the end

    def close(self, folder, facts=None):
        """End the run and write its files into `folder`, which must exist. Returns the record."""
        if self.stopped is None:
            self.stopped = "the run was closed"
        self._close_step()
        try:
            self._sample("end")
        except Exception as error:              # the emulator is gone: the run still gets its files
            self.stopped += f"; no truth was read at the end: {type(error).__name__}: {error}"
        last = max(self.frame, 1, *(step["end"] for step in self.steps))
        self.script.end(last)
        # No text of the bot can fail a write: what cannot be written was refused, and the log keeps it escaped.
        write = lambda name, lines: _write_lines(os.path.join(folder, name), lines)
        write("log.jsonl", (json.dumps(entry, ensure_ascii=False) for entry in self.log))
        write("inputs.txt", self.script.text().splitlines())
        write("steps.jsonl", (json.dumps(step) for step in self.steps))
        write("screens.jsonl", [json.dumps({"format": SCREENS, "from": "the looks of a bot through c64re.fairplay"})])
        _write_lines(os.path.join(folder, "screens.jsonl"), (json.dumps({"frame": frame, "text": text}, ensure_ascii=False)
                                                             for frame, text in sorted(self.screens.items())), "ab")
        record = {"format": FORMAT, "game_sha256": self.game.sha256,
                  "font_sha256": hashlib.sha256(self.font.to_text().encode("utf-8")).hexdigest(), "model": self.game.model,
                  "start": "snapshot" if self.script.snapshot else "power-on", "frames": self.frame, "script_end": last,
                  "ended": self.stopped, "strict": self.strict, "requests": self.counts,
                  "refused": len(self.refusals), "steps": len(self.steps), "looks": len(self.screens),
                  "emulator": facts or {}, "files": {}}
        for name in ("log.jsonl", "inputs.txt", "steps.jsonl", "screens.jsonl"):
            record["files"][name] = _sha256(os.path.join(folder, name))
        return record


def _size(entry):
    """The bytes that something takes in a file of the run, as JSON."""
    try:
        return len(json.dumps(entry, ensure_ascii=False))
    except (ValueError, TypeError, RecursionError):
        return LONGEST_LINE


def _write_lines(path, lines, mode="xb"):
    """Write the lines of a new file one by one, so that a long log is not in the memory a second time."""
    try:
        file = open(path, mode)
    except FileExistsError:
        raise FairPlayError(f"{path}: already exists") from None
    with file:
        for line in lines:
            file.write(line.encode("utf-8", "backslashreplace") + b"\n")


def _sha256(path):
    """The sha256 of a file, read in parts."""
    digest = hashlib.sha256()
    with open(path, "rb") as file:
        for part in iter(lambda: file.read(1 << 20), b""):
            digest.update(part)
    return digest.hexdigest()


def _one_of(value, allowed):
    """Whether a value of a request is one of these whole numbers: true is not 1, nor 2.0 two."""
    return type(value) is int and value in allowed


def _found(pattern, lines):
    """Whether a pattern is in lines of text, joined with a space or with nothing."""
    return bool(pattern.search(" ".join(lines)) or len(lines) > 1 and pattern.search("".join(lines)))


def _unwritable(request):
    """Why a request cannot be written into the files of a run and read again by any reader of JSON, or None. Half of a
    surrogate pair is valid JSON for Python, and is no text; NaN and Infinity are no JSON for other readers; and a depth
    that Python can just read may be one that it cannot write again inside another message."""
    if _depth(request) > DEEPEST:
        return f"it is nested deeper than {DEEPEST}"
    try:
        json.dumps(request, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except UnicodeEncodeError:
        return "it holds half of a surrogate pair, which is no text"
    except ValueError:
        return "it holds NaN or Infinity, which are no JSON"
    except (TypeError, RecursionError):
        return "it is not JSON"
    return None


def _depth(value):
    """How deep lists and objects are inside each other in a value, counted without recursion, up to DEEPEST + 1."""
    deepest, todo = 0, [(value, 1)]
    while todo:
        value, depth = todo.pop()
        if isinstance(value, (dict, list)):
            if depth > DEEPEST:
                return depth
            deepest = max(deepest, depth)
            todo.extend((item, depth + 1) for item in (value.values() if isinstance(value, dict) else value))
    return deepest


def _short(request):
    """A request as the log keeps it: not too long, and always text that can be written."""
    try:
        if _depth(request) > DEEPEST:
            raise RecursionError
        text = json.dumps(request, ensure_ascii=False, default=str, allow_nan=False)
        text.encode("utf-8")
    except (ValueError, TypeError, RecursionError):
        try:
            text = json.dumps(request, default=repr)            # half of a surrogate pair as JSON escapes it
        except (ValueError, TypeError, RecursionError):
            return "a request that cannot be written"
        return text[:300] + ("..." if len(text) > 300 else "")
    return request if len(text) <= 300 else text[:300] + "..."


# ---------------------------------------------------------------------------------------------------- the referee

class Referee:
    """Takes the truth that the gate sends, and the claims. When the run is over, judge() compares and checks."""

    def __init__(self, game):
        self.game, self.samples = game, []

    def take(self, message):
        self.samples.append(message)

    def judge(self):
        """The findings, a list of dicts, and a summary."""
        findings, agreed, claims = [], 0, 0
        for sample in self.samples:
            for name, value in (sample.get("claim") or {}).items():
                if name not in sample["truth"]:
                    findings.append({"frame": sample["frame"], "kind": "unknown claim", "name": name, "claimed": value})
                    continue
                claims += 1
                if type(value) is type(sample["truth"][name]) and value == sample["truth"][name]:    # true is not 1
                    agreed += 1
                else:
                    findings.append({"frame": sample["frame"], "kind": "wrong claim", "name": name, "claimed": value,
                                     "truth": sample["truth"][name]})
            for check in self.game.checks:
                value = sample["truth"][check["truth"]]
                broken = ("least" in check and value < check["least"]) or ("most" in check and value > check["most"]) or \
                    ("equals" in check and value != check["equals"])
                if broken:
                    findings.append({"frame": sample["frame"], "kind": "check", "check": check, "truth": value})
        summary = {"samples": len(self.samples), "claims": claims, "agreed": agreed, "findings": len(findings),
                   "passed": not findings}
        return findings, summary

    def lines(self):
        return list(self._lines())

    def _lines(self):
        findings, summary = self.judge()
        for sample in self.samples:
            yield json.dumps({"sample": sample})
        for finding in findings:
            yield json.dumps({"finding": finding})
        yield json.dumps({"summary": summary})


def _referee_process(game_path, out, sha256=None):
    """The referee as a process: messages on its standard input, one JSON line each; nothing goes back. Its file is
    written only when the input ends, so that no truth lies on the disk while the bot runs. With `sha256`, that of the
    game file as the gate read it, it refuses a file that is not the same: one referee, one set of rules."""
    game = Game.load(game_path)
    if sha256 and game.sha256 != sha256:
        raise FairPlayError(f"{game_path}: not the game file of this run: the gate read one with another sha256")
    referee = Referee(game)
    for line in sys.stdin:
        if line.strip():
            referee.take(json.loads(line))
    _write_lines(out, referee._lines())


class _RefereeLink:
    """The gate's end of the referee: a process that only listens."""

    def __init__(self, game_path, out, sha256=None):
        self.process = subprocess.Popen([sys.executable, "-m", "c64re.fairplay", "referee", game_path, out] +
                                        (["--sha256", sha256] if sha256 else []), stdin=subprocess.PIPE,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                        cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

    broken = False

    def __call__(self, message):
        try:
            self.process.stdin.write((json.dumps(message) + "\n").encode())
            self.process.stdin.flush()
        except OSError:
            self.broken = True

    def close(self, limit=60):
        """End the referee: close its input and wait, at most `limit` seconds, until it has written its file."""
        try:
            errors = self.process.communicate(timeout=limit)[1].decode("utf-8", "replace").strip()
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.communicate()
            raise FairPlayError("the referee did not end") from None
        status = self.process.returncode
        if status:
            raise FairPlayError(f"the referee failed: {errors.splitlines()[-1] if errors else f'exit status {status}'}")
        if self.broken:
            raise FairPlayError("the referee stopped listening")


# ---------------------------------------------------------------------------------------------------- the bot's side

class Client:
    """The bot's end of the gate. `send(line)` and `receive()` default to standard output and input."""

    def __init__(self, send=None, receive=None):
        self._send = send or (lambda line: (sys.stdout.write(line + "\n"), sys.stdout.flush()))
        self._receive = receive or sys.stdin.readline
        self.frame = 0

    def call(self, do, **fields):
        """Send a request and return the answer; a refusal raises Refused."""
        self._send(json.dumps({"do": do, **fields}))
        line = self._receive()
        if not line:
            raise FairPlayError("the gate has gone")
        answer = json.loads(line)
        self.frame = answer.get("frame", self.frame)
        if "refused" in answer:
            raise Refused(answer["refused"])
        return answer

    def hello(self):
        return self.call("hello")

    def wait(self, frames=1):
        self.call("wait", frames=frames)

    def press(self, *keys):
        self.call("press", keys=list(keys))

    def release(self, *keys):
        self.call("release", keys=list(keys))

    def tap(self, *keys, hold=3, after=3):
        self.press(*keys)
        self.wait(hold)
        self.release(*keys)
        if after:
            self.wait(after)

    def type(self, text, hold=3, after=3):
        from c64re.emulator import keys_for
        for keys in keys_for(text):
            self.tap(*keys, hold=hold, after=after)

    def joystick(self, *directions, port=2):
        self.call("joystick", port=port, directions=list(directions))

    def insert(self, disk, unit=8):
        self.call("insert", disk=disk, unit=unit)

    def eject(self, unit=8):
        self.call("eject", unit=unit)

    def picture(self):
        """The screen now as an Image of c64re.png: a colour number for each pixel."""
        from c64re.png import Image
        answer = self.call("picture")
        pixels, width = base64.b64decode(answer["pixels"]), answer["width"]
        image = Image(width, answer["height"])
        image.rows = [list(pixels[row * width:(row + 1) * width]) for row in range(answer["height"])]
        image.palette = [tuple(colour) for colour in answer["palette"]]
        return image

    def text(self):
        return self.call("text")["lines"]

    def fact(self, name):
        return self.call("fact", name=name)["value"]

    def step(self, step, action):
        self.call("step", step=step, action=action)

    def claim(self, **values):
        self.call("claim", claim=values)

    def end(self):
        self.call("end")


# ---------------------------------------------------------------------------------------------------- a run

def run(game, emulator, bot, folder, disks=None, script=None, strict=False, rom=None, game_path=None, facts=None,
        say=print):
    """Play a bot through the gate and write the run into a new `folder`. `bot` is its command line, a list. With
    `game_path`, the path of the game file, and truth in it, a referee process listens. Returns the record."""
    shown, folder = os.fspath(folder), os.path.abspath(folder)
    if os.path.exists(folder) and (not os.path.isdir(folder) or os.listdir(folder)):
        raise FairPlayError(f"{folder}: already exists; a run needs a new folder")
    gate = Gate(game, emulator, disks, None, script, strict, rom)       # checks the disks before anything is made
    environment = {name: os.environ[name] for name in ("PATH", "LANG", "LC_ALL", "PYTHONPATH", "HOME") if name in os.environ}
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    environment["PYTHONPATH"] = os.pathsep.join(filter(None, [here, environment.get("PYTHONPATH")]))
    made = not os.path.exists(folder)
    os.makedirs(folder, exist_ok=True)
    referee, failed = None, None
    with open(os.path.join(folder, "bot-errors.txt"), "wb") as errors:
        try:
            if game_path and game.truth:
                gate._referee = referee = _RefereeLink(os.path.abspath(game_path), os.path.join(folder, "referee.jsonl"),
                                                       game.sha256)
            # The bot leads a process group of its own, so that what it starts can be ended with it.
            process = subprocess.Popen(bot, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors,
                                       env=environment, start_new_session=True)
        except BaseException:                   # a run that never started leaves nothing: no referee, no file
            if referee:
                referee.process.kill()
                referee.process.communicate()
            errors.close()
            for name in ("bot-errors.txt", "referee.jsonl"):
                if os.path.exists(os.path.join(folder, name)):
                    os.remove(os.path.join(folder, name))
            if made:
                os.rmdir(folder)
            raise
        # The bot's lines are read, and the answers written, by threads of their own, so that the limit of seconds holds
        # whatever the bot does: also when it never reads its answers, or writes without end.
        lines, answers, written, over = queue.Queue(WAITING), queue.Queue(), queue.Queue(), threading.Event()

        # Each closes its own pipe when it ends. If a process that left the bot's group still holds the other end, the
        # thread waits on with its pipe, and the run does not wait for it.
        def reading():
            try:
                for line in iter(lambda: process.stdout.readline(LONGEST_LINE), b""):
                    if not _put(lines, line, over):
                        return
                _put(lines, None, over)
            finally:
                _close(process.stdout)

        def writing():
            try:
                for data in iter(answers.get, None):
                    try:
                        process.stdin.write(data)
                        process.stdin.flush()
                    except (OSError, ValueError):
                        written.put(False)
                        return
                    written.put(True)
            finally:
                _close(process.stdin)
        reader, writer = threading.Thread(target=reading, daemon=True), threading.Thread(target=writing, daemon=True)
        reader.start()
        writer.start()
        gate.deadline = deadline = time.monotonic() + game.limits["seconds"]
        stuck = False
        try:
            while not gate.stopped:
                try:
                    if time.monotonic() >= deadline:
                        raise queue.Empty
                    line = lines.get(timeout=max(0.0, deadline - time.monotonic()))
                except queue.Empty:
                    gate.stopped = gate.out_of_time()
                    break
                if line is None:
                    gate.stopped = "the bot ended"
                    break
                try:
                    request = json.loads(line)
                except (ValueError, UnicodeDecodeError, RecursionError):
                    request = {"do": None, "line": line[:200].decode("utf-8", "replace")}
                answers.put((json.dumps(gate.handle(request)) + "\n").encode())
                try:
                    if not written.get(timeout=max(0.0, deadline - time.monotonic())):
                        gate.stopped = gate.stopped or "the bot ended"
                except queue.Empty:             # the bot does not read its answers
                    stuck = True
                    gate.stopped = gate.stopped or gate.out_of_time()
        finally:
            over.set()
            if stuck:                           # frees the writer from its write
                _kill_group(process)
            answers.put(None)
            writer.join(2)                      # the bot sees that its input has ended
            # A bot that ended its run normally gets a moment to finish, but not past the limit of seconds.
            normal = gate.stopped in ("the bot ended", "the bot ended it")
            _ended(process, min(10.0, max(1.0, deadline - time.monotonic())) if normal else 1.0)
            _kill_group(process)                # the bot, if it is still there, and whatever it started and left
            writer.join(2)
            reader.join(2)
            record = gate.close(folder, facts)
            if referee:                         # a referee that failed fails the run, but after its record is written
                try:
                    referee.close()
                except FairPlayError as error:
                    failed = record["referee_failed"] = str(error)
    record["bot_exit_status"] = process.returncode
    record["files"]["bot-errors.txt"] = _sha256(os.path.join(folder, "bot-errors.txt"))
    if os.path.exists(os.path.join(folder, "referee.jsonl")):
        record["files"]["referee.jsonl"] = _sha256(os.path.join(folder, "referee.jsonl"))
    save_new(os.path.join(folder, "record.json"), json.dumps(record, indent=1).encode() + b"\n")
    say(report(shown))
    if failed:
        raise FairPlayError(f"{failed}; the run is in {shown}, without the referee's findings")
    return record


def _ended(process, seconds):
    """Whether the bot's process ends within so many seconds. Where the system can, it is not reaped here: until then the
    number of its process group cannot go to another process, so that _kill_group() cannot kill a stranger."""
    if not hasattr(os, "waitid"):
        try:
            process.wait(seconds)
        except subprocess.TimeoutExpired:
            return False
        return True
    limit = time.monotonic() + seconds
    while process.returncode is None:
        try:
            if os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None:
                return True
        except ChildProcessError:
            return True
        if time.monotonic() >= limit:
            return False
        time.sleep(0.02)
    return True


def _kill_group(process):
    """Kill the bot and everything that it started and that stayed in its process group, and reap the bot. A process that
    left the group, with a session of its own, is not found here."""
    if process.returncode is None and hasattr(os, "killpg"):
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:                         # nothing is left of the group
            pass
    process.kill()
    process.wait()


def _close(pipe):
    try:
        pipe.close()
    except OSError:                             # what was not written yet cannot be: the other end is closed
        pass


def _put(where, item, over):
    """Put an item in a bounded queue, unless the run is over first."""
    while not over.is_set():
        try:
            where.put(item, timeout=0.1)
            return True
        except queue.Full:
            pass
    return False


def report(folder):
    """A summary of a run, as text."""
    with open(os.path.join(folder, "record.json"), encoding="utf-8") as file:
        record = json.load(file)
    lines = [f"{folder}: {count_of(record['frames'], 'frame')} from {record['start']}; ended: {record['ended']}",
             "requests: " + (", ".join(f"{name} {count}" for name, count in sorted(record["requests"].items())) or "none"),
             f"refused: {record['refused']}; steps: {record['steps']}; frames looked at: {record['looks']}"]
    if record.get("bot_exit_status"):
        lines.append(f"the bot ended with the exit status {record['bot_exit_status']}; see bot-errors.txt")
    if record.get("referee_failed"):
        lines.append(f"no findings of the referee: {record['referee_failed']}")
    for entry in _entries(os.path.join(folder, "log.jsonl")):
        if "refused" in entry:
            lines.append(f"    REFUSED at frame {entry['frame']}: {entry['refused']}")
    path = os.path.join(folder, "referee.jsonl")
    if os.path.exists(path):
        for entry in _entries(path):            # one at a time: the file can be as long as the run's limit allows
            if "finding" in entry:
                lines.append(f"    referee at frame {entry['finding']['frame']}: {_finding_text(entry['finding'])}")
            if "summary" in entry:
                summary = entry["summary"]
                lines.append(f"referee: {count_of(summary['samples'], 'sample')}, {summary['agreed']} of "
                             f"{count_of(summary['claims'], 'claim')} right, {count_of(summary['findings'], 'finding')}")
    return "\n".join(lines)


def _entries(path):
    """The entries of a file of a run, one JSON object a line, read one at a time; a line that cannot be read raises
    FairPlayError, never a traceback."""
    with open(path, encoding="utf-8") as file:
        for number, line in enumerate(file, 1):
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except (ValueError, RecursionError) as error:
                raise FairPlayError(f"{path}: line {number} cannot be read: {type(error).__name__}") from None
            if not isinstance(entry, dict):
                raise FairPlayError(f"{path}: line {number} is not an object")
            yield entry


def _finding_text(finding):
    if finding["kind"] == "wrong claim":
        return f"the bot claimed {finding['name']} = {_brief(finding['claimed'])}, the truth was {finding['truth']!r}"
    if finding["kind"] == "unknown claim":
        return (f"the bot claimed {_brief(finding['name'])[1:-1]} = {_brief(finding['claimed'])}, which is no truth of the "
                "game file")
    return f"{finding['check']['truth']} = {finding['truth']!r} breaks {json.dumps(finding['check'])}"


def _brief(value):
    """What a bot claimed, for a report: not too long, and nothing that cannot be printed."""
    text = repr(value)
    return text if len(text) <= 80 else text[:38] + " ... " + text[-37:]


RUN_FILES = ("log.jsonl", "inputs.txt", "steps.jsonl", "screens.jsonl", "bot-errors.txt", "referee.jsonl")


def check_files(folder):
    """The record of a run, after checking that each file of the run is there with the sha256 that record.json holds for
    it, and that record.json holds one for every file of a run in the folder. Any difference raises FairPlayError. It
    cannot see a run whose record.json was changed with its files."""
    try:
        with open(os.path.join(folder, "record.json"), encoding="utf-8") as file:
            record = json.load(file)
    except (OSError, ValueError) as error:
        raise FairPlayError(f"{folder}: record.json cannot be read: {error}") from None
    files = record.get("files") if isinstance(record, dict) else None
    if not isinstance(files, dict) or not isinstance(record.get("frames"), int):
        raise FairPlayError(f"{folder}: record.json is not the record of a run")
    for name in files:
        if name not in RUN_FILES:
            raise FairPlayError(f"{folder}: record.json names a file that is no file of a run: {name!r}")
    for name in RUN_FILES:
        path = os.path.join(folder, name)
        if name not in files:
            if name in RUN_FILES[:5] or os.path.exists(path):
                raise FairPlayError(f"{folder}: record.json holds no sha256 of {name}")
            continue
        if not os.path.isfile(path):
            raise FairPlayError(f"{folder}: {name} is missing")
        if _sha256(path) != files[name]:
            raise FairPlayError(f"{folder}: {name}: its sha256 is not the one in record.json; the run was changed")
    return record


def _same_game(game, record, folder):
    """Refuse a game file that is not the one a run was played under: other facts, checks or limits are other rules."""
    played = record.get("game_sha256")
    if game.sha256 is None:
        raise FairPlayError("the game is not from a file: load it with Game.load(), so that its sha256 can be compared "
                            "with the run's")
    if not isinstance(played, str):
        raise FairPlayError(f"{folder}: record.json holds no sha256 of a game file, so the run cannot be judged under one")
    if played != game.sha256:
        raise FairPlayError(f"{folder}: the run was played under another game file: its sha256 there was {played}, and "
                            f"this one has {game.sha256}")


def judge(config, game, folder, disks=None, snapshot=None):
    """The referee from outside: play the inputs of a run in an emulator of its own, read the truth at the frames of the run's
    samples (every "every" frames, the steps, the claims and the end) and judge. Returns (findings, summary). A run whose
    files are not those whose sha256 record.json holds, or a game file that is not the one the run was played under, by
    its sha256 there, is refused before anything is played. `game` must come from Game.load()."""
    from c64re.inputs import Replay
    record = check_files(folder)
    _same_game(game, record, folder)
    end = record["frames"]
    script = Script.load(os.path.join(folder, "inputs.txt"))
    claims, steps = {}, []
    for entry in _entries(os.path.join(folder, "log.jsonl")):
        if entry.get("do") == "claim" and "refused" not in entry:
            claims.setdefault(entry["frame"], []).append(entry["claim"])
        if entry.get("do") == "step" and "refused" not in entry:
            steps.append(entry["frame"])
    frames = sorted({end, *claims, *steps, *(range(game.every, end + 1, game.every) if game.every else ())})
    referee = Referee(game)
    with Replay(config, script, disks, snapshot) as replay:
        for frame in frames:
            replay.play_to(frame)
            truth = {name: _value(replay.emulator.read(entry.first, entry.size, entry.bank), entry.size)
                     for name, entry in game.truth.items()}
            referee.take({"frame": frame, "why": "replay", "truth": truth})
            for claim in claims.get(frame, ()):
                referee.take({"frame": frame, "why": "claim", "truth": truth, "claim": claim})
    return referee.judge()


# ---------------------------------------------------------------------------------------------------- command line

def _disks(texts):
    disks = {}
    for text in texts:
        name, equals, path = text.partition("=")
        if not equals or name in disks:
            raise FairPlayError(f"--disk {text}: " + ("there are two files for this disk" if equals else "not NAME=FILE"))
        disks[name] = path
    return disks


def start_emulator(config, game, disks=None, snapshot=None):
    """A new emulator at the start of a run, with the game file's start disk in drive 8 or the snapshot loaded, and the
    script of that start, for run() and Gate. Stop the emulator when the run is over."""
    disks = dict(disks or {})
    from c64re.emulator import Emulator
    script = Script(game.model, snapshot)
    first = None
    if game.start_disk and not snapshot:
        if game.start_disk not in disks:
            raise FairPlayError(f"the game starts with the disk {game.start_disk}: give it with --disk")
        script.disk(game.start_disk, disks[game.start_disk])
        script.insert(0, game.start_disk)
        first = disks[game.start_disk]
    emulator = Emulator(dataclasses.replace(config, model=game.model), first)
    try:
        if snapshot:
            emulator.load(snapshot)
    except BaseException:
        emulator.stop()
        raise
    return emulator, script


def command_run(arguments):
    from c64re.emulator import Config
    from c64re.recording import _emulator_facts
    if not arguments.bot:
        raise FairPlayError("give the bot's command after --")
    game, disks = Game.load(arguments.game), _disks(arguments.disk)
    emulator, script = start_emulator(Config.load(arguments.config), game, disks, arguments.snapshot)
    try:
        record = run(game, emulator, arguments.bot, arguments.folder, disks, script, arguments.strict, arguments.rom,
                     arguments.game, _emulator_facts(emulator))
    finally:
        emulator.stop()
    if record["refused"]:
        raise FairPlayError(f"the gate refused {count_of(record['refused'], 'request')}")


def command_report(arguments):
    print(report(arguments.folder))


def command_judge(arguments):
    from c64re.emulator import Config
    game = Game.load(arguments.game)
    findings, summary = judge(Config.load(arguments.config), game, arguments.folder, _disks(arguments.disk),
                              arguments.snapshot)
    for finding in findings:
        print(f"frame {finding['frame']}: {_finding_text(finding)}")
    print(f"{count_of(summary['samples'], 'sample')}, {summary['agreed']} of {count_of(summary['claims'], 'claim')} right, "
          f"{count_of(summary['findings'], 'finding')}")
    if findings:
        raise FairPlayError("the referee found something")


def command_referee(arguments):
    _referee_process(arguments.game, arguments.out, arguments.sha256)


def make_parser():
    parser = argparse.ArgumentParser(prog="python3 -m c64re.fairplay",
                                     description="Let a bot play only as a person could, log what it saw, and referee it.")
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def command(name, function, text):
        sub = commands.add_parser(name, help=text, description=text)
        sub.set_defaults(function=function)
        return sub
    sub = command("run", command_run, "start the emulator and play the bot through the gate into a new folder; exit status "
                                      "1 if a request was refused")
    sub.add_argument("config", metavar="CONFIG", help="the config file of the emulator")
    sub.add_argument("game", metavar="GAME", help="the game file")
    sub.add_argument("folder", metavar="FOLDER", help="the new folder of the run")
    sub.add_argument("bot", nargs="*", metavar="-- BOT", help="the bot's command line, after --")
    sub.add_argument("--disk", action="append", default=[], metavar="NAME=FILE", help="the file of a disk of the game file")
    sub.add_argument("--snapshot", metavar="FILE", help="start from this snapshot instead of power-on")
    sub.add_argument("--rom", metavar="FILE", help="the character ROM for the font, instead of the game file's")
    sub.add_argument("--strict", action="store_true", help="end the run at the first refusal")
    sub = command("report", command_report, "summarise a run: requests, refusals and the referee's findings")
    sub.add_argument("folder", metavar="FOLDER")
    sub = command("judge", command_judge, "the referee from outside: play a run's inputs again and check its claims and "
                                          "the game file's checks; exit status 1 if anything is wrong")
    sub.add_argument("config", metavar="CONFIG")
    sub.add_argument("game", metavar="GAME")
    sub.add_argument("folder", metavar="FOLDER")
    sub.add_argument("--disk", action="append", default=[], metavar="NAME=FILE")
    sub.add_argument("--snapshot", metavar="FILE")
    sub = command("referee", command_referee, "the referee's process, which the run starts: messages on standard input")
    sub.add_argument("game", metavar="GAME")
    sub.add_argument("out", metavar="FILE")
    sub.add_argument("--sha256", metavar="HEX", help="refuse a game file with another sha256")
    return parser


def main(argv=None):
    arguments = sys.argv[1:] if argv is None else list(argv)
    if "--" in arguments and arguments[:1] == ["run"]:          # the bot's words are not options of this command
        at = arguments.index("--")
        parsed = make_parser().parse_args(arguments[:at])
        parsed.bot = arguments[at + 1:]
        return run_command(_Fixed(parsed), [])
    return run_command(make_parser(), argv)


class _Fixed:
    """A parser that returns arguments already parsed."""

    def __init__(self, parsed):
        self.parsed = parsed

    def parse_args(self, _):
        return self.parsed


if __name__ == "__main__":
    sys.exit(main())
