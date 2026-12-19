r"""Drive an ordinary VICE, without any add-on, through its binary monitor.

    from c64re.monitor import Monitor
    from c64re.vice import Config
    with Monitor.start(Config("/usr/bin/x64sc"), disk="game.g64") as monitor:       # a private one, stopped after a reset
        monitor.run(150)                        # 150 frames
        monitor.type('LOAD"*",8,1\n')
        monitor.run_to(0xC000, frames=5000).reason

    with Monitor(6502) as monitor:              # one that you started yourself
        monitor.registers()

Run "python3 -m c64re.monitor --help" for the command line. docs/emulator-tools.md says what this cannot do; c64re.emulator can do more,
but needs a VICE with an add-on. Where both have a method, it has the same name; type(), step() and breakpoint() do less
here, as their own texts say.

Start your own VICE with: x64sc -binarymonitor -binarymonitoraddress ip4://127.0.0.1:6502

VICE stops the machine at the end of a frame when a command comes. So it stands still from the moment of the connection, except
during run(), run_to(), resume() and step(), until close() or the end of the `with` block lets it go on.
"""
import argparse
import dataclasses
import socket
import struct
import sys
import time
import warnings

from c64re.emulator import BANKS, BREAK_ON, Ended, EmulatorError, NoAnswer, Registers, _check_range, _positive
from c64re.g64 import count_of, hex_dump, run_command, save_new
from c64re.memory import SIZE, address_range, hexadecimal
from c64re.vice import HOST, Config, Vice, _PortTaken

__all__ = ["Config", "Ended", "EmulatorError", "Monitor", "NoAnswer", "Registers"]

ANSWER_LIMIT = 30               # seconds that a command may take, for an emulator that you started yourself
TIME_LIMIT = 600                # the same for a run
LAST_LIMIT = 5                  # the same for taking the breakpoints out after a lost connection
PORT = 6502                     # VICE's own choice
EVERYWHERE = 0x0000, 0xFFFF
AFTER_RESET = 0xFCE4            # the second instruction of the KERNAL after a reset. VICE does not stop before the first one.

# The commands and answers of the binary monitor, from chapter 13 of the manual of VICE 3.10
READ, WRITE, ADD, DELETE, LIST, TOGGLE, CONDITION = 0x01, 0x02, 0x12, 0x13, 0x14, 0x15, 0x22
GET_REGISTERS, SET_REGISTERS, GET_SETTING, STEP, FEED, PING = 0x31, 0x32, 0x51, 0x71, 0x72, 0x81
LIST_BANKS, LIST_REGISTERS, GO_ON, RESET = 0x82, 0x83, 0xAA, 0xCC
HIT, STOPPED = 0x11, 0x62
ERRORS = {0x01: "there is no such thing", 0x02: "there is no such memory", 0x80: "its length is wrong",
          0x81: "a parameter is wrong", 0x82: "its version is wrong", 0x83: "there is no such command",
          0x8F: "it failed"}
KINDS = {"read": 1, "write": 2, "run": 4}
# The line of the picture where a frame ends for VICE, for each value of its setting MachineVideoStandard: 1 is PAL, 2 NTSC
FRAME_END = {1: 0, 2: 12}


class _PlainVice(Vice):
    """A private emulator without the add-on. The monitor has no password. To know that it is ours that answers, it gets a
    setting that no other one has."""

    def __init__(self, config, disk):
        self.connection = None
        super().__init__(dataclasses.replace(config, speed_up=""), disk)

    def _command(self, disk):
        control = ["-binarymonitor", "-binarymonitoraddress", f"ip4://{HOST}:{self.port}", "-monlogname", self._token]
        return self.config.words(control, disk, leave_out=("-initbreak reset",))        # that would wait for a window

    def _wait_until_ready(self):
        end = time.monotonic() + self.config.start_limit
        while True:
            self._check_alive("at the start")
            try:
                connection = _Connection(self.port, self.config.answer_limit)
                break
            except OSError:
                if time.monotonic() > end:
                    raise EmulatorError(f"the emulator did not answer on port {self.port} within "
                                        f"{self.config.start_limit:g} seconds{self._log_text()}") from None
                time.sleep(0.02)
        try:
            if connection.setting("MonitorLogFileName") != self._token:
                raise _PortTaken
        except EmulatorError:
            connection.close()
            time.sleep(0.1)                     # one that has just died is noticed a moment later
            self._check_alive("at the start")
            raise _PortTaken from None
        except _PortTaken:
            connection.close()
            raise
        self.connection = connection

    def stop(self):
        if self.connection:
            self.connection.close()
        super().stop()


class _Connection:
    """The protocol: a header of 12 bytes and a body in each direction. Events come between the answers."""

    def __init__(self, port, answer_limit):
        self.port, self.answer_limit, self._lost, self._number = port, answer_limit, None, 0
        self._socket = socket.create_connection((HOST, port), timeout=answer_limit)
        self._socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self._received = b""

    def close(self):
        self._socket.close()
        self._lost = self._lost or "it was closed"

    def _next(self, end):
        """The next message: kind, error, number and body. None if it has not come before the time `end`."""
        while True:
            if len(self._received) >= 12:
                start, _, length, kind, error, number = struct.unpack("<BBIBBI", self._received[:12])
                if start != 2:
                    raise ConnectionError("this is not the binary monitor of VICE")
                if len(self._received) >= 12 + length:
                    body, self._received = self._received[12:12 + length], self._received[12 + length:]
                    return kind, error, number, body
            left = end - time.monotonic()
            if left <= 0:
                return None
            self._socket.settimeout(left)
            try:
                data = self._socket.recv(1 << 20)
            except TimeoutError:
                return None
            if not data:
                raise ConnectionError("the emulator closed the connection")
            self._received += data

    def _use(self, name):
        if self._lost:
            raise EmulatorError(f"this connection cannot be used any more: {self._lost}")
        return name

    def call(self, command, body=b"", name=None):
        """Send a command, once, and return the body of its answer. Events that come before the answer are left out: they
        belong to what was before. For a list of the breakpoints, the answer is a list with a body for each."""
        name = self._use(name or f"command ${command:02x}")
        self._number += 1
        try:
            self._socket.settimeout(self.answer_limit)
            self._socket.sendall(struct.pack("<BBIIB", 2, 2, len(body), self._number, command) + body)
            end, listed = time.monotonic() + self.answer_limit, []
            while True:
                message = self._next(end)
                if message is None:
                    raise ConnectionError(f"nothing came within {self.answer_limit:g} seconds")
                if message[2] == self._number:
                    if command != LIST or message[0] != HIT:
                        break
                    listed.append(message[3])
        except OSError as error:
            self._lost = f"there was no answer to {name}"
            raise NoAnswer(f"no answer to {name}: {error}. It is not known whether it was carried out, and it was not sent "
                           "again.") from None
        except BaseException:                   # Ctrl-C: the answer is lost here too
            self._lost = f"{name} was interrupted"
            raise
        if message[1]:
            raise EmulatorError(f"{name}: VICE refused it: {ERRORS.get(message[1], f'error ${message[1]:02x}')}")
        return listed if command == LIST else message[3]

    def event(self, end):
        """The next event, as its kind and body, or None if none came before the time `end`."""
        self._use("")
        try:
            message = self._next(end)
        except OSError as error:
            self._lost = "it ended during a run"
            raise EmulatorError(f"the emulator ended during a run: {error}") from None
        except BaseException:
            self._lost = "a run was interrupted"
            raise
        return message and (message[0], message[3])

    def setting(self, name):
        """One of VICE's own settings, a text or a number."""
        body = self.call(GET_SETTING, bytes([len(name)]) + name.encode(), f"the setting {name}")
        value = body[2:2 + body[1]]
        return value.decode(errors="replace") if body[0] == 0 else int.from_bytes(value, "little")


class Monitor:
    """A connection to an ordinary VICE that you started, through the port of its binary monitor. Monitor.start() starts a
    private one instead. One connection at a time can use a VICE."""

    def __init__(self, port=PORT):
        try:
            connection = _Connection(port, ANSWER_LIMIT)
        except OSError as error:
            raise EmulatorError(f"there is no VICE with a binary monitor on port {port}: {error}") from None
        self._set_up(connection, None, TIME_LIMIT)

    @classmethod
    def start(cls, config, disk=None):
        """Start a private emulator, with the c64re.vice.Config that c64re.emulator uses too, and a copy of a disk. It is
        stopped when you are done. The machine stands just after a reset, as after reset()."""
        self = cls.__new__(cls)
        vice = _PlainVice(config, disk)
        try:
            self._set_up(vice.connection, vice, config.time_limit)
            self.reset()
        except BaseException:
            vice.stop()
            raise
        return self

    def _set_up(self, connection, vice, time_limit):
        self._connection, self._vice, self._time_limit = connection, vice, time_limit
        self._breakpoints, self._made, self._line = {}, 0, None     # _breakpoints: VICE's number for each of ours
        self._places = {}                       # the first and last address and the kinds of each, by VICE's number
        self._closed = False
        # VICE's numbers of all breakpoints that were made here, and the command for one whose number is not known yet
        self._ours, self._adding = set(), None
        try:
            self._others = {_number(entry) for entry in connection.call(LIST)}
            self._registers = self._names(LIST_REGISTERS, b"\0", 2)
            self._banks = {name: int.from_bytes(number, "little") for name, number in self._names(LIST_BANKS, b"", 0).items()}
            self._frame_end = FRAME_END.get(connection.setting("MachineVideoStandard"))
        except BaseException:
            connection.close()
            raise

    def _names(self, command, body, skip):
        """A list of names from VICE, with the bytes of the number of each."""
        answer, at, result = self._call(command, body), 2, {}
        for _ in range(int.from_bytes(answer[:2], "little")):
            item = answer[at + 1:at + 1 + answer[at]]
            number, text = (item[:1], item[2:]) if skip else (item[:2], item[2:])
            result[text[1:1 + text[0]].decode()] = number
            at += 1 + answer[at]
        return result

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    @property
    def pid(self):
        """The number of the process, for a private emulator."""
        return self._vice and self._vice.pid

    def close(self):
        """Stop a private emulator. One that you started yourself is left running, without the breakpoints that were made
        here."""
        connection = self._connection
        if self._vice:
            return self._vice.stop()
        if self._closed:
            return None
        self._closed = True
        try:
            if not connection._lost:
                return self._leave(connection)
        finally:
            connection.close()
        # After Ctrl-C or a lost answer nobody knows what comes next on this connection, but VICE takes a new one.
        try:
            connection = _Connection(connection.port, LAST_LIMIT)
        except OSError:
            return None                         # it has ended
        try:
            self._leave(connection)
        except EmulatorError as error:          # no error, because that would hide why the connection was lost
            warnings.warn(f"breakpoints may be left in your VICE: {error}", RuntimeWarning, stacklevel=2)
        finally:
            connection.close()

    def _leave(self, connection):
        """Take out the breakpoints that were made here, and let the machine go on."""
        for entry in connection.call(LIST):
            number = _number(entry)
            if number in self._ours or self._adding and number not in self._others and _same_place(entry, self._adding):
                connection.call(DELETE, struct.pack("<I", number))
        connection.call(GO_ON)

    def _call(self, command, body=b"", name=None):
        try:
            return self._connection.call(command, body, name)
        except NoAnswer:
            self._say_if_it_ended()
            raise

    def _say_if_it_ended(self):
        if self._vice:
            time.sleep(0.1)                     # an emulator that has just died is noticed a moment later
            self._vice._check_alive("by itself")

    # ------------------------------------------------------------------------------------------------ running

    def resume(self, seconds=None):
        """Run until a breakpoint stops the machine, at most so many seconds in real time. In the Ended that this returns,
        `frames` is 0, because nobody counts them."""
        end = time.monotonic() + (self._time_limit if seconds is None else seconds)
        passed = self._pass(end)
        if passed and passed[1].breakpoints:
            return passed[1]
        return self._resume(end)

    def _pass(self, end, extra=()):
        """VICE may count a breakpoint on the instruction where the machine stands before that instruction has run, or not; it
        depends on how the machine came to stand there. So that every run begins with that instruction, it runs alone first,
        with those breakpoints switched off. Returns None if there are none, or else how many frames ended in it, 0 or 1, and
        what ended it: an Ended with the numbers of the breakpoints on memory that stopped it."""
        running = [number for number in (*self._breakpoints.values(), *extra) if self._places[number][2] & KINDS["run"]]
        if not running:
            return None
        raw = self._raw_registers()
        here = [number for number in running if self._places[number][0] <= raw["PC"] <= self._places[number][1]]
        if not here:
            return None
        for number in here:
            self._switch(number, False)
        try:
            ended, after = self._step_one(end, raw)
        finally:
            if not self._connection._lost:
                for number in here:
                    self._switch(number, True)
        line = self._frame_end
        return int(line is not None and raw["LIN"] != line and after["LIN"] == line), ended

    def _step_one(self, end, before=None):
        """Run one instruction. Returns what ended it and the registers after it. After a stop by the time limit, VICE counts
        the instruction where the machine stands as done before it runs it, and a step of one runs nothing. Then it is asked
        again. The line of the picture and the cycle in it show whether anything ran."""
        before = before or self._raw_registers()
        for _ in range(2):
            ended = self._resume(end, STEP, struct.pack("<BH", 0, 1))
            if ended.reason == "time":
                raise EmulatorError("the machine does not stop after an instruction")
            after = self._raw_registers()
            if ended.breakpoints or (after["LIN"], after["CYC"]) != (before["LIN"], before["CYC"]):
                break
        return ended, after

    def _resume(self, end, command=GO_ON, body=b""):
        self._call(command, body)
        hits = set()
        while True:
            try:
                event = self._connection.event(end)
            except EmulatorError:
                self._say_if_it_ended()
                raise
            if event is None:
                self._call(PING)                # any command stops the machine
                return Ended("time", 0, self.registers().pc)
            kind, body = event
            if kind == HIT and body[4]:
                hits.add(int.from_bytes(body[:4], "little"))
            elif kind == STOPPED:
                numbers = tuple(number for number, vices in self._breakpoints.items() if vices in hits)
                self._other_hits = hits - set(self._breakpoints.values())
                return Ended("breakpoint", 0, int.from_bytes(body[:2], "little"), numbers)

    def run(self, frames=1, seconds=None):
        """Run a number of frames, each up to the moment when a picture is finished. A breakpoint can end the run in the
        middle of a frame; the next frame then ends at the end of that same picture."""
        return self._run(frames, seconds)

    def run_to(self, address, frames=1000, seconds=None):
        """Run until the program gets to an address, before the instruction there, but at most so many frames."""
        _check_range(address, 1)
        target = self._add(address, address, KINDS["run"])
        try:
            return self._run(frames, seconds, target)
        finally:
            if not self._connection._lost:
                self._delete(target)

    def _run(self, frames, seconds, target=None):
        """VICE's monitor knows no frames, but a breakpoint can have the line of the picture as its condition. VICE ends a
        frame at the beginning of a line, and the first instruction that begins in it is where c64re.emulator stops too."""
        if not isinstance(frames, int) or frames < 1:
            raise EmulatorError(f"not a number of frames: {frames}")
        if self._frame_end is None:
            raise EmulatorError("the frames of this model cannot be counted, only those of the usual PAL and NTSC models")
        if self._line is None:
            self._line = [self._add(*EVERYWHERE, KINDS["run"], f"RL {sign} ${self._frame_end:02x}", enabled=False)
                          for sign in ("!=", "==")]
        end = time.monotonic() + (self._time_limit if seconds is None else seconds)
        done, passed = 0, self._pass(end, () if target is None else (target,))
        if passed:
            done, ended = passed
            if ended.breakpoints or done == frames:
                return ended._replace(frames=done, reason="breakpoint" if ended.breakpoints else "frames")
        beginning = self._raw_registers()["LIN"] == self._frame_end
        while True:
            line = self._line[0 if beginning else 1]        # first out of the line where the last frame ended
            self._switch(line, True)
            try:
                ended = self._resume(end)
            finally:
                if not self._connection._lost:
                    self._switch(line, False)
            if ended.reason == "time":
                return ended._replace(frames=done)
            if line in self._other_hits:
                done += not beginning
                beginning = not beginning
            if target in self._other_hits or ended.breakpoints:
                return ended._replace(frames=done, reason="address" if target in self._other_hits else "breakpoint")
            if line not in self._other_hits:
                raise EmulatorError(f"something other than a breakpoint of this connection stopped the machine at "
                                    f"${ended.pc:04x}")
            if done == frames:
                return Ended("frames", done, ended.pc)
            if time.monotonic() >= end:
                return Ended("time", done, ended.pc)

    def step(self, instructions=1):
        """Run so many instructions. Returns the registers. Breakpoints on the way are ignored."""
        if not isinstance(instructions, int) or not 1 <= instructions <= 10000:
            raise EmulatorError(f"not a number of instructions from 1 to 10000: {instructions}")
        end = time.monotonic() + self._time_limit
        if self._pass(end) is None:
            self._step_one(end)
        for _ in range(instructions - 1):
            # One at a time, because VICE does not say whether a breakpoint or the number of instructions stopped it
            if self._resume(time.monotonic() + self._time_limit, STEP, struct.pack("<BH", 0, 1)).reason == "time":
                raise EmulatorError("the machine does not stop after an instruction")
        return self.registers()

    def reset(self, seconds=30):
        """Switch the machine off and on. It stops after the first instruction of the KERNAL, at $fce4."""
        number = self._add(AFTER_RESET, AFTER_RESET, KINDS["run"])
        try:
            if self._resume(time.monotonic() + seconds, RESET, b"\1").pc != AFTER_RESET:
                raise EmulatorError("the machine did not start again after the reset")
        finally:
            if not self._connection._lost:
                self._delete(number)

    # ------------------------------------------------------------------------------------------------ breakpoints

    def _add(self, first, last, kinds, condition=None, enabled=True):
        body = struct.pack("<HHBBBBB", first, last, True, enabled, kinds, False, 0)
        self._adding = body                     # if Ctrl-C comes now, close() finds it by this
        number = _number(self._call(ADD, body, "a new breakpoint"))
        self._ours.add(number)
        self._places[number] = first, last, kinds
        self._adding = None
        if condition is not None:
            text = condition.encode()
            try:
                if len(text) > 255:
                    raise EmulatorError("the condition is too long")
                self._call(CONDITION, struct.pack("<IB", number, len(text)) + text, f"the condition {condition!r}")
            except EmulatorError:
                if not self._connection._lost:
                    self._delete(number)
                raise
        return number

    def _delete(self, number):
        self._call(DELETE, struct.pack("<I", number))
        self._ours.discard(number)
        self._places.pop(number, None)

    def _switch(self, number, on):
        self._call(TOGGLE, struct.pack("<IB", number, on))

    def breakpoint(self, address, last=None, on="run", condition=None):
        """Stop whenever the program runs, reads or writes an address, or one in a range, as in c64re.emulator. `condition` is
        one of VICE's monitor, such as "A == $05" or "(A == $05) && (RL < $80)", where RL is the line of the picture. Without
        the parentheses VICE takes the second one for something else, and does not say so. Returns the number of the
        breakpoint."""
        kinds = on.split()
        if not kinds or not set(kinds) <= set(BREAK_ON):
            raise EmulatorError(f"on: {on!r} is not made of {', '.join(BREAK_ON)}")
        last = address if last is None else last
        _check_range(address, last - address + 1)
        number = self._add(address, last, sum(KINDS[kind] for kind in set(kinds)), condition)
        self._made += 1
        self._breakpoints[self._made] = number
        return self._made

    def remove_breakpoint(self, number):
        if number not in self._breakpoints:
            raise EmulatorError(f"there is no breakpoint {number}")
        self._delete(self._breakpoints.pop(number))

    # ------------------------------------------------------------------------------------------------ memory and registers

    def _bank(self, bank):
        if bank not in BANKS or bank not in self._banks:
            raise EmulatorError(f"bank: {bank!r} is not one of {', '.join(BANKS)}")
        return self._banks[bank]

    def read(self, address, size=1, bank="cpu"):
        """Memory as bytes, with the banks of c64re.emulator. Reading changes nothing, also not in the chips."""
        _check_range(address, size)
        answer = self._call(READ, struct.pack("<BHHBH", 0, address, address + size - 1, 0, self._bank(bank)), "reading")
        return answer[2:]                       # the two bytes before it are the length, which is 0 for all 65536

    def memory(self):
        """All 65536 bytes of RAM."""
        return self.read(0, SIZE, "ram")

    def write(self, address, data, bank="cpu"):
        """Change memory by hand. With "cpu" it goes where a program's write would go now, "ram" and "io" always reach the RAM
        or the chips."""
        data = bytes(data)
        _check_range(address, len(data))
        if bank == "rom":
            raise EmulatorError("the ROM cannot be written")
        self._call(WRITE, struct.pack("<BHHBH", 0, address, address + len(data) - 1, 0, self._bank(bank)) + data, "writing")

    def _raw_registers(self):
        answer = self._call(GET_REGISTERS, b"\0")
        values = {answer[at + 1]: int.from_bytes(answer[at + 2:at + 4], "little") for at in range(2, len(answer), 4)}
        return {name: values[number[0]] for name, number in self._registers.items() if number[0] in values}

    def registers(self):
        raw = self._raw_registers()
        flags = raw["FL"]
        return Registers(raw["PC"], raw["A"], raw["X"], raw["Y"], raw["SP"],
                         *(flags >> bit & 1 for bit in (7, 6, 3, 2, 1, 0)))

    def set_registers(self, **values):
        """Change registers or flags by hand, for example set_registers(pc=0xC000, a=1, c=0)."""
        new = self.registers()._asdict()
        for name, value in values.items():
            if name not in new:
                raise EmulatorError(f"there is no register {name}")
            if not 0 <= value <= {"pc": 0xFFFF, "a": 0xFF, "x": 0xFF, "y": 0xFF, "sp": 0xFF}.get(name, 1):
                raise EmulatorError(f"register {name} cannot hold {value}")
        new.update(values)
        flags = sum(new[name] << bit for name, bit in zip("nvdizc", (7, 6, 3, 2, 1, 0))) | 0x20
        items = {name.upper(): new[name] for name in values if len(name) > 1 or name in "axy"}
        items["FL"] = flags
        body = b"".join(struct.pack("<BBH", 3, self._registers[name][0], value) for name, value in items.items())
        self._call(SET_REGISTERS, struct.pack("<BH", 0, len(items)) + body, "setting registers")

    def type(self, text):
        """Put a text into the keyboard buffer of the KERNAL, which has to be running to see it. "\\n" is RETURN. No key is
        pressed, so most games do not notice. VICE itself decides when each character goes in."""
        if not text.isascii() or not 1 <= len(text) <= 255:
            raise EmulatorError("only a text of 1 to 255 ASCII characters can be typed")
        self._call(FEED, bytes([len(text)]) + text.upper().replace("\n", "\r").encode("ascii"), "typing")


def _number(entry):
    """VICE's number of a breakpoint, from what it says about it."""
    return int.from_bytes(entry[:4], "little")


def _same_place(entry, body):
    """Whether what VICE says about a breakpoint fits the command that made one: its addresses and its kinds."""
    return entry[5:9] == body[:4] and entry[11] == body[6]


# ---------------------------------------------------------------------------------------------------- command line

def command_run(arguments):
    if arguments.config:
        monitor = Monitor.start(Config.load(arguments.config), arguments.disk)
    elif arguments.disk:
        raise EmulatorError("--disk needs --config: an emulator that you started has its own disks")
    else:
        monitor = Monitor(arguments.port)
    with monitor:
        if arguments.until is not None:
            ended = monitor.run_to(arguments.until, arguments.frames or 1000)
        elif arguments.frames:
            ended = monitor.run(arguments.frames)
        else:
            ended = None
        if ended:
            print(f"{count_of(ended.frames, 'frame')}, ended by: {ended.reason}, at ${ended.pc:04x}")
        for first, last in arguments.show:
            print(hex_dump(monitor.read(first, last - first + 1, arguments.bank), first, 4))
        if arguments.save:
            save_new(arguments.save, monitor.memory())
            print(f"{arguments.save}: all 64 KB of RAM")
        print(" ".join(f"{name}={value:0{4 if name == 'pc' else 2 if name in ('a', 'x', 'y', 'sp') else 1}x}"
                       for name, value in monitor.registers()._asdict().items()))
        if arguments.until is not None and ended.reason != "address":
            raise EmulatorError(f"the program did not get to ${arguments.until:04x}")


def make_parser():
    parser = argparse.ArgumentParser(
        prog="python3 -m c64re.monitor",
        description="Look into an ordinary VICE that you started with -binarymonitor, or into a private one. Addresses are "
                    "hexadecimal, numbers of frames are decimal.")
    parser.set_defaults(function=command_run)
    parser.add_argument("--port", type=int, default=PORT, help="that of the VICE that you started (default: %(default)s)")
    parser.add_argument("--config", help="start a private emulator with this config file instead; see examples/emulator.ini")
    parser.add_argument("--disk", help="a disk image for the private emulator, which gets a copy")
    parser.add_argument("--frames", type=_positive, help="first run so many frames; with --until, the most that it may take "
                                                         "(default: 1000)")
    parser.add_argument("--until", type=hexadecimal, metavar="ADDRESS", help="run until the program gets to this address")
    parser.add_argument("--show", type=address_range, action="append", default=[], metavar="FIRST-LAST",
                        help="show this memory; can be repeated")
    parser.add_argument("--bank", choices=BANKS, default="cpu", help="which memory --show shows (default: %(default)s)")
    parser.add_argument("--save", metavar="FILE", help="save all 64 KB of RAM to this new file")
    return parser


def main(argv=None):
    return run_command(make_parser(), argv)


if __name__ == "__main__":
    sys.exit(main())
