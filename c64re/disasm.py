r"""Turn the bytes of a C64 program into 6502 code, follow it from its starting points, and say who uses an address.

    from c64re.disasm import Notes, listing, references, trace
    from c64re.memory import Memory
    memory = Memory()
    memory.load_file("game.prg")
    result = trace(memory, entries=[0x0810], inline={0x0900: 2})
    result.instructions[0x0810].text            # "lda #$05"
    result.problems                             # what could not be followed
    result.self_modifying                       # instructions that write into code
    references(result, 0xD020)                  # who reads, writes, calls or jumps to it
    print(listing(result, Notes(labels={0x0810: "start"})))

Run "python3 -m c64re.disasm --help" for the command line.

The trace reads the program and does not run it. It follows every branch, call and jump whose target is in the code itself.
Bytes that it does not reach are shown as data, but may be code that is reached in a way it cannot see. It does not know
which way a branch goes, so it also follows the bytes after a branch that is always taken, such as "clc" then "bcc", and
shows data there as code.
"""
import argparse
import re
import sys
from collections import namedtuple

from c64re.g64 import G64Error, count_of, petscii, read_input, run_command
from c64re.memory import SIZE, add_files, address_range, hexadecimal, load_files, range_text, ranges
from c64re.opcodes import OPCODES, operand_value, reach

UNOFFICIAL, CUT_OFF = "an unofficial opcode", "cut off by the end of the loaded memory"
ROW = 8                                         # data bytes in a line of a listing
DETECT = 24                                     # how many instructions of a routine the search for inline bytes reads
NOTES_LIMIT = 4 * 1024 * 1024


class DisasmError(G64Error):
    """The request makes no sense; the message says why."""


class Instruction(namedtuple("Instruction", "address data opcode operand problem")):
    """One instruction, or one byte that is none: then `opcode` is None and `problem` says why. `operand` is the number
    in it, or the address that a branch goes to."""
    __slots__ = ()

    @property
    def text(self):
        return instruction_text(self)

    @property
    def following(self):
        return self.address + len(self.data)


# kind is one of those in PROBLEMS. address is where it happens, target an address it concerns, or None.
Problem = namedtuple("Problem", "kind address target text")

# A place that uses an address. use: read, write, modify (reads and writes), call, jump, branch or pointer. certain: False
# if it depends on an index register.
Reference = namedtuple("Reference", "instruction use certain")

# An instruction that writes into code. target: the first byte of code that it can change. changed: the instruction there,
# or None when it is one of the bytes after a call. certain as above.
CodeWrite = namedtuple("CodeWrite", "instruction target changed certain")

# A routine that seems to read the bytes after a call to it, and why.
InlineRoutine = namedtuple("InlineRoutine", "address reason calls")

PROBLEMS = {"computed jump": "Computed jumps, not followed",
            "unofficial": "Unofficial opcodes, where the trace stopped",
            "brk": "BRK, where the trace stopped; often a sign that data was taken for code",
            "outside": "Places outside the loaded memory that the code goes to. Calls there are taken to come back",
            "end": "Code that runs out of the loaded memory",
            "overlap": "Instructions that share bytes with others",
            "inline": "Bytes after a call that could not be skipped"}


# ------------------------------------------------------------------------------------------------ single instructions

def decode(memory, address):
    """The Instruction at an address of a Memory."""
    if not memory.is_loaded(address):
        raise DisasmError(f"nothing is loaded at ${address:04x}")
    opcode = OPCODES.get(memory.data[address])
    if opcode is None:
        return Instruction(address, bytes(memory.data[address:address + 1]), None, None, UNOFFICIAL)
    if not memory.is_loaded(address, opcode.length):
        return Instruction(address, bytes(memory.data[address:address + 1]), None, None, CUT_OFF)
    data = bytes(memory.data[address:address + opcode.length])
    return Instruction(address, data, opcode, operand_value(opcode, address, data), None)


def instruction_text(instruction, name=None):
    """The instruction as text. name(address) may return a name to use instead of the number, or None."""
    opcode, operand = instruction.opcode, instruction.operand
    if opcode is None:
        return f".byte ${instruction.data[0]:02x}"
    if opcode.mode == "imp":
        return opcode.mnemonic
    if opcode.mode == "acc":
        return f"{opcode.mnemonic} a"
    if opcode.mode == "imm":
        return f"{opcode.mnemonic} #${operand:02x}"
    digits = 2 if opcode.mode in ("zp", "zpx", "zpy", "izx", "izy") else 4
    place = name and name(operand) or f"${operand:0{digits}x}"
    form = {"zpx": "{},x", "abx": "{},x", "zpy": "{},y", "aby": "{},y", "izx": "({},x)", "izy": "({}),y",
            "ind": "({})"}.get(opcode.mode, "{}")
    return f"{opcode.mnemonic} {form.format(place)}"


def disassemble(memory, first, last):
    """Every Instruction from `first` up to `last`, one after the other, as if all of it were code. The last one may end
    after `last`."""
    address = first
    while address <= last:
        instruction = decode(memory, address)
        yield instruction
        address = instruction.following


# ------------------------------------------------------------------------------------------------ tracing

class Trace:
    """What was reached. `instructions` is {address: Instruction}, `arguments` is {address of the first byte after a call:
    number of bytes}, for the calls whose routine was said to read them."""

    def __init__(self, memory):
        self.memory = memory
        self.instructions, self.arguments = {}, {}
        self.problems = []
        self.inline_routines = []               # the likely ones that were not named in `inline`

    @property
    def code(self):
        """(first, last) of each stretch of code."""
        return ranges(address for start, instruction in self.instructions.items()
                      for address in range(start, instruction.following))

    @property
    def data(self):
        """(first, last) of each stretch of loaded bytes that is not code, the bytes after calls included."""
        code = {address for first, last in self.code for address in range(first, last + 1)}
        return ranges(address for _, first, last in self.memory.parts for address in range(first, last + 1)
                      if address not in code)

    @property
    def self_modifying(self):
        """A CodeWrite for each instruction that writes into code, or into the bytes after a call, by its own address.
        Writes through a pointer are not among them: see pointer_writes."""
        owner = {}
        for start, count in self.arguments.items():
            owner.update(dict.fromkeys(range(start, start + count)))
        for start in sorted(self.instructions, reverse=True):       # where two overlap, the first one counts
            owner.update(dict.fromkeys(range(start, self.instructions[start].following), start))
        result = []
        for _, instruction in sorted(self.instructions.items()):
            opcode, operand = instruction.opcode, instruction.operand
            if opcode.use not in ("write", "modify") or opcode.mode in ("izx", "izy"):
                continue
            size = 0x100 if opcode.mode in ("zpx", "zpy") else SIZE
            steps = 0x100 if opcode.mode in ("zpx", "zpy", "abx", "aby") else 1
            target = next((address for address in ((operand + step) % size for step in range(steps))
                           if address in owner), None)
            if target is not None:
                changed = self.instructions.get(owner[target])
                result.append(CodeWrite(instruction, target, changed, steps == 1))
        return result

    @property
    def pointer_writes(self):
        """The instructions that write through a pointer, so that nobody can tell from the code alone where to."""
        return [instruction for _, instruction in sorted(self.instructions.items())
                if instruction.opcode.use == "write" and instruction.opcode.mode in ("izx", "izy")]


def trace(memory, entries, inline=None, code=()):
    """Follow the code from the starting points `entries`.

    inline: {address of a routine: what it does with the bytes after a call to it}, which is their number, "zero" for
        bytes up to and including the first 0, "stop" for a routine that does not come back to its caller, or a function
        (memory, address after the call) that returns where the code goes on, or None if it does not.
    code: (first, last) ranges that are code from beginning to end, also where nothing leads there."""
    inline = inline or {}
    for entry in entries:
        if not memory.is_loaded(entry):
            raise DisasmError(f"nothing is loaded at the starting point ${entry:04x}")
    for first, last in code:
        if not memory.is_loaded(first, last - first + 1):
            raise DisasmError(f"not all of the code range {range_text(first, last)} is loaded")
    result = Trace(memory)
    tracer = _Tracer(result, inline)
    for first, last in code:
        tracer.follow(first, last)
    tracer.todo += reversed(list(entries))
    while tracer.todo:
        tracer.follow(tracer.todo.pop())
    tracer.finish()
    return result


class _Tracer:
    def __init__(self, result, inline):
        self.result, self.memory, self.inline = result, result.memory, inline
        self.todo, self.problems, self.calls = [], {}, {}

    def problem(self, kind, address, text, target=None):
        self.problems[kind, address] = Problem(kind, address, target, text)

    def follow(self, address, last=None):
        """One path, up to where it ends. With `last`, everything up to there, whatever the instructions are."""
        previous, instructions = None, self.result.instructions
        while last is None or address <= last:
            if not self.memory.is_loaded(address):
                if previous is not None and last is None:
                    self.problem("end", previous, f"goes on at ${address & 0xFFFF:04x}, where nothing is loaded", address)
                return
            if address in instructions:
                if last is None:
                    return
                instruction = instructions[address]
            else:
                instruction = decode(self.memory, address)
            opcode = instruction.opcode
            if opcode is None:
                kind = "end" if instruction.problem == CUT_OFF else "unofficial"
                self.problem(kind, address, f"${instruction.data[0]:02x} is {UNOFFICIAL}" if kind == "unofficial"
                             else f"the instruction is {CUT_OFF}")
            else:
                instructions[address] = instruction
            goes_on = self.after(instruction)
            if last is not None and (goes_on is None or goes_on <= address):
                goes_on = instruction.following
            if goes_on is None:
                return
            previous, address = address, goes_on

    def after(self, instruction):
        """Where the code goes on after an instruction; None if it does not. Other places it can go to are put on the
        list."""
        opcode, address, target = instruction.opcode, instruction.address, instruction.operand
        if opcode is None:
            return None
        if opcode.mnemonic in ("rts", "rti"):
            return None
        if opcode.mnemonic == "brk":
            self.problem("brk", address, "BRK")
            return None
        if opcode.mode == "ind":
            second = target & 0xFF00 | target + 1 & 0xFF
            holds = "which is not loaded"
            if self.memory.is_loaded(target) and self.memory.is_loaded(second):
                holds = f"which holds ${self.memory.data[target] | self.memory.data[second] << 8:04x} as loaded"
            self.problem("computed jump", address, f"{instruction.text}: through ${target:04x}, {holds}", target)
            return None
        if opcode.use in ("branch", "call", "jump"):
            if self.memory.is_loaded(target):
                self.todo.append(target)
            else:
                self.problem("outside", address, instruction.text, target)
        if opcode.use == "jump":
            return None
        if opcode.use == "call":
            self.calls.setdefault(target, set()).add(address)
            if target in self.inline:
                return self.skip(instruction)
        return instruction.following

    def skip(self, call):
        """Where the code goes on after a call to a routine that reads the bytes after it."""
        rule, start = self.inline[call.operand], call.following
        if rule == "stop":
            return None
        if rule == "zero":
            end = start
            while self.memory.is_loaded(end) and self.memory.data[end]:
                end += 1
            end += 1
        elif callable(rule):
            end = rule(self.memory, start)
            if end is None:
                return None
        else:
            end = start + rule
        if end < start or end > start and not self.memory.is_loaded(start, end - start):
            self.problem("inline", call.address, f"{call.text}: the bytes after it go past the end of the loaded memory",
                         call.operand)
            return None
        if end > start:
            self.result.arguments[start] = end - start
        return end

    def finish(self):
        result, instructions = self.result, self.result.instructions
        ending = {instruction.following: instruction for instruction in instructions.values()}
        for address, instruction in instructions.items():
            for inside in range(address + 1, instruction.following):
                if inside in instructions:
                    self.problem("overlap", inside, f"{instructions[inside].text} lies inside "
                                 f"{instruction.text} at ${address:04x}", address)
            if instruction.opcode.mnemonic == "rts" and pushed_before(ending, address) >= 2:
                self.problem("computed jump", address, "rts after two bytes were pushed: probably a jump to that address")
        for start, count in result.arguments.items():
            for inside in range(start, start + count):
                if inside in instructions:
                    self.problem("overlap", inside, f"{instructions[inside].text} lies in the bytes after the call at "
                                 f"${start - 3:04x}", start - 3)
        order = list(PROBLEMS)
        result.problems = sorted(self.problems.values(), key=lambda problem: (order.index(problem.kind), problem.address))
        for target, calls in sorted(self.calls.items()):
            reason = None if target in self.inline else inline_reason(self.memory, target)
            if reason:
                result.inline_routines.append(InlineRoutine(target, reason, sorted(calls)))


def pushed_before(ending, address):
    """How many bytes more were pushed than pulled in the unbroken run of instructions that ends at an address. `ending`
    finds an instruction by the address after it."""
    pushed = 0
    while address in ending:
        instruction = ending[address]
        if instruction.opcode.use in ("branch", "call", "jump") or instruction.opcode.mnemonic in ("rts", "rti", "brk"):
            break
        pushed += {"pha": 1, "pla": -1}.get(instruction.opcode.mnemonic, 0)
        address = instruction.address
    return pushed


def inline_reason(memory, routine):
    """Why a routine seems to use its return address, and so perhaps the bytes after the call; None if it does not. Reads
    the start of the routine only, straight on, and follows no branches and no calls."""
    address, depth, indexed_from, pulled, seen = routine, 0, None, [], set()
    stored, text = set(), None
    for _ in range(DETECT):
        if address in seen or not memory.is_loaded(address):
            break
        seen.add(address)
        instruction = decode(memory, address)
        opcode, operand = instruction.opcode, instruction.operand
        if opcode is None:
            break
        if opcode.mnemonic in ("pha", "php"):
            depth += 1
        elif opcode.mnemonic in ("pla", "plp"):
            depth -= 1
            if depth < 0:
                pulled.append(address)
        elif opcode.mnemonic == "tsx":
            indexed_from = depth
        elif opcode.mode == "abx" and indexed_from is not None and operand - 0x0101 - indexed_from in (0, 1):
            text = text or f"reads its return address from the stack at ${address:04x}"
        elif opcode.mnemonic in ("ldx", "tax", "txs", "inx", "dex"):
            indexed_from = None
        if (pulled or text) and opcode.use == "write" and opcode.mode == "zp":
            stored.add(operand)
        if opcode.mode in ("izx", "izy") and {operand, operand + 1} & stored:
            return f"{text or f'pulls its return address at ${pulled[0]:04x}'} and reads through it at ${address:04x}"
        if opcode.mnemonic in ("rts", "rti", "brk") or opcode.mode == "ind":
            if opcode.mnemonic == "rts" and depth == -2:
                return (f"pulls its return address at ${pulled[0]:04x} and never puts it back: perhaps it does not come "
                        f"back to its caller")
            break
        address = operand if opcode.use == "jump" else instruction.following
    if pulled:
        return f"pulls its return address at ${pulled[0]:04x}"
    return text


# ------------------------------------------------------------------------------------------------ who uses an address

def references(result, first, last=None):
    """Every traced instruction that uses an address from `first` to `last`, as a Reference, in the order of the code.

    An instruction with an index register counts for the 256 addresses it can reach, with certain=False, except for the one
    it names. What is read or written through a pointer cannot be seen; only the use of the pointer itself is listed."""
    last = first if last is None else last
    found = []
    for _, instruction in sorted(result.instructions.items()):
        opcode = instruction.opcode
        how = reach(opcode, instruction.operand, first, last)
        if how:
            use = "pointer" if opcode.mode in ("ind", "izx", "izy") else opcode.use
            found.append(Reference(instruction, use, how == "exact"))
    return found


# ------------------------------------------------------------------------------------------------ notes and listings

class Notes:
    """What the user knows about a program: starting points, routines with bytes after the call, code ranges, labels and
    comments."""

    def __init__(self, entries=(), inline=None, code=(), labels=None, comments=None):
        self.entries, self.inline, self.code = list(entries), dict(inline or {}), list(code)
        self.labels, self.comments = dict(labels or {}), dict(comments or {})

    @classmethod
    def read(cls, path):
        """Read a file with one note on each line; see examples/notes.txt."""
        data, _ = read_input(path, NOTES_LIMIT)
        notes = cls()
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            raise DisasmError(f"{path}: not a text file in UTF-8") from None
        for number, line in enumerate(text.splitlines(), 1):
            if line.strip() and not line.lstrip().startswith("#"):
                try:
                    notes._add(*line.split(None, 2))
                except (argparse.ArgumentTypeError, DisasmError, TypeError) as error:
                    reason = "a note is a word, an address and perhaps a text" if isinstance(error, TypeError) else error
                    raise DisasmError(f"{path}, line {number}: {reason}") from None
        return notes

    def _add(self, kind, where, rest=""):
        rest = rest.strip()
        if kind in ("entry", "code") and rest and not rest.startswith("#"):
            raise DisasmError(f"nothing can follow the address: {rest}")
        if kind == "entry":
            self.entries.append(hexadecimal(where))
        elif kind == "code":
            self.code.append(address_range(where))
        elif kind == "inline":
            self._once(self.inline, hexadecimal(where), inline_rule(rest.partition("#")[0].strip()))
        elif kind == "label":
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", rest):
                raise DisasmError(f"not a name for a label: {rest}")
            if rest in self.labels.values():
                raise DisasmError(f"the label {rest} exists already")
            self._once(self.labels, hexadecimal(where), rest)
        elif kind == "comment":
            self._once(self.comments, hexadecimal(where), rest)
        else:
            raise DisasmError(f"not a kind of note: {kind}")

    @staticmethod
    def _once(table, address, value):
        if address in table:
            raise DisasmError(f"${address:04x} has such a note already")
        table[address] = value


def inline_rule(text):
    if text in ("zero", "stop"):
        return text
    if re.fullmatch(r"[0-9]{1,3}", text):
        return int(text)
    raise argparse.ArgumentTypeError(f"not a number of bytes, zero or stop: {text}")


def automatic_labels(result, taken=()):
    """Names for the places in the code that other code goes to, or changes: sub_1234 for routines, loc_1234 for others."""
    kinds = {}
    for instruction in result.instructions.values():
        if instruction.opcode.use in ("call", "jump", "branch") and instruction.opcode.mode != "ind":
            if instruction.operand in result.instructions:
                kinds.setdefault(instruction.operand, set()).add(instruction.opcode.use)
    for write in result.self_modifying:
        if write.changed and write.certain:
            kinds.setdefault(write.changed.address, set())
    names = {address: f"{'sub' if 'call' in uses else 'loc'}_{address:04x}" for address, uses in kinds.items()}
    return {address: name for address, name in names.items() if name not in taken}


def listing(result, notes=None, first=None, last=None, automatic=True):
    """The loaded memory as text: code where the trace found some, and everything else as data.

    Code that other code changes is marked, and so is every instruction that does the changing."""
    notes = notes or Notes()
    instructions, memory = result.instructions, result.memory
    labels = dict(notes.labels)
    if automatic:
        labels = {**automatic_labels(result, set(labels.values())), **labels}
    inside = {address: start for start in sorted(instructions, reverse=True)
              for address in range(start, instructions[start].following)}

    def name(address):
        if address in labels:
            return labels[address]
        start = inside.get(address)
        return f"{labels[start]}+{address - start}" if start is not None and start in labels else None

    remarks = {}
    for address, text in notes.comments.items():
        remarks.setdefault(address, []).append(text)
    for write in result.self_modifying:
        may = "" if write.certain else "may "
        what = f"{may}change{'' if may else 's'} the code at ${write.target:04x}"
        if write.changed is None:
            what = f"{may}change{'' if may else 's'} the bytes after the call, at ${write.target:04x}"
        remarks.setdefault(write.instruction.address, []).append(f"SELF-MODIFYING: {what}")
        place = write.changed.address if write.changed else write.target
        remarks.setdefault(place, []).append(
            f"SELF-MODIFYING: {'' if write.certain else 'perhaps '}changed by ${write.instruction.address:04x}")
    for problem in result.problems:
        if problem.kind != "outside":
            remarks.setdefault(problem.address, []).append(problem.text)

    lines = []

    def put(address, data, text):
        if address in labels:
            lines.append(f"{labels[address]}:")
        comments = [remark for place in range(address, address + len(data)) for remark in remarks.get(place, ())
                    if place == address or place not in instructions]
        bytes_text = data.hex(" ") if len(data) <= 3 else ""
        head = f"${address:04x}  {bytes_text:8}  {text}"
        lines.append(f"{head:43} ; {comments[0]}" if comments else head)
        lines.extend(f"{'':44}; {comment}" for comment in comments[1:])

    starts = set(instructions) | set(labels) | set(notes.comments) | set(result.arguments)
    starts |= {start + count for start, count in result.arguments.items()}
    for part_first, part_last in ranges(address for _, low, high in memory.parts for address in range(low, high + 1)):
        address = max(part_first, first or 0)
        end = min(part_last, SIZE - 1 if last is None else last)
        if address > end:
            continue
        if lines:
            lines.append("")
        while address <= end:
            instruction = instructions.get(address)
            if instruction:
                put(address, instruction.data, instruction_text(instruction, name))
                for other in range(address + 1, instruction.following):     # code that starts in the middle of this
                    if other in instructions:
                        lines.append(f"; also ${other:04x}  {instruction_text(instructions[other], name)}")
                        lines.extend(f"{'':44}; {remark}" for remark in remarks.get(other, ()))
                    if other in labels:
                        lines.append(f"; {labels[other]} is at ${other:04x}")
                address = instruction.following
                rest = address                  # of one that started in the middle and is longer than this one
                while rest <= end and rest not in instructions and rest in inside:
                    rest += 1
                if rest > address:
                    remarks.setdefault(address, []).append(f"the rest of the instruction at ${inside[address]:04x}")
                    data = bytes(memory.data[address:rest])
                    put(address, data, ".byte " + ", ".join(f"${value:02x}" for value in data))
                    address = rest
                continue
            stop = address + 1
            while stop <= end and stop not in starts and stop - address < ROW:
                stop += 1
            row = bytes(memory.data[address:stop])
            text = ".byte " + ", ".join(f"${value:02x}" for value in row)
            put(address, row, f"{text:{6 + 5 * ROW}}  |{petscii(row, '.')}|")
            address = stop
    return "\n".join(lines) + "\n" if lines else ""


# ------------------------------------------------------------------------------------------------ reports

def shorten(addresses, most=8):
    text = ", ".join(f"${address:04x}" for address in addresses[:most])
    return text + (f" and {len(addresses) - most} more" if len(addresses) > most else "")


def warnings(result):
    """What anyone who reads the results must know: likely bytes after calls, and code that changes code."""
    lines = []
    if result.inline_routines:
        lines.append("Routines that may read the bytes after a call. The trace took those bytes for code. Say what is there "
                     "with --inline:")
        for routine in result.inline_routines:
            lines.append(f"  ${routine.address:04x} {routine.reason}; called from {shorten(routine.calls)}")
    writes = result.self_modifying
    if writes:
        lines.append("SELF-MODIFYING CODE. What these instructions change is shown as it was loaded, not as it runs:")
        for write in writes:
            what = f"{write.changed.text} at ${write.changed.address:04x}" if write.changed else "the bytes after a call"
            part = ""
            if write.changed:
                offset = write.target - write.changed.address
                part = "the opcode of " if not offset else "the operand of "
            lines.append(f"  ${write.instruction.address:04x}  {write.instruction.text:14}  "
                         f"{'changes' if write.certain else 'may change'} {part}{what}")
    else:
        lines.append("No traced instruction names an address in traced code to write to.")
    pointers = result.pointer_writes
    if pointers:
        lines.append(f"{count_of(len(pointers), 'instruction')} {'writes' if len(pointers) == 1 else 'write'} through a "
                     f"pointer, and could change code too: {shorten([item.address for item in pointers])}")
    return lines


def report(result):
    """The whole result of a trace, as lines of text."""
    size = sum(last - first + 1 for first, last in result.code)
    rest = sum(last - first + 1 for first, last in result.data)
    lines = [f"{count_of(len(result.instructions), 'instruction')} in {count_of(size, 'byte')} of code; "
             f"{count_of(rest, 'byte')} not reached as code"]
    lines += [f"  code {range_text(*pair)}" for pair in result.code]
    lines += [f"  data {range_text(*pair)}" for pair in result.data]
    for kind, title in PROBLEMS.items():
        problems = [problem for problem in result.problems if problem.kind == kind]
        if not problems:
            continue
        lines.append(f"{title}:")
        if kind == "outside":
            places = {}
            for problem in problems:
                places.setdefault((problem.target, problem.text), []).append(problem.address)
            lines += [f"  {text}  at {shorten(addresses)}" for (_, text), addresses in sorted(places.items())]
        else:
            lines += [f"  ${problem.address:04x}  {problem.text}" for problem in problems]
    return lines + warnings(result)


# ------------------------------------------------------------------------------------------------ command line

def command_range(arguments):
    memory = load_files(arguments.files)
    for instruction in disassemble(memory, *arguments.range):
        line = f"${instruction.address:04x}  {instruction.data.hex(' '):8}  {instruction.text}"
        print(f"{line:44}; {instruction.problem}" if instruction.problem else line)


def traced(arguments):
    memory = load_files(arguments.files)
    notes = Notes.read(arguments.notes) if arguments.notes else Notes()
    notes.entries += arguments.entry
    for address, rule in arguments.inline:
        notes.inline[address] = rule
    notes.code += arguments.code
    if not notes.entries and not notes.code:
        raise DisasmError("no starting point: give one with --entry, or in a file with --notes")
    return trace(memory, notes.entries, notes.inline, notes.code), notes


def command_trace(arguments):
    print("\n".join(report(traced(arguments)[0])))


def command_list(arguments):
    result, notes = traced(arguments)
    first, last = arguments.range or (None, None)
    print("\n".join(f"; {line}" for line in report(result)))
    print()
    print(listing(result, notes, first, last, not arguments.plain), end="")


def command_refs(arguments):
    result, _ = traced(arguments)
    first, last = arguments.range
    found = references(result, first, last)
    for reference in found:
        instruction = reference.instruction
        print(f"${instruction.address:04x}  {instruction.data.hex(' '):8}  {instruction.text:16} {reference.use}"
              f"{'' if reference.certain else ', if its index reaches that far'}")
    print(f"{count_of(len(found), 'instruction')} in the traced code {'uses' if len(found) == 1 else 'use'} "
          f"{range_text(first, last)}")
    print("\n".join(warnings(result)))


def inline_argument(text):
    address, separator, rule = text.partition("=")
    if not separator:
        raise argparse.ArgumentTypeError(f"not ADDRESS=COUNT: {text}")
    return hexadecimal(address), inline_rule(rule)


def make_parser():
    parser = argparse.ArgumentParser(prog="python3 -m c64re.disasm", description="Disassemble and trace 6502 code. All "
                                     "addresses are hexadecimal. FIRST-LAST includes LAST.")
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def command(name, function, text, range_help=None, traces=True):
        result = commands.add_parser(name, help=text, description=text)
        result.set_defaults(function=function)
        if range_help:
            result.add_argument("range", type=address_range, metavar="FIRST-LAST", help=range_help)
        add_files(result)
        if traces:
            result.add_argument("--entry", type=hexadecimal, action="append", default=[], metavar="ADDRESS",
                                help="a starting point of the code; can be given more than once")
            result.add_argument("--inline", type=inline_argument, action="append", default=[], metavar="ADDRESS=COUNT",
                                help="the routine there reads COUNT bytes after each call (decimal), or all up to a 0 "
                                     "(zero), or does not come back to its caller (stop)")
            result.add_argument("--code", type=address_range, action="append", default=[], metavar="FIRST-LAST",
                                help="all of this is code, also where nothing leads to it")
            result.add_argument("--notes", metavar="FILE", help="a file with such notes, and labels and comments")
        return result

    command("range", command_range, "Disassemble a range as if all of it were code.", "what to show", False)
    command("trace", command_trace, "Follow the code and report code, data and what could not be followed.")
    listing_parser = command("list", command_list, "Follow the code and print a listing.")
    listing_parser.add_argument("--range", type=address_range, metavar="FIRST-LAST", help="list only this")
    listing_parser.add_argument("--plain", action="store_true", help="make up no labels, only use those from the notes")
    command("refs", command_refs, "Follow the code and show who reads, writes, calls or jumps to an address.",
            "the address, or a range")
    return parser


def main(argv=None):
    return run_command(make_parser(), argv)


if __name__ == "__main__":
    sys.exit(main())
