r"""Map a game: try every action from every state not yet seen, on several emulators at once, and keep the states and the moves
between them in a store that survives a crash.

    python3 -m c64re.explore run emulator.ini examples/maze.py maze.explore --workers 4
    python3 -m c64re.explore status maze.explore
    python3 -m c64re.explore graph maze.explore --dot maze.dot          # then: dot -Tpng maze.dot -o maze.png
    python3 -m c64re.explore path maze.explore 7 to-7.txt             # an input script from power-on to state 7
    python3 -m c64re.explore check emulator.ini maze.explore --random 3

    from c64re.explore import Limits, explore, read_graph, check_paths
    summary = explore("emulator.ini", "examples/maze.py", "maze.explore", workers=4, limits=Limits(states=1000))
    graph = read_graph("maze.explore")

Run "python3 -m c64re.explore --help" for the command line.

The user describes the game in a plug-in, a Python file: how to start it, its actions as keys or joystick, when it has
settled after one, and which memory makes up a state. examples/maze.py explains each name and is one for a made-up game.
Nothing about any one game is in this module.

The explorer plays the plug-in's start() from power-on and keeps a snapshot of the first state. Each job is a state and an
action: a worker loads the state's snapshot, plays the action, waits until the game has settled, and reads the state. Two
states are the same when their memory is the same, apart from the bytes that are ignored. A new state is kept with a snapshot,
and gets a job for each of its actions; jobs are done breadth first, and no job is begun while one of a lower depth is
still running, so each state is found by a shortest path, also with several workers. Everything a
job finds is written in one transaction of an SQLite file, so a crash loses at most the jobs that were running, and they are
done again. No result is written twice: a worker that lost its job, because it was thought stuck, cannot write its result.

Everything that is pressed is written down with its frame. The first path to each state is therefore an input script from
power-on (c64re.inputs), which check_paths() plays in one emulator, without snapshots, comparing the state after each step.

The store is a folder:

    explore.db          states, jobs and moves (SQLite)
    states/             a snapshot for each state that still has jobs; removed when they are done
    disks/              the disks that the plug-in made
    work/               the private folders of the emulators while they run
    logs/               what each worker printed

A store may come from someone else. What runs is the config and the plug-in that you name, never those that it names; and a
store that could lead outside its folder, by a link, a name or something in its SQLite file, is refused before it is used.
"""
import argparse
import contextlib
import dataclasses
import hashlib
import importlib.util
import json
import os
import random
import re
import secrets
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import traceback

from c64re.emulator import Config, Emulator, EmulatorError, keys_for
from c64re.g64 import MAX_FILE_SIZE, SIGNATURE, G64Error, count_of, read_input, run_command
from c64re.inputs import Replay, ReplayError, Script
from c64re.memory import SIZE, address_range, range_text

__all__ = ["ExploreError", "Graph", "Limits", "Move", "PathCheck", "Play", "PluginError", "State", "Summary", "Unsettled",
           "check_paths", "explore", "load_game", "path_script", "read_graph", "to_dot"]

FORMAT = 1
TRIES = 3                       # how often a job is begun before it counts as failed
START = ""                      # the action of the job that plays start()
POLL = 0.2                      # seconds between two looks at the store, by a worker that has nothing to do
SLOWER = 3                      # after IDLE, so many times IDLE more, to find bytes that change by themselves more slowly
CRASH = "C64RE_EXPLORE_CRASH"   # for the tests: "point:count" makes a worker end at that point of its count-th job, once


class ExploreError(G64Error):
    """The exploration cannot go on like this; the message says why."""


class PluginError(ExploreError):
    """The plug-in is wrong, or one of its functions failed."""


class Unsettled(ExploreError):
    """The game did not settle within the limit. `frames` says after how many frames it was given up."""

    def __init__(self, message, frames=None, late=False):
        super().__init__(message)
        self.frames, self.late = frames, late


# ---------------------------------------------------------------------------------------------------- the plug-in

def _ranges(name, value, path):
    if isinstance(value, str) or not isinstance(value, (list, tuple)):
        raise PluginError(f"{path}: {name} must be a list of ranges, such as [\"cf00-cfff\"]")
    result = []
    for item in value:
        try:
            first, last = address_range(item) if isinstance(item, str) else (int(item[0]), int(item[1]))
        except (ValueError, TypeError, IndexError, argparse.ArgumentTypeError) as error:
            raise PluginError(f"{path}: {name}: not a range: {item!r} ({error})") from None
        if not 0 <= first <= last < SIZE:
            raise PluginError(f"{path}: {name}: not a range of addresses: {item!r}")
        result.append((first, last))
    return result


@dataclasses.dataclass
class Game:
    """A plug-in, loaded and checked."""
    path: str
    digest: str
    module: object
    actions: dict
    state: list
    ignore: list
    idle: int
    settle_limit: int
    start_limit: int
    model: str

    def call(self, name, *arguments):
        """Call a function of the plug-in; whatever goes wrong in it is a PluginError."""
        try:
            return getattr(self.module, name)(*arguments)
        except (ExploreError, EmulatorError):
            raise
        except Exception as error:
            place = traceback.extract_tb(error.__traceback__)[-1]
            raise PluginError(f"{self.path}: {name}() failed, at line {place.lineno} of {os.path.basename(place.filename)}: "
                              f"{type(error).__name__}: {error}") from None

    def has(self, name):
        return callable(getattr(self.module, name, None))

    def action_names(self, memory):
        if not self.has("actions"):
            return list(self.actions)
        names = self.call("actions", memory)
        if isinstance(names, str) or not all(isinstance(name, str) for name in names or ()):
            raise PluginError(f"{self.path}: actions() must return a list of names, not {names!r}")
        unknown = [name for name in names if name not in self.actions]
        if unknown:
            raise PluginError(f"{self.path}: actions() returned {', '.join(map(repr, unknown))}, which is not in ACTIONS")
        return list(dict.fromkeys(names))

    def describe(self, memory):
        if not self.has("describe"):
            return ""
        text = self.call("describe", memory)
        if not isinstance(text, str):
            raise PluginError(f"{self.path}: describe() must return a text, not {text!r}")
        return text


def load_game(path, sha256=None):
    """Load a plug-in and check it. Every fault is a PluginError that says what is wrong. With `sha256`, a file that has
    another one is refused and not run."""
    path = os.path.abspath(path)
    try:
        with open(path, "rb") as file:
            source = file.read()
    except OSError as error:
        raise PluginError(f"{path}: the plug-in cannot be read: {error.strerror}") from None
    digest = hashlib.sha256(source).hexdigest()
    if sha256 is not None and digest != sha256:
        raise ExploreError(f"{path}: the plug-in changed since this exploration began; explore into a new folder")
    spec = importlib.util.spec_from_file_location(f"c64re_plugin_{digest[:12]}", path)
    module = importlib.util.module_from_spec(spec)
    try:
        exec(spec.loader.source_to_code(source, path), module.__dict__)     # what was read above, not a compiled copy
    except SyntaxError as error:
        raise PluginError(f"{path}: line {error.lineno}: {error.msg}") from None
    except Exception as error:
        place = traceback.extract_tb(error.__traceback__)[-1]
        raise PluginError(f"{path}: loading it failed, at line {place.lineno}: {type(error).__name__}: {error}") from None
    missing = [name for name in ("start", "ACTIONS", "STATE", "settled") if not hasattr(module, name)]
    if missing:
        raise PluginError(f"{path}: the plug-in has no {', '.join(missing)}; examples/maze.py shows what each is")
    for name in ("start", "settled", "actions", "describe", "disks"):
        if hasattr(module, name) and not callable(getattr(module, name)):
            raise PluginError(f"{path}: {name} must be a function")
    actions = module.ACTIONS
    if not isinstance(actions, dict) or not actions:
        raise PluginError(f"{path}: ACTIONS must be a dict of names and functions, and not empty")
    for name, function in actions.items():
        if not isinstance(name, str) or not name or not name.isprintable() or name != name.strip():
            raise PluginError(f"{path}: ACTIONS: {name!r} cannot be the name of an action")
        if not callable(function):
            raise PluginError(f"{path}: ACTIONS: {name} is not a function")
    numbers = {}
    for name, default, least in (("IDLE", 0, 0), ("SETTLE_LIMIT", 600, 1), ("START_LIMIT", 20000, 1)):
        value = getattr(module, name, default)
        if not isinstance(value, int) or isinstance(value, bool) or value < least:
            raise PluginError(f"{path}: {name} must be a whole number of frames, at least {least}")
        numbers[name] = value
    model = getattr(module, "MODEL", None)
    if model not in (None, "ntsc", "pal"):
        raise PluginError(f"{path}: MODEL must be \"ntsc\" or \"pal\"")
    state = _ranges("STATE", module.STATE, path)
    if not state:
        raise PluginError(f"{path}: STATE has no range")
    return Game(path, digest, module, dict(actions), state, _ranges("IGNORE", getattr(module, "IGNORE", []), path),
                numbers["IDLE"], numbers["SETTLE_LIMIT"], numbers["START_LIMIT"], model)


# ---------------------------------------------------------------------------------------------------- playing

class Play:
    """What a plug-in plays the game with: start() and every action get one. Everything that it presses, and when, is
    written down in `events`, as (frame, action, words) of c64re.inputs, the frame counted from the beginning of this Play,
    so that it can be played again from an input script. Look at the machine through `emulator`, but do not change it, nor
    run it yourself: use run() and wait()."""

    def __init__(self, emulator=None, disks=None, config=None, deadline=None):
        self._emulator, self._config, self._disk = emulator, config, None
        self.disks = dict(disks or {})
        self.events, self.frames = [], 0
        self.deadline = deadline                # time.time() after which wait() gives up: the job would be stopped

    @property
    def emulator(self):
        """The emulator. A Play for start() makes it at the first use, with the disk that was inserted at frame 0."""
        if self._emulator is None:
            self._emulator = Emulator(self._config, self._disk)
        return self._emulator

    @staticmethod
    def _check(check, *words):
        try:
            check(*words)
        except ReplayError as error:
            raise PluginError(str(error)) from None

    def _event(self, action, *words):
        self.events.append((self.frames, action, [str(word) for word in words]))

    def press(self, *keys):
        self._check(Script._check_keys, *keys)
        self.emulator.press(*keys)
        self._event("press", *keys)

    def release(self, *keys):
        self._check(Script._check_keys, *keys)
        self.emulator.release(*keys)
        self._event("release", *keys)

    def tap(self, *keys, hold=3, after=3):
        """Press keys together for `hold` frames, then let go and run `after` frames."""
        if hold < 1 or after < 0:
            raise PluginError("tap(): hold must be at least 1 frame, and after not below 0")
        self.press(*keys)
        self.run(hold)
        self.release(*keys)
        self.run(after)

    def type(self, text, hold=3, after=3):
        """Type a text, as c64re.emulator does it; "\\n" is RETURN."""
        for keys in keys_for(text):
            self.tap(*keys, hold=hold, after=after)

    def joystick(self, *directions, port=2):
        """Hold the joystick in a position until the next call; without directions, let go."""
        self._check(Script._check_joystick, str(port), *directions)
        self.emulator.joystick(*directions, port=port)
        self._event("joystick", port, *directions)

    def insert(self, name, unit=8):
        """Put a disk that disks() named into a drive. At the very beginning of start(), it is there at power-on."""
        if name not in self.disks:
            raise PluginError(f"insert(): there is no disk with the name {name!r}; disks() names {', '.join(self.disks) or 'none'}")
        if self._emulator is None and self.frames == 0 and unit == 8 and self._disk is None:
            self._disk = self.disks[name]
        elif self.frames == 0 and self._config is not None:
            raise PluginError("insert(): a disk for drive 8 at power-on must be inserted before anything else; others "
                              "after a frame has run")
        else:
            self.emulator.attach(self.disks[name], unit)
        self._event("insert", name, *([unit] if unit != 8 else []))

    def eject(self, unit=8):
        self.emulator.detach(unit)
        self._event("eject", *([unit] if unit != 8 else []))

    def run(self, frames=1):
        """Run so many frames."""
        if not isinstance(frames, int) or frames < 1:
            raise PluginError(f"run(): not a number of frames: {frames!r}")
        ended = self.emulator.run(frames)
        if ended.reason != "frames":
            raise EmulatorError(f"the run ended at ${ended.pc:04x}, by {ended.reason}")
        self.frames += frames

    def wait(self, condition, limit):
        """Run frame by frame until condition(emulator) is true, at most `limit` frames; it is first asked before any frame
        runs. Returns how many frames it took. Unsettled if the condition did not come true."""
        for waited in range(limit + 1):
            if condition(self.emulator):
                return waited
            if self.deadline is not None and time.time() > self.deadline:
                raise Unsettled(f"not settled after {count_of(waited, 'frame')}, when the time of the job was nearly over",
                                waited, late=True)
            if waited < limit:
                self.run(1)
        raise Unsettled(f"not settled after {count_of(limit, 'frame')}", limit)


def _read_state(emulator, ranges, ignored):
    """The 64 KB of RAM, and the bytes of a state with those that are ignored set to 0."""
    memory = emulator.memory()
    data = bytearray(b"".join(memory[first:last + 1] for first, last in ranges))
    for at in ignored:
        data[at] = 0
    return memory, bytes(data)


def _key(data):
    return hashlib.sha256(data).hexdigest()[:24]


def _positions(ranges, addresses):
    """The places in the bytes of a state of these addresses."""
    places, offset = [], 0
    for first, last in ranges:
        places += [offset + address - first for address in addresses if first <= address <= last]
        offset += last - first + 1
    return sorted(set(places))


# ---------------------------------------------------------------------------------------------------- the store

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS states(id INTEGER PRIMARY KEY, key TEXT NOT NULL UNIQUE, data BLOB NOT NULL, label TEXT NOT NULL,
    depth INTEGER NOT NULL, via INTEGER, frames INTEGER NOT NULL, snapshot TEXT, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS jobs(id INTEGER PRIMARY KEY, state INTEGER, action TEXT NOT NULL, depth INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending', worker INTEGER, token TEXT, started REAL, tries INTEGER NOT NULL DEFAULT 0,
    error TEXT, UNIQUE(state, action));
CREATE INDEX IF NOT EXISTS waiting ON jobs(status, depth, id);
CREATE TABLE IF NOT EXISTS moves(job INTEGER PRIMARY KEY, source INTEGER, action TEXT NOT NULL, target INTEGER,
    result TEXT NOT NULL, frames INTEGER, events TEXT, seconds REAL, worker INTEGER, error TEXT);
"""


# The names that the explorer gives to snapshots: that of the first state, and those of _found_state()
SNAPSHOT = re.compile(r"start\.vsf|[0-9a-f]{24}-[0-9]+\.vsf")


def _check_folder(folder):
    """Refuse a store whose files are not all its own, before any is opened: the explorer writes into these folders and
    removes files there, which through a link would be files elsewhere."""
    def mode(path):
        try:
            return os.lstat(path).st_mode
        except FileNotFoundError:               # not there, or another worker has just removed it
            return None
    journal = os.path.join(folder, "explore.db-journal")
    if mode(journal) is not None:               # it can name a file that SQLite then deletes
        raise ExploreError(f"{journal}: a journal that SQLite would carry out; the explorer leaves one only when it is "
                           f"stopped while it makes a store, so this store is not used")
    files = [os.path.join(folder, name) for name in ("explore.db", "explore.db-wal", "explore.db-shm")]
    for name in ("states", "work", "logs"):
        path = os.path.join(folder, name)
        found = mode(path)
        if found is None:
            continue
        if not stat.S_ISDIR(found):
            raise ExploreError(f"{path}: a link, or not a folder, so this store is not used")
        if name != "work":                      # nothing that was left in there is used again
            files += [os.path.join(path, inside) for inside in os.listdir(path)]
    for path in files:
        found = mode(path)
        if found is not None and not stat.S_ISREG(found):
            raise ExploreError(f"{path}: a link, or not an ordinary file, so this store is not used")


def _tables(db):
    return sorted(db.execute("SELECT type, name, tbl_name, coalesce(sql, '') FROM sqlite_master").fetchall())


class Store:
    """The SQLite file of an exploration, with what workers and the supervisor do with it."""

    def __init__(self, folder):
        self.folder = os.path.abspath(folder)
        path = os.path.join(self.folder, "explore.db")
        if not os.path.isfile(path):
            raise ExploreError(f"{self.folder}: not the folder of an exploration")
        _check_folder(self.folder)
        self.db = sqlite3.connect(path, timeout=60, isolation_level=None)
        try:
            self._check()
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=FULL")
            self.db.execute("PRAGMA busy_timeout=60000")
        except BaseException:
            self.db.close()
            raise

    def _check(self):
        """Read the meta table, and refuse a store that this module did not write like this: a trigger could change what is
        written, and the name of a snapshot could be that of any file."""
        with contextlib.closing(sqlite3.connect(":memory:")) as fresh:
            fresh.executescript(SCHEMA)
            expected = _tables(fresh)
        if _tables(self.db) != expected:
            raise ExploreError(f"{self.folder}: its SQLite file does not have the tables of an exploration, or has more than "
                               f"these, so this store is not used")
        self.meta = dict(self.db.execute("SELECT name, value FROM meta"))
        if self.meta.get("format") != str(FORMAT):
            raise ExploreError(f"{self.folder}: an exploration of another format, {self.meta.get('format')}")
        for name, in self.db.execute("SELECT snapshot FROM states WHERE snapshot IS NOT NULL"):
            _snapshot_path(self.folder, name)

    @classmethod
    def create(cls, folder, entries):
        os.makedirs(folder, exist_ok=True)
        db = sqlite3.connect(os.path.join(folder, "explore.db"), isolation_level=None)
        try:
            db.executescript(SCHEMA)
            db.execute("BEGIN IMMEDIATE")
            db.executemany("INSERT INTO meta VALUES(?, ?)", [("format", str(FORMAT)), *entries.items()])
            db.execute("INSERT INTO jobs(state, action, depth) VALUES(NULL, ?, 0)", (START,))
            db.execute("COMMIT")
        finally:
            db.close()
        return cls(folder)

    def close(self):
        self.db.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def set_meta(self, name, value):
        self.db.execute("INSERT OR REPLACE INTO meta VALUES(?, ?)", (name, value))
        self.meta[name] = value

    def stop_reason(self):
        return self.value("stop") or None

    def count(self, what):
        queries = {"states": "SELECT count(*) FROM states", "moves": "SELECT count(*) FROM moves",
                   "pending": "SELECT count(*) FROM jobs WHERE status='pending'",
                   "running": "SELECT count(*) FROM jobs WHERE status='running'",
                   "failed": "SELECT count(*) FROM jobs WHERE status='failed'",
                   "unsettled": "SELECT count(*) FROM moves WHERE result='unsettled'"}
        return self.db.execute(queries[what]).fetchone()[0]

    def claim(self, worker):
        """Take the next job, breadth first: (id, state, action, token), or None. No job is given out while a job of a
        lower depth is still running, which could find one of its states by a shorter path."""
        self.db.execute("BEGIN IMMEDIATE")
        try:
            row = self.db.execute("SELECT id, state, action FROM jobs WHERE status='pending' AND depth <= "
                                  "coalesce((SELECT min(depth) FROM jobs WHERE status='running'), depth) "
                                  "ORDER BY depth, id LIMIT 1").fetchone()
            token = secrets.token_hex(8)
            if row:
                self.db.execute("UPDATE jobs SET status='running', worker=?, token=?, started=?, tries=tries+1 WHERE id=?",
                                (worker, token, time.time(), row[0]))
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        return (*row, token) if row else None

    def _ours(self, job, token):
        row = self.db.execute("SELECT status, token FROM jobs WHERE id=?", (job,)).fetchone()
        return row == ("running", token)

    def give_back(self, job, token, error, tries_count=True):
        """A job that could not be done goes back to the queue, or fails after TRIES tries."""
        self.db.execute("BEGIN IMMEDIATE")
        try:
            if self._ours(job, token):
                self._fail_or_wait(f"id={int(job)}", error, tries_count)
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def _fail_or_wait(self, where, error, tries_count=True):
        """Inside a transaction: the running jobs that `where` selects go back to the queue or fail."""
        if not tries_count:
            self.db.execute(f"UPDATE jobs SET tries=tries-1 WHERE status='running' AND {where}")
        failing = self.db.execute(f"SELECT id, state, action FROM jobs WHERE status='running' AND tries>=? AND {where}",
                                  (TRIES,)).fetchall()
        for job, state, action in failing:
            if action != START:                 # the start is no move
                self.db.execute("INSERT OR REPLACE INTO moves(job, source, action, result, error) VALUES(?, ?, ?, 'failed', "
                                "?)", (job, state, action, error))
        self.db.execute(f"UPDATE jobs SET status=CASE WHEN tries>=? THEN 'failed' ELSE 'pending' END, error=?, token=NULL "
                        f"WHERE status='running' AND {where}", (TRIES, error))

    def give_back_all(self, worker, error):
        """The jobs of a worker that ended or was stopped."""
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self._fail_or_wait(f"worker={int(worker)}", error)
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def state(self, number):
        row = self.db.execute("SELECT id, key, data, label, depth, via, frames, snapshot FROM states WHERE id=?",
                              (number,)).fetchone()
        if row is None:
            raise ExploreError(f"there is no state {number}")
        return row

    def known(self, key):
        row = self.db.execute("SELECT id FROM states WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def finish(self, job, token, found, crash=None):
        """Write what a job found, in one transaction. `found` is a dict: source, action, result ("new", "same",
        "unsettled"), key, data, label, actions, snapshot, frames, events, seconds, worker. Returns the result written, or
        "lost" if the job is no longer this worker's, or "limit" if a new state would be one too many."""
        db = self.db
        db.execute("BEGIN IMMEDIATE")
        try:
            if not self._ours(job, token):
                db.execute("ROLLBACK")
                return "lost"
            result, target = found["result"], None
            if result == "new":
                target = self.known(found["key"])
                if target is not None:
                    result = "known" if target != found["source"] else "same"
                else:
                    limit = int(self.meta.get("max_states") or 0)
                    if limit and self.count("states") >= limit:
                        self._fail_or_wait(f"id={int(job)}", None, tries_count=False)
                        db.execute("INSERT OR REPLACE INTO meta VALUES('stop', ?)",
                                   (f"the limit of {count_of(limit, 'state')} is reached",))
                        db.execute("COMMIT")
                        return "limit"
                    if found["source"] is None:
                        depth, frames = 0, found["frames"]
                    else:
                        depth, frames = db.execute("SELECT depth + 1, frames FROM states WHERE id=?",
                                                   (found["source"],)).fetchone()
                        frames += found["frames"]
                    target = db.execute("INSERT INTO states(key, data, label, depth, via, frames, snapshot, created) "
                                        "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                                        (found["key"], found["data"], found["label"], depth,
                                         None if found["source"] is None else job, frames, found["snapshot"],
                                         time.time())).lastrowid
                    db.executemany("INSERT OR IGNORE INTO jobs(state, action, depth) VALUES(?, ?, ?)",
                                   [(target, action, depth + 1) for action in found["actions"]])
            elif result == "same":
                target = found["source"]
            if found["source"] is not None:
                db.execute("INSERT OR REPLACE INTO moves VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
                           (job, found["source"], found["action"], target, result, found["frames"],
                            json.dumps(found["events"]), found["seconds"], found["worker"]))
            for name, value in found.get("meta", {}).items():
                db.execute("INSERT OR REPLACE INTO meta VALUES(?, ?)", (name, value))
            db.execute("UPDATE jobs SET status='done', error=NULL WHERE id=?", (job,))
            if crash:
                crash("inside")
            db.execute("COMMIT")
            self.meta.update(found.get("meta", {}))
            return result
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise

    def done_with(self, state):
        """Remove the snapshot of a state if none of its jobs is left."""
        row = self.db.execute("SELECT snapshot FROM states s WHERE id=? AND snapshot IS NOT NULL AND NOT EXISTS("
                              "SELECT 1 FROM jobs j WHERE j.state=s.id AND j.status IN ('pending', 'running'))",
                              (state,)).fetchone()
        if row:
            self.drop_snapshot(state, row[0])

    def value(self, name):
        """A value of the meta table as it is now, also if another process changed it."""
        row = self.db.execute("SELECT value FROM meta WHERE name=?", (name,)).fetchone()
        return row[0] if row else None

    def finished_snapshots(self):
        """Snapshots of states that have no job left to do, which are no longer needed."""
        return self.db.execute("SELECT id, snapshot FROM states s WHERE snapshot IS NOT NULL AND NOT EXISTS("
                               "SELECT 1 FROM jobs j WHERE j.state=s.id AND j.status IN ('pending', 'running'))").fetchall()

    def drop_snapshot(self, state, name):
        _remove_snapshot(self.folder, name)
        self.db.execute("UPDATE states SET snapshot=NULL WHERE id=?", (state,))


def _snapshot_path(folder, name):
    """The path of a snapshot. Its name may come from a store of someone else: only one that the explorer gives is taken."""
    if not isinstance(name, str) or not SNAPSHOT.fullmatch(name):
        raise ExploreError(f"{folder}: {name!r} is not the name of a snapshot of an exploration, so this store is not used")
    return os.path.join(folder, "states", name)


def _remove_snapshot(folder, name):
    for path in (_snapshot_path(folder, name), _snapshot_path(folder, name) + ".json"):
        try:
            os.remove(path)
        except FileNotFoundError:
            pass


def _disks(store):
    """The disks that the store names, {name: path}. Each may be anywhere, as the plug-in said, but a store of someone else
    could name any file: what is there must be a G64 image, or it is not read further. One that is not there is an error
    only when it is needed."""
    disks = json.loads(store.meta["disks"])
    if not isinstance(disks, dict) or not all(isinstance(path, str) for path in disks.values()):
        raise ExploreError(f"{store.folder}: its list of disks is damaged")
    for name, path in disks.items():
        if os.path.lexists(path) and not _is_g64(path):
            raise ExploreError(f"{store.folder}: its disk {name!r} is {path}, which is not a G64 disk image")
    return disks


def _is_g64(path):
    try:
        return read_input(path, MAX_FILE_SIZE)[0].startswith(SIGNATURE)
    except (G64Error, OSError, ValueError):
        return False


# ---------------------------------------------------------------------------------------------------- a worker

def _config(store, path):
    config = Config.load(path)
    return dataclasses.replace(config, model=store.meta["model"], folder=os.path.join(store.folder, "work"))


class _Crash:
    """For the tests: ends the process at a point of its count-th job, once; a file in the store remembers that it did."""

    def __init__(self, folder):
        self.point, _, count = os.environ[CRASH].partition(":")
        self.count, self.jobs, self.folder = int(count or 1), 0, folder

    def __call__(self, point):
        marker = os.path.join(self.folder, f"crashed-{point}")
        if point == self.point and self.jobs == self.count and not os.path.exists(marker):
            open(marker, "w").close()
            os._exit(9)


def work(folder, slot, config, plugin, sha256):
    """One worker: take jobs from the store and do them with one emulator, until there is none or it is told to stop. The
    paths of the config and the plug-in, and the sha256 of the plug-in, come from the supervisor, which has them from the
    user: those in the store are only a note of what was used, and run nothing."""
    store = Store(folder)
    game = load_game(plugin, sha256)
    config = _config(store, config)
    disks = _disks(store)
    stopping = threading.Event()

    def listen():
        for line in sys.stdin:
            if line.strip() == "stop":
                stopping.set()
        os._exit(0)             # the supervisor has gone: end at once; the keeper ends the emulator
    threading.Thread(target=listen, daemon=True).start()
    crash = _Crash(store.folder) if os.environ.get(CRASH) else None
    emulator = None
    try:
        while not stopping.is_set() and not store.stop_reason():
            claimed = store.claim(slot)
            if claimed is None:
                time.sleep(POLL)
                continue
            job, state, action, token = claimed
            if crash:
                crash.jobs += 1
                crash("claimed")
            began = time.time()
            try:
                if action == START:
                    if emulator:
                        emulator.stop()
                    limit = store.value("job_limit")
                    emulator, found = _do_start(store, game, config, disks, crash, float(limit) if limit else None)
                else:
                    emulator = emulator or Emulator(config)
                    found = _do_move(store, game, emulator, disks, state, action, job, crash)
                found.update(seconds=round(time.time() - began, 3), worker=slot)
                written = store.finish(job, token, found, crash)
                if written in ("lost", "known", "same", "limit") and found.get("snapshot"):
                    _remove_snapshot(store.folder, found["snapshot"])
                crash and crash("committed")
                if state is not None:
                    store.done_with(state)
            except PluginError as error:
                store.give_back(job, token, str(error), tries_count=False)
                store.set_meta("fault", str(error))
                store.set_meta("stop", "the plug-in failed")
                raise
            except (EmulatorError, OSError) as error:
                print(f"job {job} ({action or 'start'} from state {state}): {error}", flush=True)
                store.give_back(job, token, f"{type(error).__name__}: {error}")
                if emulator:
                    emulator.stop()
                emulator = None
    finally:
        if emulator:
            emulator.stop()
        store.close()


def _settle(play, game, limit):
    try:
        play.wait(lambda emulator: game.call("settled", emulator), limit)
        return True
    except Unsettled as error:
        return error


def _check_by_hand(game, emulator, what):
    if emulator.changed_by_hand is not False:
        raise PluginError(f"{game.path}: {what} changed the machine by hand, so that the path could not be played again "
                          f"from an input script; use only the methods of the Play")


def _found_state(store, game, emulator, ranges, ignored, job, crash):
    """Read the state where the emulator stands; keep a snapshot if it is new."""
    memory, data = _read_state(emulator, ranges, ignored)
    key = _key(data)
    found = {"key": key, "data": data, "label": "", "actions": [], "snapshot": None}
    if store.known(key) is None:
        found["label"] = game.describe(memory)
        found["actions"] = game.action_names(memory)
        found["snapshot"] = f"{key}-{job}.vsf"
        os.makedirs(os.path.join(store.folder, "states"), exist_ok=True)
        emulator.save(_snapshot_path(store.folder, found["snapshot"]), f"state {key}", overwrite=True)
        crash and crash("saved")
    return found


def _do_start(store, game, config, disks, crash, job_limit=None):
    # The start must end before the supervisor stops its job, so that a game that never settles is said to be one, and
    # the job is not tried again and again
    play = Play(disks=disks, config=config, deadline=time.time() + 0.9 * job_limit if job_limit else None)
    try:
        try:
            game.call("start", play)
            _check_by_hand(game, play.emulator, "start()")
            settled = _settle(play, game, game.start_limit)
        except Unsettled as error:
            if error.late:
                raise PluginError(f"{game.path}: start() did not end within the --job-limit of {job_limit:g} seconds: a "
                                  f"wait() in it had waited {count_of(error.frames, 'frame')}; give a larger --job-limit")
            raise PluginError(f"{game.path}: a wait() in start() came to its limit: {error}") from None
    except BaseException:
        if play._emulator:
            play._emulator.stop()
        raise
    emulator = play.emulator
    if settled is not True:
        within = f"START_LIMIT, {count_of(game.start_limit, 'frame')}" if settled.frames == game.start_limit else \
            (f"{count_of(settled.frames, 'frame')}, as the job had nearly taken the --job-limit of {job_limit:g} seconds; "
             f"START_LIMIT is {count_of(game.start_limit, 'frame')}")
        raise PluginError(f"{game.path}: the game never settled after start(): settled() was not true within {within}")
    crash and crash("played")
    start = {"events": play.events, "frames": play.frames}
    ranges = json.loads(store.meta["state"])
    memory, data = _read_state(emulator, ranges, ())
    label, actions = game.describe(memory), game.action_names(memory)
    os.makedirs(os.path.join(store.folder, "states"), exist_ok=True)
    emulator.save(_snapshot_path(store.folder, "start.vsf"), "the first state", overwrite=True)
    crash and crash("saved")
    ignore = set(json.loads(store.meta["ignore"]))
    if game.idle:
        # bytes that change while the game waits, such as a clock, do not count; the snapshot is from before
        play.run(game.idle)
        _, after = _read_state(emulator, ranges, ())
        addresses = [address for first, last in ranges for address in range(first, last + 1)]
        ignore |= {address for address, one, other in zip(addresses, data, after) if one != other}
        # then three times as long: a byte that changes only now, such as a slow clock, is not ignored, but named
        play.run(SLOWER * game.idle)
        _, later = _read_state(emulator, ranges, ())
        slow = [address for address, one, other in zip(addresses, after, later) if one != other and address not in ignore]
    else:
        slow = []
    ignore = sorted(ignore)
    data = bytearray(data)
    for at in _positions(ranges, ignore):
        data[at] = 0
    return emulator, {"source": None, "action": START, "result": "new", "key": _key(bytes(data)), "data": bytes(data),
                      "label": label, "actions": actions, "snapshot": "start.vsf", "frames": start["frames"],
                      "events": start["events"], "meta": {"start": json.dumps(start), "ignore": json.dumps(ignore),
                                                          "slow": json.dumps(slow), "idle": str(game.idle)}}


def _do_move(store, game, emulator, disks, state, action, job, crash):
    number, key, _, _, _, _, _, snapshot = store.state(state)
    if snapshot is None:
        raise ExploreError(f"state {number} has no snapshot any more")
    emulator.load(_snapshot_path(store.folder, snapshot))
    play = Play(emulator, disks)
    try:
        game.actions[action](play)
        _check_by_hand(game, emulator, f"the action {action!r}")
        settled = _settle(play, game, game.settle_limit) is True
    except Unsettled:                       # a wait() of the action itself
        settled = False
    except (ExploreError, EmulatorError):
        raise
    except Exception as error:
        place = traceback.extract_tb(error.__traceback__)[-1]
        raise PluginError(f"{game.path}: the action {action!r} failed, at line {place.lineno}: "
                          f"{type(error).__name__}: {error}") from None
    crash and crash("played")
    found = {"source": number, "action": action, "frames": play.frames, "events": play.events}
    if not settled:
        found.update(result="unsettled", key=None, snapshot=None)
        return found
    ranges = json.loads(store.meta["state"])
    ignored = _positions(ranges, json.loads(store.value("ignore")))
    found.update(_found_state(store, game, emulator, ranges, ignored, job, crash), result="new")
    if found["key"] == key:
        found["result"] = "same"
    return found


# ---------------------------------------------------------------------------------------------------- the supervisor

@dataclasses.dataclass
class Limits:
    """When an exploration stops by itself. Memory and disk in MB."""
    states: int = 100_000       # states at most
    seconds: float = None       # for the whole run
    memory: int = 500           # the computer must keep at least so much memory free
    disk: int = 1000            # and so much room on the disk of the store
    store: float = None         # the store may take at most so much
    job: float = 300            # seconds for one job; a worker that takes longer is stopped and the job tried again


@dataclasses.dataclass
class Summary:
    states: int
    moves: int
    pending: int
    failed: int
    unsettled: int
    reason: str                 # why it ended
    finished: bool              # every job is done
    warning: str = ""           # bytes that changed by themselves, later than IDLE


def _free_memory():
    """MB of memory available, or None where that is not known."""
    try:
        with open("/proc/meminfo", encoding="ascii") as file:
            for line in file:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except OSError:
        pass
    return None


def _size(folder):
    total = 0
    for root, _, files in os.walk(folder):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                pass
    return total


def _resources(folder, limits):
    """What is short, or None."""
    free = _free_memory()
    if free is not None and free < limits.memory:
        return f"only {free} MB of memory are free, and the limit is {limits.memory} MB"
    disk = shutil.disk_usage(folder).free // (1 << 20)
    if disk < limits.disk:
        return f"only {disk} MB are free on the disk, and the limit is {limits.disk} MB"
    if limits.store is not None:
        size = _size(folder) / (1 << 20)
        if size > limits.store:
            return f"the store takes {size:.1f} MB, and the limit is {limits.store:g} MB"
    return None


def _open(config_path, plugin_path, folder):
    """Check the plug-in and the config, and make or open the store."""
    store = Store(folder) if os.path.exists(os.path.join(folder, "explore.db")) else None
    try:
        game = load_game(plugin_path, store.meta["plugin_sha256"] if store else None)
        config = Config.load(config_path)
        if game.model and game.model != config.model:
            raise PluginError(f"{game.path}: the game needs {game.model}, and {config_path} gives {config.model}")
        if store:
            if store.meta["model"] != config.model:
                raise ExploreError(f"{folder}: explored with {store.meta['model']}, and {config_path} gives {config.model}")
            _disks(store)
            store.set_meta("config", os.path.abspath(config_path))
            store.set_meta("plugin", game.path)
            return game, store
    except BaseException:
        if store:
            store.close()
        raise
    if os.path.exists(folder) and os.listdir(folder):
        raise ExploreError(f"{folder}: is not empty, and not an exploration")
    os.makedirs(os.path.join(folder, "disks"), exist_ok=True)
    disks = {}
    if game.has("disks"):
        disks = game.call("disks", os.path.join(os.path.abspath(folder), "disks"))
        if not isinstance(disks, dict) or not all(isinstance(name, str) and os.path.isfile(path) for name, path in disks.items()):
            raise PluginError(f"{game.path}: disks() must return {{name: path}} of files that exist, not {disks!r}")
        disks = {name: os.path.abspath(path) for name, path in disks.items()}
        for path in disks.values():
            if not _is_g64(path):
                raise PluginError(f"{game.path}: disks(): {path} is not a G64 disk image")
    ignore = sorted({address for first, last in game.ignore for address in range(first, last + 1)})
    return game, Store.create(folder, {
        "plugin": game.path, "plugin_sha256": game.digest, "config": os.path.abspath(config_path), "model": config.model,
        "state": json.dumps(game.state), "ignore": json.dumps(ignore), "disks": json.dumps(disks),
        "created": time.strftime("%Y-%m-%d %H:%M:%S")})


def explore(config, plugin, folder, workers=2, limits=None, say=print):
    """Explore, or go on with an exploration in `folder` that was stopped or crashed. `config` is the config file of
    c64re.emulator, `plugin` the plug-in file. Returns a Summary; `say` gets a line now and then."""
    limits = limits or Limits()
    if workers < 1:
        raise ExploreError("there must be at least one worker")
    game, store = _open(config, plugin, folder)
    folder, config = store.folder, os.path.abspath(config)
    processes, logs = {}, []
    try:
        store.db.execute("BEGIN IMMEDIATE")
        store._fail_or_wait("1", "the exploration was interrupted", tries_count=False)
        store.db.execute("COMMIT")
        store.set_meta("max_states", str(limits.states))
        store.set_meta("job_limit", str(limits.job))
        store.set_meta("stop", "")
        store.set_meta("fault", "")
        _clean_snapshots(store)
        os.makedirs(os.path.join(folder, "logs"), exist_ok=True)
        began, restarts, reason = time.time(), 0, None
        if not store.count("pending"):
            reason = _done(store)
        elif limits.states and store.count("states") >= limits.states:
            reason = f"the limit of {count_of(limits.states, 'state')} is reached"
        else:
            reason = _resources(folder, limits)
        if reason:
            return _summary(store, reason)

        environment = dict(os.environ, PYTHONPATH=os.pathsep.join(
            [os.path.dirname(os.path.dirname(os.path.abspath(__file__))), os.environ.get("PYTHONPATH", "")]))

        def spawn(slot):
            log = open(os.path.join(folder, "logs", f"worker-{slot}.log"), "ab")
            logs.append(log)
            processes[slot] = subprocess.Popen([sys.executable, "-m", "c64re.explore", "_worker", folder, str(slot),
                                                config, game.path, game.digest],
                                               stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT,
                                               env=environment, start_new_session=True)
        for slot in range(workers):
            spawn(slot)
        last_said, done_before, checked = 0, store.count("moves"), 0
        while True:
            time.sleep(POLL)
            now = time.time()
            reason = store.stop_reason()
            if reason:
                break
            pending, running = store.count("pending"), store.count("running")
            if not pending and not running:
                reason = _done(store)
                break
            if limits.seconds is not None and now - began > limits.seconds:
                reason = f"the limit of {limits.seconds:g} seconds is reached"
                break
            if now - checked > 2:
                checked, reason = now, _resources(folder, limits)
                if reason:
                    break
            for slot, process in list(processes.items()):
                if process.poll() is not None:
                    _kill(process)
                    store.give_back_all(slot, f"the worker ended with status {process.returncode}")
                    done = store.count("moves")
                    restarts = 0 if done > done_before else restarts + 1
                    done_before = done
                    if restarts > 3 * workers:
                        reason = f"the workers keep ending; see {os.path.join(folder, 'logs')}"
                        break
                    spawn(slot)
            if reason:
                break
            for job, slot in store.db.execute("SELECT id, worker FROM jobs WHERE status='running' AND started<?",
                                              (now - limits.job,)).fetchall():
                say(f"job {job} takes longer than {limits.job:g} seconds: worker {slot} is stopped")
                _kill(processes.get(slot))
                store.give_back_all(slot, f"it took longer than {limits.job:g} seconds")
                spawn(slot)
            if now - last_said > 10:
                last_said = now
                say(f"{count_of(store.count('states'), 'state')}, {count_of(store.count('moves'), 'move')}, "
                    f"{pending} jobs waiting, {running} running")
        _stop(processes, limits.job)
        for slot in processes:
            store.give_back_all(slot, "the worker was stopped")
        if store.value("fault"):
            raise PluginError(store.value("fault"))
        return _summary(store, reason)
    except KeyboardInterrupt:
        _stop(processes, 10)
        for slot in processes:
            store.give_back_all(slot, "the worker was stopped")
        return _summary(store, "stopped by the user")
    finally:
        for process in processes.values():
            _kill(process)
        for log in logs:
            log.close()
        store.close()


def _clean_snapshots(store):
    """Remove snapshots that no state needs: of states without jobs, and of those that a crash left behind."""
    for number, name in store.finished_snapshots():
        store.drop_snapshot(number, name)
    used = {name for name, in store.db.execute("SELECT snapshot FROM states WHERE snapshot IS NOT NULL")}
    folder = os.path.join(store.folder, "states")
    for name in os.listdir(folder) if os.path.isdir(folder) else ():
        if name.removesuffix(".json") not in used:
            os.remove(os.path.join(folder, name))


def _kill(process):
    """End a worker, if it still runs, and close the pipe to it."""
    if process is None:
        return
    if process.poll() is None:
        process.kill()
        process.wait()
    try:
        process.stdin.close()
    except OSError:
        pass


def _stop(processes, patience):
    """Tell the workers to stop after their job, wait for them, and end those that do not."""
    for process in processes.values():
        if process.stdin.closed:                # it ended, and no new one took its place
            continue
        try:
            process.stdin.write(b"stop\n")
            process.stdin.flush()
        except OSError:
            pass
    end = time.time() + patience
    for process in processes.values():
        try:
            process.wait(max(0.1, end - time.time()))
        except subprocess.TimeoutExpired:
            _kill(process)


def _done(store):
    """Why a run with no job left ended."""
    failed = store.db.execute("SELECT error FROM jobs WHERE action=? AND status='failed'", (START,)).fetchone()
    if failed:
        return f"the start failed {count_of(TRIES, 'time')}, so nothing was explored; the last time: {failed[0]}"
    return "every job is done"


def _summary(store, reason):
    slow = json.loads(store.value("slow") or "[]")
    warning = (f"{', '.join(f'${address:04x}' for address in slow)} changed by itself after IDLE, {store.value('idle')} "
               f"frames, while the first state waited: if that is a clock, states that differ only in it are counted "
               f"twice; name it in IGNORE, or give a larger IDLE") if slow else ""
    return Summary(store.count("states"), store.count("moves"), store.count("pending"), store.count("failed"),
                   store.count("unsettled"), reason, not store.count("pending") and not store.count("running"), warning)


# ---------------------------------------------------------------------------------------------------- results

@dataclasses.dataclass
class State:
    id: int
    key: str
    label: str
    depth: int                  # actions from the first state, on the shortest path
    frames: int                 # frames from power-on, on that path
    data: bytes                 # the bytes of the state, with those that are ignored set to 0


@dataclasses.dataclass
class Move:
    source: int
    action: str
    target: int                 # None if it did not settle or failed
    result: str                 # new, known, same, unsettled or failed
    frames: int


@dataclasses.dataclass
class Graph:
    states: list
    moves: list
    ignored: list               # the addresses that do not count
    ranges: list                # the memory of a state


def read_graph(folder):
    store = Store(folder)
    try:
        states = [State(*row) for row in store.db.execute(
            "SELECT id, key, label, depth, frames, data FROM states ORDER BY id")]
        moves = [Move(*row) for row in store.db.execute(
            "SELECT source, action, target, result, frames FROM moves WHERE source IS NOT NULL ORDER BY source, action")]
        return Graph(states, moves, json.loads(store.meta["ignore"]), json.loads(store.meta["state"]))
    finally:
        store.close()


def _quote(text):
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def to_dot(graph, same=False):
    """The graph in the language of Graphviz: a node for each state, an arrow for each move. Moves that stay in the same
    state are left out, unless `same`; those that did not settle or failed are dashed and go to a node of their own."""
    lines = ["digraph explored {", '  node [shape=box, fontname="Helvetica"];', '  edge [fontname="Helvetica"];']
    for state in graph.states:
        lines.append(f"  s{state.id} [label={_quote(f'{state.id}: {state.label}' if state.label else str(state.id))}];")
    lost = 0
    for move in graph.moves:
        if move.result == "same" and not same:
            continue
        if move.target is None:
            lost += 1
            lines.append(f"  x{lost} [label={_quote(move.result)}, shape=plaintext];")
            lines.append(f"  s{move.source} -> x{lost} [label={_quote(move.action)}, style=dashed];")
        else:
            lines.append(f"  s{move.source} -> s{move.target} [label={_quote(move.action)}];")
    return "\n".join(lines + ["}"]) + "\n"


def to_json(graph):
    return json.dumps({"ranges": [range_text(*item) for item in graph.ranges], "ignored": [f"{at:04x}" for at in graph.ignored],
                       "states": [{"id": state.id, "key": state.key, "label": state.label, "depth": state.depth,
                                   "frames": state.frames, "data": state.data.hex()} for state in graph.states],
                       "moves": [dataclasses.asdict(move) for move in graph.moves]}, indent=1) + "\n"


def path_script(folder, state):
    """The first path to a state as an input script from power-on. Returns the Script, the disks {name: path}, and for the
    first state and after each step: (frame, the state's id, its key, the action)."""
    store = Store(folder)
    try:
        steps, number = [], state
        while True:
            row = store.state(number)
            via = row[5]
            if via is None:
                break
            source, action, events, frames = store.db.execute(
                "SELECT source, action, events, frames FROM moves WHERE job=?", (via,)).fetchone()
            steps.append((row[0], row[1], action, json.loads(events), frames))
            number = source
        first = store.state(number)
        start = json.loads(store.meta["start"])
        disks = _disks(store)
        script = Script(store.meta["model"])
        for name, path in disks.items():
            script.disk(name, path)
        for frame, action, words in start["events"]:
            script.add(frame, action, *words)
        frame = start["frames"]
        points = [(frame, first[0], first[1], None)]
        for number, key, action, events, frames in reversed(steps):
            for offset, kind, words in events:
                script.add(frame + offset, kind, *words)
            frame += frames
            points.append((frame, number, key, action))
        script.end(frame)
        return script, disks, points
    finally:
        store.close()


@dataclasses.dataclass
class PathCheck:
    state: int
    steps: int                  # actions on the path
    matched: int                # steps after which the state was the one written down
    problem: str                # None if every step matched

    def __str__(self):
        return (f"state {self.state}: {self.matched} of {count_of(self.steps, 'step')} as written down"
                + (f"; {self.problem}" if self.problem else ""))


def check_paths(config, folder, states):
    """Play the first path to each state from power-on in one emulator, without snapshots, and compare the state after each
    step with the one written down. `config` is the config file of c64re.emulator."""
    config = Config.load(config) if isinstance(config, str) else config
    store = Store(folder)
    try:
        ranges = json.loads(store.meta["state"])
        ignored = _positions(ranges, json.loads(store.meta["ignore"]))
    finally:
        store.close()
    results = []
    for state in states:
        script, disks, points = path_script(folder, state)
        matched, problem = 0, None
        with Replay(config, script, disks) as replay:
            for index, (frame, number, key, action) in enumerate(points):
                replay.play_to(frame)
                _, data = _read_state(replay.emulator, ranges, ignored)
                if _key(data) != key:
                    where = "after start()" if action is None else f"after step {index}, {action!r}"
                    problem = f"{where}, at frame {frame}, the state is not {number}"
                    break
                matched += index > 0
        results.append(PathCheck(state, len(points) - 1, matched, problem))
    return results


# ---------------------------------------------------------------------------------------------------- command line

def _state_number(store_folder, text):
    store = Store(store_folder)
    try:
        if text.isdigit():
            return store.state(int(text))[0]
        rows = store.db.execute("SELECT id FROM states WHERE key LIKE ?", (text + "%",)).fetchall()
        if len(rows) != 1:
            raise ExploreError(f"{text}: names {'no' if not rows else 'more than one'} state")
        return rows[0][0]
    finally:
        store.close()


def command_run(arguments):
    limits = Limits(arguments.max_states, arguments.max_seconds, arguments.min_memory, arguments.min_disk,
                    arguments.max_store, arguments.job_limit)
    summary = explore(arguments.config, arguments.plugin, arguments.folder, arguments.workers, limits)
    print(f"{count_of(summary.states, 'state')}, {count_of(summary.moves, 'move')} "
          f"({summary.unsettled} did not settle), {summary.failed} failed jobs, {summary.pending} waiting")
    print(f"ended: {summary.reason}" + ("" if summary.finished else "; run it again to go on"))
    if summary.warning:
        print(f"warning: {summary.warning}")


def command_status(arguments):
    store = Store(arguments.folder)
    try:
        print(f"{arguments.folder}: {store.meta['plugin']}, {store.meta['model']}")
        for what in ("states", "moves", "pending", "running", "failed", "unsettled"):
            print(f"{what}: {store.count(what)}")
        if store.stop_reason():
            print(f"stopped: {store.stop_reason()}")
        for job, action, error in store.db.execute("SELECT id, action, error FROM jobs WHERE status='failed'"):
            print(f"failed: job {job}, {action or 'start'}: {error}")
    finally:
        store.close()


def command_graph(arguments):
    graph = read_graph(arguments.folder)
    from c64re.g64 import save_new
    written = False
    if arguments.dot:
        save_new(arguments.dot, to_dot(graph, arguments.same).encode(), arguments.overwrite)
        written = True
    if arguments.json:
        save_new(arguments.json, to_json(graph).encode(), arguments.overwrite)
        written = True
    if not written:
        sys.stdout.write(to_dot(graph, arguments.same))


def command_path(arguments):
    script, _, points = path_script(arguments.folder, _state_number(arguments.folder, arguments.state))
    script.save(arguments.out, arguments.overwrite)
    print(f"{arguments.out}: {count_of(len(points) - 1, 'action')}, {count_of(script.last, 'frame')} from power-on")
    for frame, number, _, action in points:
        print(f"  frame {frame}: state {number}" + (f", after {action}" if action else ", after start()"))


def command_check(arguments):
    store = Store(arguments.folder)
    try:
        numbers = [number for number, in store.db.execute("SELECT id FROM states ORDER BY id")]
    finally:
        store.close()
    chosen = [_state_number(arguments.folder, text) for text in arguments.states]
    if arguments.random:
        chosen += random.Random(arguments.seed).sample(numbers, min(arguments.random, len(numbers)))
    if not chosen:
        raise ExploreError("name states, or give --random")
    bad = 0
    for result in check_paths(arguments.config, arguments.folder, chosen):
        print(result)
        bad += result.problem is not None
    if bad:
        raise ExploreError(f"{count_of(bad, 'path')} did not reach the state written down")


def command_worker(arguments):
    try:
        work(arguments.folder, arguments.slot, arguments.config, arguments.plugin, arguments.sha256)
    except PluginError as error:
        print(f"error: {error}", flush=True)
        sys.exit(2)


def make_parser():
    parser = argparse.ArgumentParser(
        prog="python3 -m c64re.explore",
        description="Map a game: try every action from every state, on several emulators, and keep the states and moves in "
                    "a store that survives a crash. A plug-in describes the game; see examples/maze.py.")
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def command(name, function, text):
        sub = commands.add_parser(name, help=text, description=text)
        sub.set_defaults(function=function)
        return sub

    sub = command("run", command_run, "Explore, or go on with an exploration that was stopped")
    sub.add_argument("config", metavar="CONFIG", help="the config file of c64re.emulator")
    sub.add_argument("plugin", metavar="PLUGIN", help="the plug-in that describes the game, a Python file")
    sub.add_argument("folder", metavar="FOLDER", help="the store: a new or empty folder, or that of an earlier run")
    sub.add_argument("--workers", type=int, default=max(1, min(4, (os.cpu_count() or 2) - 1)),
                     help="emulators at once (default: %(default)s)")
    sub.add_argument("--max-states", type=int, default=Limits.states, metavar="N", help="(default: %(default)s)")
    sub.add_argument("--max-seconds", type=float, metavar="S", help="for this run")
    sub.add_argument("--min-memory", type=int, default=Limits.memory, metavar="MB",
                     help="stop when less memory is free (default: %(default)s)")
    sub.add_argument("--min-disk", type=int, default=Limits.disk, metavar="MB",
                     help="stop when less room is free on the disk (default: %(default)s)")
    sub.add_argument("--max-store", type=float, metavar="MB", help="stop when the store takes more")
    sub.add_argument("--job-limit", type=float, default=Limits.job, metavar="S",
                     help="seconds for one job, after which its emulator counts as stuck (default: %(default)s)")

    sub = command("status", command_status, "Count the states, moves and jobs of an exploration")
    sub.add_argument("folder", metavar="FOLDER")

    sub = command("graph", command_graph, "The graph of states and moves, as DOT for Graphviz or as JSON")
    sub.add_argument("folder", metavar="FOLDER")
    sub.add_argument("--dot", metavar="FILE", help="write DOT here; without --dot and --json, DOT is printed")
    sub.add_argument("--json", metavar="FILE", help="write JSON here: every state with its bytes, every move")
    sub.add_argument("--same", action="store_true", help="also the moves that stay in their state")
    sub.add_argument("--overwrite", action="store_true", help="replace existing files")

    sub = command("path", command_path, "Write the first path to a state as an input script from power-on")
    sub.add_argument("folder", metavar="FOLDER")
    sub.add_argument("state", metavar="STATE", help="its number, or the beginning of its key")
    sub.add_argument("out", metavar="OUT", help="the script, for c64re.inputs")
    sub.add_argument("--overwrite", action="store_true", help="replace an existing file")

    sub = command("check", command_check, "Play the paths to states from power-on, without snapshots, and compare")
    sub.add_argument("config", metavar="CONFIG", help="the config file of c64re.emulator")
    sub.add_argument("folder", metavar="FOLDER")
    sub.add_argument("states", metavar="STATE", nargs="*", help="numbers, or beginnings of keys")
    sub.add_argument("--random", type=int, metavar="N", help="also N states chosen at random")
    sub.add_argument("--seed", type=int, default=1, help="for --random (default: %(default)s)")

    sub = commands.add_parser("_worker")            # started by "run"; not for people
    sub.set_defaults(function=command_worker)
    sub.add_argument("folder")
    sub.add_argument("slot", type=int)
    for name in ("config", "plugin", "sha256"):
        sub.add_argument(name)
    return parser


def main(argv=None):
    if argv is None and len(sys.argv) > 1 and sys.argv[1] == "_worker":
        signal.signal(signal.SIGINT, signal.SIG_IGN)            # the supervisor stops the workers
    return run_command(make_parser(), argv)


if __name__ == "__main__":
    sys.exit(main())
