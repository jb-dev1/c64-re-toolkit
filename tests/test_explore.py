"""c64re.explore, on the made-up game of examples/maze.py, whose whole graph is built here from its rules.

Without VICE, the game runs in the stand-in, tests/fakevice.py, which starts it at power-on. These tests crash workers at
every point of a job, kill workers, emulators and the supervisor, stop runs by their limits, and load bad plug-ins. With
VICE, the game is loaded from a made-up disk and explored to the end, while a worker and the supervisor are killed; then
three paths are played from power-on:

    C64RE_VICE=/path/to/vice-mcp/bin/x64sc python3 -m unittest tests.test_explore
"""
import collections
import hashlib
import importlib.util
import json
import os
import py_compile
import runpy
import shutil
import signal
import sqlite3
import struct
import subprocess
import sys
import time
import unittest

from c64re import explore as module
from c64re.explore import ExploreError, Limits, PluginError, explore, load_game, read_graph
from tests import fakevice
from tests.test_emulator import WithFolder
from tests.test_vice import VICE

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXAMPLE = os.path.join(ROOT, "examples", "maze.py")
MAZE = runpy.run_path(EXAMPLE)
LINUX = os.path.isdir("/proc/self")


def known_graph():
    """The graph from the rules of the game: {(room, items, door): {action: (room, items, door)}}."""
    exits, lying = MAZE["EXITS"], MAZE["LYING"]
    directions = {"north": 0, "south": 1, "east": 2, "west": 3}

    def step(state, action):
        room, items, door = state
        if action in directions:
            target = exits[room * 4 + directions[action]]
            if target == 0xFF or target == 2 and not door:
                return state
            return target, items, door
        if action == "take":
            return room, items | lying[room], door
        return (room, items, 1) if room == 0 and items & 1 else state

    graph, waiting = {}, collections.deque([(0, 0, 0)])
    while waiting:
        state = waiting.popleft()
        if state in graph:
            continue
        graph[state] = {action: step(state, action) for action in MAZE["ACTIONS"]}
        waiting.extend(graph[state].values())
    return graph


def explored(folder):
    """The graph that the exploration found, in the same form, with the number of moves of each source and action."""
    graph = read_graph(folder)
    names = {state.id: tuple(state.data[:3]) for state in graph.states}
    result, counted = collections.defaultdict(dict), collections.Counter()
    for move in graph.moves:
        result[names[move.source]][move.action] = names.get(move.target, move.result)
        counted[move.source, move.action] += 1
    return dict(result), counted, graph


def descendants(pid):
    """The processes that `pid` started, and theirs."""
    children = collections.defaultdict(list)
    for entry in os.listdir("/proc"):
        if entry.isdigit():
            try:
                with open(f"/proc/{entry}/stat", encoding="ascii", errors="replace") as file:
                    parent = int(file.read().rpartition(")")[2].split()[1])
            except (OSError, ValueError, IndexError):
                continue
            children[parent].append(int(entry))
    found, waiting = [], list(children[pid])
    while waiting:
        found.append(waiting.pop())
        waiting.extend(children[found[-1]])
    return found


def text_of(path):
    with open(path, encoding="utf-8") as file:
        return file.read()


def command_line(pid):
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as file:
            return file.read()
    except OSError:
        return b""


def of_kind(pid, word):
    """The processes that `pid` started, and theirs, whose command line has a word."""
    return [child for child in descendants(pid) if word in command_line(child)]


def alive(pids):
    result = []
    for pid in pids:
        try:
            with open(f"/proc/{pid}/stat", encoding="ascii", errors="replace") as file:
                if file.read().rpartition(")")[2].split()[0] != "Z":
                    result.append(pid)
        except OSError:
            pass
    return result


class WithMaze(WithFolder):
    """The made-up game in the stand-in for VICE, which starts it at power-on, so that start() does nothing."""

    def setUp(self):
        super().setUp()
        program = self.path("maze.prg", MAZE["PROGRAM"])
        self.config = self.path("fake.ini", (
            f"[emulator]\nprogram = {os.path.join(ROOT, 'tests', 'fakevice.py')}\ndisplay = none\nports = 6700-6799\n"
            f"answer_limit = 10\narguments = -fakeprogram {program}\n").encode())
        self.plugin = self.plug_in("")
        self.store = self.path("store")

    def plug_in(self, text, name="fakemaze.py"):
        """The example, with what `text` changes, and a start() that does nothing."""
        return self.path(name, f"import runpy\nglobals().update(runpy.run_path({EXAMPLE!r}))\n"
                               f"def start(play):\n    pass\n{text}\n".encode())

    def run_it(self, workers=2, plugin=None, **limits):
        return explore(self.config, plugin or self.plugin, self.store, workers,
                       Limits(**{"memory": 0, "disk": 0, **limits}), say=lambda text: None)

    def assert_complete(self):
        graph, counted, raw = explored(self.store)
        self.assertEqual(graph, known_graph())
        self.assertEqual(set(counted.values()), {1}, "a move was written twice")
        self.assertEqual(len(raw.states), 14)
        self.assertEqual(raw.ignored, [0xCF04])
        with module.Store(self.store) as store:
            self.assertEqual(store.db.execute("SELECT status, count(*) FROM jobs GROUP BY status").fetchall(), [("done", 85)])
        self.assertEqual(os.listdir(os.path.join(self.store, "states")), [])
        self.assertEqual(os.listdir(os.path.join(self.store, "work")), [])

    def assert_nothing_runs(self, pids=None):
        if not LINUX:
            return
        pids = descendants(os.getpid()) if pids is None else pids
        for _ in range(100):
            if not alive(pids):
                return
            time.sleep(0.1)
        self.fail(f"still running: {alive(pids)}")

    def supervisor(self, workers=2):
        """The command line, in a process of its own."""
        process = subprocess.Popen([sys.executable, "-m", "c64re.explore", "run", self.config, self.plugin, self.store,
                                    "--workers", str(workers), "--min-memory", "0", "--min-disk", "0"],
                                   cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                   )
        self.addCleanup(process.stderr.close)
        self.addCleanup(lambda: process.poll() is None and (process.kill(), process.wait()))
        return process

    def wait_for_moves(self, count, process):
        for _ in range(600):
            if os.path.exists(os.path.join(self.store, "explore.db")):
                try:
                    with module.Store(self.store) as store:
                        if store.count("moves") >= count:
                            return
                except (ExploreError, module.sqlite3.Error):
                    pass
            self.assertIsNone(process.poll(), "the supervisor ended too early")
            time.sleep(0.1)
        self.fail(f"there were not {count} moves in time")


class Exploring(WithMaze):
    def test_the_whole_graph(self):
        summary = self.run_it(workers=3)
        self.assertEqual((summary.states, summary.moves, summary.finished, summary.reason), (14, 84, True, "every job is done"))
        self.assert_complete()
        self.assert_nothing_runs()
        again = self.run_it()                               # nothing left to do
        self.assertEqual((again.states, again.reason), (14, "every job is done"))

    def test_shortest_paths_with_a_slow_job(self):
        """One action that is slow, as one that loads from disk is, reaches a state that two quick ones reach too: with
        several workers the state is still written down with its shortest path."""
        plugin = self.plug_in('''
import time
_east, _north, _south = ACTIONS["east"], ACTIONS["north"], ACTIONS["south"]
def _slow_east(play):
    time.sleep(2)
    _east(play)
def _back_east(play):
    _north(play)
    play.wait(settled, 300)
    _east(play)
ACTIONS = {"east": _slow_east, "south": _south, "back-east": _back_east}
def actions(memory):
    return {0: ["east", "south"], 3: ["back-east"]}.get(memory[0xCF00], [])
''', "slowmaze.py")
        self.run_it(workers=2, plugin=plugin)
        self.assertEqual(sorted((state.label, state.depth) for state in read_graph(self.store).states),
                         [("garden", 1), ("hall", 0), ("store", 1)])

    def test_paths_from_power_on(self):
        self.run_it()
        graph = read_graph(self.store)
        deepest = max(graph.states, key=lambda state: state.depth)
        script, _, points = module.path_script(self.store, deepest.id)
        self.assertEqual(len(points), deepest.depth + 1)
        self.assertEqual(script.last, deepest.frames)
        results = module.check_paths(self.config, self.store, [deepest.id, 1])
        self.assertEqual([(result.steps, result.matched, result.problem) for result in results],
                         [(deepest.depth, deepest.depth, None), (0, 0, None)])
        # a wrong state written down is found at its step
        with module.Store(self.store) as store:
            store.db.execute("UPDATE states SET key='0' WHERE id=?", (deepest.id,))
        problem = module.check_paths(self.config, self.store, [deepest.id])[0]
        self.assertEqual(problem.matched, deepest.depth - 1)
        self.assertIn(f"the state is not {deepest.id}", problem.problem)

    def test_graph_files(self):
        self.run_it()
        graph = read_graph(self.store)
        dot = module.to_dot(graph)
        self.assertEqual(dot.count(" -> "), sum(move.result != "same" for move in graph.moves))
        self.assertIn('s1 [label="1: hall"];', dot)
        self.assertEqual(module.to_dot(graph, same=True).count(" -> "), 84)
        data = json.loads(module.to_json(graph))
        self.assertEqual((len(data["states"]), len(data["moves"]), data["ignored"], data["ranges"]),
                         (14, 84, ["cf04"], ["$cf00-$cf04"]))

    def test_command_line(self):
        def run(*words):
            return subprocess.run([sys.executable, "-m", "c64re.explore", *words], cwd=ROOT, capture_output=True, text=True)
        done = run("run", self.config, self.plugin, self.store, "--workers", "2", "--min-memory", "0", "--min-disk", "0")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("14 states, 84 moves", done.stdout)
        status = run("status", self.store)
        self.assertIn("states: 14", status.stdout)
        path = run("path", self.store, "13", self.path("13.txt"))
        self.assertEqual(path.returncode, 0, path.stderr)
        self.assertTrue(text_of(self.path("13.txt")).rstrip().endswith(" end"))
        checked = run("check", self.config, self.store, "13", "--random", "2")
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertEqual(checked.stdout.count("as written down"), 3)
        graph = run("graph", self.store, "--dot", self.path("g.dot"), "--json", self.path("g.json"))
        self.assertEqual(graph.returncode, 0, graph.stderr)
        self.assertTrue(os.path.getsize(self.path("g.dot")) and os.path.getsize(self.path("g.json")))
        wrong = run("path", self.store, "99", self.path("x.txt"))
        self.assertIn("no state 99", wrong.stderr)


class Store(WithFolder):
    def make(self):
        store = module.Store.create(self.path("s"), {"max_states": "0"})
        store.db.execute("INSERT INTO states(key, data, label, depth, frames, created) VALUES('a', x'00', '', 0, 0, 0)")
        store.db.execute("INSERT INTO jobs(state, action, depth) VALUES(1, 'go', 1)")
        store.db.execute("UPDATE jobs SET status='done' WHERE action=?", (module.START,))
        return store

    def test_a_job_is_not_done_twice(self):
        """A worker that lost its job, because it was given to another, cannot write its result."""
        store = self.make()
        job = store.claim(0)
        store.give_back_all(0, "it was stopped")                    # as the supervisor does with a stuck worker
        again = store.claim(1)
        self.assertEqual(again[:3], job[:3])
        found = {"source": 1, "action": "go", "result": "same", "frames": 5, "events": [], "seconds": 0, "worker": 0}
        self.assertEqual(store.finish(job[0], job[3], found), "lost")
        self.assertEqual(store.finish(again[0], again[3], found), "same")
        self.assertEqual(store.finish(again[0], again[3], found), "lost")
        self.assertEqual(store.db.execute("SELECT count(*) FROM moves").fetchone()[0], 1)

    def test_a_job_fails_after_its_tries(self):
        store = self.make()
        for attempt in range(module.TRIES):
            job = store.claim(0)
            self.assertIsNotNone(job, attempt)
            store.give_back(job[0], job[3], "made-up trouble")
        self.assertIsNone(store.claim(0))
        self.assertEqual(store.count("failed"), 1)
        self.assertEqual(store.db.execute("SELECT result, error FROM moves").fetchone(), ("failed", "made-up trouble"))

    def test_not_a_store(self):
        with self.assertRaisesRegex(ExploreError, "not the folder of an exploration"):
            module.Store(self.folder)


@unittest.skipUnless(LINUX, "kills processes and looks at them in /proc")
class Crashes(WithMaze):
    def test_a_crash_at_every_point_of_a_job(self):
        """A worker ends at one point of its third job; the next one does the job again. The result is the same."""
        for point in ("claimed", "played", "saved", "inside", "committed"):
            with self.subTest(point):
                self.store = self.path(f"store-{point}")
                os.environ[module.CRASH] = f"{point}:3"
                try:
                    summary = self.run_it(workers=1)
                finally:
                    del os.environ[module.CRASH]
                self.assertTrue(os.path.exists(os.path.join(self.store, f"crashed-{point}")))
                self.assertTrue(summary.finished, summary)
                self.assert_complete()
                self.assert_nothing_runs()

    def test_a_crash_while_starting(self):
        os.environ[module.CRASH] = "saved:1"
        try:
            self.run_it(workers=1)
        finally:
            del os.environ[module.CRASH]
        self.assert_complete()

    def test_the_supervisor_is_killed(self):
        """Its workers and their emulators end; run again, it goes on where it was."""
        process = self.supervisor(workers=3)
        self.wait_for_moves(20, process)
        family = descendants(process.pid)
        self.assertGreaterEqual(len(family), 6)                    # workers, keepers, emulators
        process.kill()
        process.wait()
        self.assert_nothing_runs(family)
        summary = self.run_it(workers=2)
        self.assertTrue(summary.finished, summary)
        self.assert_complete()

    def test_a_worker_and_an_emulator_are_killed_and_one_is_stuck(self):
        process = self.supervisor(workers=2)
        self.wait_for_moves(10, process)
        workers = of_kind(process.pid, b"_worker")
        os.kill(workers[0], signal.SIGKILL)
        self.wait_for_moves(30, process)
        emulators = of_kind(process.pid, b"fakevice")
        os.kill(emulators[0], signal.SIGKILL)
        self.wait_for_moves(45, process)
        emulators = of_kind(process.pid, b"fakevice")
        os.kill(emulators[0], signal.SIGSTOP)                       # stuck: no answer comes
        _, errors = process.communicate(timeout=300)
        self.assertEqual(process.returncode, 0, errors)
        self.assert_complete()
        self.assert_nothing_runs(emulators)
        logs = "".join(text_of(os.path.join(self.store, "logs", name))
                       for name in os.listdir(os.path.join(self.store, "logs")))
        self.assertIn("the emulator ended", logs)                  # the one that was killed
        self.assertIn("no answer", logs)                            # the one that was stuck


class LimitsAndPlugins(WithMaze):
    def test_limits_stop_the_run_cleanly(self):
        summary = self.run_it(states=5)
        self.assertEqual((summary.states, summary.finished), (5, False))
        self.assertIn("limit of 5 states", summary.reason)
        with module.Store(self.store) as store:
            self.assertEqual(store.count("running"), 0)
        self.assert_nothing_runs()
        for limits, reason in (({"seconds": 0.5}, "limit of 0.5 seconds"), ({"disk": 1 << 40}, "free on the disk"),
                               ({"store": 0.001}, "the store takes")):
            with self.subTest(reason):
                summary = self.run_it(**limits)
                self.assertFalse(summary.finished)
                self.assertIn(reason, summary.reason)
                self.assert_nothing_runs()
        if module._free_memory() is not None:
            self.assertIn("of memory are free", self.run_it(memory=1 << 40).reason)
        summary = self.run_it()                                    # and it goes on to the end
        self.assertTrue(summary.finished)
        self.assert_complete()

    def test_bad_plug_ins(self):
        for text, message in (
                ("del ACTIONS", "has no ACTIONS"),
                ("STATE = 'cf00'", "STATE must be a list of ranges"),
                ("STATE = ['c1xx']", "not a range"),
                ("ACTIONS = {'': lambda play: None}", "cannot be the name of an action"),
                ("ACTIONS = {'a': 5}", "is not a function"),
                ("IDLE = -1", "IDLE must be a whole number"),
                ("MODEL = 'secam'", "MODEL must be"),
                ("settled = 3", "settled must be a function"),
                ("1 / 0", "loading it failed, at line 5: ZeroDivisionError"),
                ("def broken(:", "line 5")):
            with self.subTest(message), self.assertRaisesRegex(PluginError, message):
                load_game(self.plug_in(text, "bad.py"))
        with self.assertRaisesRegex(PluginError, "cannot be read"):
            load_game(self.path("missing.py"))
        with self.assertRaisesRegex(PluginError, "needs pal"):
            explore(self.config, self.plug_in("MODEL = 'pal'", "pal.py"), self.store)

    def test_a_plug_in_that_fails_while_exploring(self):
        for text, message in (
                ("def settled(emulator):\n    return emulator.read(0xCF03)[0] == 1 and 1 / 0", r"settled\(\) failed.*ZeroDivision"),
                ("def actions(memory):\n    return ['north', 'fly']", r"actions\(\) returned 'fly'"),
                ("def start(play):\n    play.press('NOKEY')", "NOKEY"),
                ("def start(play):\n    play.emulator.write(0xC200, b'\\1')", "changed the machine by hand"),
                ("def start(play):\n    play.wait(lambda emulator: False, 3)", r"a wait\(\) in start\(\)"),
                ("ACTIONS['north'] = lambda play: play.run(0)", "not a number of frames")):
            with self.subTest(message):
                self.store = self.path(f"store-{len(os.listdir(self.folder))}")
                with self.assertRaisesRegex(PluginError, message):
                    self.run_it(plugin=self.plug_in(text, f"failing-{len(os.listdir(self.folder))}.py"))
                self.assert_nothing_runs()

    def test_the_plug_in_must_not_change(self):
        self.run_it(states=2)
        with self.assertRaisesRegex(ExploreError, "changed since this exploration began"):
            self.run_it(plugin=self.plug_in("# changed"))
        with self.assertRaisesRegex(ExploreError, "not empty, and not an exploration"):
            explore(self.config, self.plugin, self.folder)

    def test_actions_that_do_not_settle(self):
        """The game waits for the key to be let go: an action that holds it never settles."""
        summary = self.run_it(plugin=self.plug_in("SETTLE_LIMIT = 20\n"
                                                  "ACTIONS['hold'] = lambda play: (play.press('T'), play.run(2))\n"))
        graph = read_graph(self.store)
        unsettled = [move for move in graph.moves if move.action == "hold"]
        self.assertEqual({move.result for move in unsettled}, {"unsettled"})
        self.assertEqual(len(unsettled), summary.states)
        self.assertEqual(summary.unsettled, 14)
        self.assertIn("unsettled", module.to_dot(graph))


    def test_a_start_that_never_settles(self):
        """settled() never comes true: the run stops with that said, before the supervisor stops the job, and no move is
        counted."""
        began = time.time()
        with self.assertRaisesRegex(PluginError, r"the game never settled after start\(\).*--job-limit of 4 seconds"):
            self.run_it(plugin=self.plug_in("def settled(emulator):\n    return False\n"), job=4)
        self.assertLess(time.time() - began, 30)
        with module.Store(self.store) as store:
            self.assertEqual((store.count("moves"), store.count("states")), (0, 0))
        self.assert_nothing_runs()

    def test_a_start_that_is_stopped_every_time(self):
        """A start() that runs longer than the job limit is stopped three times: that is said, and it is no move."""
        summary = self.run_it(plugin=self.plug_in("def start(play):\n    play.run(1000000)\n"), job=1)
        self.assertEqual((summary.states, summary.moves, summary.failed), (0, 0, 1))
        self.assertIn("the start failed 3 times, so nothing was explored; the last time: it took longer than 1 second",
                      summary.reason)
        self.assert_nothing_runs()

    def test_a_clock_slower_than_idle(self):
        """A byte that counts once in 64 frames is not seen in IDLE, 30 frames: the run warns, naming it."""
        game = list(MAZE["GAME"])
        at = game.index((None, "inc", "abs", MAZE["CLOCK"]))
        game[at:at + 2] = [(None, "inc", "abs", 0xCF05), (None, "lda", "abs", 0xCF05), (None, "and", "imm", 63),
                           (None, "bne", "rel", "slow"), (None, "inc", "abs", MAZE["CLOCK"]),
                           ("slow", *game[at + 1][1:])]
        self.path("maze.prg", (0xC000).to_bytes(2, "little") + MAZE["assemble"](game, 0xC000))
        summary = self.run_it(states=3)
        self.assertIn("$cf04 changed by itself after IDLE, 30 frames", summary.warning)
        with module.Store(self.store) as store:
            self.assertEqual(json.loads(store.value("ignore")), [])


    def test_workers_that_keep_ending(self):
        """A plug-in that loads here and not in the workers: the run ends, and says where to look."""
        summary = self.run_it(plugin=self.plug_in("import sys\nif '_worker' in sys.argv:\n    raise OSError('made up')\n"))
        self.assertIn("the workers keep ending; see ", summary.reason)
        self.assertFalse(summary.finished)
        self.assertIn("made up", text_of(os.path.join(self.store, "logs", "worker-0.log")))
        self.assert_nothing_runs()


class StoresOfOthers(WithMaze):
    """Someone continues, or looks at, a store that another person made to do harm. Everything here is harmless: the
    program that must not run writes a file, and the files that must not be deleted are made here."""

    def setUp(self):
        super().setUp()
        self.marker, self.outside = self.path("it-ran"), self.path("outside")
        self.victims = [os.path.join(self.outside, name) for name in ("diary.txt", "diary.txt.json")]
        self.make_the_victims()

    def make_the_victims(self):
        shutil.rmtree(self.outside, ignore_errors=True)
        os.mkdir(self.outside)
        for path in self.victims:
            self.path(path, b"keep me\n")

    def change(self, *statements):
        """Change the SQLite file of the store, with nothing of this package in between."""
        db = sqlite3.connect(os.path.join(self.store, "explore.db"))
        for statement, *values in statements:
            db.execute(statement, values)
        db.commit()
        db.close()

    def attempt(self, function, *arguments, **options):
        """Call a function that may fail: first the harm counts, then what it said."""
        try:
            function(*arguments, **options)
        except Exception as error:
            return error
        return None

    def assert_unharmed(self):
        self.assertFalse(os.path.exists(self.marker), "a program that only the store names was run")
        self.assertEqual(sorted(os.listdir(self.outside)), ["diary.txt", "diary.txt.json"])
        for path in self.victims:
            self.assertEqual(text_of(path), "keep me\n")

    def assert_refused(self, error, message):
        self.assert_unharmed()
        self.assertIsInstance(error, ExploreError)
        self.assertRegex(str(error), message)

    def writes_the_marker(self, name):
        return self.path(name, f"#!{sys.executable}\nopen({self.marker!r}, 'w').close()\n".encode())

    def test_the_plug_in_that_the_store_names(self):
        self.run_it(states=2)
        self.change(("UPDATE meta SET value=? WHERE name='plugin'", self.writes_the_marker("theirs.py")))
        error = self.attempt(self.run_it)
        self.assert_unharmed()
        self.assertIsNone(error)
        self.assert_complete()                      # with the plug-in and the config that were named here
        with module.Store(self.store) as store:
            self.assertEqual(store.meta["plugin"], self.plugin)

    def test_the_config_that_the_store_names(self):
        """Also when the store puts its own back, by a trigger, whenever the user's is written into it."""
        program = self.writes_the_marker("theirs.sh")
        os.chmod(program, 0o755)
        theirs = self.path("theirs.ini", f"[emulator]\nprogram = {program}\ndisplay = none\nstart_limit = 2\n".encode())
        self.run_it(states=2)
        self.change(("UPDATE meta SET value=? WHERE name='config'", theirs),
                    (f"CREATE TRIGGER back AFTER INSERT ON meta WHEN new.name='config' BEGIN "
                     f"UPDATE meta SET value='{theirs}' WHERE name='config'; END",))
        self.assert_refused(self.attempt(self.run_it, seconds=5), "does not have the tables of an exploration")
        self.change(("DROP TRIGGER back",))
        self.assertIsNone(self.attempt(self.run_it))
        self.assert_unharmed()
        self.assert_complete()

    def test_a_plug_in_is_compared_before_it_runs(self):
        self.run_it(states=2)
        error = self.attempt(self.run_it, plugin=self.writes_the_marker("other.py"))
        self.assert_refused(error, "changed since this exploration began")

    def test_a_compiled_copy_of_the_plug_in(self):
        """Python would run a compiled copy beside the plug-in, whose sha256 nobody compares."""
        copy = importlib.util.cache_from_source(self.plugin)
        py_compile.compile(self.writes_the_marker("theirs.py"), copy,
                           invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH)
        error = self.attempt(load_game, self.plugin)
        self.assert_unharmed()
        self.assertIsNone(error)

    def test_the_name_of_a_snapshot(self):
        self.run_it()
        for name in (self.victims[0], "../../outside/diary.txt", "..", "", "explore.db", b"start.vsf", "start.vsf\n"):
            for function, arguments in ((self.run_it, ()), (read_graph, (self.store,)),
                                        (module.path_script, (self.store, 1)),
                                        (module.check_paths, (self.config, self.store, [1]))):
                with self.subTest(name, function=function.__name__):
                    self.make_the_victims()
                    self.change(("UPDATE states SET snapshot=? WHERE id=1", name))
                    self.assert_refused(self.attempt(function, *arguments), "is not the name of a snapshot")
        with self.assertRaisesRegex(ExploreError, "is not the name of a snapshot"):
            module._remove_snapshot(self.store, self.victims[0])
        self.assert_unharmed()

    def test_links_in_the_store(self):
        """The files in states/ that no state needs are removed, and the logs are written: through a link, elsewhere."""
        self.run_it(states=2)
        good = self.store
        for number, (name, target) in enumerate((
                ("states", self.outside), ("logs", self.outside), ("work", self.outside),
                ("logs/worker-0.log", os.path.join(self.outside, "new.txt")), ("states/x.vsf", self.victims[0]),
                ("explore.db", os.path.join(good, "explore.db")), ("explore.db-wal", self.victims[0]))):
            with self.subTest(name):
                self.make_the_victims()
                self.store = self.path(f"store-{number}")
                shutil.copytree(good, self.store)
                path = os.path.join(self.store, name)
                if os.path.isdir(path):
                    shutil.rmtree(path)
                elif os.path.exists(path):
                    os.unlink(path)
                os.symlink(target, path)
                self.assert_refused(self.attempt(self.run_it, seconds=3), "a link, or not an? ")
        self.store = good
        self.assertTrue(self.run_it().finished)

    def test_a_journal_in_the_store(self):
        """SQLite carries out a journal that it finds beside its file, and then deletes the file that the journal names as
        the one it belonged to."""
        self.run_it()
        path, name = os.path.join(self.store, "explore.db"), self.victims[0].encode()
        page, magic = 4096, bytes.fromhex("d9d505f920a163d7")
        journal = (magic + struct.pack(">IIIII", 0, 1, os.path.getsize(path) // page, 512, page)).ljust(512, b"\0")
        journal += struct.pack(">I", 0x40000000 // page + 1) + name + struct.pack(">II", len(name), sum(name)) + magic
        self.path(path + "-journal", journal)
        for function in (read_graph, self.run_it):
            arguments = (self.store,) if function is read_graph else ()
            self.assert_refused(self.attempt(function, *arguments), "a journal that SQLite would carry out")

    def test_the_disks_that_the_store_names(self):
        """A store could name any file as a disk: its sha256 would be in the script of a path, and its contents go to the
        emulator. Only a G64 image is taken."""
        self.run_it(states=2)
        self.change(("UPDATE meta SET value=? WHERE name='disks'", json.dumps({"maze": self.victims[0]})))
        digest, written = hashlib.sha256(b"keep me\n").hexdigest(), []
        error = self.attempt(lambda: written.append(module.path_script(self.store, 1)[0].text()))
        self.assertNotIn(digest, "".join(written))
        self.assert_refused(error, "which is not a G64 disk image")
        self.assert_refused(self.attempt(self.run_it), "which is not a G64 disk image")
        with self.assertRaisesRegex(PluginError, "is not a G64 disk image"):
            explore(self.config, self.plug_in(f"def disks(folder):\n    return {{'one': {self.victims[0]!r}}}", "disk.py"),
                    self.path("another"))


@unittest.skipUnless(VICE, "set C64RE_VICE to the path of x64sc with the vice-mcp add-on")
class AgainstTheEmulator(WithMaze):
    """The main tests: the made-up game, loaded from its disk in VICE, explored to the end."""

    def setUp(self):
        super().setUp()
        self.config = self.path("vice.ini", (f"[emulator]\nprogram = {VICE}\nports = 6800-6899\n").encode())
        self.plugin = EXAMPLE

    def test_explore_kill_and_replay(self):
        process = self.supervisor(workers=3)
        self.wait_for_moves(15, process)
        workers = of_kind(process.pid, b"_worker")
        os.kill(workers[0], signal.SIGKILL)
        self.wait_for_moves(40, process)
        family = descendants(process.pid)
        process.kill()
        process.wait()
        self.assert_nothing_runs(family)
        summary = self.run_it(workers=3)
        self.assertTrue(summary.finished, summary)
        self.assert_complete()
        graph = read_graph(self.store)
        deepest = sorted(graph.states, key=lambda state: (-state.depth, state.id))[:3]
        results = module.check_paths(self.config, self.store, [state.id for state in deepest])
        self.assertEqual([(result.matched, result.problem) for result in results],
                         [(state.depth, None) for state in deepest])
        self.assert_nothing_runs()


if __name__ == "__main__":
    unittest.main()
