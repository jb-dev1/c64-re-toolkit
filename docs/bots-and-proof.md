# Recordings, clues and the fair-play guard

Record a replay frame by frame, show that a bot saw each clue before it used it, and let a bot play only as a person could.
These three are for anyone who wants to show that a program played a game through the keyboard, the joystick and the screen
alone, with a record that others can check: for example when programs or language models that play old games are compared.
The recording is useful on its own too, as an exact video of a replay. Run the commands from the repository's folder.

## Verified recording: `c64re.recording`

Plays an input script of `c64re.inputs` and records every frame of it, exactly: no frame is skipped or taken twice, and the
number of each picture is counted, not guessed. It stores the colour numbers themselves, and makes a lossless video if ffmpeg
is there. Then it checks that the video shows the recorded frames, and compares recordings frame by frame.

**In:** the config file of the emulator, a script, and the disks or the snapshot that it names; or recordings that it made.
**Out:** a folder for each recording; for `verify`, `compare` and `recheck`, the frames that differ, and the exit status 1 if
any do.

| Command | What it does |
|---|---|
| `record CONFIG SCRIPT FOLDER` | Plays the script from its start and records frames 1 to its end into a new folder; `--no-video`, `--rate` |
| `verify FOLDER` | Checks every frame against its hash, the files against the record, and the video, decoded again, picture by picture against the frames |
| `compare FOLDER OTHER` | Compares two recordings frame by frame and names the first frame where they part |
| `recheck CONFIG SCRIPT FOLDER` | Plays the script again and compares every frame with the hashes of the recording, without saving anything |
| `video FOLDER` | Makes the video afterwards, for example when ffmpeg was not there; `--rate`, `--overwrite` |
| `picture FOLDER FRAME PNG` | Saves one frame as a PNG image; `--area X,Y,WIDTH,HEIGHT` for a part of it |

`record` and `recheck` take `--disk NAME=FILE`, `--snapshot FILE` and `--other-files` as `c64re.inputs` does. The rate of the
video is that of the script's model unless `--rate` says `ntsc`, `pal`, a number or a fraction such as `50/1`. The rates of
VICE are its clock divided by the cycles of a frame: 1022730 / (263 × 65), about 59.826 a second, in NTSC, and 985248 /
(312 × 63), about 50.125, in PAL.

```
$ python3 -m c64re.testdisk example.g64
$ python3 -m c64re.recording record emulator.ini examples/inputs.txt run1 --disk example=example.g64
run1: 520 frames of 384 x 247 pixels
video: video.mkv
$ python3 -m c64re.recording verify run1
run1: 520 frames
frames.sha256: 520 frames; the video: 520 frames
the same
verified
$ python3 -m c64re.recording record emulator.ini examples/inputs.txt run2 --disk example=example.g64
run2: 520 frames of 384 x 247 pixels
video: video.mkv
$ python3 -m c64re.recording compare run1 run2
run1: 520 frames; run2: 520 frames
the same
```

A recording is a folder:

| File | What is in it |
|---|---|
| `record.json` | The sha256 of the script, its model, start and end, and of its disks and snapshot; the emulator: its name, sha256, version, model and settings; the size of the pictures and the 16 colours; the sha256 of `frames.bin` and `frames.sha256`; how the video was made, with which ffmpeg, and its sha256; and why the recording ended early, if it did |
| `frames.bin` | Every picture as colour numbers, one byte a pixel, rows from the top, each frame compressed with zlib on its own, after its number and length |
| `frames.sha256` | A line for each frame: its number and the sha256 of its colour numbers |
| `video.mkv` | The same pictures as a video: FFV1, every frame a key frame with checksums, no scaling, in the colours of the emulator |

So anyone with the script, the disks and the same emulator can check a recording with `recheck`, which plays it again: that
is what shows that the emulator made it. Anyone with the folder alone can check with `verify` that it is whole and agrees with
itself; but nothing signs the folder, so `verify` cannot tell a recording from one that was made or changed by hand together
with its `record.json`. The record holds no folders of your computer.

In Python:

```python
from c64re.emulator import Config
from c64re.inputs import Script
from c64re.recording import Recording, compare, differences, make_video, recheck, record, verify

config, script, disks = Config.load("emulator.ini"), Script.load("examples/inputs.txt"), {"example": "example.g64"}
recording = record(config, script, "run3", disks, video=True, rate="ntsc")
result = verify("run1")                        # also compare("run1", "run2"), recheck(config, script, "run1", disks)
result.passed, result.damaged, result.problems, result.video.first
for frame, pixels in Recording("run1").frames():  # bytes: a colour number for each pixel, rows from the top
    ...
Recording("run1").picture(120)                 # an Image of c64re.png
list(differences(Recording("run1").hashes(), Recording("run2").hashes()))   # any two sequences of hashes
```

**What it promises**

- Picture n is the screen after n frames from the start of the script, before what the script says for frame n happens: what
  was on the screen when an input for frame n was made. An input for frame n can show first in picture n + 1. Frame 0 has no
  picture.
- Each picture is taken after the emulator ran exactly one frame. VICE writes it as a BMP file whose 16 colours are in the order
  of the colour numbers, so the numbers are stored as they are; no colour is matched or guessed. A picture of another size or
  with other colours than the first stops the recording.
- `verify` names every frame whose stored pixels do not match their hash, and every frame of the video that differs. Both
  `frames.bin` and the video are compared with `frames.sha256` if that is the file the record names, else with `frames.bin`
  if that one is, so the file that was changed is the one blamed. A frame that is missing from a file, or there twice, is
  named as such, when the next 8 pictures agree again. Where both would fit, as in pictures that alternate (A B A B), the
  reading after which the two agree longer is taken, up to 1,000 frames on, so a doubled frame is named as one, not as a
  missing frame and one more at the end. Without ffmpeg the frames are still checked completely, and the result says that
  the video was not.
- The video is made with ffmpeg's bit-exact options, so the same frames give the same `video.mkv`, byte for byte, with the
  same version of ffmpeg: its sha256 in the record can be made again with the command the record gives. Another version of
  ffmpeg may write a different file of the same pictures; `verify` compares pictures, not files.
- `compare` and `recheck` name the first frame where two recordings part, every frame that differs after it, and a frame that
  one of them lacks or has twice. They also say when the scripts, the emulators or the colours were not the same.
- If the replay ends early, the frames until then are kept, and the record and `verify` say why; also after Ctrl-C, which
  then still ends the command. If ffmpeg fails, the frames are complete, and the record says why there is no video. A
  recorder that is killed leaves a folder without `record.json`, which is no recording. Memory stays flat: a frame at a
  time is read or written, about 100 KB.
- The video needs ffmpeg 5.1 or later, which knows the option `-fps_mode`; only 6.1 was tried. An older one fails with a
  message that says so.

**How sure it is**

The tests record a made-up program that counts the frames in the border colour and on the screen and turns the screen red
while a key is held. Every picture showed the count of its own frame, in the right colour number, so no frame was skipped or
taken twice. Two recordings of the same script were the same, frame for frame; with the key pressed 10 frames later, the
comparison named exactly the six frames that differ, from the first one that can show the key. One byte damaged in one frame
of the video was named by `verify`, at that frame. Without the emulator, made-up pictures with dropped, doubled and changed
frames, damaged files and a video made from one wrong picture are found.

**What it cannot do**

- Record the sound, or what happens within a frame: a picture is the screen at the end of a frame.
- Take a picture at frame 0, begin anywhere but at the start of the script, or record what you play yourself: only a script
  is played.
- Place a frame that is missing or there twice inside a stretch of pictures that are all the same: that shows only at its end.
- Prove that another computer or another version of VICE would show the same; `recheck` there says whether it does. The video
  is checked only where ffmpeg can decode it.
- Run without the vice-mcp add-on: the ordinary VICE of `c64re.monitor` is not used. Recording is slow without the speed-up of
  `c64re.emulator`, about 70 ms a frame instead of 4.

## Clue-order check: `c64re.clues`

Shows that each clue that a bot used was on the screen before the step that used it: for every step that needs a clue, the
frame where the clue was first seen, or that it was not seen before. It also names the clues that never appear at all. It
reads files only; nothing runs. It is for showing that a bot, a program or a model that plays a game such as an adventure,
did not act on something that the game had not shown it yet: a door code typed before the sign with the code was on the
screen is caught.

**In:** a clues file, which says what text or picture counts as each clue and which steps need which; a screen log, which says
what was on the screen from which frame; and the log of the bot's steps, with their frames. For picture clues, a recording of
`c64re.recording` instead of, or beside, the screen log.
**Out:** a line for each step that needs clues, with the first frame of each clue or `NOT SEEN`; and exit status 1 if a step
came before its clue.

| Command | What it does |
|---|---|
| `check CLUES STEPS` | The check; `--screens LOG` for text clues, `--recording FOLDER` for pictures, `--least FRAMES`, `--json FILE` for the report as JSON |
| `audit CLUES` | For each clue: whether the text that it was taken from has it, and where it is first on the screen in each `--screens LOG` and `--recording FOLDER` given |
| `screens FOLDER LOG` | Reads the text of every frame of a recording into a screen log, with a font as `c64re.screentext` takes it (`--rom`, `--font` with `--letters`, `--font-file`); `--x`, `--y`, `--columns`, `--rows`, `--paper` |

A clues file with every kind of clue (the examples below use the smaller [examples/clues.json](../examples/clues.json)):

```json
{"clues": [
   {"id": "door code", "text": "the code is 4711", "source": {"file": "texts.json", "path": "signs/1"}},
   {"id": "password", "pattern": "(?i)pass ?word: [a-z]+"},
   {"id": "map", "picture": "map.png", "x": 40, "y": 60}],
 "needs": [
   {"action": "open door", "clues": ["door code"], "note": "the code is not written anywhere else"},
   {"step": 4, "action": "log in", "clues": ["door code", "password"], "used_at": "enter password"}],
 "free": ["walk", "talk"]}
```

- A `text` clue: case does not count, a space in it matches any run of spaces or none, and it is found only as whole words
  and numbers: `the code is 4711` is not found in `THE CODE IS 47112`, nor `plum` in `PLUMTREE`. `"whole": false` finds it
  inside longer words too. The end of a line counts as the end of a word. A `pattern`: a regular expression
  of Python, searched as it is. Both are searched in the lines of a screen joined with a space, and joined with nothing, so
  that a word that wraps at the end of a line is found too.
- A `picture` clue: a PNG file beside the clues file, in the colours of the recording, such as `c64re.recording picture
  --area` saves. It is found pixel for pixel, paper included, anywhere in a frame, or at `x` and `y`.
- A `source` names the text that the clue was taken from: a file beside the clues file, and a path in it if it is JSON.
  `audit` says whether the clue is found there. A picture clue cannot have one.
- A need applies to every step with its `action`, or with `step` only to that one. `step` is written as the steps log writes
  it: `4` and `"4"` are different, and a need for one when the log has only the other is refused, not skipped. The step needs
  all the clues it lists. It uses them at its frame, or, with `used_at`, at the first frame inside the step at which that
  text is on the screen; a screen from before the step that is still there counts from the step's frame, so the use is never
  placed later than the step allows. If the text is not on the screen in the step, the use stays at the step's frame, and
  the report says so. A `note` is shown when the check fails.
- With `free`, the actions that need no clue, every step must be in a need or free, so that none is left out by mistake. A
  need for one `step` covers that step only: another step with the same action must be in a need of its own, or free.

The screen log has a line of JSON for each screen: `{"frame": 120, "text": ["line 1", "line 2"]}`. The screen is there from its
frame until the next line. `screens` writes one from a recording, with a first line that gives the `frames_sha256` of that
recording; `check` with `--recording` refuses a log that was read from another one. The steps log has a line
for each step: `{"step": 12, "action": "log in", "frame": 4000, "end": 4300}`, with frames as whole numbers (`true` is not
one), and `end`, the first frame after the step,
needed only for `used_at`. Frames are counted as `c64re.inputs` and `c64re.recording` count them. Logs may be gzipped.

A clue counts as seen before a step if it was on the screen at a frame at least `--least` frames, by default 1, before the step
uses it. Picture n of a recording shows the screen when an input for frame n was made, so a clue first in picture n does not
count for a step at frame n.

The examples are made up: [clues.json](../examples/clues.json), [steps.jsonl](../examples/steps.jsonl),
[screens.jsonl](../examples/screens.jsonl) and [texts.json](../examples/texts.json).

```
$ python3 -m c64re.clues check examples/clues.json examples/steps.jsonl --screens examples/screens.jsonl
step 2 'open door' uses at frame 350: ok
    door code: first seen at frame 300
step 4 'log in' uses at frame 900: FAILED
    door code: first seen at frame 300
    password: NOT SEEN before; first at frame 1000
    used where 'enter password' is first on the screen in the step
not played: 'swim'
never on the screen: keep out, the text 'keep out'
2 steps need clues, 1 without them; FAILED
error: a step came before its clue
$ python3 -m c64re.clues audit examples/clues.json --screens examples/screens.jsonl
door code: the text 'the code is 4711'; in its source: yes
    examples/screens.jsonl: first at frame 300
password: the pattern /(?i)pass ?word: [a-z]+/
    examples/screens.jsonl: first at frame 1000
keep out: the text 'keep out'; in its source: yes
    examples/screens.jsonl: never
    on no screen given
```

With a recording, such as `run1` of `c64re.recording` above, the screen log comes from `screens`, and a picture clue from
`c64re.recording picture`. `clues.json` and `steps.jsonl` are then your own: the clues of your game and the steps of your
bot.

```
$ python3 -m c64re.recording picture run1 400 map.png --area 40,60,64,32
map.png: frame 400, 64 x 32 pixels
$ python3 -m c64re.clues screens run1 screens.jsonl --rom chargen.bin --x 32 --y 23 --paper 6
screens.jsonl: 28 screens
$ python3 -m c64re.clues check clues.json steps.jsonl --screens screens.jsonl --recording run1
```

The place of the text in `screens` is that of `c64re.screentext picture`: in VICE's picture, the first cell of the normal
screen is at 32, 23 in NTSC and 32, 35 in PAL.

In Python:

```python
from c64re.clues import Clues, audit, check, read_screens, read_steps, screens_from_recording

clues = Clues.load("examples/clues.json")
report = check(clues, read_steps("examples/steps.jsonl"), read_screens("examples/screens.jsonl"), least=1)
report.passed, report.failed, report.not_played, report.unaccounted, report.never_seen
for use in report.uses:
    print(use.step.step, use.frame, use.seen, use.missing(1))     # seen: {clue: first frame on the screen, or None}
print(report)
report.to_json()
audit(clues, [read_screens("examples/screens.jsonl")])         # as the command audit
# With a recording of c64re.recording for picture clues: check(..., recording="run1"), and
# screens_from_recording("run1", font) for a screen log read from it.
```

**What it cannot do**

- Know what a bot knew in any other way, or whether it understood a clue: it only shows when the clue was on the screen.
- Read a screen by itself: text comes from a screen log, which is only as good as the font that read it. A cell that matches no
  letter is `�` in the log, and a clue across it is not found.
- Find a picture clue that is scaled, partly covered, or drawn in other colours; or a text clue that another program wrote
  with other words. A pattern can allow for some of that.
- Tell apart two texts that join only across lines: joining lines with nothing can make a word from the end of one line and
  the start of the next, and a clue that ends a line counts as a whole word even if the next line goes on with letters.
- See what happened between two lines of the screen log, or in a frame that a recording skipped. `c64re.recording` skips none.

## Fair-play guard: `c64re.fairplay`

Lets a bot play a game in the emulator through a gate that gives it only what a person at the machine has: it may press
keys, move the joysticks, insert the disks that the game asks for, wait, and look at the screen. Through the gate it cannot
read or change memory, load snapshots or change the machine. Every request is logged with its frame, and a referee in a
process of its own, which answers the bot nothing, reads the truth from the emulator and checks the bot's claims. The log
then goes to the clue-order check and the verified recording, so that the run can be checked afterwards. It is for anyone
who lets a program or a model play a C64 game and wants to show that it played through the keyboard, the joystick and the
screen alone. It is a referee for a well-meant bot, not a sandbox: what it does not promise is listed below.

**In:** the config file of the emulator, a game file that says everything about one game, its disks, and the bot: any
program that reads and writes lines of JSON. **Out:** a folder for each run; for `report`, a summary; for `judge`, the
referee's findings, and the exit status 1 if there are any.

| Command | What it does |
|---|---|
| `run CONFIG GAME FOLDER -- BOT ...` | Starts the emulator and the referee, runs the bot's command, and answers its requests through the gate; `--disk NAME=FILE`, `--rom FILE` for the font, `--snapshot FILE` to start there instead of at power-on, `--strict` to end the run at the first refusal. Exit status 1 if anything was refused; 0 also when the referee has findings, which the report shows and `judge` gives the exit status 1 |
| `report FOLDER` | The requests of a run, every refusal, and the referee's findings |
| `judge CONFIG GAME FOLDER` | The referee from outside any player: first checks every file of the run against its sha256 in `record.json` and refuses the run if one differs or is missing, and refuses a game file whose sha256 is not the one in `record.json`; then plays the run's `inputs.txt` again in an emulator of its own and checks the claims and the game file's checks there; `--disk`, `--snapshot` |

The bot gets the gate on its standard input and output: a line of JSON for each request, such as `{"do": "press", "keys":
["T"]}`, and one for each answer, `{"ok": true, "frame": 120}` or `{"refused": "why", "frame": 120}`. It writes anything else
to its standard error, which goes to `bot-errors.txt`. It runs in the current folder with only `PATH`, `HOME`, `LANG`,
`LC_ALL` and `PYTHONPATH` of the environment, in a session and process group of its own, without a terminal. When the run
ends, the bot is killed with everything in that group, also what it started and left running. It is not given the
emulator's port or token, but it runs as the same user, and both are on VICE's command line, where `ps` shows them: see
what the guard does not promise.

| Request | What it does |
|---|---|
| `hello` | The model, the names of the facts and disks, and the size of the screen |
| `wait` | `frames`: runs so many frames, up to the limit `wait` |
| `press`, `release` | `keys`: the keys of `c64re.emulator`, each once, held until released |
| `joystick` | `port` 1 or 2, `directions`: any of up, down, left, right, fire, each once; none lets go |
| `insert`, `eject` | `disk`: a name of the game file, never a file, and only while the screen shows its `when`; `unit`. A run may insert as often as the limit `inserts` says |
| `picture` | The screen now: `width`, `height`, `palette` and `pixels`, a colour number for each pixel, in base64 |
| `text` | The text of the screen now, read with the font of the game file: `lines` |
| `fact` | `name`: the `value` of a fact of the game file, or null and why it was `withheld` |
| `step` | `step`, `action`: the bot begins a step, for the clue-order check |
| `claim` | `claim`: what the bot believes, such as `{"room": 1}`; it goes to the referee, and nothing comes back |
| `end` | The bot is done |

Everything else is refused: reading or writing memory, registers, snapshots, a reset, the monitor, breakpoints, a disk by
its file or not named, a key the C64 does not have, and anything unknown. So is a request that holds half of a surrogate
pair, which JSON allows and which is no text: nothing of it is used, and the log keeps it as JSON escapes it; one that holds
`NaN` or `Infinity`, which Python reads and other readers of JSON do not; and one with lists and objects nested more than 16
deep. A request is one line of at most 1 MiB; a longer line is cut there, and each piece is taken as a request of its own. In Python, `Client` speaks for the bot:

```python
from c64re.fairplay import Client, Refused
gate = Client()                                 # stdin and stdout
gate.type('LOAD"MAZE",8,1\n')                   # also press(), release(), tap(), joystick(), wait(), insert(), eject()
lines = gate.text()                             # or gate.picture(), an Image of colour numbers
room = gate.fact("room")                        # None while its rule withholds it
gate.step(2, "take"); gate.tap("T"); gate.claim(room=1)
```

A game file, as [examples/maze-fairplay.json](../examples/maze-fairplay.json) has it without its notes (`"game"` and
`"note"` may be anywhere, and are not read):

```json
{"model": "ntsc",
 "disks": {"maze": {}},
 "start_disk": "maze",
 "screen": {"font": {"rom": "chargen"}, "x": 32, "y": 23, "columns": 40, "rows": 25, "paper": 6},
 "facts": [{"name": "room", "shown": "^{value} ", "rule": "while shown", "looks": 2}],
 "truth": [{"name": "room", "read": "cf00"}, {"name": "carried", "read": "cf01"}, {"name": "door", "read": "cf02"}],
 "every": 500,
 "checks": [{"truth": "door", "most": 1}],
 "limits": {"wait": 3000, "frames": 50000, "seconds": 600}}
```

- `disks`: the disks the bot may insert, by name, with their `sha256` if the run must refuse any other file, and `when`, a
  pattern that must be on the screen when one is inserted. `start_disk` is in drive 8 at power-on.
- `screen`: where the text is in VICE's picture (32, 23 in NTSC, 32, 35 in PAL) and its font: `{"rom": FILE}` with
  `"lower": true` for the second half, `{"file": FILE}` that `c64re.screentext learn` wrote, or `{"bytes": "FILE@OFFSET",
  "letters": ...}`. Files are beside the game file; `--rom` gives the character ROM of your own VICE instead.
- `facts`: what the bot may ask for. The gate reads each from the text of the screen, never from memory, so that no answer,
  given or withheld, tells the bot anything that the screen did not show. `shown` is a regular expression that must hold
  `{value}`, where the screen shows the value. `value` says what that can be: `number`, decimal digits (the default), `hex`,
  hexadecimal digits, or `{"words": ["hall", "store", ...]}`, one of these texts, given as written there. With the rule
  `while shown` the fact is given only while the screen shows it; with `after shown`, the value that the screen showed last.
  `looks`, by default 2, is how many reads of the screen in different frames in a row must have shown the same value, because
  a screen that is being drawn can show a value in part. Where the screen shows two different values for `shown`, the fact
  is withheld. A game file whose fact has no `{value}`, or names memory with `read`, `bank` or `mask`, is refused: what is
  only in memory belongs in `truth`, for the referee. In the maze, what the player carries is never on the screen, so it is
  no fact, only a truth.
- `truth`: what the referee reads from memory, every `every` frames (by default 0, which means only at each step and each
  claim, and at the end), at each step and each claim, and at the end. `read` is an address or a range in hexadecimal,
  `bank` is `ram` (the default), `io`, `rom` or `cpu`; up to 4 bytes are a little-endian number, more are a text of small
  hexadecimal digits. `checks` are rules for it: `least`, `most` or `equals`, whole numbers; a truth of more than 4 bytes
  can only be checked with `equals` and its text. A claim agrees with the truth only if it is the same value of the same
  kind: `true` is not 1, nor `1.0`.
- `limits`: the most frames of one `wait` (by default 3000), of the whole run (1,000,000), and seconds of the whole run
  (3600); `inserts`, how often a disk may be inserted in the run, by default 100, because the emulator keeps a copy of every
  disk inserted until it stops; and `megabytes`, how much the run may keep, by default 256, because the gate holds the log,
  and the referee every sample of the truth, until the run is over: each request counts with its entry in `log.jsonl` and
  512 bytes more, each screen logged with its size, and each sample sent to the referee with its size, so a wide `truth` or
  a small `every` uses the limit sooner. A run that reaches it ends there, as at the limit of seconds. A bot that looks at every frame uses about
  3,300 bytes for each, so 256 megabytes are about 80,000 such frames: give more for a longer run. The seconds hold whatever the bot does: the gate looks at the clock before each request and during a `wait`, which ends at
  the limit in the frame it has reached, and a bot that stops reading its answers, or writes requests without end, is
  stopped there. A run ended so is no refusal. When a run ends, the bot is killed with everything that it started and that
  stayed in its process group.

A run is a folder:

| File | What is in it |
|---|---|
| `record.json` | The sha256 of the game file and of the font that the screen was read with, the emulator as `c64re.recording` describes it, the start, the frames, how the run ended, the counts of the requests and refusals, the bot's exit status, the sha256 of every file, and `referee_failed` if the referee did |
| `log.jsonl` | Every request in order, with its frame and what the bot got: the hash of a picture, the text, a fact's value or why it was withheld; or why it was refused |
| `inputs.txt` | Everything the bot pressed, moved and inserted, as a script of `c64re.inputs` from power-on |
| `steps.jsonl` | The bot's steps, for `c64re.clues`; a step ends where the next begins |
| `screens.jsonl` | The text of the screen at each frame where the gate read it for the bot: a look at the picture or the text, a request for a fact, given or withheld, or an insert of a disk with `when`; for `c64re.clues` |
| `referee.jsonl` | The referee's samples of the truth, its findings and its summary, written when the run is over |
| `bot-errors.txt` | What the bot wrote to its standard error |

The example plays [examples/mazebot.py](../examples/mazebot.py) through the made-up maze of `c64re.explore`. Make its disk with
`python3 -c 'import runpy; runpy.run_path("examples/maze.py")["disks"](".")'` and copy the character ROM of your VICE, such
as `share/vice/C64/chargen-901225-01.bin`, to `chargen`:

```
$ python3 -m c64re.fairplay run emulator.ini examples/maze-fairplay.json play1 --disk maze=maze.g64 --rom chargen -- python3 examples/mazebot.py
play1: 497 frames from power-on; ended: the bot ended
requests: claim 5, fact 8, joystick 6, press 27, release 27, step 6, text 14, wait 83
refused: 0; steps: 6; frames looked at: 22
referee: 12 samples, 6 of 6 claims right, 0 findings
$ python3 -m c64re.clues check examples/maze-clues.json play1/steps.jsonl --screens play1/screens.jsonl
step 2 'take' uses at frame 457: ok
    store: first seen at frame 455
step 4 'unlock' uses at frame 474: ok
    hall: first seen at frame 445
step 6 'take' uses at frame 491: ok
    vault: first seen at frame 489
3 steps need clues, 0 without them; passed
$ python3 -m c64re.fairplay judge emulator.ini examples/maze-fairplay.json play1 --disk maze=maze.g64
15 samples, 6 of 6 claims right, 0 findings
$ python3 -m c64re.recording record emulator.ini play1/inputs.txt rec1 --disk maze=maze.g64
rec1: 497 frames of 384 x 247 pixels
video: video.mkv
```

The clue-order check counts a clue only if it was seen a frame before the
step, so a bot that acts in the frame it looks needs `--least 0` there: an input made in frame n shows first in frame n + 1.
`judge` samples each frame once and each claim again, so it counts more samples than the live referee.

In Python:

```python
from c64re.emulator import Config
from c64re.fairplay import Game, Gate, judge, report, run, start_emulator
config, game = Config.load("emulator.ini"), Game.load("examples/maze-fairplay.json")
emulator, script = start_emulator(config, game, {"maze": "maze.g64"})      # with the start disk, and its script
try:
    record = run(game, emulator, ["python3", "examples/mazebot.py"], "play2", {"maze": "maze.g64"}, script,
                 rom="chargen", game_path="examples/maze-fairplay.json")
finally:
    emulator.stop()
print(report("play2"))
findings, summary = judge(config, game, "play2", {"maze": "maze.g64"})

emulator, script = start_emulator(config, game, {"maze": "maze.g64"})      # the gate alone, in one process, as in tests
samples = []
gate = Gate(game, emulator, {"maze": "maze.g64"}, referee=samples.append, script=script, rom="chargen")
print(gate.handle({"do": "wait", "frames": 100}), gate.handle({"do": "text"})["lines"][1])     # the one door
emulator.stop()
```

The gate uses only `run`, `press`, `release`, `joystick`, `attach`, `detach`, `picture` and `read` of the emulator, so
anything with these methods of `c64re.emulator.Emulator` can stand in for it, as in the tests. Make the game with
`Game.load()`, as above: `run()` needs the path of its file for the referee, and `judge()` refuses a game whose sha256 is not
known, which only a game from a file has.

**What it promises**

The guard is a referee for a bot. It is not a security sandbox: see what it does not promise. Each promise here is tested
against the attacks in the guard's test suite, `tests/test_fairplay.py`, and holds as far as those tests go.

- The bot gets nothing from the emulator through the gate but the picture, the text read from it, and facts under their
  rules, which are read from that text. The gate reads memory only for the referee, at the addresses of `truth`; no answer
  to the bot, given or withheld, depends on memory. A value that a rule withholds is not in any answer, nor in the log.
- Whatever the bot sends through the gate, and whether it reads its answers, ends, hangs, or starts other processes, the run
  ends within its limit of seconds and a few seconds more, and every file of the run is written, `record.json` included.
  A request cannot crash the gate, make it work without end, or make it keep more than the limit `megabytes` allows.
- Every time the gate reads the screen for the bot, the text of that screen is in `screens.jsonl` with its frame, and every
  request is in `log.jsonl`.
- The referee is a process of its own that gets the truth and the claims and answers nothing; its file is written only when
  the run is over, so that no truth lies on the disk while the bot runs. It judges by the game file that the gate read, and
  refuses another. A run that cannot start, because a disk is not the file that the game file names or the bot's command
  cannot be run, leaves no referee, no file and no folder that it made.
- `judge` checks the same from outside, on a replay, only for a run whose files are the ones whose sha256 `record.json`
  holds, and only under the game file whose sha256 `record.json` holds: a run played under other facts, checks or limits
  is refused. `check_files(folder)` does the check of the files alone.
- The inputs of a run replay exactly: `c64re.recording record` makes a verified recording of them, and the screen log that
  `c64re.clues screens` reads from it can be checked against the run's steps.

**How sure it is**

The tests use a stand-in for the emulator that serves only made-up pictures and memory that were recorded for it, and refuses
everything else, so they show what the gate tried. These are the attacks in the test suite:

- A bot that tries 28 forbidden things is refused each time, and nothing of the emulator is used for them; so are 24
  malformed requests, such as a list for a name or `true` for a port, and 11 requests that hold half of a surrogate pair,
  as a name, a step, a key of a claim, a disk or the request itself. Each is logged as the bot's refusal, the run goes on,
  and its files are written in UTF-8.
- A fact is what the screen shows, also while memory already has a new value, and the same screens over other memory give
  the same answers, every one, withheld or not. Nothing that a rule withheld is in the bot's answers or the log; the referee
  has it and finds a wrong claim. A game file whose fact names memory, has no `{value}`, or can match without its value is
  refused.
- A bot and a referee run as processes of their own. The limit of seconds ends a bot that never answers, never reads its
  answers, sends requests without end, or waits longer than the run may last. A request that names 170,000 keys is
  refused at once, because it names a key twice. A bot that starts a child which holds its pipes open ends with the run,
  and the child with it, whether the bot ended its run or filled the pipe of its answers; a child that left the bot's
  process group is not killed, but cannot hold the run.
- A bot that sends claims of a megabyte each without end, or asks without end, or waits under a game file whose truth is
  wide or whose `every` is 1, is stopped by the limit `megabytes`, which counts what the referee keeps too. Claims nested
  just below the depth that Python can read, and claims of `NaN`, are refused; the referee goes on, and `report` and
  `judge` read the run. A bot
  that inserts a disk 5,000 times gets 100 inserts.
- A run whose emulator ended in the middle, and a run whose referee failed, still get their files and their record, which
  says what happened.
- `judge` refuses a run in which any file differs from its sha256 in `record.json`, such as a log with a wrong claim cut
  out, and a game file that is not the run's. In the stand-in for VICE, the live referee and `judge` agree on the made-up
  maze.

In VICE with the add-on, a bot loads the maze from its disk by typing, walks and takes the key through the gate, is refused
three forbidden things, and its run passes the clue-order check from its own screen log and from a verified recording of
its inputs.

**What it does not promise**

The guard is not a security sandbox. A bot is an ordinary program of yours: it runs as your user, and can do whatever that
user can. The guard watches the one door that it gives the bot, and promises nothing about what the bot does beside that
door. It is tested against the attacks in its test suite and against no others.

- It does not keep out a bot that attacks the computer itself. Such a bot could read the emulator's command line, which
  holds its port and its token, and then drive the emulator itself, or read its memory; stop or kill the emulator, the
  referee or the guard; change the game file, or write into the folder of the run; fill the disk, through its standard
  error or any file; or start a process that leaves its process group and outlives the run. Run the bot in a container or
  a virtual machine where that matters. Running it as another user was not tried: by reading the code, the guard could
  then not end the bot's processes at the end of the run, and would fail there.
- The limit of seconds is a limit for the bot, not a clock for the guard: the gate looks at the clock before each request
  and every 50 frames of a `wait`. After the limit it still ends the bot, reads the truth and writes the files, which takes
  a few seconds, and up to a minute more if the referee does not end.
- It does not know what a bot learned from a picture: every picture it looked at counts as seen, all of it. So does every
  screen that the gate read for it: a request for a fact, given or withheld, and an insert of a disk with `when`, count as
  a look at the whole screen. The screen log holds these frames and no others.
- `judge` shows that a run fits the game file it is given, and that this is the game file of the run. Whether that is the
  right game file, it cannot know: judge with your own copy. It does not check the font: `record.json` names the font that
  the screen was read with by `font_sha256`, the sha256 of the font as `c64re.screentext` writes it, to compare yourself.
- It cannot catch a run that was changed together with its `record.json`: the sha256 of its files are in the same folder,
  and nothing signs them. Keep `record.json`, or its own sha256, where neither the bot nor anyone who could change the run
  can write.
- `report` and `c64re.clues check` read the files of a run as they are. Run `judge`, or `check_files(folder)`, first.
- It cannot read text that the font of the game file does not have; such a cell is `�` and a fact tied to it is withheld.
- It does not load a game's saved position for the bot: a run starts at power-on, or at a snapshot that you give.
- It does not give the bot sound, or the time between two frames it did not wait for.
- It is tested on Linux only. The bot's process group, and the way its children are ended with it, need a POSIX system;
  elsewhere only the bot itself would be ended.
