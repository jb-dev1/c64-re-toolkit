r"""Show that each clue that a bot used was on the screen before the step that used it.

    from c64re.clues import Clues, check, read_screens, read_steps
    clues = Clues.load("clues.json")            # what counts as each clue, and which steps need which clues
    report = check(clues, read_steps("steps.jsonl"), read_screens("screens.jsonl"), recording="run1")
    print(report)                               # for every step that needs a clue: where it was first seen, or that it was not
    report.passed, report.steps, report.never_seen

Run "python3 -m c64re.clues --help" for the command line.

It reads three kinds of files, and nothing else; no emulator runs.

The clues file, JSON:

    {"clues": [
        {"id": "door code", "text": "the code is 4711"},
        {"id": "password", "pattern": "(?i)pass ?word: [a-z]+"},
        {"id": "map", "picture": "map.png", "x": 40, "y": 60},
        {"id": "sign", "text": "keep out", "source": {"file": "texts.json", "path": "signs/2"}}],
     "needs": [
        {"action": "open door", "clues": ["door code"], "note": "the code is not written anywhere else"},
        {"step": 12, "action": "log in", "clues": ["password", "map"], "used_at": "PASSWORD?"}],
     "free": ["walk", "fight"]}

A clue is a "text": case does not count, a space in it matches any run of spaces and line ends, or none, because text that
wraps at the end of a line loses its space, and it is found only as whole words: "4711" is not found in "47112", nor "plum" in
"plumtree" (`"whole": false` finds it inside longer words too; the end of a line counts as the end of a word); a "pattern": a regular expression of Python, searched as it is; or a "picture": a
PNG file, beside the clues file, in the colours of the recording, found pixel for pixel anywhere in a frame, or at "x" and "y".
A "source" names the text that the clue was taken from, a file beside the clues file and a path in it if it is JSON; `audit`
checks that the clue is found there.

A need applies to every step with its "action", or only to the step with its "step", which must be written as the steps log
writes it: 4 and "4" are different steps, and a need for one when the log has only the other is refused. A step needs all the
clues it lists. It uses them at its frame, or, with "used_at", at the first frame inside the step at which that text is on the
screen; a screen from before the step that is still there at its frame counts from that frame. If the text is not on the
screen in the step, the use stays at the step's frame and the report says so. If "free" is given, every step must be in a need
or have a free action: a need for one step covers only that step, so another step with the same action must be in a need of
its own, or its action free.

The screen log, JSON lines, as the command `screens` writes it from a recording:

    {"format": "c64re-screens 1", "frames_sha256": ...}     # this first line may be left out
    {"frame": 120, "text": ["line 1", "line 2", ...]}

Each screen is there from its frame until the next one. If the first line gives the "frames_sha256" of a recording and
check() is given a recording too, they must be the same recording. A text clue or a pattern is searched in the lines joined with a space,
and joined with nothing, so that a word that wraps at the end of a line is found too.

The steps log, JSON lines, with frames as c64re.inputs counts them:

    {"step": 12, "action": "log in", "frame": 4000, "end": 4300}

"end", the first frame after the step, is needed only with "used_at". A clue counts as seen before a step if it was on the
screen at a frame at least `least` frames before the step uses it: by default 1, which means before that frame.
"""
import argparse
import dataclasses
import gzip
import json
import os
import re
import sys

from c64re.g64 import G64Error, count_of, read_input, run_command, save_new
from c64re.png import read_png

__all__ = ["Clue", "ClueError", "Clues", "Need", "Report", "Step", "Use", "audit", "check", "compile_text", "first_frames",
           "read_screens", "read_steps", "screens_from_recording"]

SCREENS = "c64re-screens 1"
LONGEST = 1 << 30                       # bytes in a log


class ClueError(G64Error):
    """An input file cannot be used; the message says why."""


@dataclasses.dataclass
class Clue:
    """What counts as one clue: a text, a pattern or a picture (an Image of colour numbers or of colours, at `place` or
    anywhere)."""
    id: str
    text: str = None
    pattern: str = None
    picture: str = None
    place: tuple = None
    source: dict = None
    whole: bool = True

    @property
    def kind(self):
        return "picture" if self.picture is not None else "text"

    def regex(self):
        return compile_text(self.text, self.whole) if self.text is not None else re.compile(self.pattern)

    def __str__(self):
        if self.picture:
            return f"the picture {self.picture}" + (f" at {self.place[0]},{self.place[1]}" if self.place else "")
        return f"the text {self.text!r}" if self.text is not None else f"the pattern /{self.pattern}/"


@dataclasses.dataclass
class Need:
    """The clues that a step needs: those of every step with `action`, or of the one step `step`."""
    action: str
    clues: list
    step: object = None
    used_at: str = None
    note: str = ""


def compile_text(text, whole=True):
    """A text as a regular expression: case does not count, and a space matches any run of white space, or none. With
    `whole`, it is found only where it is not inside a longer word or number: a letter or digit may not come right before
    or after it."""
    words = text.split()
    if not words:
        raise ClueError("a text clue must not be empty")
    expression = r"\s*".join(re.escape(word) for word in words)
    if whole:
        expression = (r"(?<!\w)" if re.match(r"\w", words[0]) else "") + expression + \
            (r"(?!\w)" if re.search(r"\w$", words[-1]) else "")
    return re.compile(expression, re.I)


class Clues:
    """The clues file. `folder` is where its pictures and sources are."""

    def __init__(self, clues, needs, free=None, folder="."):
        self.clues, self.needs, self.free, self.folder = {}, list(needs), free, folder
        for clue in clues:
            if clue.id in self.clues:
                raise ClueError(f"the clue {clue.id!r} is there twice")
            self.clues[clue.id] = clue
        for need in self.needs:
            unknown = [name for name in need.clues if name not in self.clues]
            if unknown:
                raise ClueError(f"the need of {need.action!r} names clues that are not there: {', '.join(unknown)}")
            if not need.clues:
                raise ClueError(f"the need of {need.action!r} names no clue")

    @classmethod
    def load(cls, path):
        data, _ = read_input(path, LONGEST)
        try:
            document = json.loads(data)
        except (ValueError, UnicodeDecodeError) as error:
            raise ClueError(f"{path}: not JSON: {error}") from None
        try:
            return cls.parse(document, os.path.dirname(os.path.abspath(path)))
        except ClueError as error:
            raise ClueError(f"{path}: {error}") from None

    @classmethod
    def parse(cls, document, folder="."):
        if not isinstance(document, dict) or not isinstance(document.get("clues"), list) or \
                not isinstance(document.get("needs", []), list):
            raise ClueError('it must be an object with a list "clues" and a list "needs"')
        clues = [_clue(entry, number) for number, entry in enumerate(document["clues"], 1)]
        needs = [_need(entry, number) for number, entry in enumerate(document.get("needs", []), 1)]
        free = document.get("free")
        if free is not None and (not isinstance(free, list) or not all(isinstance(action, str) for action in free)):
            raise ClueError('"free" must be a list of actions')
        return cls(clues, needs, free, folder)

    def picture(self, clue, palette):
        """The picture of a clue as rows of colour numbers, with the colours of a recording."""
        from c64re.pictures import colour_numbers
        image = read_png(os.path.join(self.folder, clue.picture))
        numbers, inexact = colour_numbers(image, palette)
        if inexact:
            raise ClueError(f"{clue.picture}: {count_of(inexact, 'pixel')} are not in the colours of the recording; save "
                            "the picture with c64re.recording picture")
        return [bytes(row) for row in numbers.rows]


def _clue(entry, number):
    if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
        raise ClueError(f"clue {number}: must be an object with an \"id\"")
    kinds = [kind for kind in ("text", "pattern", "picture") if kind in entry]
    if len(kinds) != 1 or not isinstance(entry[kinds[0]], str):
        raise ClueError(f"clue {entry['id']!r}: needs exactly one of \"text\", \"pattern\" and \"picture\"")
    unknown = set(entry) - {"id", "text", "pattern", "picture", "x", "y", "source", "note", "whole"}
    if unknown:
        raise ClueError(f"clue {entry['id']!r}: unknown entries: {', '.join(sorted(unknown))}")
    place = None
    if "x" in entry or "y" in entry:
        if kinds != ["picture"] or not all(isinstance(entry.get(axis), int) and entry[axis] >= 0 for axis in "xy"):
            raise ClueError(f"clue {entry['id']!r}: \"x\" and \"y\" are for a picture, both, from 0")
        place = entry["x"], entry["y"]
    if "whole" in entry and (kinds != ["text"] or not isinstance(entry["whole"], bool)):
        raise ClueError(f"clue {entry['id']!r}: \"whole\" is true or false, for a text")
    if kinds == ["picture"] and not entry["picture"].strip():
        raise ClueError(f"clue {entry['id']!r}: the name of its picture must not be empty")
    source = entry.get("source")
    if source is not None and kinds == ["picture"]:
        raise ClueError(f"clue {entry['id']!r}: \"source\" is for a text or a pattern, which a source can hold")
    if isinstance(source, str):
        source = {"file": source}
    if source is not None and (not isinstance(source, dict) or not isinstance(source.get("file"), str)):
        raise ClueError(f"clue {entry['id']!r}: \"source\" must name a \"file\"")
    clue = Clue(entry["id"], entry.get("text"), entry.get("pattern"), entry.get("picture"), place, source,
                entry.get("whole", True))
    if clue.kind == "text":
        try:
            clue.regex()
        except re.error as error:
            raise ClueError(f"clue {entry['id']!r}: not a regular expression: {error}") from None
    return clue


def _need(entry, number):
    if not isinstance(entry, dict) or not isinstance(entry.get("action"), str) or \
            not isinstance(entry.get("clues"), list) or not all(isinstance(name, str) for name in entry["clues"]):
        raise ClueError(f"need {number}: must be an object with an \"action\" and a list \"clues\"")
    unknown = set(entry) - {"action", "clues", "step", "used_at", "note"}
    if unknown:
        raise ClueError(f"need {number}: unknown entries: {', '.join(sorted(unknown))}")
    if "step" in entry and (isinstance(entry["step"], (bool, float)) or entry["step"] is None):
        raise ClueError(f"need {number}: \"step\" must be a number or a text, as the steps log writes it")
    if entry.get("used_at") is not None:
        if not isinstance(entry["used_at"], str):
            raise ClueError(f"need {number}: \"used_at\" must be a text")
        compile_text(entry["used_at"])
    return Need(entry["action"], entry["clues"], entry.get("step"), entry.get("used_at"), entry.get("note", ""))


# ---------------------------------------------------------------------------------------------------- logs

def _json_lines(path):
    """(line number, object) for each line that is not empty."""
    opener = gzip.open if os.fspath(path).endswith(".gz") else open
    try:
        with opener(path, "rt", encoding="utf-8") as file:
            for number, line in enumerate(file, 1):
                if line.strip():
                    try:
                        yield number, json.loads(line)
                    except ValueError:
                        raise ClueError(f"{path}: line {number} is not JSON") from None
    except (OSError, EOFError, UnicodeDecodeError) as error:
        if isinstance(error, FileNotFoundError):
            raise
        raise ClueError(f"{path}: cannot be read: {error}") from None


def _is_frame(value):
    """Whether a value of JSON is a frame number: a whole number from 0, and not true or false."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


class Screens(list):
    """The screen log: a list of (frame, lines), with `header`, the first line if it gives the format, else None."""
    header = None


def read_screens(path):
    """The screen log as Screens, a list of (frame, lines)."""
    screens = Screens()
    for number, entry in _json_lines(path):
        if number == 1 and isinstance(entry, dict) and entry.get("format") == SCREENS:
            screens.header = entry
            continue
        if not isinstance(entry, dict) or not _is_frame(entry.get("frame")):
            raise ClueError(f"{path}: line {number} is not {{\"frame\": N, \"text\": ...}}")
        text = entry.get("text")
        if isinstance(text, str):
            text = [text]
        if not isinstance(text, list) or not all(isinstance(line, str) for line in text):
            raise ClueError(f"{path}: line {number}: \"text\" must be a text or a list of lines")
        if screens and entry["frame"] <= screens[-1][0]:
            raise ClueError(f"{path}: line {number}: frame {entry['frame']} does not come after frame {screens[-1][0]}")
        screens.append((entry["frame"], tuple(text)))
    return screens


def _shown(regex, lines):
    """Whether a regular expression is found in lines, joined with a space or with nothing."""
    return bool(regex.search(" ".join(lines)) or len(lines) > 1 and regex.search("".join(lines)))


@dataclasses.dataclass
class Step:
    step: object
    action: str
    frame: int
    end: int = None


def read_steps(path):
    """The steps log as a list of Step, in the order of the file."""
    steps, seen = [], {}
    for number, entry in _json_lines(path):
        if not isinstance(entry, dict) or "step" not in entry or not isinstance(entry.get("action"), str) or \
                not _is_frame(entry.get("frame")):
            raise ClueError(f"{path}: line {number} is not {{\"step\": ..., \"action\": ..., \"frame\": N}}")
        end = entry.get("end")
        if end is not None and (not _is_frame(end) or end <= entry["frame"]):
            raise ClueError(f"{path}: line {number}: \"end\" must be a frame after \"frame\"")
        key = json.dumps(entry["step"])
        if key in seen:
            raise ClueError(f"{path}: the step {entry['step']!r} is there twice, in lines {seen[key]} and {number}")
        seen[key] = number
        steps.append(Step(entry["step"], entry["action"], entry["frame"], end))
    return steps


# ---------------------------------------------------------------------------------------------------- finding clues

def _find_picture(pixels, width, rows, place):
    """Whether rows of colour numbers are in a frame, at `place` or anywhere."""
    height, size = len(rows), len(rows[0])
    if place:
        x, y = place
        return x + size <= width and y + height <= len(pixels) // width and all(
            pixels[(y + row) * width + x:(y + row) * width + x + size] == rows[row] for row in range(height))
    for y in range(len(pixels) // width - height + 1):
        line = pixels[y * width:(y + 1) * width]
        x = line.find(rows[0])
        while x >= 0:
            if all(pixels[(y + row) * width + x:(y + row) * width + x + size] == rows[row] for row in range(1, height)):
                return True
            x = line.find(rows[0], x + 1)
    return False


def first_frames(clues, screens=None, recording=None, names=None):
    """{clue id: the first frame where it is on the screen, or None}. Text clues are searched in `screens`, pictures in the
    frames of `recording`, a folder of c64re.recording."""
    names = list(clues.clues) if names is None else names
    found = {name: None for name in names}
    texts = [(name, clues.clues[name].regex()) for name in names if clues.clues[name].kind == "text"]
    pictures = [clues.clues[name] for name in names if clues.clues[name].kind == "picture"]
    if texts and screens is None:
        raise ClueError("text clues need a screen log")
    if pictures and recording is None:
        raise ClueError("picture clues need a recording")
    for frame, lines in screens or ():
        for name, regex in texts:
            if found[name] is None and _shown(regex, lines):
                found[name] = frame
    if pictures:
        from c64re.recording import Recording
        recording = Recording(recording)
        wanted = [(clue, clues.picture(clue, recording.palette)) for clue in pictures]
        previous, seen = None, set()
        for (frame, pixels), digest in zip(recording.frames(), recording.hashes()):
            if digest == previous:
                continue
            previous = digest
            for clue, rows in wanted:
                if clue.id not in seen and _find_picture(pixels, recording.width, rows, clue.place):
                    seen.add(clue.id)
                    found[clue.id] = frame
            if len(seen) == len(wanted):
                break
    return found


def _first_showing(screens, text, start, end):
    """The first frame from `start` to before `end` at which a text is on the screen, or None. A screen from before `start`
    that is still there at `start` counts from `start`."""
    regex = compile_text(text)
    before = [lines for frame, lines in screens if frame <= start]
    if before and _shown(regex, before[-1]):
        return start
    return next((frame for frame, lines in screens if start < frame < end and _shown(regex, lines)), None)


# ---------------------------------------------------------------------------------------------------- checking

@dataclasses.dataclass
class Use:
    """One step that needs clues: where it uses them, and for each clue where it was first on the screen."""
    step: Step
    need: Need
    frame: int
    basis: str
    seen: dict                          # clue id: first frame on the screen, or None

    def missing(self, least):
        return [name for name, frame in self.seen.items() if frame is None or frame > self.frame - least]


@dataclasses.dataclass
class Report:
    """The result of check(). `uses` lists the steps that need clues, `not_played` the needs that no step had, `unaccounted`
    the steps whose action is neither in a need nor free, and `never_seen` the clues that are on no screen at all."""
    least: int
    uses: list = dataclasses.field(default_factory=list)
    not_played: list = dataclasses.field(default_factory=list)
    unaccounted: list = dataclasses.field(default_factory=list)
    never_seen: list = dataclasses.field(default_factory=list)
    notes: list = dataclasses.field(default_factory=list)
    clues: dict = dataclasses.field(default_factory=dict)

    @property
    def failed(self):
        return [use for use in self.uses if use.missing(self.least)]

    @property
    def passed(self):
        return not self.failed and not self.unaccounted

    def __str__(self):
        lines = []
        for use in self.uses:
            missing = use.missing(self.least)
            lines.append(f"step {use.step.step} {use.step.action!r} uses at frame {use.frame}: "
                         + ("ok" if not missing else "FAILED"))
            for name, frame in use.seen.items():
                if name not in missing:
                    lines.append(f"    {name}: first seen at frame {frame}")
                elif frame is None:
                    lines.append(f"    {name}: NOT SEEN, never on the screen")
                else:
                    lines.append(f"    {name}: NOT SEEN before; first at frame {frame}")
            if missing and use.need.note:
                lines.append(f"    note: {use.need.note}")
            if use.basis:
                lines.append(f"    {use.basis}")
        for need in self.not_played:
            which = f"step {need.step} " if need.step is not None else ""
            lines.append(f"not played: {which}{need.action!r}")
        for step in self.unaccounted:
            lines.append(f"FAILED: step {step.step} {step.action!r} at frame {step.frame} is neither in a need nor free")
        for name in self.never_seen:
            lines.append(f"never on the screen: {name}, {self.clues[name]}")
        lines += self.notes
        lines.append(f"{count_of(len(self.uses), 'step')} {'needs' if len(self.uses) == 1 else 'need'} clues, "
                     f"{len(self.failed)} without them; "
                     + ("passed" if self.passed else "FAILED"))
        return "\n".join(lines)

    def to_json(self):
        return {"passed": self.passed, "least": self.least,
                "uses": [{"step": use.step.step, "action": use.step.action, "frame": use.frame, "basis": use.basis,
                          "note": use.need.note, "seen": use.seen, "missing": use.missing(self.least)} for use in self.uses],
                "not_played": [dataclasses.asdict(need) for need in self.not_played],
                "unaccounted": [dataclasses.asdict(step) for step in self.unaccounted],
                "never_seen": self.never_seen, "notes": self.notes}


def check(clues, steps, screens=None, recording=None, least=1):
    """For every step that needs clues, the first frame on which each was on the screen, as a Report. `screens` is the screen
    log of read_screens(), `recording` the folder of a recording, for picture clues."""
    if least < 0:
        raise ClueError("least must not be below 0")
    report = Report(least, clues={name: str(clue) for name, clue in clues.clues.items()})
    first = first_frames(clues, screens, recording)
    report.never_seen = [name for name, frame in first.items() if frame is None]
    _same_recording(screens, recording)
    by_step = {json.dumps(step.step): step for step in steps}
    needed = set()
    for need in clues.needs:
        if need.step is not None:
            step = by_step.get(json.dumps(need.step))
            if step is None:
                alike = [other.step for other in steps if str(other.step) == str(need.step)]
                if alike:
                    raise ClueError(f"the need for step {need.step!r} does not match the step {alike[0]!r} of the log: write "
                                    "it as the log does, as a number or as a text")
            if step is not None and step.action != need.action:
                raise ClueError(f"the need for step {need.step!r} names the action {need.action!r}, the step is "
                                f"{step.action!r}")
            chosen = [step] if step else []
        else:
            chosen = [step for step in steps if step.action == need.action]
        if not chosen:
            report.not_played.append(need)
        for step in chosen:
            needed.add(json.dumps(step.step))
            frame, basis = step.frame, ""
            if need.used_at is not None:
                if step.end is None:
                    raise ClueError(f"step {step.step!r}: \"used_at\" needs the \"end\" of the step")
                if screens is None:
                    raise ClueError("\"used_at\" needs a screen log")
                shown = _first_showing(screens, need.used_at, step.frame, step.end)
                if shown is not None:
                    frame, basis = shown, f"used where {need.used_at!r} is first on the screen in the step"
                else:
                    basis = f"{need.used_at!r} is not on the screen in the step: its first frame is taken"
            report.uses.append(Use(step, need, frame, basis, {name: first[name] for name in need.clues}))
    report.uses.sort(key=lambda use: (use.frame, use.step.frame))
    if clues.free is not None:
        actions = set(clues.free) | {need.action for need in clues.needs if need.step is None}
        report.unaccounted = [step for step in steps if step.action not in actions and json.dumps(step.step) not in needed]
    return report


def _same_recording(screens, recording):
    """A screen log made from a recording must be checked with that recording."""
    header = getattr(screens, "header", None) or {}
    if recording is None or "frames_sha256" not in header:
        return
    from c64re.recording import Recording
    if header["frames_sha256"] != Recording(recording).record["frames"]["sha256"]:
        raise ClueError(f"the screen log was read from another recording than {recording}: the frames_sha256 differ")


# ---------------------------------------------------------------------------------------------------- sources and logs

def _source_text(clues, source):
    path = os.path.join(clues.folder, source["file"])
    data, _ = read_input(path, LONGEST)
    if "path" not in source:
        return data.decode("utf-8", "replace")
    try:
        value = json.loads(data)
        for part in str(source["path"]).strip("/").split("/"):
            value = value[int(part)] if isinstance(value, list) else value[part]
    except (ValueError, KeyError, IndexError, TypeError):
        raise ClueError(f"{source['file']}: has no {source['path']!r}") from None
    if isinstance(value, dict):
        value = " ".join(item for item in value.values() if isinstance(item, str))
    return value if isinstance(value, str) else json.dumps(value)


def audit(clues, logs=(), recordings=()):
    """For each clue: whether it is in its source, if it names one, and its first frame in each screen log and recording.
    Returns a list of (clue id, in source: True, False or None, [first frame or None for each log, then each recording])."""
    rows = []
    for name, clue in clues.clues.items():
        in_source = None
        if clue.source:
            in_source = bool(clue.kind == "text" and clue.regex().search(" ".join(_source_text(clues, clue.source).split())))
        firsts = []
        for screens in logs:
            firsts.append(first_frames(clues, screens, None, [name])[name] if clue.kind == "text" else None)
        for recording in recordings:
            firsts.append(first_frames(clues, None, recording, [name])[name] if clue.kind == "picture" else None)
        rows.append((name, in_source, firsts))
    return rows


def screens_from_recording(folder, font, x=None, y=None, columns=40, rows=25, paper=None, least=3):
    """Read the text of every frame of a recording with a font of c64re.screentext, and yield the entries of a screen log:
    one for each frame whose text differs from that of the frame before. With `x` and `y`, the cells are read from there,
    else lines are looked for anywhere, which is slow. Frames that are the same picture as the one before are not read
    again."""
    from c64re.png import Image
    from c64re.recording import Recording
    from c64re.screentext import find_lines, read_picture
    recording = Recording(folder)
    yield {"format": SCREENS, "frames_sha256": recording.record["frames"]["sha256"], "frames": recording.count}
    previous, last = None, None
    for (frame, pixels), digest in zip(recording.frames(), recording.hashes()):
        if digest == previous:
            continue
        previous = digest
        image = Image(recording.width, recording.height)
        image.rows = [pixels[row * recording.width:(row + 1) * recording.width] for row in range(recording.height)]
        if x is not None:
            lines = read_picture(image, font, x, y, columns, rows, paper).lines
        else:
            lines = [text.lines[0] for text in find_lines(image, font, paper, least)]
        if lines != last:
            last = lines
            yield {"frame": frame, "text": lines}


# ---------------------------------------------------------------------------------------------------- command line

def command_check(arguments):
    clues = Clues.load(arguments.clues)
    screens = read_screens(arguments.screens) if arguments.screens else None
    report = check(clues, read_steps(arguments.steps), screens, arguments.recording, arguments.least)
    print(report)
    if arguments.json:
        save_new(arguments.json, json.dumps(report.to_json(), indent=1).encode() + b"\n", arguments.overwrite)
    if not report.passed:
        raise ClueError("a step came before its clue" if report.failed else "a step is neither in a need nor free")


def command_audit(arguments):
    clues = Clues.load(arguments.clues)
    logs = [read_screens(path) for path in arguments.screens]
    names = arguments.screens + arguments.recording
    rows = audit(clues, logs, arguments.recording)
    bad = []
    for name, in_source, firsts in rows:
        clue = clues.clues[name]
        text = f"{name}: {clue}"
        if in_source is not None:
            text += "; in its source: " + ("yes" if in_source else "NO")
            if not in_source:
                bad.append(name)
        print(text)
        for where, frame in zip(names, firsts):
            print(f"    {where}: " + (f"first at frame {frame}" if frame is not None else "never"))
        if names and all(frame is None for frame in firsts):
            print("    on no screen given")
    if bad:
        raise ClueError(f"not in their sources: {', '.join(bad)}")


def command_screens(arguments):
    from c64re.screentext import _font
    font = _font(arguments)
    if (arguments.x is None) != (arguments.y is None):
        raise ClueError("give both --x and --y, or neither")
    lines = (json.dumps(entry, ensure_ascii=False) + "\n" for entry in screens_from_recording(
        arguments.recording, font, arguments.x, arguments.y, arguments.columns, arguments.rows, arguments.paper,
        arguments.least))
    save_new(arguments.out, "".join(lines).encode("utf-8"), arguments.overwrite)
    print(f"{arguments.out}: {count_of(len(read_screens(arguments.out)), 'screen')}")


def _colour(text):
    if not text.isdecimal() or not 0 <= int(text) <= 15:
        raise argparse.ArgumentTypeError(f"not a colour number from 0 to 15: {text}")
    return int(text)


def make_parser():
    parser = argparse.ArgumentParser(prog="python3 -m c64re.clues",
                                     description="Show that each clue that a bot used was on the screen before the step "
                                                 "that used it.")
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def command(name, function, text):
        sub = commands.add_parser(name, help=text, description=text)
        sub.set_defaults(function=function)
        return sub
    sub = command("check", command_check, "for every step that needs clues, where each was first on the screen; exit "
                                          "status 1 if one was not there before the step")
    sub.add_argument("clues", metavar="CLUES", help="the clues file")
    sub.add_argument("steps", metavar="STEPS", help="the log of the steps")
    sub.add_argument("--screens", metavar="LOG", help="the screen log, for text clues")
    sub.add_argument("--recording", metavar="FOLDER", help="a recording of c64re.recording, for picture clues")
    sub.add_argument("--least", type=int, default=1, metavar="FRAMES",
                     help="how many frames before its use a clue must have been seen (default: %(default)s)")
    sub.add_argument("--json", metavar="FILE", help="write the report as JSON")
    sub.add_argument("--overwrite", action="store_true", help="replace a JSON file that is there")
    sub = command("audit", command_audit, "for each clue, whether its source has it and where it is first on the screen; "
                                          "exit status 1 if a source does not have it")
    sub.add_argument("clues", metavar="CLUES")
    sub.add_argument("--screens", action="append", default=[], metavar="LOG", help="a screen log; repeat it for more")
    sub.add_argument("--recording", action="append", default=[], metavar="FOLDER", help="a recording; repeat it for more")
    sub = command("screens", command_screens, "read the text of every frame of a recording into a screen log")
    sub.add_argument("recording", metavar="FOLDER", help="a recording of c64re.recording")
    sub.add_argument("out", metavar="LOG", help="the screen log to write")
    sub.add_argument("--x", type=int, help="the left pixel of the first cell; without --x and --y, lines are looked for "
                                           "anywhere, which is slow")
    sub.add_argument("--y", type=int, help="its top line")
    sub.add_argument("--columns", type=int, default=40)
    sub.add_argument("--rows", type=int, default=25)
    sub.add_argument("--paper", type=_colour, metavar="COLOUR", help="the colour number of the background; without it, "
                                                                     "the most common colour of each cell")
    sub.add_argument("--least", type=int, default=3, help="without --x: the fewest letters of a line (default: 3)")
    sub.add_argument("--overwrite", action="store_true")
    sub.add_argument("--rom", metavar="FILE", help="the character ROM, from your own VICE: the C64's letters")
    sub.add_argument("--lower", action="store_true", help="its second half, with small letters")
    sub.add_argument("--font", metavar="FILE", help="a program's font: 8 bytes for each letter; FILE@OFFSET in hexadecimal")
    sub.add_argument("--letters", help="the letters of --font, in order")
    sub.add_argument("--skip", default="\u00a0", help="a letter in --letters that stands for a character to leave out "
                                                      "(default: the no-break space)")
    sub.add_argument("--multicolour", action="store_true", help="the font has pairs of bits")
    sub.add_argument("--font-file", metavar="FILE", help="a font that c64re.screentext learn wrote")
    return parser


def main(argv=None):
    return run_command(make_parser(), argv)


if __name__ == "__main__":
    sys.exit(main())
