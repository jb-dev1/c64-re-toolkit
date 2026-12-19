"""c64re.recording, on made-up pictures and against the stand-in for VICE, and against the real one if its path is given.

The main tests are those with the real emulator: a made-up program counts the frames on the screen, so a frame that is skipped
or taken twice shows, and the colour of the screen shows when the A key is held."""
import contextlib
import hashlib
import io
import json
import os
import shutil
import struct
import subprocess
import unittest
from unittest import mock

from c64re import recording as module
from c64re.inputs import Replay, ReplayError, Script
from c64re.recording import (Difference, Recording, RecordingError, compare, differences, make_video, read_bmp, recheck,
                             record, verify)
from tests.fakevice import bmp, config
from tests.test_emulator import WithFolder
from tests.test_vice import WithVice

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
# For the stand-in: inc $d020, jmp $c000. The border changes thousands of times a frame, so most frames differ.
BORDER_LOOP = bytes.fromhex("ee20d0 4c00c0")


def make_bmp(rows, bits=4, top_down=False, colours=16):
    """A BMP file of these rows of colour numbers."""
    height, width = len(rows), len(rows[0])
    stride = (width * bits + 31) // 32 * 4
    data = b""
    for row in (rows if top_down else rows[::-1]):
        if bits == 4:
            row = list(row) + [0] * (width % 2)
            line = bytes(row[at] << 4 | row[at + 1] for at in range(0, len(row), 2))
        else:
            line = bytes(row)
        data += line.ljust(stride, b"\0")
    table = b"".join(bytes([number, 0, 255 - number, 0]) for number in range(colours))
    start = 54 + len(table)
    return (b"BM" + struct.pack("<IHHI", start + len(data), 0, 0, start) +
            struct.pack("<IiiHHIIiiII", 40, width, -height if top_down else height, 1, bits, 0, len(data), 0, 0, colours,
                        colours) + table + data)


def packet_of(video, frame):
    """(position, size) of a frame in a video file, from ffprobe."""
    answer = subprocess.run([FFPROBE, "-v", "error", "-select_streams", "v:0", "-show_entries", "packet=pos,size", "-of",
                             "json", video], capture_output=True, text=True, check=True)
    packet = json.loads(answer.stdout)["packets"][frame - 1]
    return int(packet["pos"]), int(packet["size"])


def damage(path, position):
    with open(path, "r+b") as file:
        file.seek(position)
        value = file.read(1)[0]
        file.seek(position)
        file.write(bytes([value ^ 0xFF]))


class Pictures(unittest.TestCase):
    def test_four_bits(self):
        rows = [[(x + y) % 16 for x in range(5)] for y in range(3)]
        for top_down in (False, True):
            frame = read_bmp(make_bmp(rows, top_down=top_down))
            self.assertEqual((frame.width, frame.height), (5, 3))
            self.assertEqual(frame.pixels, bytes(sum(rows, [])))
            self.assertEqual(frame.palette[3], (255 - 3, 0, 3))

    def test_eight_bits(self):
        rows = [[15, 0, 7], [1, 2, 3]]
        self.assertEqual(read_bmp(make_bmp(rows, 8, colours=256)).pixels, bytes([15, 0, 7, 1, 2, 3]))

    def test_that_of_the_stand_in(self):
        frame = read_bmp(bmp(384, 247, 9))
        self.assertEqual((frame.width, frame.height, set(frame.pixels)), (384, 247, {9}))

    def test_mistakes(self):
        for data, message in ((b"GIF89a" + bytes(60), "not a BMP file"),
                              (make_bmp([[1, 2]])[:-1], "ends too early"),
                              (make_bmp([[1, 2]], 8, colours=256).replace(bytes([1, 2, 0, 0]), bytes([1, 99, 0, 0])),
                               "colour 99"),
                              (make_bmp([[1, 2]], colours=8), "fewer than 16 colours")):
            with self.subTest(message), self.assertRaisesRegex(RecordingError, message):
                read_bmp(data)
        data = bytearray(make_bmp([[1, 2]]))
        data[28] = 24                                   # 24 bits a pixel
        with self.assertRaisesRegex(RecordingError, "4 or 8 bits"):
            read_bmp(bytes(data))


class Sequences(unittest.TestCase):
    """Differences between made-up sequences of hashes."""
    frames = [f"h{number}" for number in range(1, 41)]

    def found(self, other, one=None):
        return list(differences(self.frames if one is None else one, other))

    def test_the_same(self):
        self.assertEqual(self.found(list(self.frames)), [])
        self.assertEqual(self.found([], []), [])

    def test_a_changed_frame(self):
        other = list(self.frames)
        other[11] = "x"
        self.assertEqual(self.found(other), [Difference("changed", 12)])

    def test_a_dropped_frame(self):
        self.assertEqual(self.found(self.frames[:11] + self.frames[12:]), [Difference("missing", 12)])

    def test_a_doubled_frame(self):
        self.assertEqual(self.found(self.frames[:12] + self.frames[11:]), [Difference("extra", 12, True)])

    def test_one_more_that_is_not_a_copy(self):
        self.assertEqual(self.found(self.frames[:12] + ["x"] + self.frames[12:]), [Difference("extra", 12, False)])

    def test_at_the_ends(self):
        self.assertEqual(self.found(self.frames[1:]), [Difference("missing", 1)])
        self.assertEqual(self.found(self.frames[:-2]), [Difference("missing", 39), Difference("missing", 40)])
        self.assertEqual(self.found(self.frames + ["h40"]), [Difference("extra", 40, True)])
        self.assertEqual(self.found(["x"] + self.frames), [Difference("extra", 0, False)])

    def test_from_one_frame_on(self):
        """Everything after a difference differs: each frame is named, and no frame is called missing."""
        found = self.found(self.frames[:20] + [f"y{number}" for number in range(20)])
        self.assertEqual(found, [Difference("changed", number) for number in range(21, 41)])

    def test_pictures_that_alternate(self):
        """In A B A B ..., a doubled frame could also be a missing one followed by one more at the end: the simpler is
        named."""
        one = ["A", "B"] * 6
        self.assertEqual(self.found(one[:1] + ["A"] + one[1:], one), [Difference("extra", 1, True)])
        self.assertEqual(self.found(one[:5] + one[6:], one), [Difference("missing", 6)])
        self.assertEqual(self.found(one[:6] + ["B"] + one[6:], one), [Difference("extra", 6, True)])

    def test_inside_pictures_that_are_all_the_same(self):
        """A frame dropped from a still stretch can only be seen at its end."""
        still = ["a"] * 10 + self.frames[:10]
        self.assertEqual(self.found(still[1:], still), [Difference("missing", 10)])


class MadeUp(WithFolder):
    """Recordings written here, without an emulator, and then damaged."""
    palette = tuple((number * 16, 255 - number * 16, number * 3) for number in range(16))

    def made(self, name="run", count=30):
        folder = self.path(name)
        os.makedirs(folder)
        writer = module._Writer(folder)
        pictures = [bytes([(number >> bit) & 1 for bit in range(16)] * 8) for number in range(1, count + 1)]
        for number, pixels in enumerate(pictures, 1):
            writer.add(number, module.Frame(16, 8, pixels, self.palette))
        module._write_record(folder, {"format": module.FORMAT, "script": {"model": "ntsc"}, "emulator": {},
                                      "frames": writer.close(), "video": {"file": None, "why": "made up"}, "error": None})
        if FFMPEG:
            make_video(folder)
        return folder, pictures

    def write_frames(self, folder, pictures):
        with open(os.path.join(folder, "frames.bin"), "wb") as file:
            file.write(module.MAGIC + struct.pack("<HH", 16, 8))
            for number, pixels in enumerate(pictures, 1):
                data = module.zlib.compress(pixels)
                file.write(struct.pack("<II", number, len(data)) + data)

    def test_an_empty_file_of_frames(self):
        folder, _ = self.made()
        open(os.path.join(folder, "frames.bin"), "wb").close()
        result = verify(folder)
        self.assertEqual((result.frames, result.damaged), (0, []))
        self.assertIn("frames.bin: it is empty", result.problems)
        self.assertIn("frames 1-30 are missing in frames.bin", result.problems)
        self.assertNotIn("has 1 frame", str(result))

    def test_a_frame_dropped_from_the_file(self):
        """The file that lost a frame is blamed, not the video, and the frame is named."""
        folder, pictures = self.made()
        self.write_frames(folder, pictures[:9] + pictures[10:])
        result = verify(folder)
        self.assertEqual(result.damaged, [])
        self.assertIn("frame 10 is missing in frames.bin", result.problems)
        self.assertFalse(result.passed)
        if FFMPEG:
            self.assertTrue(result.video.passed, str(result.video))

    def test_a_frame_doubled_in_the_file(self):
        folder, pictures = self.made()
        self.write_frames(folder, pictures[:10] + [pictures[9]] + pictures[10:])
        result = verify(folder)
        self.assertEqual(result.damaged, [])
        self.assertIn("frames.bin has one more picture after frame 10, a copy of it", result.problems)
        if FFMPEG:
            self.assertTrue(result.video.passed, str(result.video))

    @unittest.skipUnless(FFMPEG, "needs ffmpeg")
    def test_the_same_video_twice(self):
        folder, _ = self.made()
        first = Recording(folder).record["video"]["sha256"]
        self.assertEqual(make_video(folder, overwrite=True)["sha256"], first)
        self.assertIn("+bitexact", Recording(folder).record["video"]["command"])


class WithTheStandIn(WithFolder):
    def snapshot(self):
        if os.path.exists(self.path("loop.vsf")):
            return self.path("loop.vsf")
        emulator = self.start()
        emulator.run(3)
        emulator.write(0xC000, BORDER_LOOP)
        emulator.set_registers(pc=0xC000)
        emulator.save(self.path("loop.vsf"))
        emulator.stop()
        return self.path("loop.vsf")

    def script(self, last=30):
        script = Script(snapshot=self.snapshot())
        script.tap(5, "A")
        script.end(last)
        return script

    def recorded(self, name="run", video=True, last=30):
        script = self.script(last)
        return record(config(), script, self.path(name), snapshot=self.path("loop.vsf"), video=video), script

    def test_record_and_verify(self):
        recording, script = self.recorded()
        self.assertEqual((recording.count, recording.width, recording.height), (30, 384, 247))
        self.assertEqual(sorted(os.listdir(recording.folder)),
                         ["frames.bin", "frames.sha256", "record.json"] + (["video.mkv"] if FFMPEG else []))
        facts = recording.record
        self.assertEqual(facts["script"]["text_sha256"], hashlib.sha256(script.text().encode()).hexdigest())
        self.assertEqual((facts["script"]["start"], facts["script"]["end"], facts["error"]), ("snapshot", 30, None))
        self.assertEqual(facts["emulator"]["program"], "fakevice.py")
        self.assertNotIn(os.path.dirname(os.path.dirname(__file__)), json.dumps(facts))      # no folders of this computer
        frames = list(recording.frames())
        self.assertEqual([number for number, _ in frames], list(range(1, 31)))
        self.assertEqual([hashlib.sha256(pixels).hexdigest() for _, pixels in frames], list(recording.hashes()))
        self.assertGreater(len({pixels for _, pixels in frames}), 1)
        result = verify(recording.folder)
        self.assertTrue(result.passed, str(result))
        if FFMPEG:
            self.assertEqual((result.video.frames, facts["video"]["frames"]), ((30, 30), 30))
        self.assertEqual(str(result).splitlines()[-1], "verified")

    def test_the_picture_of_a_frame(self):
        recording, _ = self.recorded(video=False)
        number, pixels = list(recording.frames())[6]
        image = recording.picture(7)
        self.assertEqual(bytes(sum(image.rows, [])), pixels)
        with self.assertRaisesRegex(RecordingError, "has no frame 31"):
            recording.picture(31)

    def test_damaged_frames(self):
        recording, _ = self.recorded(video=False)
        path = recording.path("frames.bin")
        shutil.copyfile(path, self.path("good"))
        with open(path, "rb") as file:
            data = file.read()
        at = len(module.MAGIC) + 4
        for _ in range(6):                              # to frame 7
            at += 8 + struct.unpack_from("<I", data, at + 4)[0]
        damage(path, at + 20)
        result = verify(recording.folder)
        self.assertEqual(result.damaged, [7])
        self.assertIn("frames.bin is not the file that the record names", str(result))
        self.assertFalse(result.passed)
        with open(path, "wb") as file:                  # cut off in the last frame
            file.write(data[:-40])
        result = verify(recording.folder)
        self.assertIn("frames.bin: frame 30: the file cannot be read from here on", result.problems)
        self.assertIn("frames.bin has 29 frames, the record says 30", result.problems)
        shutil.copyfile(self.path("good"), path)
        with open(recording.path("frames.sha256"), "r+", encoding="ascii") as file:
            lines = file.readlines()
            lines[2] = "3 " + "0" * 64 + "\n"
            file.seek(0)
            file.writelines(lines)
        result = verify(recording.folder)            # frames.bin is right, so frames.sha256 is blamed
        self.assertEqual(result.damaged, [])
        self.assertIn("frames.sha256 is not the file that the record names: its sha256 differs", result.problems)
        self.assertIn("frame 3 differs in frames.sha256", result.problems)
        self.assertFalse(result.passed)

    def test_broken_files(self):
        recording, _ = self.recorded(video=False)
        with open(recording.path("frames.sha256"), "a", encoding="ascii") as file:
            file.write("31 abc\n")
        self.assertRegex(str(verify(recording.folder)), "line 31 is not")
        with open(recording.path("record.json"), "w", encoding="utf-8") as file:
            file.write("{}")
        with self.assertRaisesRegex(RecordingError, "not a record that this module wrote"):
            verify(recording.folder)
        with self.assertRaisesRegex(RecordingError, "not a recording; it has no record.json"):
            Recording(self.folder)

    @unittest.skipUnless(FFMPEG, "needs ffmpeg")
    def test_a_video_with_a_changed_picture(self):
        """Made from other pictures: one frame of the video shows something else."""
        recording, _ = self.recorded()
        original = module._rgb

        def other(pixels, palette, calls=[0]):
            calls[0] += 1
            return original(bytes(len(pixels)) if calls[0] == 9 else pixels, palette)
        with mock.patch.object(module, "_rgb", other):
            make_video(recording.folder, overwrite=True)
        result = verify(recording.folder)
        self.assertEqual((result.video.first, result.video.count, result.passed), (Difference("changed", 9), 1, False))
        self.assertIn("they part at frame 9: frame 9 differs in the video", str(result))

    @unittest.skipUnless(FFMPEG and FFPROBE, "needs ffmpeg and ffprobe")
    def test_a_damaged_video(self):
        recording, _ = self.recorded()
        position, size = packet_of(recording.path("video.mkv"), 17)
        damage(recording.path("video.mkv"), position + size // 2)
        result = verify(recording.folder)
        self.assertFalse(result.passed)
        self.assertEqual(result.video.first.frame, 17)
        self.assertIn("video.mkv is not the file that the record names", str(result))

    def test_without_ffmpeg(self):
        with mock.patch.object(shutil, "which", return_value=None):
            recording, _ = self.recorded()
            self.assertEqual(recording.record["video"], {"file": None, "why": "ffmpeg was not found"})
            result = verify(recording.folder)
            self.assertTrue(result.passed)
            self.assertIn("there is no video: ffmpeg was not found", str(result))
            with self.assertRaisesRegex(RecordingError, "ffmpeg was not found"):
                make_video(recording.folder)
        if FFMPEG:
            make_video(recording.folder, "pal")
            self.assertEqual(Recording(recording.folder).record["video"]["rate"], "13684/273")
            with mock.patch.object(shutil, "which", return_value=None):
                result = verify(recording.folder)
            self.assertTrue(result.passed)
            self.assertIn("the video was not checked: ffmpeg was not found", str(result))
            self.assertTrue(verify(recording.folder).video.passed)

    def test_compare(self):
        one, _ = self.recorded("one", video=False)
        two, _ = self.recorded("two", video=False)
        result = compare(one.folder, two.folder)
        self.assertTrue(result.passed, str(result))
        with open(two.path("frames.sha256"), "r+", encoding="ascii") as file:
            lines = file.readlines()
            lines[13:] = [f"{number + 14} {'1' * 64}\n" for number in range(len(lines) - 13)]
            file.seek(0)
            file.writelines(lines)
        result = compare(one.folder, two.folder)
        self.assertEqual((result.first, result.count), (Difference("changed", 14), 17))
        self.assertIn("frames that differ: 14-30", str(result))
        self.assertEqual(str(result).splitlines()[-1], "DIFFERENT")

    def test_recheck(self):
        recording, script = self.recorded(video=False)
        result = recheck(config(), script, recording.folder, snapshot=self.path("loop.vsf"))
        self.assertTrue(result.passed, str(result))
        self.assertEqual(result.frames, (30, 30))
        with open(recording.path("frames.sha256"), "r+", encoding="ascii") as file:
            lines = file.readlines()
            lines[6] = "7 " + "2" * 64 + "\n"
            file.seek(0)
            file.writelines(lines)
        result = recheck(config(), script, recording.folder, snapshot=self.path("loop.vsf"))
        self.assertEqual((result.first, result.count), (Difference("changed", 7), 1))
        other = Script(snapshot=self.path("loop.vsf"))
        other.end(30)
        with self.assertRaisesRegex(RecordingError, "not the script of the recording"):
            recheck(config(), other, recording.folder, snapshot=self.path("loop.vsf"))

    def test_mistakes(self):
        recording, script = self.recorded(video=False)
        with self.assertRaisesRegex(RecordingError, "already exists; a recording needs a new folder"):
            record(config(), script, recording.folder, snapshot=self.path("loop.vsf"))
        with self.assertRaisesRegex(ReplayError, "the script starts from a snapshot"):
            record(config(), script, self.path("new"))
        self.assertFalse(os.path.exists(self.path("new")))           # nothing is left behind
        with self.assertRaisesRegex(RecordingError, "rate: 'fast' is not"):
            record(config(), script, self.path("new"), snapshot=self.path("loop.vsf"), rate="fast")
        with self.assertRaisesRegex(RecordingError, "must end at frame 1 or later"):
            record(config(), Script(), self.path("new"))

    def test_an_early_end(self):
        """The frames until then are kept, and the record says why it ended."""
        script = self.script()

        class Ending(Replay):
            def play_to(self, frame, run=None):
                if frame == 11:
                    raise ReplayError("made-up end")
                super().play_to(frame, run)
        with mock.patch.object(module, "Replay", Ending), \
                self.assertRaisesRegex(RecordingError, "made-up end; the frames before are kept"):
            record(config(), script, self.path("run"), snapshot=self.path("loop.vsf"))
        recording = Recording(self.path("run"))
        self.assertEqual((recording.count, recording.record["error"]), (10, "made-up end; the frames before are kept"))
        result = verify(recording.folder)
        self.assertEqual(result.problems, ["the recording ended early: made-up end; the frames before are kept"])
        with self.assertRaisesRegex(RecordingError, "ended early"):
            recheck(config(), script, recording.folder, snapshot=self.path("loop.vsf"))

    def test_interrupted(self):
        """Ctrl-C while it records: the frames until then are a recording that says so, and the interrupt goes on."""
        script = self.script()

        class Interrupted(Replay):
            def play_to(self, frame, run=None):
                if frame == 11:
                    raise KeyboardInterrupt
                super().play_to(frame, run)
        with mock.patch.object(module, "Replay", Interrupted), self.assertRaises(KeyboardInterrupt):
            record(config(), script, self.path("run"), snapshot=self.path("loop.vsf"))
        recording = Recording(self.path("run"))
        self.assertEqual((recording.count, recording.record["error"]), (10, "it was interrupted; the frames before are kept"))
        self.assertEqual(verify(recording.folder).problems,
                         ["the recording ended early: it was interrupted; the frames before are kept"])

    def test_interrupted_between_a_frame_and_its_hash(self):
        """Ctrl-C when a frame is in frames.bin and its hash is not in frames.sha256: neither file keeps that frame."""
        class Hashes:
            def __init__(self, file):
                self.file, self.lines = file, 0

            def write(self, line):
                self.lines += 1
                if self.lines == 11:
                    raise KeyboardInterrupt
                return self.file.write(line)

            def __getattr__(self, name):
                return getattr(self.file, name)

        class Interrupted(module._Writer):
            def __init__(self, folder):
                super().__init__(folder)
                self._hashes = Hashes(self._hashes)
        script = self.script()
        with mock.patch.object(module, "_Writer", Interrupted), self.assertRaises(KeyboardInterrupt):
            record(config(), script, self.path("run"), snapshot=self.path("loop.vsf"))
        recording = Recording(self.path("run"))
        self.assertEqual((recording.count, len(list(recording.hashes()))), (10, 10))
        self.assertEqual(verify(recording.folder).problems,
                         ["the recording ended early: it was interrupted; the frames before are kept"])

    def test_a_disk_that_is_missing(self):
        """Nothing was recorded, so nothing is left, and the same command works once the disk is there."""
        with open(self.path("one.g64", b"made-up disk"), "rb") as file:
            disk = file.read()
        script = Script()
        script.disk("one", self.path("one.g64"))
        script.insert(0, "one")
        script.end(3)
        os.unlink(self.path("one.g64"))
        os.mkdir(self.path("empty"))
        for folder in ("new", "empty"):
            with self.assertRaisesRegex(FileNotFoundError, "one.g64"):
                record(config(), script, self.path(folder), {"one": self.path("one.g64")})
        self.assertFalse(os.path.exists(self.path("new")))
        self.assertEqual(os.listdir(self.path("empty")), [])
        self.path("one.g64", disk)
        self.assertEqual(record(config(), script, self.path("new"), {"one": self.path("one.g64")}, video=False).count, 3)

    def test_a_video_that_ffmpeg_cannot_make(self):
        """The record says why there is no video, and names the version of ffmpeg that is needed."""
        self.path("ffmpeg", b"#!/bin/sh\necho \"Unrecognized option 'fps_mode'.\" >&2\nexit 1\n")
        os.chmod(self.path("ffmpeg"), 0o755)
        with mock.patch.object(shutil, "which", return_value=self.path("ffmpeg")), \
                self.assertRaisesRegex(RecordingError, "fps_mode.*ffmpeg 5.1 or later"):
            self.recorded()
        why = Recording(self.path("run")).record["video"]
        self.assertIsNone(why["file"])
        self.assertIn("ffmpeg did not make the video", why["why"])

    def test_an_end_before_the_first_frame(self):
        with self.assertRaisesRegex(ReplayError, "the time limit ended the replay in frame 0"):
            record(config(fault="slow:vice_frame_advance"), self.script(), self.path("run"),
                   snapshot=self.path("loop.vsf"))
        self.assertFalse(os.path.exists(self.path("run")))

    def run_it(self, *words):
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            status = module.main(list(words))
        return status, output.getvalue(), errors.getvalue()

    def test_command_line(self):
        script = self.script()
        script.save(self.path("script.txt"))
        self.path("emulator.ini", f"[emulator]\nprogram = {config().program}\ndisplay = none\n".encode())
        status, output, errors = self.run_it("record", self.path("emulator.ini"), self.path("script.txt"), self.path("one"),
                                             "--snapshot", self.path("loop.vsf"), "--no-video")
        self.assertEqual((status, errors), (0, ""))
        self.assertEqual(output, f"{self.path('one')}: 30 frames of 384 x 247 pixels\nno video: not asked for\n")
        status, output, _ = self.run_it("verify", self.path("one"))
        self.assertEqual((status, output.splitlines()[-1]), (0, "verified"))
        shutil.copytree(self.path("one"), self.path("two"))
        status, output, _ = self.run_it("compare", self.path("one"), self.path("two"))
        self.assertEqual((status, output.splitlines()[-1]), (0, "the same"))
        status, output, _ = self.run_it("recheck", self.path("emulator.ini"), self.path("script.txt"), self.path("one"),
                                        "--snapshot", self.path("loop.vsf"))
        self.assertEqual((status, output.splitlines()[-1]), (0, "the same"))
        status, output, _ = self.run_it("picture", self.path("one"), "3", self.path("three.png"), "--area", "0,0,16,8")
        self.assertEqual((status, output), (0, f"{self.path('three.png')}: frame 3, 16 x 8 pixels\n"))
        damage(self.path("two/frames.bin"), os.path.getsize(self.path("two/frames.bin")) - 30)
        status, output, errors = self.run_it("verify", self.path("two"))
        self.assertEqual((status, errors), (1, "error: the recording is not as its record says\n"))
        self.assertIn("frames in frames.bin that do not match their hash: 30", output)
        if FFMPEG:
            status, output, _ = self.run_it("video", self.path("one"), "--rate", "50")
            self.assertEqual(status, 0)
            self.assertRegex(output, r"video.mkv: 30 frames at 50 frames a second, sha256 [0-9a-f]{64}\n$")


# The made-up program for the real emulator, at $c000. In every frame, at line 20, before the picture begins, it counts the
# frame in $c100 and $c101, shows the count in the border colour and in the first two characters of the screen, and makes the
# background red (2) while the A key is held, else blue (6):
# sei; wait for line 20; inc $c100, bne, inc $c101; lda $c100, sta $d020, sta $0400; lda $c101, sta $0401; lda #$fd, sta $dc00,
# lda $dc01, and #$04, beq, lda #6, bne, lda #2, sta $d021; wait until line 20 is over; jmp to the wait
COUNTING = bytes.fromhex("78 ad12d0 c914 d0f9 ee00c1 d003 ee01c1 ad00c1 8d20d0 8d0004 ad01c1 8d0104 a9fd 8d00dc ad01dc 2904 "
                         "f004 a906 d002 a902 8d21d0 ad12d0 c914 f0f9 4c01c0")
INSIDE = 150 * 384 + 200                # a pixel of the background, in NTSC


class WithTheRealEmulator(WithVice):
    def config(self):
        from c64re.emulator import Config
        from tests.test_vice import VICE
        return Config(program=VICE, speed_up=self.speed_up, folder=self.work, ports=(6800, 6899))

    def counting(self):
        """A snapshot of the made-up program, and the count in it."""
        emulator = self.start()
        emulator.run(150)
        emulator.write(0xC000, COUNTING)
        emulator.write(0xC100, b"\0\0")
        emulator.set_registers(pc=0xC000)
        emulator.run(2)
        count = int.from_bytes(emulator.read(0xC100, 2), "little")
        emulator.save(self.path("counting.vsf"))
        emulator.stop()
        return self.path("counting.vsf"), count

    def script(self, key_at, snapshot):
        script = Script(snapshot=snapshot)
        script.tap(key_at, "A")                         # held for 3 frames
        script.end(200)
        return script

    def test_every_frame_once(self):
        """Recorded twice: each picture shows the count of its own frame, the key shows in the frames after it was pressed,
        both recordings verify, and they are the same."""
        snapshot, count = self.counting()
        script = self.script(100, snapshot)
        one = record(self.config(), script, self.path("one"), snapshot=snapshot)
        two = record(self.config(), script, self.path("two"), snapshot=snapshot)
        frames = list(one.frames())
        self.assertEqual([pixels[0] for _, pixels in frames], [(count + number) & 15 for number in range(1, 201)])
        self.assertEqual([number for number, pixels in frames if pixels[INSIDE] == 2], [101, 102, 103])
        self.assertEqual({pixels[INSIDE] for _, pixels in frames}, {2, 6})
        self.assertEqual(one.record["emulator"]["version"], two.record["emulator"]["version"])
        for recording in (one, two):
            result = verify(recording.folder)
            self.assertTrue(result.passed, str(result))
            self.assertEqual(result.video is not None, bool(FFMPEG))
        result = compare(one.folder, two.folder)
        self.assertTrue(result.passed, str(result))
        result = recheck(self.config(), script, one.folder, snapshot=snapshot)
        self.assertTrue(result.passed, str(result))

    def test_one_key_later(self):
        """The comparison names the first frame that shows the other key, and every other frame that differs."""
        snapshot, _ = self.counting()
        one = record(self.config(), self.script(100, snapshot), self.path("one"), snapshot=snapshot, video=False)
        two = record(self.config(), self.script(110, snapshot), self.path("two"), snapshot=snapshot, video=False)
        result = compare(one.folder, two.folder)
        self.assertEqual(result.first, Difference("changed", 101))
        self.assertEqual([difference.frame for difference in result.differences], [101, 102, 103, 111, 112, 113])
        self.assertIn("the scripts are not the same", result.notes)
        self.assertIn("they part at frame 101", str(result))

    @unittest.skipUnless(FFMPEG and FFPROBE, "needs ffmpeg and ffprobe")
    def test_a_damaged_video(self):
        snapshot, _ = self.counting()
        recording = record(self.config(), self.script(100, snapshot), self.path("one"), snapshot=snapshot)
        position, size = packet_of(recording.path("video.mkv"), 57)
        damage(recording.path("video.mkv"), position + size // 2)
        result = verify(recording.folder)
        self.assertFalse(result.passed)
        self.assertEqual((result.video.first, result.video.count, result.damaged), (Difference("changed", 57), 1, []))
