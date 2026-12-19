#!/usr/bin/env python3
"""A stand-in for an ordinary VICE with its binary monitor, for the tests of c64re.monitor.

    from tests.fakemonitor import config
    with Monitor.start(config()) as monitor: ...        # starts this file as if it were VICE

The machine is that of tests/fakevice.py. Like the real one, it runs until a command comes, stops then at the end of a frame,
and runs on only when told to. config(fault="KIND:COMMAND"), with a command in two hexadecimal digits, asks for a fault:
    hang        no answer comes
    refuse      the answer is an error
    garbage     the answer is something else
    die         the emulator ends in the middle of the command
    dierun      it ends in the middle of a run; without a command
and without a command "nostart", "deaf" and "stranger", a VICE that is not the one that was started.
"""
import os
import re
import select
import socket
import struct
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests import fakevice  # noqa: E402

REGISTERS = {"PC": 3, "A": 0, "X": 1, "Y": 2, "SP": 4, "00": 0x37, "01": 0x38, "FL": 5, "LIN": 0x35, "CYC": 0x36}
BANKS = {"default": 0, "cpu": 0, "ram": 1, "rom": 2, "io": 3, "cart": 4}
EVENT = 0xFFFFFFFF


def config(fault=None, **entries):
    """A c64re.vice.Config that starts this file."""
    arguments = (*entries.pop("arguments", ()), *(("-fakefault", fault) if fault else ()))
    return fakevice.config(program=os.path.abspath(__file__), arguments=arguments, **entries)


class Error(Exception):
    pass


class Server:
    def __init__(self, options):
        self.options = options
        self.fault, _, number = options.get("-fakefault", "").partition(":")
        self.faulty = int(number or "0", 16)
        self.frames = 0
        self.trapped = self.nothing = False     # stopped by a command; a step that runs nothing
        self.power_on()

    def power_on(self):
        self.pal = self.options.get("-model") == "c64"
        old = getattr(self, "machine", None)
        self.machine = fakevice.FakeVice(19656 if self.pal else 17095)
        if old:
            self.machine.checkpoints, self.machine.number = old.checkpoints, old.number

    def listen(self, port):
        with socket.create_server(("127.0.0.1", port)) as server:
            while True:
                self.connection = server.accept()[0]
                self.running, self.steps = True, 0
                try:
                    while True:
                        if self.running:
                            self.run()
                        self.command()
                except (ConnectionError, EOFError):
                    self.connection.close()

    # ------------------------------------------------------------------------------------------------ the protocol

    def receive(self, size):
        data = b""
        while len(data) < size:
            part = self.connection.recv(size - len(data))
            if not part:
                raise EOFError
            data += part
        return data

    def send(self, kind, body=b"", number=EVENT, error=0):
        self.connection.sendall(struct.pack("<BBIBBI", 2, 2, len(body), kind, error, number) + body)

    def command(self):
        _, version, length, number, kind = struct.unpack("<BBIIB", self.receive(11))
        body, self.request = self.receive(length), number
        if kind == self.faulty:
            if self.fault == "die":
                os._exit(3)
            if self.fault == "hang":
                time.sleep(600)
            if self.fault == "garbage":
                return self.connection.sendall(b"hello, this is not a VICE")
        try:
            if version != 2 or kind == self.faulty and self.fault == "refuse":
                raise Error(0x82 if version != 2 else 0x8F)
            method = getattr(self, f"do_{kind:02x}", None)
            if not method:
                raise Error(0x83)
            self.send(kind if kind not in (0x12,) else 0x11, method(body) or b"", number)
        except Error as error:
            self.send(0, b"", number, error.args[0])

    # ------------------------------------------------------------------------------------------------ running

    def run(self):
        """Run until a breakpoint, the end of the steps, or a command. A step is not stopped by a breakpoint on the instruction
        where the machine stands; that was seen in the real one."""
        machine = self.machine
        at_once = self.nothing or not self.steps and machine._at_once()
        if self.nothing:
            machine.hits, self.nothing = set(), False
        self.trapped = False
        while True:
            stops = at_once or machine._instruction()
            for hit in sorted(machine.hits):
                self.send(0x11, self.info(hit, True))
            self.steps -= 1
            if stops or self.steps == 0:
                break
            if machine.cpu.cycles >= machine.next_frame:
                machine.next_frame += machine.cycles_per_frame
                self.frames += 1
                if self.fault == "dierun" and self.frames == 5:
                    os._exit(3)
                if select.select([self.connection], [], [], 0)[0]:
                    self.trapped = True
                    break
        self.running = False
        self.send(0x31, self.registers())
        self.send(0x62, struct.pack("<H", machine.cpu.pc))

    def go(self):
        self.running = True
        self.send(0x63, struct.pack("<H", self.machine.cpu.pc))

    # ------------------------------------------------------------------------------------------------ the commands

    def info(self, number, hit=False):
        entry = self.machine._checkpoint(number)
        kinds = entry["check_load"] | entry["check_store"] << 1 | entry["check_exec"] << 2
        return struct.pack("<IBHHBBBBIIBB", number, hit, entry["start"], entry["end"], entry["stop"], entry["enabled"], kinds,
                           0, entry["hit_count"], 0, "condition" in entry, 0)

    def checkpoint(self, body):
        number = int.from_bytes(body[:4], "little")
        if number not in self.machine.checkpoints:
            raise Error(0x01)
        return number

    def registers(self):
        cpu = self.machine.cpu
        values = {"PC": cpu.pc, "A": cpu.a, "X": cpu.x, "Y": cpu.y, "SP": cpu.sp, "00": self.machine.ram[0],
                  "01": self.machine.ram[1], "FL": cpu.status, "LIN": self.machine.line,
                  "CYC": cpu.cycles % (63 if self.pal else 65)}
        return struct.pack("<H", len(values)) + b"".join(struct.pack("<BBH", 3, REGISTERS[name], value)
                                                         for name, value in values.items())

    def do_01(self, body):                              # read
        _, first, last, _, bank = struct.unpack("<BHHBH", body)
        if first > last:
            raise Error(0x81)
        name = {number: name for name, number in BANKS.items()}[bank]
        return struct.pack("<H", last + 1 - first & 0xFFFF) + bytes(self.machine._view(at, name)
                                                                    for at in range(first, last + 1))

    def do_02(self, body):                              # write
        _, first, last, _, bank = struct.unpack("<BHHBH", body[:8])
        for address, value in zip(range(first, last + 1), body[8:], strict=True):
            io = bank == BANKS["io"] or bank == BANKS["cpu"] and self.machine._io_visible()
            if io and 0xD000 <= address <= 0xDFFF:
                self.machine.io[address - 0xD000] = value
            else:
                self.machine.ram[address] = value

    def do_12(self, body):                              # a new breakpoint
        first, last, stop, enabled, kinds, _, _ = struct.unpack("<HHBBBBB", body)
        number = self.machine.checkpoint_add(first, last, bool(stop), bool(kinds & 4), bool(kinds & 1),
                                             bool(kinds & 2))["checkpoint_num"]
        self.machine._toggle(number, bool(enabled))
        return self.info(number)

    def do_13(self, body):                              # delete it
        self.machine.checkpoint_delete(self.checkpoint(body))

    def do_14(self, _):                                 # list them all
        for number in self.machine.checkpoints:
            self.send(0x11, self.info(number), self.request)
        return struct.pack("<I", len(self.machine.checkpoints))

    def do_15(self, body):                              # switch it on or off
        self.machine._toggle(self.checkpoint(body), bool(body[4]))

    def do_22(self, body):                              # its condition
        number = self.checkpoint(body)
        match = re.fullmatch(r"RL (==|!=) \$([0-9a-f]{2})", body[5:5 + body[4]].decode())
        if not match:
            raise Error(0x8F)
        self.machine.checkpoints[number]["condition"] = match[1], int(match[2], 16)

    def do_31(self, _):
        return self.registers()

    def do_32(self, body):                              # set registers
        names = {number: name for name, number in REGISTERS.items()}
        for at in range(3, len(body), 4):
            _, number, value = struct.unpack_from("<BBH", body, at)
            setattr(self.machine.cpu, "status" if names[number] == "FL" else names[number].lower(), value)
        return self.registers()

    def do_51(self, body):                              # a setting of VICE
        name = body[1:].decode()
        if name == "MonitorLogFileName":
            value = b"another" if self.fault == "stranger" else self.options.get("-monlogname", "").encode()
            return bytes([0, len(value)]) + value
        if name == "MachineVideoStandard":
            return struct.pack("<BBI", 1, 4, 7 if "-fakeother" in self.options else 1 if self.pal else 2)
        raise Error(0x01)

    def do_71(self, body):                              # step
        self.steps = struct.unpack("<BH", body)[1]
        if self.trapped:                                # as in the real one, the first instruction is counted, not run
            self.steps -= 1
            self.nothing = not self.steps
        self.go()

    def do_72(self, body):                              # a text for the keyboard buffer, which goes to $0277 here
        self.machine.ram[0x0277:0x0277 + body[0]] = body[1:]

    def do_81(self, _):
        pass

    def do_82(self, _):
        return struct.pack("<H", len(BANKS)) + b"".join(struct.pack("<BHB", len(name) + 3, number, len(name)) + name.encode()
                                                        for name, number in BANKS.items())

    def do_83(self, _):
        return struct.pack("<H", len(REGISTERS)) + b"".join(
            struct.pack("<BBBB", len(name) + 3, number, 16, len(name)) + name.encode() for name, number in REGISTERS.items())

    def do_aa(self, _):
        self.steps = 0
        self.go()

    def do_cc(self, _):
        self.steps = 0
        self.power_on()
        self.go()


def serve(words):
    options = {word: following for word, following in zip(words, [*words[1:], ""]) if word[0] in "-+"}
    if "-initbreak" in options:
        sys.exit("a real one would wait for a window here")
    fault = options.get("-fakefault")
    if fault == "nostart":
        sys.exit("made-up reason")
    if fault == "deaf":
        time.sleep(600)
    Server(options).listen(int(options["-binarymonitoraddress"].rpartition(":")[2]))


if __name__ == "__main__":
    serve(sys.argv[1:])
