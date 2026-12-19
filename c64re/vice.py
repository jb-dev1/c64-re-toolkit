r"""Start private copies of the VICE emulator and send them commands. c64re.emulator builds on this and is easier to use.

    from c64re.vice import Config, Vice
    with Vice(Config.load("emulator.ini")) as vice:
        vice.call("vice_registers_get")         # any command of the vice-mcp add-on

Each emulator has its own port, settings, folder, invisible screen and copies of the disks. It listens only on this computer,
and takes commands only with a password that is made for it alone. So a command can never reach another emulator by
accident, even if that one has taken the port.

A command is sent once and never repeated. If no answer comes, nobody can know whether it was carried out: you get a
NoAnswer error, and this emulator then accepts nothing but stop().
"""
import atexit
import configparser
import dataclasses
import http.client
import json
import os
import secrets
import select
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import weakref

from c64re.g64 import G64Error

HOST = "127.0.0.1"
LOG = "monitor.log"             # in the private folder; breakpoints write to it, and c64re.watch reads it
NEEDED = {"vice_ping", "vice_frame_advance", "vice_execution_step", "vice_registers_get", "vice_registers_set",
          "vice_memory_read", "vice_memory_write", "vice_checkpoint_add", "vice_checkpoint_delete", "vice_checkpoint_list",
          "vice_checkpoint_set_condition", "vice_keyboard_matrix", "vice_keyboard_restore",
          "vice_joystick_set", "vice_disk_attach", "vice_disk_detach", "vice_snapshot_save", "vice_snapshot_load",
          "vice_display_screenshot", "vice_cycles_stopwatch"}

# The settings of VICE, each with its reason. Those of the model and the private ones of each emulator are added in
# command(). The "arguments" of your config file come last, and VICE uses the last one when a setting is given twice.
SETTINGS = (
    ("-default", "start from VICE's own defaults"),
    ("-silent", "log errors only; otherwise every command adds several lines"),
    ("-drive8type 1541", "the usual drive"),
    ("-drive8truedrive", "emulate the drive's own processor, which fast loaders and copy protection need"),
    ("+trapdevice8", "no shortcuts for loading, so that it takes its real time"),
    ("-raminitstartvalue 0", "memory holds the same bytes at every power-on; VICE otherwise mixes in random ones"),
    ("-raminitrandomchance 0", "the same"),
    ("-raminitstartrandom 0", "the same"),
    ("-raminitrepeatrandom 0", "the same"),
    ("-drive8rpm 30000", "the disk turns at exactly 300.00 turns a minute"),
    ("-drive8wobblefrequency 0", "and at a steady speed; VICE otherwise varies it"),
    ("-drive8wobbleamplitude 0", "the same"),
    ("+autostart-delay-random", "no random delay, if you use VICE's autostart"),
    ("-seed 1", "the same random numbers for everything else that uses them"),
    ("-VICIIborders 0", "pictures with the normal borders"),
    ("-sounddev fs -soundarg /dev/null", "throw the sound away; with the device \"dummy\" the sound chip stands still, and a "
                                         "program that reads random numbers from $d41b gets only zeros"),
    ("-soundwarpmode 1", "keep the sound chip running at full speed too, for the same reason"),
    ("-jamaction 1", "go on when a program crashes the processor; VICE otherwise waits for an answer in a window"),
    ("-initbreak reset", "stop before the first instruction, so that frame 0 is the same moment in every run; a machine that "
                         "is stopped later stops at a different point each time, and loading then differs"),
)
MODELS = {"ntsc": "-model ntsc -VICIIpalette pepto-ntsc.vpl", "pal": "-model c64 -VICIIpalette pepto-pal.vpl"}

_reserved = set()               # the ports of the emulators of this program
_running = weakref.WeakSet()    # the emulators of this program


def _after_fork():
    """A forked copy of your program closes its copy of each keeper's pipe, so that only your program holds the emulator
    alive: when it ends, also by kill -9, the emulator ends, whatever the copy does."""
    for vice in list(_running):
        keeper = vice._keeper
        if keeper is not None:
            try:
                keeper.stdin.close()
            except OSError:
                pass


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)
_reserved_lock = threading.Lock()


class EmulatorError(G64Error):
    """The emulator cannot do this; the message says why."""


class NoAnswer(EmulatorError):
    """There was no answer, so nobody knows whether the command was carried out."""


class _PortTaken(Exception):
    pass


@dataclasses.dataclass(frozen=True)
class Config:
    """Where the emulator is and how to start it. examples/emulator.ini explains each entry."""
    program: str
    data: str = ""
    model: str = "ntsc"
    ports: tuple = (6600, 6699)
    warp: bool = True
    display: str = "virtual"
    arguments: tuple = ()
    speed_up: str = ""
    folder: str = ""
    time_limit: float = 600
    start_limit: float = 60
    answer_limit: float = 30

    def __post_init__(self):
        if self.model not in MODELS:
            raise EmulatorError(f"model: {self.model!r} is not one of {', '.join(MODELS)}")
        if self.display not in ("virtual", "desktop", "none"):
            raise EmulatorError(f"display: {self.display!r} is not one of virtual, desktop, none")
        first, last = self.ports
        if not 1024 <= first <= last <= 65535:
            raise EmulatorError(f"ports: {first}-{last} is not a range between 1024 and 65535")
        for argument in self.arguments:
            if argument.lstrip("-+").startswith("mcpserver"):
                raise EmulatorError(f"arguments: {argument} is set by this module")

    @classmethod
    def load(cls, path):
        """Read a config file. Paths in it may start with ~, and are relative to the folder of the file."""
        parser = configparser.ConfigParser(interpolation=None)
        try:
            with open(path, encoding="utf-8") as file:
                parser.read_file(file)
        except (configparser.Error, UnicodeDecodeError) as error:
            raise EmulatorError(f"{path}: {error}") from None
        if parser.sections() != ["emulator"]:
            raise EmulatorError(f"{path}: it must have one section, [emulator]")
        entries, here = {}, os.path.dirname(os.path.abspath(path))
        fields = {field.name: field for field in dataclasses.fields(cls)}
        for name, text in parser["emulator"].items():
            if name not in fields:
                raise EmulatorError(f"{path}: unknown entry: {name}")
            if not text:
                continue
            try:
                if name in ("program", "data", "speed_up", "folder"):
                    entries[name] = os.path.join(here, os.path.expanduser(text))
                elif name == "ports":
                    first, _, last = text.partition("-")
                    entries[name] = int(first), int(last or first)
                elif name == "arguments":
                    entries[name] = tuple(shlex.split(text))
                elif name == "warp":
                    entries[name] = parser["emulator"].getboolean(name)
                elif name.endswith("_limit"):
                    entries[name] = float(text)
                else:
                    entries[name] = text
            except ValueError:
                raise EmulatorError(f"{path}: {name}: cannot use {text!r}") from None
        if "program" not in entries:
            raise EmulatorError(f"{path}: the entry \"program\" is missing")
        try:
            return cls(**entries)
        except EmulatorError as error:
            raise EmulatorError(f"{path}: {error}") from None

    def command(self, port, token, disk=None):
        """The command line of one emulator with the add-on."""
        return self.words(["-mcpserver", "-mcpserverhost", HOST, "-mcpserverport", str(port), "-mcpservertoken", token,
                           "-monlog", "-monlogname", LOG], disk)

    def words(self, control, disk=None, leave_out=()):
        """A command line with these words, which let us control the emulator, and without some of the SETTINGS."""
        data = self.data or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(self.program))), "share", "vice")
        words = [os.path.abspath(self.program)]
        for setting, _ in SETTINGS:
            words += [] if setting in leave_out else setting.split()
        words += MODELS[self.model].split()
        if os.path.isdir(data):
            words += ["-directory", os.path.abspath(data)]
        elif self.data:
            raise EmulatorError(f"data: {self.data}: there is no such folder")
        words += ["-warp"] if self.warp else []
        words += control
        words += ["-8", disk] if disk else []
        return words + list(self.arguments)


class Vice:
    """One emulator of our own. It runs from the moment it is made until stop(), or until the end of a `with` block.

    c64re.emulator.Emulator builds on this and is what you normally want. `port` is the one that this emulator listens on,
    `pid` the number of its process, and `disks` gives the private copy of the disk in each drive."""

    def __init__(self, config, disk=None):
        self.config, self.disks = config, {}
        self._keeper = self._folder = self._lost = self._held = None
        self._copies, self._owner = 0, os.getpid()
        if not os.path.isfile(config.program):
            raise EmulatorError(f"{config.program}: there is no such program; see \"Getting the emulator\" in docs/emulator.md")
        for port in range(config.ports[0], config.ports[1] + 1):
            with _reserved_lock:
                if port in _reserved or not _is_free(port):
                    continue
                _reserved.add(port)
            self.port = self._held = port
            try:
                self._start(disk)
                return
            except _PortTaken:              # another program was faster
                self.stop()
            except BaseException:
                self.stop()
                raise
        first, last = config.ports
        raise EmulatorError(f"port {first} is taken by another program" if first == last else
                            f"all ports from {first} to {last} are taken by other programs")

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.stop()

    # ------------------------------------------------------------------------------------------------ start and stop

    def _start(self, disk):
        config = self.config
        self._token = secrets.token_hex(16)
        self._folder = self._lost = None
        if config.folder:
            try:
                os.makedirs(config.folder, exist_ok=True)
            except OSError as error:
                raise EmulatorError(f"folder: {config.folder} cannot be made: {error.strerror}") from None
        keeper = os.path.join(os.path.dirname(os.path.abspath(__file__)), "keeper.py")
        # A session of its own, so that a Ctrl-C in the terminal reaches your program and not the emulator.
        self._owner = os.getpid()
        self._keeper = subprocess.Popen([sys.executable, "-I", keeper], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        start_new_session=True)
        _running.add(self)
        self._folder = tempfile.mkdtemp(prefix="c64re-", dir=config.folder or None)
        atexit.register(self.stop)
        environment = dict(os.environ)
        if config.display != "desktop":
            for name in ("DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY"):
                environment.pop(name, None)
        # VICE keeps its settings and snapshots under these, so each emulator has its own and yours are not touched.
        for name in ("HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME", "XDG_DATA_HOME"):
            environment[name] = self._folder
        self._snapshots = os.path.join(self._folder, "vice", "mcp_snapshots")
        os.makedirs(self._snapshots)
        if config.speed_up:
            library = os.path.join(self._folder, "shorttick.so")
            shutil.copyfile(config.speed_up, library)
            environment["LD_PRELOAD"] = library
        if disk:
            self.disks[8] = self._copy_disk(disk)
        order = {"folder": self._folder, "display": config.display == "virtual", "environment": environment,
                 "command": self._command(self.disks.get(8))}
        self._keeper.stdin.write(json.dumps(order).encode() + b"\n")
        self._keeper.stdin.flush()
        answer = json.loads(self._keeper.stdout.readline() or '{"failed": "its keeper ended"}')
        if "failed" in answer:
            raise EmulatorError(f"the emulator did not start: {answer['failed']}")
        self.pid = answer["started"]
        self._wait_until_ready()

    def _command(self, disk):
        return self.config.command(self.port, self._token, disk)

    def _wait_until_ready(self):
        """Wait for the answer of our own emulator. Only that one refuses a wrong token and takes the right one."""
        end = time.monotonic() + self.config.start_limit
        while True:
            self._check_alive("at the start")
            try:
                if self._post("vice_ping", {}, 5, token="wrong")[0] != 401 or self._post("vice_ping", {}, 5)[0] != 200:
                    raise _PortTaken
                break
            except http.client.HTTPException:
                raise _PortTaken from None
            except OSError:                 # it does not listen yet
                if time.monotonic() > end:
                    raise EmulatorError(f"the emulator did not answer on port {self.port} within "
                                        f"{self.config.start_limit:g} seconds{self._log_text()}") from None
                time.sleep(0.02)
        if self.config.speed_up and "cannot be preloaded" in self._log_text():
            raise EmulatorError(f"speed_up: {self.config.speed_up} cannot be used{self._log_text()}")
        answer = self._request("tools/list", {}, self.config.answer_limit, "the list of commands")
        missing = NEEDED - {tool["name"].replace(".", "_") for tool in answer.get("tools", [])}
        if missing:
            raise EmulatorError(f"this version of the vice-mcp add-on does not know {', '.join(sorted(missing))}; "
                                "docs/emulator.md names the version to use")
        self._wait_until_stopped(end)

    def _wait_until_stopped(self, end):
        while self.call("vice_ping")["execution"] != "paused":
            if time.monotonic() > end:
                raise EmulatorError("the emulated machine does not stop")
            time.sleep(0.002)

    def stop(self):
        """End the emulator and remove its private folder. Does nothing if that was done already."""
        keeper = self._keeper
        if os.getpid() != self._owner:      # a forked copy of your program must not stop it
            return
        if keeper is None:                  # it never started, or was stopped: only its port may still be held
            self._release()
            return
        try:
            try:
                keeper.stdin.close()        # this tells the keeper to end everything
            except OSError:
                pass
            try:
                keeper.wait(15)
            except subprocess.TimeoutExpired:
                pass
        finally:
            # The emulator is in the process group of its keeper. Normally the group is empty by now.
            if _group_exists(keeper.pid):
                os.killpg(keeper.pid, signal.SIGKILL)
            keeper.wait()
            keeper.stdout.close()
            if self._folder:
                shutil.rmtree(self._folder, ignore_errors=True)
            self._release()
            self._keeper, self._lost = None, "it was stopped"
            atexit.unregister(self.stop)

    def _release(self):
        with _reserved_lock:
            if self._held is not None:
                _reserved.discard(self._held)
                self._held = None

    def _copy_disk(self, path):
        """The emulator gets a copy, because a game may write to its disk. copyfile() leaves the file's permissions behind, so
        the copy can always be written to. VICE takes a file that cannot be for a disk with its write protection on, and the
        drive then runs a little differently."""
        self._copies += 1
        copy = os.path.join(self._folder, f"disk{self._copies}{os.path.splitext(path)[1].lower()}")
        shutil.copyfile(path, copy)
        return copy

    def _log_text(self):
        try:
            with open(os.path.join(self._folder, "emulator.log"), encoding="utf-8", errors="replace") as file:
                lines = [line.rstrip() for line in file if line.strip()]
        except OSError:
            return ""
        return "; its last messages:\n  " + "\n  ".join(lines[-5:]) if lines else ""

    def _check_alive(self, when):
        if self._lost:
            raise EmulatorError(f"this emulator cannot be used any more: {self._lost}")
        if select.select([self._keeper.stdout], [], [], 0)[0]:
            line = self._keeper.stdout.readline()
            status = json.loads(line).get("ended") if line else None
            self._lost = "it ended by itself" + ("" if status is None else f", with status {status}")
            raise EmulatorError(f"the emulator ended {when}" + ("" if status is None else f", with status {status}") +
                                self._log_text())

    # ------------------------------------------------------------------------------------------------ commands

    def _post(self, method, parameters, timeout, token=None):
        """Send one request. Returns the status and the contents of the answer."""
        if method.startswith("vice_"):
            method, parameters = "tools/call", {"name": method, "arguments": parameters}
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": parameters})
        connection = http.client.HTTPConnection(HOST, self.port, timeout=timeout)
        try:
            connection.request("POST", "/mcp", body, {
                "Content-Type": "application/json", "Accept": "application/json",
                "Authorization": f"Bearer {token or self._token}"})
            answer = connection.getresponse()
            return answer.status, answer.read()
        finally:
            connection.close()

    def _request(self, method, parameters, timeout, name):
        self._check_alive(f"before {name}")
        try:
            status, body = self._post(method, parameters, timeout)
        except (OSError, http.client.HTTPException) as error:
            time.sleep(0.1)                 # an emulator that has just died is noticed a moment later
            self._check_alive(f"during {name}")
            self._lost = f"there was no answer to {name}"
            raise NoAnswer(f"no answer to {name}: {error or type(error).__name__}. It is not known whether it was carried "
                           "out, and it was not sent again.") from None
        except BaseException:               # Ctrl-C: the answer is lost here too
            self._lost = f"{name} was interrupted"
            raise
        try:
            if status != 200:
                raise ValueError(f"status {status}")
            answer = json.loads(body)
            if "error" in answer:
                raise EmulatorError(f"{name}: {answer['error'].get('message', answer['error'])}")
            return answer["result"]
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            self._lost = f"the answer to {name} made no sense"
            raise NoAnswer(f"the answer to {name} makes no sense ({error}). It is not known whether it was carried out, "
                           "and it was not sent again.") from None

    def call(self, name, /, extra_time=0, **parameters):
        """Send one command and return its answer. `extra_time` is added to the seconds that it may take."""
        answer = self._request(name, parameters, self.config.answer_limit + extra_time, name)
        try:
            text = answer["content"][0]["text"]
            if answer.get("isError"):
                raise EmulatorError(f"{name}: {text}")
            return json.loads(text)
        except (ValueError, KeyError, TypeError, IndexError):
            self._lost = f"the answer to {name} made no sense"
            raise NoAnswer(f"the answer to {name} makes no sense") from None


def _group_exists(group):
    try:
        os.killpg(group, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def _is_free(port):
    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind((HOST, port))
            return True
        except OSError:
            return False
