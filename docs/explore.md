# State explorer

Map a game automatically, from a plug-in that describes it. Run the commands from the repository's folder.

## State explorer: `c64re.explore`

Maps a game by itself: it tries every action from every state not yet seen, on several emulators at once, and keeps the states
and the moves between them. You describe the game in a plug-in; the explorer knows nothing about any one game. Every path that
it finds can be played again from power-on as an input script of `c64re.inputs`, and checked to reach the same state.

**In:** the config file of `c64re.emulator`, and a plug-in: a Python file that says how to start the game, what its actions
are (keys or joystick), when the game has settled after one, and which memory makes up a state.
**Out:** a store, a folder that holds the states, the moves and the jobs in an SQLite file. From it: the graph as DOT for
Graphviz or as JSON, and the input script of the path to any state.

| Command | What it does |
|---|---|
| `run CONFIG PLUGIN FOLDER` | Explores, or goes on with an exploration that was stopped or crashed. `--workers N` emulators at once (by default the number of processors less one, at most 4); the limits `--max-states` (100,000), `--max-seconds` (none), `--min-memory` (500 MB free), `--min-disk` (1000 MB free), `--max-store` (none) and `--job-limit` (300 seconds for one job) |
| `status FOLDER` | Counts states, moves and jobs, and lists the jobs that failed |
| `graph FOLDER` | Prints the graph as DOT; `--dot FILE`, `--json FILE` to write it, `--same` with the moves that stay in their state |
| `path FOLDER STATE OUT` | Writes the first path to a state as an input script from power-on |
| `check CONFIG FOLDER [STATE ...]` | Plays the paths to states from power-on, in one emulator without snapshots, and compares the state after each step; `--random N` |

[examples/maze.py](../examples/maze.py) is a plug-in for a made-up game of four rooms, two things to take and a locked door, a
few hundred bytes of 6502 that it puts on a made-up disk. It explains each name that a plug-in can have. In short:

```python
STATE = ["cf00-cf04"]                       # the memory of a state
IDLE = 30                                   # let the first state run 30 frames: bytes that change then are ignored
IGNORE = []                                 # or name them, such as a clock

def start(play):                            # from power-on to the first state
    play.insert("maze")
    play.wait(lambda emulator: basic_is_ready(emulator), 1000)       # your own test of the screen
    play.type('LOAD"MAZE",8,1\n')
    ...

def settled(emulator):                      # asked after each frame of an action
    return emulator.read(0xCF03, 1, "ram")[0] == 1

ACTIONS = {"take": lambda play: play.tap("T", hold=2, after=1), "north": ...}
```

`play` offers `press`, `release`, `tap`, `type`, `joystick`, `insert`, `eject`, `run(frames)` and `wait(condition, limit)`;
`play.emulator` is there to read memory, but not to change it. Everything pressed is written down with its frame.

```
$ python3 -m c64re.explore run emulator.ini examples/maze.py maze.explore --workers 3
0 states, 0 moves, 0 jobs waiting, 1 running
11 states, 51 moves, 12 jobs waiting, 3 running
14 states, 84 moves (0 did not settle), 0 failed jobs, 0 waiting
ended: every job is done
$ python3 -m c64re.explore graph maze.explore --dot maze.dot
$ dot -Tpng maze.dot -o maze.png
$ python3 -m c64re.explore path maze.explore 13 to-13.txt
to-13.txt: 8 actions, 450 frames from power-on
  frame 410: state 1, after start()
  frame 415: state 2, after east
  frame 420: state 4, after take
  frame 425: state 5, after west
  frame 430: state 7, after unlock
  frame 435: state 8, after north
  frame 440: state 11, after take
  frame 445: state 12, after south
  frame 450: state 13, after south
$ python3 -m c64re.explore check emulator.ini maze.explore 13 --random 2
state 13: 8 of 8 steps as written down
state 3: 1 of 1 step as written down
state 10: 5 of 5 steps as written down
```

This took 35 seconds. The numbers of the states depend on the order in which the workers finished their jobs. `to-13.txt`
is an ordinary input script, which `python3 -m c64re.inputs play` plays and `check` shows to run the same every time.

In Python:

```python
from c64re.explore import Limits, check_paths, explore, path_script, read_graph, to_dot

summary = explore("emulator.ini", "examples/maze.py", "maze.explore", workers=3, limits=Limits(states=1000, seconds=3600))
summary.states, summary.moves, summary.finished, summary.reason
graph = read_graph("maze.explore")            # graph.states: id, key, label, depth, frames, data; graph.moves
open("maze.dot", "w").write(to_dot(graph))
script, disks, points = path_script("maze.explore", 13)     # a c64re.inputs.Script, and where each step ends
print(check_paths("emulator.ini", "maze.explore", [13]))
```

**How it works**

- The first job plays `start()` from power-on, waits until `settled()`, at most `START_LIMIT` frames and nine tenths of
  `--job-limit`, and keeps a snapshot of the first state. A game that never settles stops the run with that said, at once,
  and a start that fails is not counted as a move. With `IDLE`, it then lets the game run, and ignores the bytes of `STATE`
  that change by themselves; then it waits three times as long, and names the bytes that changed only then.
- Each further job is a state and an action. A worker loads the state's snapshot, plays the action, and waits until
  `settled()`, at most `SETTLE_LIMIT` frames. Two states are the same when their bytes are, apart from those ignored. A new
  state gets a snapshot and a job for each action that `actions(memory)` offers, or for every action. Jobs are done breadth
  first, and no job is begun while one of a lower depth still runs, so the first path to each state is a shortest one, also
  with several workers and jobs of unequal length. That costs some time at the end of each depth.
- What a job finds, the move and a new state with its jobs, is written in one transaction. A job that was running when a
  worker, its emulator or the whole run ended is done again; one is given up after three tries and listed as failed. A worker
  that lost its job, because it was thought stuck and the job was given to another, cannot write its result, so no job is
  done twice.
- A supervisor starts the workers, starts a new one when one ends, and stops one whose job takes longer than `--job-limit`.
  Each emulator runs under the keeper of `c64re.emulator`, so it ends when its worker ends in any way; and each worker ends
  when the supervisor does, also after `kill -9`. Run the same command again to go on.
- It stops cleanly, with every job either done or waiting, at the limits: states, time, free memory, free disk and the size
  of the store. A plug-in that is wrong, or fails, stops the run with a message that names the plug-in and the line.
- The config file and the plug-in are always those that you name; the ones written in the store are only a note. A plug-in
  that is not the file the exploration began with, by its sha256, is refused before it is run. So is a store that could
  make the explorer write, delete or run something outside its folder: one with links in it, with names of snapshots, tables
  or triggers that the explorer does not write, or with a SQLite journal. A disk may be anywhere, but must be a G64 image.
- Snapshots are removed when all jobs of their state are done. The path to a state is the chain of moves by which it was
  first found; its input script holds the inputs of `start()` and of every action with their frames, and the frames each
  took to settle.

**How sure it is**

The tests explore the made-up game in VICE, from its disk, to the end, while a worker and then the supervisor are killed, and
compare the graph with the one built from the game's rules: the same 14 states and 84 moves. Three paths are played from
power-on and reach their states after every step. Without VICE, the game runs in the stand-in: a worker is ended at every point
of a job (after taking it, after playing, after the snapshot, inside the transaction, after it), workers, emulators and the
supervisor are killed or stopped, and each time the result is the same, every job done once. The limits and broken plug-ins
are tested there too.

**What it cannot do**

- Explore without a plug-in, or know by itself what an action is or when a game waits for one. A wrong `settled()` makes
  wrong states: if it is true too early, a state is read in the middle of a change.
- Tell states apart that differ only outside `STATE`, or in ignored bytes; or see that two states with different bytes are
  the same to the player. Choose `STATE` with care: too little merges states, too much (a clock, a random seed) counts the
  same state more than once. A clock that `IDLE` does not see, because it changes more slowly, gives a graph that looks
  right and ends as usual, but with states counted twice or more: the start therefore waits three times `IDLE` longer, and
  the run warns about bytes that change by themselves only then. A clock slower than that is not found.
- Find more than the first path to each state, or the best one by any other measure than the number of actions.
- Change the game by hand: a plug-in may only press, type, move the joystick and change disks, so that every path is an
  input script. One that writes memory stops the run.
- Promise the same graph on another emulator or version of VICE: it is a map of the game in the emulator it ran on.
- Work on a game whose results depend on time outside the emulator, or on chance that the emulator does not repeat: the
  machine must run the same from the same snapshot, which `c64re.inputs` checks.
- Keep its speed on a large map: each job loads a snapshot, and SQLite and one disk carry all workers. Many thousands of
  states take hours.
