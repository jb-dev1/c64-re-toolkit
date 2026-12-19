#!/usr/bin/env python3
"""A stand-in for VICE with the vice-mcp add-on, so that tools which use c64re.emulator can be tested without VICE.

    from tests.fakevice import config
    with Emulator(config()) as emulator: ...            # starts this file as if it were VICE

It answers the commands that c64re.emulator uses, over the same kind of connection. Its machine is c64re.cpu with 64 KB of
RAM, a few made-up bytes for the ROM, the registers of the chips as plain memory, except the line of the picture, and a
keyboard and joysticks. After power-on a made-up program counts in $00fb and $00fc for ever. There is no picture but a plain
one in the colour of the border, and no drive: a disk is only remembered. A program that has written $81 to $dc0d gets an interrupt after each frame,
if the flag I allows it. The KERNAL has a made-up routine for loading at $ffd5, which puts $2000 into $ae and $af, counts them
up to $2002, and returns that in X and Y.

It copies what was seen in the real one and matters to a caller: a breakpoint on the instruction where the machine stands
stops it at once, before that instruction runs, unless such a breakpoint stopped it there (the real one does that only
sometimes, depending on how it stopped), and a step of one instruction then says it is done; after a stop at the end of a
frame, while there is any breakpoint, the first instruction of a step is counted but does not run; a write by hand sets off a
breakpoint, and so does
reading $0000 or $0001 by hand; the log of the monitor names the instruction that used an address, but for the last one before
the machine stops without a breakpoint only when it goes on again, with what is in the registers and memory then; the last
part of the log is kept back; the numbers of breakpoints begin again when none is left; held keys are lost when a snapshot is
loaded; and a snapshot that was loaded only once into a new emulator does not go on as it should. The memory switch at $0001
follows the outputs set at $0000, and there is a character ROM of made-up bytes.

A test can ask for a fault with config(fault="KIND:COMMAND"):
    hang        the command is carried out, but no answer comes
    refuse      the answer is an error
    garbage     the answer is not JSON
    die         the emulator ends in the middle of the command
    slow        a frame does not end in time
    differ      no command, but a frame: after it, $0002 and $0003 hold something else in every emulator
    otherlog    no command: the monitor's log names the registers AC, XR and YR, as another version of VICE might
and without a command: "nostart" (it ends at once), "deaf" (it runs but does not listen), "old" (a command is missing).
config(log=FILE) lists the commands that arrived in a file, one on each line. config(autostart=FILE) puts a program file (two
bytes of its address, then its bytes) into the RAM at power-on and starts it there, as if it had been loaded, because the
stand-in has no drive.

FakeVice is the machine alone, for tests in one process: FakeVice()("vice_memory_read", address=0, size=1).
"""
import http.server
import json
import os
import struct
import sys
import threading
import time
import zlib

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from c64re.cpu import Cpu, CpuError  # noqa: E402
from c64re.disasm import instruction_text, Instruction, operand_value  # noqa: E402
from c64re.opcodes import OPCODES  # noqa: E402

RESET = 0xFCE2
PROGRAM = bytes.fromhex("a2ff 78 9a e6fb d0fc e6fc 4ce6fc")     # ldx #$ff, sei, txs, inc $fb, bne, inc $fc, jmp
# ldy #$20, sty $ae, lda #$00, sta $ae, sty $af, lda #$02, sta $ae, ldx $ae, clc, rts
LOAD, LOADING = 0xFFD5, bytes.fromhex("a020 84ae a900 85ae 84af a902 85ae a6ae 18 60")
ROMS = ((0xA000, 0xBFFF), (0xE000, 0xFFFF))
COMMANDS = ("ping execution_step frame_advance registers_get registers_set memory_read memory_write checkpoint_add "
            "checkpoint_delete checkpoint_list checkpoint_set_condition checkpoint_toggle keyboard_matrix keyboard_restore "
            "joystick_set disk_attach disk_detach snapshot_save snapshot_load display_screenshot cycles_stopwatch").split()


def config(fault=None, log=None, autostart=None, **entries):
    """A c64re.emulator.Config that starts this file."""
    from c64re.emulator import Config
    arguments = (*entries.pop("arguments", ()), *(("-fakefault", fault) if fault else ()), *(("-fakelog", log) if log else ()),
                 *(("-fakeprogram", autostart) if autostart else ()))
    return Config(**{"program": os.path.abspath(__file__), "display": "none", "ports": (6700, 6799), "start_limit": 20,
                     "answer_limit": 10, "arguments": arguments, **entries})


class Refused(Exception):
    pass


class FakeVice:
    """Call it with the name of a command and its parameters. `on_frame`, if set, is called with it after every frame."""

    def __init__(self, cycles_per_frame=17095, folder=None, log=None):
        self.cycles_per_frame, self.folder = cycles_per_frame, folder
        self.io = bytearray(0x1000)
        self.cpu = Cpu()
        self.ram = self.cpu.memory
        self.ram[RESET:RESET + len(PROGRAM)] = PROGRAM
        self.ram[0:2] = b"\x2f\x37"
        self.cpu.pc, self.cpu.sp = RESET, 0
        self.cpu.on_read, self.cpu.on_write = self._read, self._write
        # As in the real one, line 0 begins at cycle 0, and a frame ends at the beginning of line 12 in NTSC, 0 in PAL. Unlike
        # the real one, the stand-in begins at the beginning of a frame, so that each frame is whole.
        self.cpu.cycles = 12 * 65 if cycles_per_frame == 17095 else 0
        self.frame, self.next_frame = 0, self.cpu.cycles + cycles_per_frame
        self.keys, self.sticks, self.disks = set(), {1: 0, 2: 0}, {}
        self.checkpoints, self.number, self.watched, self.hits = {}, 0, [], set()
        self.unlogged = []              # uses of memory by the last instruction that are not in the log yet
        self.names = ("A", "X", "Y")    # of the registers in the log
        self.log = open(log, "a", encoding="ascii") if log else None
        self.last = None                # the address of the last instruction
        self.interrupt = False          # one is waiting
        self.settled = None             # the snapshot that was loaded last, as long as nothing ran
        self.stood = None               # where a breakpoint on running stopped the machine, before the instruction there
        self.trapped = False            # it stopped at the end of a frame
        self.on_frame = None

    # ------------------------------------------------------------------------------------------------ the machine

    @property
    def lines(self):
        """The memory switch: bits that are no outputs read as 1."""
        return (self.ram[1] | ~self.ram[0]) & 7

    def _io_visible(self):
        return self.lines & 4 and self.lines & 3

    def _view(self, address, bank):
        visible = {"cpu": self._io_visible(), "default": self._io_visible(), "io": True}.get(bank, False)
        if 0xD000 <= address <= 0xDFFF and visible:
            if address in (0xDC00, 0xDC01):
                return self._port(address)
            if address in (0xD011, 0xD012):         # the line of the picture
                return self.io[0x11] & 0x7F | self.line >> 8 << 7 if address == 0xD011 else self.line & 0xFF
            return self.io[address - 0xD000]
        switch = self.lines
        if 0xD000 <= address <= 0xDFFF and (bank == "rom" or bank in ("cpu", "default") and switch & 3):
            return address * 7 & 0xFF          # the character ROM
        if address == 1 and bank in ("cpu", "default"):
            return self.ram[1] & self.ram[0] | ~self.ram[0] & 0x17
        for (first, last), mapped in zip(ROMS, (switch & 3 == 3, switch & 2)):
            # The made-up ROMs hold only $ea, except for the program, which is also in the RAM below at power-on.
            if first <= address <= last and (bank == "rom" or bank in ("cpu", "default") and mapped):
                if LOAD <= address < LOAD + len(LOADING):
                    return LOADING[address - LOAD]
                return PROGRAM[address - RESET] if RESET <= address < RESET + len(PROGRAM) else 0xEA
        return self.ram[address]

    def _port(self, address):
        if address == 0xDC00:
            return self.io[0xC00] & ~self.sticks[2] & 0xFF
        value = ~self.sticks[1] & 0xFF
        for row, column in self.keys:
            if not self.io[0xC00] >> row & 1:
                value &= ~(1 << column)
        return value

    def _watch(self, address, kind):
        """Remember a use of memory, if any breakpoint watches memory. It is compared with them after the instruction."""
        if any(checkpoint["check_load"] or checkpoint["check_store"] for checkpoint in self.checkpoints.values()):
            self.watched.append((address, kind))

    def _hits(self):
        """Compare what was remembered, and the next instruction, with the breakpoints. Returns whether one stops."""
        uses = [*sorted(self.watched, key=lambda use: use[1]), (self.cpu.pc, "check_exec")]     # reading first
        stops, self.watched, self.hits, self.unlogged = False, [], set(), uses[:-1]
        for address, kind in uses:
            for checkpoint in self._matching(address, kind):
                checkpoint["hit_count"] += 1
                self.hits.add(checkpoint["checkpoint_num"])
                if kind == "check_exec":
                    self._write_log(checkpoint, "exec", address)
                    self.stood = address if checkpoint["stop"] else self.stood
                stops = stops or checkpoint["stop"]
        if stops:
            self._write_late()
        return stops

    def _at_once(self):
        """Whether a breakpoint on the instruction where the machine stands stops it before that instruction runs."""
        pc = self.cpu.pc
        stopping = [checkpoint for checkpoint in self._matching(pc, "check_exec") if checkpoint["stop"]]
        if self.stood == pc or not stopping:
            return False
        self.hits = set()
        for checkpoint in stopping:
            checkpoint["hit_count"] += 1
            self.hits.add(checkpoint["checkpoint_num"])
        self.stood = pc
        return True

    def _matching(self, address, kind):
        return [checkpoint for checkpoint in self.checkpoints.values()
                if checkpoint["enabled"] and checkpoint[kind] and checkpoint["start"] <= address <= checkpoint["end"]
                and self._holds(checkpoint.get("condition"))]

    def _write_late(self):
        """Log the uses of memory by the last instruction, with the breakpoints, registers and memory that there are now."""
        for address, kind in self.unlogged:
            for checkpoint in self._matching(address, kind):
                self._write_log(checkpoint, kind.removeprefix("check_"), address)
        self.unlogged = []

    def _write_log(self, checkpoint, kind, address):
        if not self.log:
            return
        cpu, pc = self.cpu, self.cpu.pc if kind == "exec" else self.last
        opcode = OPCODES.get(self._view(pc, "cpu"))
        data = bytes(self._view(pc + at & 0xFFFF, "cpu") for at in range(opcode.length if opcode else 1))
        text = "???"
        if opcode:
            text = instruction_text(Instruction(pc, data, opcode, operand_value(opcode, pc, data), None)).upper()
        flags = "".join(name if cpu.status & bit else "." for name, bit in zip("NV", (128, 64))) + "-" + "".join(
            name if cpu.status & bit and name != "B" else "." for name, bit in zip("BDIZC", (16, 8, 4, 2, 1)))
        self.log.write(f"#{checkpoint['checkpoint_num']} ({'Stop on' if checkpoint['stop'] else 'Trace'} {kind:>5} "
                       f"{address:04x})  {self.line:3}/${self.line:03x},   0/$00\n"
                       f".C:{pc:04x}  {data.hex(' ').upper():8}    {text:15}- {self.names[0]}:{cpu.a:02X} "
                       f"{self.names[1]}:{cpu.x:02X} {self.names[2]}:{cpu.y:02X} "
                       f"SP:{cpu.sp:02x} {flags} {cpu.cycles:10}\n")

    @property
    def line(self):
        """The line of the picture. As in VICE, a frame ends at the beginning of line 12 in NTSC, and of line 0 in PAL."""
        lines, cycles = (263, 65) if self.cycles_per_frame == 17095 else (312, 63)
        return self.cpu.cycles // cycles % lines

    def _holds(self, condition):
        """Conditions are for tests/fakemonitor.py: None, or "==" or "!=" and a line of the picture."""
        return condition is None or (self.line == condition[1]) == (condition[0] == "==")

    def _read(self, address):
        opcode = OPCODES.get(self._view(self.last, "cpu"))
        if opcode is None or opcode.mode != "imm":      # VICE does not count the value after a "#"
            self._watch(address, "check_load")
        return self._view(address, "cpu")

    def _write(self, address, value):
        self._watch(address, "check_store")
        if 0xD000 <= address <= 0xDFFF and self._io_visible():
            self.io[address - 0xD000] = value
            return True

    def _instruction(self):
        """Run one instruction. Returns whether a breakpoint stops the machine after it."""
        self._write_late()
        self.settled, self.last, self.stood, self.trapped = None, self.cpu.pc, None, False
        try:
            self._step()
        except CpuError:                # a crashed processor does nothing, but time goes on
            self.cpu.cycles += 2
        if self.interrupt and not self.cpu.i:
            self._take_interrupt()      # before the breakpoints are looked at, as in the real one
        return self._hits()

    def _step(self):
        """One instruction, also from a ROM. c64re.cpu takes its instructions from the RAM, so put them there for a moment."""
        cpu = self.cpu
        if cpu.pc < 0x9FFE:
            return cpu.step()
        places = [cpu.pc + at & 0xFFFF for at in range(3) if cpu.pc + at & 0xFFFF >= 0xA000]
        below = bytes(self.ram[place] for place in places)
        shown = bytes(self._view(place, "cpu") for place in places)
        if shown == below:
            return cpu.step()
        for place, value in zip(places, shown):
            self.ram[place] = value
        try:
            cpu.step()
        finally:
            for place, value in zip(places, below):
                self.ram[place] = value

    def _take_interrupt(self):
        cpu, self.interrupt = self.cpu, False
        for value in (cpu.pc >> 8, cpu.pc & 0xFF, cpu.status & ~0x10):
            cpu.push(value)
        cpu.pc = cpu.read(0xFFFE) | cpu.read(0xFFFF) << 8
        cpu.i = 1
        cpu.cycles += 7

    # ------------------------------------------------------------------------------------------------ the commands

    def __call__(self, name, /, **parameters):
        short = name.removeprefix("vice_")
        if short not in COMMANDS:
            raise Refused("Tool not found")
        return {"status": "ok", **(getattr(self, short)(**parameters) or {})}

    def ping(self):
        return {"version": "fake", "machine": "C64SC", "execution": "paused"}

    def frame_advance(self, frames=1):
        if self._at_once():
            return {"frames": 0, "PC": self.cpu.pc, "stopped_early": True, "message": "Something else stopped it"}
        done = 0
        while done < frames:
            stopped = self._instruction()
            done += self._frame_ended()
            if stopped:
                return {"frames": done, "PC": self.cpu.pc, "stopped_early": True, "message": "Something else stopped it"}
        self.trapped = True
        return {"frames": done, "PC": self.cpu.pc, "message": "Stopped at the frame boundary"}

    def _frame_ended(self):
        """Whether a frame ended with the last instruction."""
        if self.cpu.cycles < self.next_frame:
            return False
        self.next_frame += self.cycles_per_frame
        self.frame += 1
        self.interrupt = self.interrupt or self.io[0xC0D] == 0x81
        if self.on_frame:
            self.on_frame(self)
        return True

    def execution_step(self, count=1):
        if self._at_once():
            return {"completed": True, "PC": self.cpu.pc}
        if self.trapped and self.checkpoints:
            self.trapped, count = False, count - 1
        for done in range(1, count + 1):
            stopped = self._instruction()
            self._frame_ended()
            if stopped and done < count:
                return {"completed": False, "stopped_early": True}
        return {"completed": True, "PC": self.cpu.pc}

    def registers_get(self):
        cpu = self.cpu
        return {"PC": cpu.pc, "A": cpu.a, "X": cpu.x, "Y": cpu.y, "SP": cpu.sp,
                **{name.upper(): bool(getattr(cpu, name)) for name in "nvdizc"}, "B": False}

    def registers_set(self, register, value):
        setattr(self.cpu, register.lower(), value)

    def memory_read(self, address, size, bank="cpu", encoding="hex"):
        if not 1 <= size <= 65535:
            raise Refused("Size out of range (must be 1-65535)")
        if bank == "cpu" and address < 2:
            self._watch(address, "check_load")
        return {"data_hex": bytes(self._view(at & 0xFFFF, bank) for at in range(address, address + size)).hex()}

    def memory_write(self, address, data):
        for at, value in enumerate(data, address):
            if not self._write(at, value):
                self.ram[at] = value

    def checkpoint_add(self, start, end=None, stop=True, exec=False, load=False, store=False):
        self.number += 1
        self.checkpoints[self.number] = {
            "checkpoint_num": self.number, "start": start, "end": start if end is None else end, "stop": stop,
            "check_exec": exec or not (load or store), "check_load": load, "check_store": store, "enabled": True,
            "hit_count": 0}
        if self.log:
            kinds = "".join(f" {name}" for name, on in (("load", load), ("store", store), ("exec", exec)) if on) or " exec"
            self.log.write(f"{'BREAK' if stop else 'TRACE'}: {self.number}  C:${start:04x}-${start if end is None else end:04x}"
                           f"  ({'Stop on' if stop else 'Trace'}{kinds})\n")
        return {"checkpoint_num": self.number}

    def _checkpoint(self, number):
        if number not in self.checkpoints:
            raise Refused("Checkpoint not found")
        return self.checkpoints[number]

    def checkpoint_delete(self, checkpoint_num):
        self._checkpoint(checkpoint_num)
        del self.checkpoints[checkpoint_num]
        self.number = self.number if self.checkpoints else 0        # it begins again

    def checkpoint_list(self):
        return {"checkpoints": list(self.checkpoints.values())}

    def checkpoint_toggle(self, checkpoint_num, enabled):
        """As in the real one: it answers, but the breakpoint stays as it was."""
        self._checkpoint(checkpoint_num)
        return {"checkpoint_num": checkpoint_num, "enabled": enabled}

    def _toggle(self, checkpoint_num, enabled):
        """What tests/fakemonitor.py needs: the ordinary VICE does switch them."""
        self._checkpoint(checkpoint_num)["enabled"] = enabled

    def checkpoint_set_condition(self, checkpoint_num, condition):
        raise Refused("the stand-in knows no conditions")

    def keyboard_matrix(self, row, col, pressed=True):
        (self.keys.add if pressed else self.keys.discard)((row, col))

    def keyboard_restore(self, pressed=True):
        pass

    def joystick_set(self, port, direction=(), fire=False):
        self.sticks[port] = sum(1 << ("up", "down", "left", "right").index(name) for name in direction) | fire << 4

    def disk_attach(self, unit, path):
        if not os.path.isfile(path):
            raise Refused("Failed to attach disk image")
        self.disks[unit] = path

    def disk_detach(self, unit):
        self.disks.pop(unit, None)

    def _snapshot(self, name):
        return os.path.join(self.folder or os.environ["XDG_CONFIG_HOME"], "vice", "mcp_snapshots", name + ".vsf")

    def snapshot_save(self, name, include_disks=False):
        state = {"ram": self.ram.hex(), "io": self.io.hex(), "frame": self.frame, "next": self.next_frame,
                 "cycles": self.cpu.cycles, "registers": self.registers_get()}
        with open(self._snapshot(name), "w", encoding="ascii") as file:
            json.dump(state, file)
        with open(self._snapshot(name)[:-4] + ".json", "w", encoding="ascii") as file:
            file.write("{}")

    def snapshot_load(self, name):
        with open(self._snapshot(name), encoding="ascii") as file:
            state = json.load(file)
        self.ram[:], self.io[:] = bytes.fromhex(state["ram"]), bytes.fromhex(state["io"])
        self.frame, self.next_frame, self.cpu.cycles = state["frame"], state["next"], state["cycles"]
        for register, value in state["registers"].items():
            self.registers_set(register, int(value))
        self.keys, self.sticks = set(), {1: 0, 2: 0}
        if self.settled != name:
            self.next_frame += 100
        self.settled = name

    def display_screenshot(self, path, format="PNG"):
        if format.upper() not in ("PNG", "BMP"):
            raise Refused("format must be PNG or BMP")
        with open(path, "wb") as file:
            file.write((png if format.upper() == "PNG" else bmp)(384, 247, self.io[0x20] & 15))

    def cycles_stopwatch(self, action):
        return {"cycles": self.cpu.cycles}


def png(width, height, colour):
    """A grey picture."""
    def part(name, data):
        return struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name + data))
    rows = (b"\0" + bytes([colour * 17]) * width) * height
    return (b"\x89PNG\r\n\x1a\n" + part(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)) +
            part(b"IDAT", zlib.compress(rows)) + part(b"IEND", b""))


PALETTE = [(number * 17, 255 - number * 17, number * 5) for number in range(16)]      # made-up colours


def bmp(width, height, colour, palette=PALETTE):
    """A picture in one colour, as VICE writes it: 4 bits a pixel, rows from the bottom, the colours in the order of the colour
    numbers."""
    stride = (width * 4 + 31) // 32 * 4
    row = bytes([colour * 17]) * (width // 2) + bytes(stride - width // 2)
    colours = b"".join(bytes([blue, green, red, 0]) for red, green, blue in palette)
    pixels = row * height
    start = 14 + 40 + len(colours)
    return (b"BM" + struct.pack("<IHHI", start + len(pixels), 0, 0, start) +
            struct.pack("<IiiHHIIiiII", 40, width, height, 1, 4, 0, len(pixels), 3937, 3937, 16, 16) + colours + pixels)


# ---------------------------------------------------------------------------------------------------- as a program

def serve(words):
    options = dict(zip(words, words[1:]))
    fault, _, faulty = options.get("-fakefault", "").partition(":")
    if fault == "nostart":
        sys.exit("made-up reason")
    if fault == "deaf":
        time.sleep(600)
    machine = FakeVice(19656 if options.get("-model") == "c64" else 17095, log=options.get("-monlogname"))
    if fault == "otherlog":
        machine.names = ("AC", "XR", "YR")
    if fault == "differ":
        def differ(machine):
            if machine.frame == int(faulty):
                machine.ram[2:4] = struct.pack("<H", os.getpid() & 0xFFFF)
        machine.on_frame = differ
    if "-8" in options:
        machine.disk_attach(8, options["-8"])
    if "-fakeprogram" in options:
        with open(options["-fakeprogram"], "rb") as file:
            data = file.read()
        start = data[0] | data[1] << 8
        machine.ram[start:start + len(data) - 2] = data[2:]
        machine.cpu.pc = start
    one_at_a_time = threading.Lock()

    def answer(name, parameters):
        if "-fakelog" in options:
            with open(options["-fakelog"], "a", encoding="utf-8") as file:
                file.write(name + "\n")
        if name == faulty and fault == "die":
            os._exit(3)
        if name == faulty and fault == "refuse":
            raise Refused("made-up refusal")
        if name == faulty and fault == "slow":
            return {"status": "ok", "frames": 0, "stopped_early": True, "timed_out": True}
        result = machine(name, **parameters)
        if name == faulty and fault == "hang":
            time.sleep(600)
        return result

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.headers["Authorization"] != "Bearer " + options.get("-mcpservertoken", ""):
                return self.reply(401, b"{}")
            parameters = request["params"]
            if request["method"] == "tools/list":
                names = [name for name in COMMANDS if fault != "old" or name != "frame_advance"]
                result = {"result": {"tools": [{"name": "vice." + name} for name in names]}}
            elif parameters["name"] == faulty and fault == "garbage":
                return self.reply(200, b"<html>")
            else:
                try:
                    with one_at_a_time:
                        text = json.dumps(answer(parameters["name"], parameters["arguments"]))
                    result = {"result": {"content": [{"type": "text", "text": text}]}}
                except Refused as error:
                    result = {"error": {"code": -32602, "message": str(error)}}
            self.reply(200, json.dumps({"jsonrpc": "2.0", "id": request["id"], **result}).encode())

        def reply(self, status, body):
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    http.server.ThreadingHTTPServer.request_queue_size = 50
    http.server.ThreadingHTTPServer(("127.0.0.1", int(options["-mcpserverport"])), Handler).serve_forever()


if __name__ == "__main__":
    serve(sys.argv[1:])
