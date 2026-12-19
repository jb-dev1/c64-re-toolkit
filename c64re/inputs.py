r"""Write down what is pressed at which frame, play it again exactly, and check that two runs are the same.

    from c64re.emulator import Config
    from c64re.inputs import Replay, Script, check
    script = Script()
    script.disk("side1", "game.g64")            # the script remembers the sha256 of the disk
    script.insert(0, "side1")
    frame = script.type(150, 'LOAD"*",8,1\n')   # returns the frame after the last key
    script.tap(frame + 1200, "SPACE")
    script.end(3000)
    script.save("start.txt")

    script = Script.load("start.txt")
    config = Config.load("emulator.ini")
    with Replay(config, script, {"side1": "game.g64"}) as replay:
        replay.play()
        replay.emulator.picture("screen.png")
    print(check(config, script, {"side1": "game.g64"}))

Run "python3 -m c64re.inputs --help" for the command line. The emulator is that of c64re.emulator.

A script is a text file. Frames count from its start, which is power-on or a snapshot. What is written for a frame happens
before that frame runs, in the order of the lines:

    c64re-inputs 1
    model ntsc
    start power-on                      # or: start snapshot SHA256
    disk side1 SHA256                   # one line for each disk
    0 insert side1                      # into drive 8; another number may follow
    150 press LSHIFT 2                  # the keys of c64re.emulator
    153 release LSHIFT 2
    400 joystick 2 up fire              # port 2, held until the next such line
    410 joystick 2                      # let go
    500 eject                           # drive 8 again
    900 end
"""
import argparse
import collections
import concurrent.futures
import dataclasses
import hashlib
import re
import sys
import typing

from c64re.emulator import JOYSTICK, KEYS, Config, Emulator, EmulatorError, keys_for
from c64re.g64 import count_of, read_input, run_command, save_new
from c64re.memory import range_text, ranges
from c64re.vice import MODELS

__all__ = ["Check", "Difference", "Event", "Jam", "Replay", "ReplayError", "Script", "check", "fingerprints"]

FIRST_LINE = "c64re-inputs 1"
LONGEST = 10_000_000            # bytes in a script
EVERY = 60                      # frames from one comparison to the next
TRIES = 3                       # how often a difference is looked for more closely
UNITS = ("8", "9", "10", "11")
COMPARED = {"memory": "the 64 KB of RAM", "chips": "the registers of the chips, with the colour RAM",
            "registers": "the registers of the processor", "cycles": "the number of cycles", "picture": "the picture",
            "disks": "the disks as they are at the end"}
NOT_COMPARED = ("the memory and the processor of the drive, which the emulator does not show, so also whether that "
                "processor has jammed, the sound, and what happened between the frames that were compared")
JAMS = (0x02, 0x12, 0x22, 0x32, 0x42, 0x52, 0x62, 0x72, 0x92, 0xB2, 0xD2, 0xF2)    # opcodes that halt the processor


class ReplayError(EmulatorError):
    """The script cannot be used, or the replay did not get to its end. The message says why."""


class Event(typing.NamedTuple):
    frame: int
    action: str                 # insert, eject, press, release or joystick
    words: tuple = ()

    @property
    def text(self):
        return " ".join((str(self.frame), self.action, *self.words))


class Script:
    """What happens at which frame. Frames are numbers from 0, and may be given in any order; what is given for the same frame
    happens in the order in which it was given.

    `disks` gives the sha256 of each disk by its name. `snapshot` is the sha256 of the snapshot that the script starts from,
    or None for power-on."""

    def __init__(self, model="ntsc", snapshot=None):
        """`snapshot` is the file that the script starts from."""
        if model not in MODELS:
            raise ReplayError(f"model: {model!r} is not one of {', '.join(MODELS)}")
        self.model, self.snapshot = model, _sha256(snapshot) if snapshot else None
        self.disks, self._events, self.last = {}, [], None

    @property
    def events(self):
        """All events, in the order in which they happen."""
        return sorted(self._events, key=lambda event: event.frame)

    # ------------------------------------------------------------------------------------------------ making one

    def disk(self, name, path):
        """Give a disk a name, for insert(). The script keeps the sha256 of the file, not the file."""
        self._name_disk(name, _sha256(path))

    def _name_disk(self, name, digest):
        if not re.fullmatch(r"[\w.-]+", name):
            raise ReplayError(f"{name!r} cannot be the name of a disk: use letters, digits, \"-\", \"_\" and \".\"")
        if name in self.disks:
            raise ReplayError(f"there are two disks with the name {name}")
        self.disks[name] = digest

    def add(self, frame, action, *words):
        """Add an event, in the words of the file: add(150, "press", "LSHIFT", "2")."""
        if not isinstance(frame, int) or frame < 0:
            raise ReplayError(f"not a frame: {frame}")
        check_words = {"insert": self._check_insert, "eject": self._check_unit, "press": self._check_keys,
                       "release": self._check_keys, "joystick": self._check_joystick}.get(action)
        if not check_words:
            raise ReplayError(f"{action!r} is not one of insert, eject, press, release, joystick, end")
        check_words(*words)
        if self.last is not None and frame > self.last:
            raise ReplayError(f"{action} at frame {frame} is after the end, at frame {self.last}")
        self._events.append(Event(frame, action, words))

    def _check_insert(self, name="", *unit):
        if name not in self.disks:
            raise ReplayError(f"there is no disk with the name {name!r}")
        self._check_unit(*unit)

    @staticmethod
    def _check_unit(unit="8", *more):
        if unit not in UNITS or more:
            raise ReplayError(f"not a drive: {' '.join((unit, *more))}")

    @staticmethod
    def _check_keys(*keys):
        for key in keys:
            if key not in KEYS and key != "RESTORE":
                raise ReplayError(f"there is no key {key!r}")
        if not keys:
            raise ReplayError("no key is given")

    @staticmethod
    def _check_joystick(port="", *directions):
        if port not in ("1", "2") or not set(directions) <= set(JOYSTICK):
            raise ReplayError(f"not a joystick position: {' '.join((port, *directions))}")

    def insert(self, frame, name, unit=8):
        """Put a disk into a drive. At frame 0 from power-on it is there when the machine is switched on."""
        self.add(frame, "insert", name, *([str(unit)] if unit != 8 else []))

    def eject(self, frame, unit=8):
        self.add(frame, "eject", *([str(unit)] if unit != 8 else []))

    def press(self, frame, *keys):
        """Press keys, and hold them until they are released. The names are those of Emulator.press()."""
        self.add(frame, "press", *(key.upper() for key in keys))

    def release(self, frame, *keys):
        self.add(frame, "release", *(key.upper() for key in keys))

    def tap(self, frame, *keys, hold=3, after=3):
        """Press keys together for `hold` frames. Returns the frame `after` frames later, for what comes next."""
        _check_length(hold, after)
        self.press(frame, *keys)
        self.release(frame + hold, *keys)
        return frame + hold + after

    def type(self, frame, text, hold=3, after=3):
        """Type a text, one key after the other, as Emulator.type() does. Returns the frame after the last key."""
        if after < 1:
            raise ReplayError("type: \"after\" must be 1 frame or more, or a key typed twice in a row is seen once")
        for keys in keys_for(text):
            frame = self.tap(frame, *keys, hold=hold, after=after)
        return frame

    def joystick(self, frame, *directions, port=2):
        """Hold the joystick in a position, any of up, down, left, right and fire, until the next such event. Without any,
        let go of it."""
        self.add(frame, "joystick", str(port), *directions)

    def end(self, frame):
        """The frame where the script ends. It must be given, and nothing can happen after it."""
        if type(frame) is not int or frame < 1:
            raise ReplayError(f"not a frame for the end: {frame}")
        late = [event for event in self._events if event.frame > frame]
        if late:
            raise ReplayError(f"{late[0].action} at frame {late[0].frame} is after the end, at frame {frame}")
        self.last = frame

    # ------------------------------------------------------------------------------------------------ the file

    def text(self):
        if self.last is None:
            raise ReplayError("the script has no end")
        return "\n".join([FIRST_LINE, f"model {self.model}",
                          f"start snapshot {self.snapshot}" if self.snapshot else "start power-on",
                          *(f"disk {name} {digest}" for name, digest in self.disks.items()),
                          *(event.text for event in self.events), f"{self.last} end", ""])

    def save(self, path, overwrite=False):
        save_new(path, self.text().encode("ascii"), overwrite)

    @classmethod
    def load(cls, path):
        data, _ = read_input(path, LONGEST)
        try:
            return cls.parse(data.decode("ascii"))
        except UnicodeDecodeError:
            raise ReplayError(f"{path}: not a script; it must start with \"{FIRST_LINE}\"") from None
        except EmulatorError as error:
            raise ReplayError(f"{path}: {error}") from None

    @classmethod
    def parse(cls, text):
        """Make a script from the text of a file."""
        script, seen = cls(), set()
        lines = [(number, line.partition("#")[0].split()) for number, line in enumerate(text.splitlines(), 1)]
        lines = [(number, words) for number, words in lines if words]
        if not lines or lines[0][1] != FIRST_LINE.split():
            raise ReplayError(f"not a script; it must start with \"{FIRST_LINE}\"")
        for number, words in lines[1:]:
            try:
                script._line(words, seen)
            except EmulatorError as error:
                raise ReplayError(f"line {number}: {error}") from None
        missing = {"model", "start", "end"} - seen
        if missing:
            raise ReplayError(f"these lines are missing: {', '.join(sorted(missing))}")
        return script

    def _line(self, words, seen):
        once = words[0] if words[0] in ("model", "start") else "end" if words[1:] == ["end"] else None
        if once in seen:
            raise ReplayError(f"a second line for \"{once}\"")
        if once == "end" or words[0].isdecimal():
            if not words[0].isdecimal():
                raise ReplayError(f"not a frame: {words[0]}")
            if once:
                self.end(int(words[0]))
            else:
                self.add(int(words[0]), *(words[1:] or [""]))
        elif words[0] == "model" and len(words) == 2 and words[1] in MODELS:
            self.model = words[1]
        elif words == ["start", "power-on"]:
            pass
        elif words[:2] == ["start", "snapshot"] and len(words) == 3 and _is_digest(words[2]):
            self.snapshot = words[2]
        elif words[0] == "disk" and len(words) == 3 and _is_digest(words[2]):
            self._name_disk(*words[1:])
        else:
            raise ReplayError(f"cannot understand \"{' '.join(words)}\"")
        if once:
            seen.add(once)


def _check_length(hold, after):
    if hold < 1 or after < 0:
        raise ReplayError(f"cannot hold a key for {count_of(hold, 'frame')} and wait for {count_of(after, 'frame')}")


def _is_digest(text):
    return re.fullmatch("[0-9a-f]{64}", text) is not None


def _sha256(path):
    with open(path, "rb") as file:
        return hashlib.sha256(file.read()).hexdigest()


# ---------------------------------------------------------------------------------------------------- playing

class Replay:
    """A script being played in an emulator of its own, from the start of the script.

    `disks` gives the file for each name in the script, and `snapshot` the file that it starts from. They must be the very
    files that the script was made with, unless you insist with `other_files`. `emulator` is the c64re.emulator.Emulator. Look
    at it as you like between two calls, but do not run it or change it: the replay would no longer be one. `frame` counts from
    the start of the script. The model in the script goes before that in the config."""

    def __init__(self, config, script, disks=None, snapshot=None, other_files=False):
        self.script, self.frame, self._disks = script, 0, dict(disks or {})
        if script.last is None:
            raise ReplayError("the script has no end")
        _check_files(script, self._disks, snapshot, other_files)
        self._waiting = collections.deque(script.events)
        first = None
        if not script.snapshot:             # a disk that is there at power-on
            for event in script.events:
                if event.frame or event.action == "eject":
                    break
                if event.action == "insert" and event.words[1:] in ((), ("8",)):
                    first = self._disks[event.words[0]]
                    self._waiting.remove(event)
                    break
        self.emulator = Emulator(dataclasses.replace(config, model=script.model), first)
        try:
            if script.snapshot:
                self.emulator.load(snapshot)
        except BaseException:
            self.stop()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.stop()

    def stop(self):
        self.emulator.stop()

    def play(self, every=0, look=None, run=None):
        """Play up to the end of the script. look(replay) is called at the start, after every `every` frames, and at the end.
        `run` is explained at play_to(). If anything ends the replay before its end, that is a ReplayError."""
        if look:
            look(self)
        while self.frame < self.script.last:
            following = (self.frame // every + 1) * every if look and every else self.script.last
            self.play_to(min(following, self.script.last), run)
            if look:
                look(self)
        self._act()                         # what is written for the last frame itself

    def play_to(self, frame, run=None):
        """Play up to a frame. What the script says for that frame happens at the beginning of the next call. run(frames) is
        used instead of emulator.run(), if you give it. It must run exactly so many frames and return an Ended."""
        if not self.frame <= frame <= self.script.last:
            raise ReplayError(f"cannot play from frame {self.frame} to frame {frame} of {self.script.last}")
        while self.frame < frame:
            self._act()
            following = min(frame, self._waiting[0].frame) if self._waiting else frame
            ended = (run or self.emulator.run)(following - self.frame)
            self.frame += ended.frames
            if ended.reason != "frames":
                reason = {"time": "the time limit"}.get(ended.reason, f"a {ended.reason}")
                raise ReplayError(f"{reason} ended the replay in frame {self.frame} of {self.script.last}, "
                                  f"at ${ended.pc:04x}")

    def _act(self):
        while self._waiting and self._waiting[0].frame <= self.frame:
            event = self._waiting.popleft()
            words, emulator = event.words, self.emulator
            if event.action == "insert":
                emulator.attach(self._disks[words[0]], *map(int, words[1:]))
            elif event.action == "eject":
                emulator.detach(*map(int, words))
            elif event.action == "joystick":
                emulator.joystick(*words[1:], port=int(words[0]))
            else:
                (emulator.press if event.action == "press" else emulator.release)(*words)


def _check_files(script, disks, snapshot, other_files):
    """Compare the files with those that the script was made with."""
    unknown = set(disks) - set(script.disks)
    if unknown:
        raise ReplayError(f"the script knows no disk with the name {', '.join(sorted(unknown))}")
    missing = [name for name in script.disks if name not in disks]
    if missing:
        raise ReplayError(f"no file was given for the disk {', '.join(missing)}")
    if bool(snapshot) != bool(script.snapshot):
        raise ReplayError("the script starts from a snapshot, and none was given" if script.snapshot else
                          "the script starts at power-on, not from a snapshot")
    expected = [(f"the disk {name}", disks[name], digest) for name, digest in script.disks.items()]
    expected += [("the snapshot", snapshot, script.snapshot)] if snapshot else []
    for what, path, digest in expected:
        if _sha256(path) != digest and not other_files:
            raise ReplayError(f"{path} is not {what} that the script was made with: its sha256 is different")


# ---------------------------------------------------------------------------------------------------- comparing

class Difference(typing.NamedTuple):
    """Where two runs differ. `frame` is the first frame after which they do, as far as is known; `same` is the last one after
    which they did not, or None. `exact` is False if a closer look at the frames in between did not find it again."""
    run: int                    # the other one is run 1
    frame: int
    same: int
    what: tuple                 # names from COMPARED
    details: str
    exact: bool = True

    def __str__(self):
        text = f"run {self.run} differs from run 1 at frame {self.frame}: {self.details}"
        if not self.exact:
            text += (f". They were still the same at frame {self.same}. More runs, with every frame in between compared, did "
                     "not show it there again: the difference does not come at the same frame every time")
        return text


class Jam(typing.NamedTuple):
    """A run in which the processor has jammed: it stood at `pc`, on such an `opcode`, after `frame`. `same` is the last frame
    that was compared before, where it had not, or None."""
    run: int
    frame: int
    same: int
    pc: int
    opcode: int

    def __str__(self):
        when = ("at the start" if self.same is None else f"in frame {self.frame}" if self.same == self.frame - 1 else
                f"after frame {self.same}, by frame {self.frame}")
        return f"run {self.run}: the processor jammed {when}, on the opcode ${self.opcode:02x} at ${self.pc:04x}"


@dataclasses.dataclass
class Check:
    """The result of check(). `difference` is the first Difference or None, `errors` says which runs ended early or jammed,
    `jam` is the first Jam or None, and `fingerprints` are those of the last frame that was compared in run 1."""
    runs: int
    frames: tuple
    difference: Difference = None
    errors: tuple = ()
    fingerprints: dict = None
    jam: Jam = None

    @property
    def passed(self):
        return not self.errors and self.difference is None

    def __str__(self):
        lines = [*self.errors, *([str(self.difference)] if self.difference else [])]
        if self.passed:
            lines.append(f"{self.runs} runs of {count_of(self.frames[-1], 'frame')} are the same")
        lines.append(f"compared, at {count_of(len(self.frames), 'frame')}: {', '.join(COMPARED.values())}")
        lines.append(f"not compared: {NOT_COMPARED}")
        return "\n".join([*lines, "passed" if self.passed else "FAILED"])


def check(config, script, disks=None, snapshot=None, runs=2, every=EVERY, other_files=False):
    """Play a script several times, each in a new emulator, and compare them at the start, after every `every` frames and at the
    end. If they differ, play again and compare every frame, to find the first one. Returns a Check, which says it all if you
    print it. `config` can also be a list, with a Config for each run."""
    configs = list(config) if isinstance(config, (list, tuple)) else [config] * runs
    if len(configs) < 2 or every < 1:
        raise ReplayError("a check needs at least two runs, and at least one frame from one comparison to the next")
    if script.last is None:
        raise ReplayError("the script has no end")
    _check_files(script, dict(disks or {}), snapshot, other_files)     # before any run, so that this is the reason given
    frames = sorted({*range(0, script.last, every), script.last})
    files = disks, snapshot, other_files
    result = _compare(configs, script, files, frames)
    for tries in range(TRIES + 1):
        found = result.difference or result.jam
        if not found or found.same is None or found.same == found.frame - 1:
            break
        closer = None
        if tries < TRIES:
            closer = _compare(configs, script, files, [frame for frame in frames if frame <= found.same] +
                              list(range(found.same + 1, found.frame + 1)))
            result.errors = closer.errors
        if not closer or not (closer.difference or closer.jam):
            if result.difference:
                result.difference = result.difference._replace(exact=False)
            break
        result.difference, result.jam = closer.difference, closer.jam
    if result.jam:
        result.errors += (str(result.jam),)
    return result


def _compare(configs, script, files, frames):
    """Play all runs side by side, and compare them after each of the given frames. Stops at the first difference."""
    done, states, replays = [], [None] * len(configs), [None] * len(configs)
    result = Check(len(configs), ())

    def advance(number, frame):
        if replays[number] is None:
            replays[number] = Replay(configs[number], script, *files)
        replays[number].play_to(frame)
        states[number] = _state(replays[number], frame == script.last)

    try:
        with concurrent.futures.ThreadPoolExecutor(len(configs)) as pool:
            for frame in frames:
                jobs = [pool.submit(advance, number, frame) for number in range(len(configs))]
                errors = [(number, job.exception()) for number, job in enumerate(jobs, 1) if job.exception()]
                for _, error in errors:
                    if not isinstance(error, EmulatorError):
                        raise error
                if errors:
                    result.errors = tuple(f"run {number} did not get to the end: {error}" for number, error in errors)
                    return result
                result.fingerprints = _fingerprints(states[0])
                same = done[-1] if done else None
                for number, state in enumerate(states[1:], 2):
                    what = tuple(name for name in COMPARED if state[name] != states[0][name])
                    if what:
                        details = "; ".join(_describe(name, states[0][name], state[name]) for name in what)
                        result.difference = Difference(number, frame, same, what, details)
                        break
                jams = [Jam(number, frame, same, state["registers"].pc, state["opcode"])
                        for number, state in enumerate(states, 1) if state["opcode"] in JAMS]
                result.jam = jams[0] if jams else None
                if result.difference or result.jam:
                    return result
                done.append(frame)
            return result
    finally:
        result.frames = tuple(done)
        for replay in replays:
            if replay:
                replay.stop()


def _state(replay, at_the_end=False):
    emulator = replay.emulator
    state = {"memory": emulator.memory(), "chips": emulator.read(0xD000, 0x1000, "io"), "registers": emulator.registers(),
             "cycles": emulator.cycles(), "picture": emulator.picture(), "disks": ()}
    # A processor that has jammed stays where it is, on the opcode that did it. One that only stands there now jams next.
    state["opcode"] = emulator.read(state["registers"].pc)[0]
    if at_the_end:
        replay._act()
        state["disks"] = []
        for unit, path in sorted(emulator.disks.items()):
            emulator.detach(unit)               # only now is all that was written to it in the file
            state["disks"].append((unit, _sha256(path)))
    return state


def _describe(name, one, other):
    if name in ("memory", "chips"):
        first = 0xD000 if name == "chips" else 0
        places = ranges(first + at for at, (a, b) in enumerate(zip(one, other)) if a != b)
        text = ", ".join(range_text(*place) for place in places[:8]) + (", ..." if len(places) > 8 else "")
        return f"{name} at {text}"
    if name == "registers":
        return "registers " + ", ".join(f"{field} ${a:02x} and ${b:02x}" for field, a, b in zip(one._fields, one, other)
                                        if a != b)
    return f"{name} {one:,} and {other:,}" if name == "cycles" else f"the {name}"


def _fingerprints(state):
    return {name: hashlib.sha256(state[name]).hexdigest() for name in ("memory", "picture")}


def fingerprints(emulator):
    """The sha256 of the RAM and of the picture, to compare with those that somebody else got from the same script. The one of
    the picture also depends on the version of VICE, because it is that of the PNG file."""
    return _fingerprints({"memory": emulator.memory(), "picture": emulator.picture()})


# ---------------------------------------------------------------------------------------------------- command line

def _files(arguments):
    disks = {}
    for text in arguments.disk:
        name, equals, path = text.partition("=")
        if not equals or name in disks:
            raise ReplayError(f"--disk {text}: " + ("there are two files for this disk" if equals else "not NAME=FILE"))
        disks[name] = path
    return disks, arguments.snapshot


def _print_fingerprints(prints):
    for name, digest in prints.items():
        print(f"sha256 of the {name}: {digest}")


def command_play(arguments):
    script = Script.load(arguments.script)
    with Replay(Config.load(arguments.config), script, *_files(arguments), arguments.other_files) as replay:
        replay.play()
        print(f"{arguments.script}: played to its end, frame {script.last}")
        _print_fingerprints(fingerprints(replay.emulator))
        if arguments.picture:
            replay.emulator.picture(arguments.picture)
        if arguments.save:
            replay.emulator.save(arguments.save, f"end of a script with the sha256 {_sha256(arguments.script)}")


def command_check(arguments):
    script = Script.load(arguments.script)
    result = check(Config.load(arguments.config), script, *_files(arguments), arguments.runs, arguments.every,
                   arguments.other_files)
    print(result)
    if not result.passed:
        raise ReplayError(result.errors[0] if result.errors else "the replay is not the same every time")
    _print_fingerprints(result.fingerprints)


def _number(least):
    def convert(text):
        if not text.isdecimal() or int(text) < least:
            raise argparse.ArgumentTypeError(f"not a number from {least}: {text}")
        return int(text)
    return convert


def add_files(parser):
    """The arguments that say what to play; c64re.watch uses them too."""
    parser.add_argument("config", metavar="CONFIG", help="the config file of the emulator; see examples/emulator.ini")
    parser.add_argument("script", metavar="SCRIPT", help="the input script; see examples/inputs.txt")
    parser.add_argument("--disk", action="append", default=[], metavar="NAME=FILE",
                        help="the disk image for a name in the script; repeat it for more disks")
    parser.add_argument("--snapshot", metavar="FILE", help="the snapshot that the script starts from")
    parser.add_argument("--other-files", action="store_true",
                        help="also accept disks and a snapshot that the script was not made with")


def make_parser():
    parser = argparse.ArgumentParser(prog="python3 -m c64re.inputs",
                                     description="Play a script of keys at exact frames, and check that it repeats.")
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    play = commands.add_parser("play", help="play a script once")
    play.set_defaults(function=command_play)
    add_files(play)
    play.add_argument("--picture", metavar="FILE", help="save the last screen as a PNG image")
    play.add_argument("--save", metavar="FILE", help="save a snapshot at the end, with a note beside it")
    compare = commands.add_parser("check", help="play it several times and compare; exit status 1 if the runs differ or end "
                                                "early")
    compare.set_defaults(function=command_check)
    add_files(compare)
    compare.add_argument("--runs", type=_number(2), default=2, help="how often to play it (default: %(default)s)")
    compare.add_argument("--every", type=_number(1), default=EVERY, metavar="FRAMES",
                         help="frames from one comparison to the next (default: %(default)s)")
    return parser


def main(argv=None):
    return run_command(make_parser(), argv)


if __name__ == "__main__":
    sys.exit(main())
