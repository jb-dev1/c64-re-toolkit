r"""Record every frame of the replay of an input script, and check that a recording is whole, or that it shows exactly
what the emulator shows when the script is played again.

    from c64re.emulator import Config
    from c64re.inputs import Script
    from c64re.recording import Recording, compare, recheck, record, verify
    config, script = Config.load("emulator.ini"), Script.load("start.txt")
    record(config, script, "run1", {"side1": "game.g64"})      # a new folder
    print(verify("run1"))                       # every frame against its hash, and the video against the frames
    print(compare("run1", "run2"))              # the first frame where two recordings part
    print(recheck(config, script, "run1", {"side1": "game.g64"}))     # play it again and compare it with the recording
    recording = Recording("run1")
    for frame, pixels in recording.frames():    # colour numbers, one byte a pixel, rows from the top
        ...
    recording.picture(120)                      # frame 120 as a c64re.png Image

Run "python3 -m c64re.recording --help" for the command line.

A recording is a folder:

    record.json     what was played, on which emulator, with which settings and disks, and the hashes of everything here
    frames.bin      every picture as the colour numbers 0 to 15, one byte a pixel, each frame compressed on its own
    frames.sha256   a line for each frame: its number and the sha256 of its colour numbers
    video.mkv       the same pictures as a lossless video (FFV1), if ffmpeg was there

Picture n is the screen after n frames from the start of the script, before what the script says for frame n happens: what
was on the screen when an input for frame n was made. Frame 0 has no picture. Each picture is taken after the emulator ran
exactly one frame, so its number is counted, not guessed. VICE writes it as a BMP file whose 16 colours are in the order of
the colour numbers, so the numbers are stored as they are, without matching colours. ffmpeg is used only for the video, if it
is found; everything else, verifying included, works without it.
"""
import argparse
import collections
import dataclasses
import datetime
import hashlib
import json
import os
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
import typing
import zlib

from c64re.emulator import EmulatorError
from c64re.g64 import count_of, run_command, save_new
from c64re.inputs import Replay, Script, add_files
from c64re.memory import ranges
from c64re.png import Image, write_png

__all__ = ["Comparison", "Difference", "Frame", "Recording", "RecordingError", "Verification", "compare", "differences",
           "make_video", "read_bmp", "recheck", "record", "verify"]

FORMAT = "c64re-recording 1"
MAGIC = b"c64re-frames 1\n"
RECORD, FRAMES, HASHES, VIDEO = "record.json", "frames.bin", "frames.sha256", "video.mkv"
# Frames a second: VICE's clock of the C64 divided by the cycles of a frame, 1022730 / (263 x 65) in NTSC and
# 985248 / (312 x 63) in PAL.
RATES = {"ntsc": "204546/3419", "pal": "13684/273"}
AHEAD = 8                       # frames that must agree again before a frame is called missing or one more
FURTHER = 1000                  # how far to look when a frame could be missing in one or one more in the other
SLOW = 100                      # pictures of a video that are turned back into colour numbers pixel by pixel
LISTED = 1000                   # how many differences a comparison keeps; it counts them all
UNREADABLE = "the file cannot be read from here on"
NUMBERING = ("picture n is the screen after n frames from the start of the script, before what the script says for frame n "
             "happens; the hash is the sha256 of its colour numbers, one byte a pixel, rows from the top")


class RecordingError(EmulatorError):
    """A recording cannot be made or read; the message says why."""


# ---------------------------------------------------------------------------------------------------- pictures

class Frame(typing.NamedTuple):
    """One picture: `pixels` holds a colour number for each pixel, rows from the top; `palette` the 16 (red, green, blue)."""
    width: int
    height: int
    pixels: bytes
    palette: tuple


_HIGH = bytes(value >> 4 for value in range(256))
_LOW = bytes(value & 15 for value in range(256))


def read_bmp(data, name="the picture"):
    """A BMP file with 4 or 8 bits a pixel, as VICE writes it, as a Frame. The pixels are the numbers of the colours in the
    file; with VICE, the colour numbers of the C64. Every pixel must be one of the first 16 colours."""
    if len(data) < 54 or data[:2] != b"BM":
        raise RecordingError(f"{name}: not a BMP file")
    start = struct.unpack_from("<I", data, 10)[0]
    size, width, height, planes, bits, packing = struct.unpack_from("<IiiHHI", data, 14)
    used = struct.unpack_from("<I", data, 46)[0]
    if size < 40 or planes != 1 or bits not in (4, 8) or packing != 0 or width < 1 or height == 0:
        raise RecordingError(f"{name}: not a BMP file of 4 or 8 bits a pixel without compression")
    count = used or 1 << bits
    table = data[14 + size:14 + size + 4 * count]
    if count < 16 or len(table) < 64:
        raise RecordingError(f"{name}: has fewer than 16 colours")
    palette = tuple((table[at + 2], table[at + 1], table[at]) for at in range(0, 64, 4))
    rows, stride = abs(height), (width * bits + 31) // 32 * 4
    if start + rows * stride > len(data):
        raise RecordingError(f"{name}: the file ends too early")
    pixels = bytearray()
    for row in range(rows):
        at = start + (rows - 1 - row if height > 0 else row) * stride
        line = data[at:at + (width * bits + 7) // 8]
        if bits == 4:
            both = bytearray(2 * len(line))
            both[0::2], both[1::2] = line.translate(_HIGH), line.translate(_LOW)
            line = both[:width]
        pixels += line
    if bits == 8 and max(pixels) > 15:
        raise RecordingError(f"{name}: has a pixel of colour {max(pixels)}; only the first 16 are colours of the C64")
    return Frame(width, abs(height), bytes(pixels), palette)


def _rgb(pixels, palette):
    """Colour numbers as (red, green, blue) bytes."""
    result = bytearray(3 * len(pixels))
    for part in range(3):
        result[part::3] = pixels.translate(bytes(palette[number % 16][part] for number in range(256)))
    return bytes(result)


def _sha256(data):
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as file:
        for block in iter(lambda: file.read(1 << 22), b""):
            digest.update(block)
    return digest.hexdigest()


# ---------------------------------------------------------------------------------------------------- the folder

class Recording:
    """A recording that is there, to read. `record` is its record.json. Reading the frames checks how the file is built, but
    not the hashes; verify() does that."""

    def __init__(self, folder):
        self.folder = os.fspath(folder)
        path = os.path.join(self.folder, RECORD)
        try:
            with open(path, encoding="utf-8") as file:
                self.record = json.load(file)
            frames = self.record["frames"]
            self.width, self.height, self.count = frames["width"], frames["height"], frames["count"]
            self.palette = tuple(tuple(colour) for colour in frames["palette"])
            if self.record["format"] != FORMAT or len(self.palette) != 16:
                raise ValueError
        except FileNotFoundError:
            raise RecordingError(f"{self.folder}: not a recording; it has no {RECORD}") from None
        except (ValueError, KeyError, TypeError):
            raise RecordingError(f"{path}: not a record that this module wrote") from None

    def path(self, name):
        return os.path.join(self.folder, name)

    def hashes(self):
        """The hash of each frame, from frames.sha256, in the order of the frames."""
        with open(self.path(HASHES), encoding="ascii") as file:
            for number, line in enumerate(file, 1):
                words = line.split()
                if len(words) != 2 or words[0] != str(number) or len(words[1]) != 64:
                    raise RecordingError(f"{self.path(HASHES)}: line {number} is not \"{number} SHA256\"")
                yield words[1]

    def frames(self):
        """(number, colour numbers) for each frame in frames.bin. A frame that cannot be read is an error."""
        for number, pixels, problem in self._read():
            if problem:
                raise RecordingError(f"{self.path(FRAMES)}: " + (f"frame {number}: " if number else "") + problem)
            yield number, pixels

    def _read(self):
        """(number, colour numbers or None, problem or None) for each frame. A frame whose data is damaged gives a problem,
        and reading goes on; if the file cannot be followed further, the last item says so, with the frame number after,
        or with 0 if the file does not even begin right."""
        size = self.width * self.height
        with open(self.path(FRAMES), "rb") as file:
            head = file.read(len(MAGIC) + 4)
            if len(head) < len(MAGIC) + 4 or head[:len(MAGIC)] != MAGIC or \
                    struct.unpack("<HH", head[len(MAGIC):]) != (self.width, self.height):
                yield 0, None, ("it is empty" if not head else
                                f"it does not begin as one of {self.width} x {self.height} pixels")
                return
            expected = 1
            while True:
                head = file.read(8)
                if not head:
                    return
                number, length = struct.unpack("<II", head) if len(head) == 8 else (None, None)
                data = file.read(length) if number == expected and length <= 2 * size + 1024 else b""
                if number != expected or len(data) != length:
                    yield expected, None, UNREADABLE
                    return
                try:
                    pixels = zlib.decompress(data)
                    problem = None if len(pixels) == size and max(pixels) <= 15 else "not a picture of the right size"
                except zlib.error:
                    pixels, problem = None, "the data are damaged"
                yield number, None if problem else pixels, problem
                expected += 1

    def picture(self, frame):
        """One frame as an Image of colour numbers."""
        for number, pixels in self.frames():
            if number == frame:
                image = Image(self.width, self.height)
                image.rows = [list(pixels[y * self.width:(y + 1) * self.width]) for y in range(self.height)]
                return image
        raise RecordingError(f"{self.folder}: has no frame {frame}; its frames are 1 to {self.count}")


class _Writer:
    """Writes frames.bin and frames.sha256, a frame at a time. Ctrl-C can come between the two, or inside one: what was
    written of a frame that is not whole in both is cut off when they are closed."""

    def __init__(self, folder):
        self.folder, self.size, self.palette = folder, None, None
        self._frames = open(os.path.join(folder, FRAMES), "xb")
        self._hashes = open(os.path.join(folder, HASHES), "xb")
        # The frames that are whole, and for each file how long it is with them and its sha256; always set in one step
        self._whole = 0, (0, hashlib.sha256()), (0, hashlib.sha256())

    @property
    def count(self):
        return self._whole[0]

    def add(self, frame, picture):
        if frame != self.count + 1:
            raise RecordingError(f"frame {frame} came after frame {self.count}")
        head = b""
        if self.size is None:
            self.size, self.palette = (picture.width, picture.height), picture.palette
            head = MAGIC + struct.pack("<HH", picture.width, picture.height)
        if (picture.width, picture.height) != self.size:
            raise RecordingError(f"frame {frame} has {picture.width} x {picture.height} pixels, the first had "
                                 f"{self.size[0]} x {self.size[1]}")
        if picture.palette != self.palette:
            raise RecordingError(f"the colours of the emulator changed at frame {frame}")
        data = zlib.compress(picture.pixels, 6)
        ends = []
        for file, (length, digest), new in (
                (self._frames, self._whole[1], head + struct.pack("<II", frame, len(data)) + data),
                (self._hashes, self._whole[2], f"{frame} {_sha256(picture.pixels)}\n".encode("ascii"))):
            file.write(new)
            digest = digest.copy()
            digest.update(new)
            ends.append((length + len(new), digest))
        self._whole = frame, *ends

    def close(self):
        count, *ends = self._whole
        for file, (length, _) in zip((self._frames, self._hashes), ends):
            try:
                file.truncate(length)
            finally:
                file.close()
        width, height = self.size or (0, 0)
        return {"file": FRAMES, "sha256": ends[0][1].hexdigest(), "count": count, "first": 1, "width": width,
                "height": height, "palette": [list(colour) for colour in self.palette or ()],
                "hashes": HASHES, "hashes_sha256": ends[1][1].hexdigest(), "numbering": NUMBERING}


def _write_record(folder, record, overwrite=False):
    save_new(os.path.join(folder, RECORD), json.dumps(record, indent=1).encode() + b"\n", overwrite)


# ---------------------------------------------------------------------------------------------------- recording

def _pictures(config, script, disks, snapshot, other_files, facts):
    """Play the script and yield (frame, Frame) for the frames 1 to its end. `facts` gets what is known about the emulator."""
    if script.last is None or script.last < 1:
        raise RecordingError("the script must end at frame 1 or later")
    with Replay(config, script, disks, snapshot, other_files) as replay:
        facts.update(_emulator_facts(replay.emulator))
        for frame in range(1, script.last + 1):
            replay.play_to(frame)
            yield frame, read_bmp(replay.emulator.picture(kind="bmp"), f"the picture after frame {frame}")


def _emulator_facts(emulator):
    config, answer = emulator.config, emulator.call("vice_ping")
    words, settings = config.words([])[1:], []
    while words:
        word = words.pop(0)
        if word == "-directory":            # a folder of this computer; the program's hash says which VICE it was
            words.pop(0)
        else:
            settings.append(word)
    return {"program": os.path.basename(config.program), "program_sha256": _sha256_file(config.program),
            "version": answer.get("version"), "machine": answer.get("machine"), "model": config.model,
            "speed_up_sha256": _sha256_file(config.speed_up) if config.speed_up else None, "settings": shlex.join(settings)}


def _script_facts(script):
    return {"text_sha256": _sha256(script.text().encode("ascii")), "model": script.model,
            "start": "snapshot" if script.snapshot else "power-on", "snapshot_sha256": script.snapshot,
            "disks_sha256": dict(script.disks), "end": script.last}


def record(config, script, folder, disks=None, snapshot=None, other_files=False, video=True, rate=None):
    """Play a script from its start and record every frame into a new folder, as the module's text describes. `disks`,
    `snapshot` and `other_files` are those of c64re.inputs.Replay. With `video`, a video is made too, if ffmpeg is found;
    `rate` is that of make_video(). Returns the Recording. If the replay ends early, the frames until then are kept, the
    record says why, and that is a RecordingError."""
    folder = os.fspath(folder)
    if os.path.exists(folder) and (not os.path.isdir(folder) or os.listdir(folder)):
        raise RecordingError(f"{folder}: already exists; a recording needs a new folder")
    if script.last is None or script.last < 1:
        raise RecordingError("the script must end at frame 1 or later")
    rate = _rate(rate or script.model)
    made = not os.path.exists(folder)
    os.makedirs(folder, exist_ok=True)
    facts, error, interrupted = {}, None, None
    writer = _Writer(folder)
    try:
        for frame, picture in _pictures(config, script, disks, snapshot, other_files, facts):
            writer.add(frame, picture)
    except (EmulatorError, OSError) as caught:
        error = caught
    except KeyboardInterrupt as caught:     # Ctrl-C: what was recorded is kept as a recording that says so
        error = interrupted = caught
    finally:
        try:
            frames = writer.close()
        finally:
            if not writer.count:            # nothing was recorded: leave nothing behind
                for name in (FRAMES, HASHES):
                    os.unlink(os.path.join(folder, name))
                if made:
                    os.rmdir(folder)
    if error and not writer.count:
        raise error
    if error:
        error = f"{'it was interrupted' if interrupted else error}; the frames before are kept"
    _write_record(folder, {"format": FORMAT, "made": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
                           "script": _script_facts(script), "emulator": facts, "frames": frames,
                           "video": {"file": None, "why": "not asked for" if not video or error else "not made yet"},
                           "error": error})
    if interrupted:
        raise interrupted
    if error:
        raise RecordingError(f"{folder}: {error}")
    if video:
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            _set_video(folder, {"file": None, "why": "ffmpeg was not found"})
            return Recording(folder)
        try:
            make_video(folder, rate, ffmpeg)
        except RecordingError as failed:
            _set_video(folder, {"file": None, "why": f"{failed}; the frames are complete without it"})
            raise
    return Recording(folder)


def _rate(text):
    text = RATES.get(text, text)
    try:
        top, _, bottom = text.partition("/")
        if int(top) > 0 and int(bottom or "1") > 0:
            return text
    except ValueError:
        pass
    raise RecordingError(f"rate: {text!r} is not ntsc, pal, a number of frames a second or a fraction such as 50/1")


def _set_video(folder, entry):
    recording = Recording(folder)
    recording.record["video"] = entry
    _write_record(folder, recording.record, overwrite=True)


def make_video(folder, rate=None, ffmpeg=None, overwrite=False):
    """Make the lossless video of a recording: FFV1, every frame once, no scaling, the colours of the emulator. `rate` is
    "ntsc", "pal" (the frame rates of VICE), a number or a fraction; without it, that of the script's model. The record says
    how it was made and gives its hash."""
    recording = Recording(folder)
    ffmpeg = ffmpeg or shutil.which("ffmpeg")
    if not ffmpeg:
        raise RecordingError("ffmpeg was not found, so no video can be made; the frames are complete without it")
    rate = _rate(rate or recording.record["script"]["model"])
    target = recording.path(VIDEO)
    if os.path.lexists(target) and not overwrite:
        raise RecordingError(f"{target}: already exists")
    part = target + ".part.mkv"
    command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-video_size",
               f"{recording.width}x{recording.height}", "-framerate", rate, "-i", "pipe:0", "-c:v", "ffv1", "-level", "3",
               "-g", "1", "-slicecrc", "1", "-pix_fmt", "bgr0", "-fps_mode", "passthrough", "-fflags", "+bitexact",
               "-flags:v", "+bitexact", "-f", "matroska", part]
    with tempfile.TemporaryFile() as said:
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=said)
        try:
            for _, pixels in recording.frames():
                process.stdin.write(_rgb(pixels, recording.palette))
        except BrokenPipeError:                 # ffmpeg ended early; its message says why
            pass
        finally:
            try:
                process.stdin.close()
            except BrokenPipeError:
                pass
            status = process.wait()
        said.seek(0)
        message = said.read().decode("utf-8", "replace").strip()
    if status:
        if os.path.exists(part):
            os.unlink(part)
        if "fps_mode" in message:
            message += " (the video needs ffmpeg 5.1 or later)"
        raise RecordingError(f"ffmpeg did not make the video: {message or f'exit status {status}'}")
    os.replace(part, target)
    entry = {"file": VIDEO, "sha256": _sha256_file(target), "bytes": os.path.getsize(target), "frames": recording.count,
             "rate": rate, "codec": "FFV1 level 3, every frame a key frame, with checksums, pixels bgr0", "ffmpeg":
             _ffmpeg_version(ffmpeg), "command": ["ffmpeg", *command[1:-1], VIDEO]}
    _set_video(folder, entry)
    return entry


def _ffmpeg_version(ffmpeg):
    answer = subprocess.run([ffmpeg, "-hide_banner", "-version"], capture_output=True, text=True, check=False)
    return answer.stdout.split(" Copyright")[0].strip()


# ---------------------------------------------------------------------------------------------------- comparing

class Difference(typing.NamedTuple):
    """Where a second sequence of pictures differs from a first one. `kind` is "changed": the second shows something else at
    `frame`; "missing": the second has no picture for `frame`, and the pictures after it come one earlier; or "extra": the
    second has one more picture after `frame`, a copy of it if `copy`."""
    kind: str
    frame: int
    copy: bool = False

    def text(self, other="the second"):
        if self.kind == "changed":
            return f"frame {self.frame} differs in {other}"
        if self.kind == "missing":
            return f"frame {self.frame} is missing in {other}"
        return f"{other} has one more picture after frame {self.frame}" + (", a copy of it" if self.copy else "")


class _Ahead:
    """An iterator that can look ahead."""

    def __init__(self, items):
        self._items, self._seen = iter(items), collections.deque()

    def ahead(self, start, count=AHEAD):
        while len(self._seen) < start + count:
            item = next(self._items, None)
            if item is None:
                break
            self._seen.append(item)
        return tuple(self._seen)[start:start + count]

    def peek(self):
        found = self.ahead(0, 1)
        return found[0] if found else None

    def next(self):
        self.peek()
        return self._seen.popleft()


def _agreement(one, other):
    """How well two look-aheads agree from their starts: (whether both end together, how many agree, up to FURTHER)."""
    first, second = one.ahead(1, FURTHER), other.ahead(0, FURTHER)
    same = next((at for at, (a, b) in enumerate(zip(first, second)) if a != b), min(len(first), len(second)))
    return first == second and len(first) < FURTHER, same


def differences(one, other):
    """Compare two sequences of hashes of pictures, frame 1 first, and yield a Difference wherever the second differs. A
    picture counts as missing or as one more only when the next AHEAD pictures agree again that way; inside pictures that are
    all the same, such a difference shows only at their end. Where both would fit, as in pictures that alternate, the one
    after which the two agree longer is taken, up to FURTHER frames on, and if both agree as long, a copy of the frame
    before counts as one more."""
    one, other = _Ahead(one), _Ahead(other)
    frame, last = 0, None
    while True:
        first, second = one.peek(), other.peek()
        if first is None and second is None:
            return
        missing = second is None or (first is not None and one.ahead(1) == other.ahead(0))
        extra = first is None or other.ahead(1) == one.ahead(0)
        if first != second and missing and extra:
            missing = _agreement(one, other) > _agreement(other, one) or \
                (_agreement(one, other) == _agreement(other, one) and second != last)
        if first == second:
            frame, last = frame + 1, one.next()
            other.next()
        elif missing:
            yield Difference("missing", frame + 1)
            frame, last = frame + 1, one.next()
        elif extra:
            yield Difference("extra", frame, second == last)
            other.next()
        else:
            yield Difference("changed", frame + 1)
            frame, last = frame + 1, one.next()
            other.next()


@dataclasses.dataclass
class Comparison:
    """The result of comparing two sequences of pictures: `frames` counts each, `differences` lists the first LISTED of the
    Difference, and `count` counts them all."""
    names: tuple
    frames: tuple = (0, 0)
    differences: list = dataclasses.field(default_factory=list)
    count: int = 0
    notes: list = dataclasses.field(default_factory=list)

    @property
    def passed(self):
        return self.count == 0 and self.frames[0] == self.frames[1]

    @property
    def first(self):
        return self.differences[0] if self.differences else None

    def _take(self, found):
        for difference in found:
            if self.count < LISTED:
                self.differences.append(difference)
            self.count += 1

    def __str__(self):
        one, other = self.names
        lines = [f"{one}: {count_of(self.frames[0], 'frame')}; {other}: {count_of(self.frames[1], 'frame')}"]
        if self.first:
            lines.append(f"they part at frame {self.first.frame}: {self.first.text(other)}")
            changed = [difference.frame for difference in self.differences if difference.kind == "changed"]
            if changed:
                shown = ", ".join(str(a) if a == b else f"{a}-{b}" for a, b in ranges(changed)[:20])
                lines.append(f"frames that differ: {shown}" + (" and more" if len(ranges(changed)) > 20 else ""))
            for difference in [difference for difference in self.differences if difference.kind != "changed"][:20]:
                lines.append(difference.text(other))
            lines.append(f"{count_of(self.count, 'difference')} in all" +
                         (f"; the first {LISTED} are listed" if self.count > LISTED else ""))
        lines += self.notes
        return "\n".join([*lines, "the same" if self.passed else "DIFFERENT"])


def compare(folder, other):
    """Compare two recordings frame by frame, by the hashes of their frames."""
    one, two = Recording(folder), Recording(other)
    result = Comparison((folder, other), (one.count, two.count))
    if (one.width, one.height) != (two.width, two.height):
        result.notes.append("the pictures have different sizes")
    if one.palette != two.palette:
        result.notes.append("the emulators had different colours; the colour numbers are compared")
    for name, part in (("script", "text_sha256"), ("emulator", "program_sha256")):
        if one.record[name].get(part) != two.record[name].get(part):
            result.notes.append(f"the {name}s are not the same")
    result._take(differences(one.hashes(), two.hashes()))
    return result


def recheck(config, script, folder, disks=None, snapshot=None, other_files=False):
    """Play the script of a recording again and compare every frame with the recording's hashes, without saving anything.
    The script must be the recording's; the disks and the snapshot are checked as by c64re.inputs."""
    recording = Recording(folder)
    if _script_facts(script)["text_sha256"] != recording.record["script"]["text_sha256"]:
        raise RecordingError(f"{folder}: this is not the script of the recording")
    if recording.record.get("error"):
        raise RecordingError(f"{folder}: the recording ended early: {recording.record['error']}")
    result, facts = Comparison((folder, "the new replay")), {}
    played = (_sha256(picture.pixels) for _, picture in _pictures(config, script, disks, snapshot, other_files, facts))
    counted = [0]

    def counting(items):
        for item in items:
            counted[0] += 1
            yield item
    result._take(differences(recording.hashes(), counting(played)))
    result.frames = (recording.count, counted[0])
    for name in ("program_sha256", "version", "settings", "speed_up_sha256"):
        if facts.get(name) != recording.record["emulator"].get(name):
            result.notes.append(f"the emulator's {name.replace('_sha256', '')} is not that of the recording")
    return result


# ---------------------------------------------------------------------------------------------------- verifying

@dataclasses.dataclass
class Verification:
    """The result of verify(). `damaged` lists the frames in frames.bin that do not match their hash or cannot be read,
    `problems` everything else that is wrong with the files, and `video` is the Comparison of the video with the frames, or
    None, with `video_note` saying why."""
    folder: str
    frames: int = 0
    damaged: list = dataclasses.field(default_factory=list)
    problems: list = dataclasses.field(default_factory=list)
    video: Comparison = None
    video_note: str = ""

    @property
    def passed(self):
        return not self.damaged and not self.problems and (self.video is None or self.video.passed)

    def __str__(self):
        lines = [f"{self.folder}: {count_of(self.frames, 'frame')}"]
        if self.damaged:
            shown = ", ".join(str(a) if a == b else f"{a}-{b}" for a, b in ranges(self.damaged)[:20])
            lines.append(f"frames in {FRAMES} that do not match their hash: {shown}")
        lines += self.problems
        lines += [str(self.video)] if self.video else [self.video_note] if self.video_note else []
        return "\n".join([*lines, "verified" if self.passed else "FAILED"])


def verify(folder, ffmpeg=None):
    """Check a recording: the hashes of the files that the record gives, every frame against its hash, and the video, decoded
    again, picture by picture against the frames. The video needs ffmpeg; without it, the rest is checked and the result
    says so.

    The list of hashes, frames.sha256, is what frames.bin and the video are compared with, if it is the file that the record
    names; if it is not and frames.bin is, frames.bin is, so that the file that was changed is the one that is blamed. A
    frame that is missing or doubled in one of them is named as such."""
    recording = Recording(folder)
    result = Verification(folder)
    entry = recording.record["frames"]
    good = {}
    for name, digest in ((FRAMES, entry["sha256"]), (HASHES, entry["hashes_sha256"])):
        if not os.path.isfile(recording.path(name)):
            result.problems.append(f"{name} is missing")
            return result
        good[name] = _sha256_file(recording.path(name)) == digest
        if not good[name]:
            result.problems.append(f"{name} is not the file that the record names: its sha256 differs")
    if recording.record.get("error"):
        result.problems.append(f"the recording ended early: {recording.record['error']}")
    try:
        listed = list(_counted(recording.hashes(), recording.count))
    except RecordingError as error:
        result.problems.append(str(error))
        listed = None
    video = _video_to_check(recording, result, ffmpeg or shutil.which("ffmpeg"))
    stored, colours = [], {}
    for number, pixels, problem in recording._read():
        if problem == UNREADABLE or number == 0:
            result.problems.append(f"{FRAMES}: " + (f"frame {number}: " if number else "") + problem)
            break
        result.frames = number
        if problem:
            stored.append(f"damaged {number}")
            continue
        stored.append(_sha256(pixels))
        if video:
            colours[_sha256(_rgb(pixels, recording.palette))] = stored[-1]
    if result.frames != recording.count:
        result.problems.append(f"{FRAMES} has {count_of(result.frames, 'frame')}, the record says {recording.count}")
    if listed is not None and (good[HASHES] or not good[FRAMES]):
        reference, name = listed, HASHES
        found = list(differences(listed, stored))
        result.damaged = [difference.frame for difference in found if difference.kind == "changed"]
        result.problems += _named(found, FRAMES)
    else:
        reference, name = stored, FRAMES
        if listed is not None:
            result.problems += _named(differences(stored, listed), HASHES, changed=True)
    if video:
        _verify_video(recording, result, video, reference, name, colours)
    return result


def _named(found, name, changed=False):
    """Lines for the frames missing in a file, as ranges, and for its pictures that are one more; with `changed`, also its
    lines that differ."""
    found = list(found)
    lines = []
    for kind, one, more in (("changed", "differs in", "differ in"), ("missing", "is missing in", "are missing in")):
        if kind != "changed" or changed:
            for first, last in ranges([difference.frame for difference in found if difference.kind == kind]):
                lines.append(f"frame {first} {one} {name}" if first == last else f"frames {first}-{last} {more} {name}")
    return lines + [difference.text(name) for difference in found if difference.kind == "extra"]


def _counted(hashes, count):
    number = 0
    for number, digest in enumerate(hashes, 1):
        yield digest
    if number != count:
        raise RecordingError(f"{HASHES} has {count_of(number, 'line')}, the record says {count} frames")


def _video_to_check(recording, result, ffmpeg):
    """The path of the video, if it is there to be decoded; else None, and the result says why."""
    entry = recording.record.get("video") or {}
    path = recording.path(VIDEO)
    if not entry.get("file"):
        result.video_note = f"there is no video: {entry.get('why', 'not made')}"
        if os.path.exists(path):
            result.problems.append(f"there is a {VIDEO}, but the record does not name it")
        return None
    if not os.path.isfile(path):
        result.problems.append(f"{VIDEO} is missing")
        return None
    if _sha256_file(path) != entry["sha256"]:
        result.problems.append(f"{VIDEO} is not the file that the record names: its sha256 differs")
    if not ffmpeg:
        result.video_note = "the video was not checked: ffmpeg was not found; the frames were checked without it"
        return None
    return ffmpeg


def _numbers(data, palette):
    """The hash of the colour numbers of a decoded picture, or of the picture itself if a pixel is in no colour of the
    palette."""
    lookup = {bytes(colour): number for number, colour in enumerate(palette)}
    pixels = bytearray(len(data) // 3)
    for at in range(0, len(data), 3):
        number = lookup.get(data[at:at + 3])
        if number is None:
            return "not in the colours " + _sha256(data)
        pixels[at // 3] = number
    return _sha256(bytes(pixels))


def _verify_video(recording, result, ffmpeg, reference, name, colours):
    """Decode the video and compare its pictures, as colour numbers, with the hashes of `reference`, the file `name`."""
    size = recording.width * recording.height * 3
    with tempfile.TemporaryFile() as said:
        process = subprocess.Popen([ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-i", recording.path(VIDEO),
                                    "-f", "rawvideo", "-pix_fmt", "rgb24", "-fps_mode", "passthrough", "pipe:1"],
                                   stdout=subprocess.PIPE, stderr=said)
        counted, short, slow = [0], [False], [0]

        def decoded():
            while True:
                data = process.stdout.read(size)
                if len(data) < size:
                    short[0] = bool(data)
                    return
                counted[0] += 1
                digest = _sha256(data)
                if digest not in colours and slow[0] < SLOW:
                    slow[0] += 1
                    colours[digest] = _numbers(data, recording.palette)
                yield colours.get(digest, "unknown " + digest)
        comparison = Comparison((name, "the video"))
        try:
            comparison._take(differences(reference, decoded()))
            process.stdout.read()
        finally:
            process.stdout.close()
            status = process.wait()
        said.seek(0)
        message = said.read().decode("utf-8", "replace").strip()
    comparison.frames = (len(reference), counted[0])
    if short[0]:
        comparison.notes.append("the video ends in the middle of a picture")
    if status or message:
        comparison.notes.append(f"ffmpeg said: {message.splitlines()[0] if message else f'exit status {status}'}"
                                + (f" and {count_of(len(message.splitlines()) - 1, 'more line')}"
                                   if len(message.splitlines()) > 1 else ""))
    if status:
        comparison.count += 1
    result.video = comparison


# ---------------------------------------------------------------------------------------------------- command line

def _files(arguments):
    disks = {}
    for text in arguments.disk:
        name, equals, path = text.partition("=")
        if not equals or name in disks:
            raise RecordingError(f"--disk {text}: " + ("there are two files for this disk" if equals else "not NAME=FILE"))
        disks[name] = path
    return disks, arguments.snapshot, arguments.other_files


def _config(arguments):
    from c64re.emulator import Config
    return Config.load(arguments.config)


def command_record(arguments):
    script = Script.load(arguments.script)
    recording = record(_config(arguments), script, arguments.folder, *_files(arguments), video=not arguments.no_video,
                       rate=arguments.rate)
    video = recording.record["video"]
    print(f"{arguments.folder}: {count_of(recording.count, 'frame')} of {recording.width} x {recording.height} pixels")
    print(f"video: {video['file']}" if video.get("file") else f"no video: {video['why']}")


def command_verify(arguments):
    result = verify(arguments.folder)
    print(result)
    if not result.passed:
        raise RecordingError("the recording is not as its record says")


def command_compare(arguments):
    result = compare(arguments.folder, arguments.other)
    print(result)
    if not result.passed:
        raise RecordingError("the recordings differ")


def command_recheck(arguments):
    result = recheck(_config(arguments), Script.load(arguments.script), arguments.folder, *_files(arguments))
    print(result)
    if not result.passed:
        raise RecordingError("the new replay differs from the recording")


def command_video(arguments):
    entry = make_video(arguments.folder, arguments.rate, overwrite=arguments.overwrite)
    print(f"{os.path.join(arguments.folder, VIDEO)}: {count_of(entry['frames'], 'frame')} at {entry['rate']} frames a "
          f"second, sha256 {entry['sha256']}")


def command_picture(arguments):
    recording = Recording(arguments.folder)
    image = recording.picture(arguments.frame)
    if arguments.area:
        image = image.crop(*arguments.area)
    write_png(arguments.png, image, recording.palette, arguments.overwrite)
    print(f"{arguments.png}: frame {arguments.frame}, {image.width} x {image.height} pixels")


def _area(text):
    try:
        numbers = [int(word) for word in text.split(",")]
        if len(numbers) == 4 and min(numbers) >= 0 and min(numbers[2:]) >= 1:
            return numbers
    except ValueError:
        pass
    raise argparse.ArgumentTypeError(f"not X,Y,WIDTH,HEIGHT: {text}")


def _frame(text):
    if not text.isdecimal() or int(text) < 1:
        raise argparse.ArgumentTypeError(f"not a frame from 1: {text}")
    return int(text)


def make_parser():
    parser = argparse.ArgumentParser(prog="python3 -m c64re.recording",
                                     description="Record every frame of a replay, and check what the recording shows.")
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def command(name, function, text):
        sub = commands.add_parser(name, help=text, description=text)
        sub.set_defaults(function=function)
        return sub
    rate = "frames a second of the video: ntsc, pal, a number or a fraction (default: the script's model)"
    sub = command("record", command_record, "play a script and record every frame into a new folder")
    add_files(sub)
    sub.add_argument("folder", metavar="FOLDER", help="the new folder of the recording")
    sub.add_argument("--no-video", action="store_true", help="make no video, even if ffmpeg is there")
    sub.add_argument("--rate", help=rate)
    sub = command("verify", command_verify, "check every frame against its hash, and the video against the frames; exit "
                                            "status 1 if anything differs")
    sub.add_argument("folder", metavar="FOLDER")
    sub = command("compare", command_compare, "compare two recordings frame by frame; exit status 1 if they differ")
    sub.add_argument("folder", metavar="FOLDER")
    sub.add_argument("other", metavar="OTHER")
    sub = command("recheck", command_recheck, "play the script again and compare it with the recording; exit status 1 if "
                                              "it differs")
    add_files(sub)
    sub.add_argument("folder", metavar="FOLDER")
    sub = command("video", command_video, "make the video of a recording, for example when ffmpeg was not there before")
    sub.add_argument("folder", metavar="FOLDER")
    sub.add_argument("--rate", help=rate)
    sub.add_argument("--overwrite", action="store_true", help="replace a video that is there")
    sub = command("picture", command_picture, "save one frame as a PNG image")
    sub.add_argument("folder", metavar="FOLDER")
    sub.add_argument("frame", metavar="FRAME", type=_frame)
    sub.add_argument("png", metavar="PNG")
    sub.add_argument("--area", type=_area, metavar="X,Y,WIDTH,HEIGHT", help="only this part of the picture")
    sub.add_argument("--overwrite", action="store_true", help="replace a file that is there")
    return parser


def main(argv=None):
    return run_command(make_parser(), argv)


if __name__ == "__main__":
    sys.exit(main())
