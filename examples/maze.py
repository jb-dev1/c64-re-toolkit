"""A plug-in for c64re.explore: a made-up game of four rooms, two things to take and a locked door.

    python3 -m c64re.explore run emulator.ini examples/maze.py maze.explore

The game is a few hundred bytes of 6502, written here and put on a made-up disk. It knows four rooms: the hall, a store to
the east, a garden to the south, and a vault to the north, behind a locked door. A key lies in the store and a gem in the
vault. The joystick in port 2 walks (up is north), T takes what lies in the room, and U unlocks the door, in the hall and
with the key. Its whole graph is known: 14 states. tests/test_explore.py builds it from these rules and compares.

A plug-in is a Python file with these names. Only the first four are needed.

    start(play)         bring the game from power-on to its first state, with play.type(), play.wait() and so on
    ACTIONS             {name: function(play)}: what can be done in a state, as keys or joystick
    STATE               the memory that makes up a state: ranges such as "cf00-cf04"
    settled(emulator)   True when the game waits for the next action; looked at after each frame
    IGNORE              ranges in STATE that do not count, such as a clock
    IDLE                frames to let the first state run, to find more bytes that change by themselves and ignore them
    SETTLE_LIMIT        frames that an action may take until settled(); after them it counts as not settled
    START_LIMIT         the same for start()
    MODEL               "ntsc" or "pal", if the game needs one of them
    disks(folder)       {name: path} of the disks, which play.insert() names; it may write them into `folder`
    actions(memory)     the names of the actions to try in a state, from its 64 KB of RAM; without it, all of ACTIONS
    describe(memory)    a short text for a state, for the graph
"""
from c64re.opcodes import OPCODES
from c64re.testdisk import DiskMaker

# ---------------------------------------------------------------------------------------------------- the game

ROOM, ITEMS, DOOR, READY, CLOCK, ACTION = 0xCF00, 0xCF01, 0xCF02, 0xCF03, 0xCF04, 0xCF10
NAMES = ("hall", "store", "vault", "garden")
NORTH, SOUTH, EAST, WEST, TAKE, UNLOCK = 1, 2, 3, 4, 5, 6
EXITS = bytes([2, 3, 1, 0xFF,               # hall: north to the vault, south to the garden, east to the store
               0xFF, 0xFF, 0xFF, 0,         # store: west to the hall
               0xFF, 0, 0xFF, 0xFF,         # vault: south to the hall
               0, 0xFF, 0xFF, 0xFF])        # garden: north to the hall
LYING = bytes([0, 1, 2, 0])                 # what lies in each room: 1 the key, 2 the gem

GAME = [
    ("start", "sei", "imp", None),
    (None, "lda", "imm", 0xFF), (None, "sta", "abs", 0xDC02),      # port A of CIA 1: outputs, port B: inputs
    (None, "lda", "imm", 0x00), (None, "sta", "abs", 0xDC03),
    (None, "ldx", "imm", 4),
    ("clear", "sta", "abx", ROOM), (None, "dex", "imp", None), (None, "bpl", "rel", "clear"),
    ("main", "lda", "abs", ROOM), (None, "ora", "imm", 0x30), (None, "sta", "abs", 0x0400),   # the room's number, on screen
    (None, "lda", "imm", 1), (None, "sta", "abs", READY),
    ("idle", "jsr", "abs", "frame"), (None, "inc", "abs", CLOCK),                            # a clock, while it waits
    (None, "jsr", "abs", "input"), (None, "beq", "rel", "idle"),
    (None, "sta", "abs", ACTION), (None, "lda", "imm", 0), (None, "sta", "abs", READY),
    ("held", "jsr", "abs", "frame"), (None, "jsr", "abs", "input"), (None, "bne", "rel", "held"),   # until let go
    (None, "lda", "abs", ACTION),
    (None, "cmp", "imm", TAKE), (None, "beq", "rel", "take"),
    (None, "cmp", "imm", UNLOCK), (None, "beq", "rel", "unlock"),
    (None, "sec", "imp", None), (None, "sbc", "imm", 1), (None, "sta", "abs", ACTION),       # a direction, 0 to 3
    (None, "lda", "abs", ROOM), (None, "asl", "acc", None), (None, "asl", "acc", None),
    (None, "clc", "imp", None), (None, "adc", "abs", ACTION), (None, "tax", "imp", None),
    (None, "lda", "abx", "exits"), (None, "bmi", "rel", "done"),                             # no way there
    (None, "cmp", "imm", 2), (None, "bne", "rel", "go"),
    (None, "ldy", "abs", DOOR), (None, "beq", "rel", "done"),                                # the vault is locked
    ("go", "sta", "abs", ROOM), (None, "jmp", "abs", "done"),
    ("take", "ldx", "abs", ROOM), (None, "lda", "abx", "lying"),
    (None, "ora", "abs", ITEMS), (None, "sta", "abs", ITEMS), (None, "jmp", "abs", "done"),
    ("unlock", "lda", "abs", ROOM), (None, "bne", "rel", "done"),
    (None, "lda", "abs", ITEMS), (None, "and", "imm", 1), (None, "beq", "rel", "done"),
    (None, "lda", "imm", 1), (None, "sta", "abs", DOOR),
    ("done", "jsr", "abs", "frame"), (None, "jsr", "abs", "frame"), (None, "jmp", "abs", "main"),
    # wait for the next frame: until line $80 of the picture has gone and come again
    ("frame", "lda", "abs", 0xD012), (None, "cmp", "imm", 0x80), (None, "beq", "rel", "frame"),
    ("line", "lda", "abs", 0xD012), (None, "cmp", "imm", 0x80), (None, "bne", "rel", "line"), (None, "rts", "imp", None),
    # the action asked for, or 0: the joystick in port 2, then T and U on the keyboard
    ("input", "lda", "imm", 0xFF), (None, "sta", "abs", 0xDC00), (None, "lda", "abs", 0xDC00),
    (None, "ldx", "imm", NORTH), (None, "lsr", "acc", None), (None, "bcc", "rel", "found"),
    (None, "ldx", "imm", SOUTH), (None, "lsr", "acc", None), (None, "bcc", "rel", "found"),
    (None, "ldx", "imm", WEST), (None, "lsr", "acc", None), (None, "bcc", "rel", "found"),
    (None, "ldx", "imm", EAST), (None, "lsr", "acc", None), (None, "bcc", "rel", "found"),
    (None, "ldx", "imm", TAKE), (None, "lda", "imm", 0xFB), (None, "sta", "abs", 0xDC00),    # T: row 2, column 6
    (None, "lda", "abs", 0xDC01), (None, "and", "imm", 0x40), (None, "beq", "rel", "found"),
    (None, "ldx", "imm", UNLOCK), (None, "lda", "imm", 0xF7), (None, "sta", "abs", 0xDC00),  # U: row 3, column 6
    (None, "lda", "abs", 0xDC01), (None, "and", "imm", 0x40), (None, "beq", "rel", "found"),
    (None, "ldx", "imm", 0),
    ("found", "txa", "imp", None), (None, "rts", "imp", None),
    ("exits", "bytes", None, EXITS),
    ("lying", "bytes", None, LYING),
]


def assemble(lines, origin):
    """Bytes from the lines of GAME: (label, mnemonic, mode, operand); the operand is a number or a label."""
    codes = {(opcode.mnemonic, opcode.mode): code for code, opcode in OPCODES.items()}
    labels, at = {}, origin
    for label, mnemonic, mode, operand in lines:
        if label:
            labels[label] = at
        at += len(operand) if mnemonic == "bytes" else OPCODES[codes[mnemonic, mode]].length
    result = bytearray()
    for _, mnemonic, mode, operand in lines:
        if mnemonic == "bytes":
            result += operand
            continue
        result.append(codes[mnemonic, mode])
        value = labels.get(operand, operand)
        if mode == "rel":
            offset = value - (origin + len(result) + 1)
            if not -128 <= offset <= 127:
                raise ValueError(f"a branch to {operand} is too far")
            result.append(offset & 0xFF)
        elif mode in ("imm", "zp"):
            result.append(value)
        elif mode in ("abs", "abx", "aby"):
            result += value.to_bytes(2, "little")
    return bytes(result)


PROGRAM = (0xC000).to_bytes(2, "little") + assemble(GAME, 0xC000)      # a program file: its address, then its bytes

# ---------------------------------------------------------------------------------------------------- the plug-in

STATE = ["cf00-cf04"]           # room, things carried, door, ready, clock
IDLE = 30                       # finds the clock at $cf04, which counts while the game waits
SETTLE_LIMIT = 300
START_LIMIT = 20000


def disks(folder):
    import os
    maker = DiskMaker(title="maze", tracks=35)
    maker.add_file("maze", PROGRAM)
    path = os.path.join(folder, "maze.g64")
    maker.save(path)
    return {"maze": path}


def _shows(emulator, text, times):
    """Whether the screen of BASIC shows a text at least so many times."""
    codes = bytes(ord(character) & 0x3F for character in text)
    return emulator.read(0x0400, 1000, "ram").count(codes) >= times


def start(play):
    play.insert("maze")                                     # at power-on
    play.wait(lambda emulator: _shows(emulator, "READY.", 1), 1000)
    play.type('LOAD"MAZE",8,1\n')
    play.wait(lambda emulator: _shows(emulator, "READY.", 2), 10000)
    play.type("SYS49152\n")                                 # then the explorer waits until settled()


def settled(emulator):
    return emulator.read(READY, 1, "ram")[0] == 1


def _keys(*keys):
    return lambda play: play.tap(*keys, hold=2, after=1)


def _stick(direction):
    def push(play):
        play.joystick(direction)
        play.run(2)
        play.joystick()
        play.run(1)
    return push


ACTIONS = {"north": _stick("up"), "south": _stick("down"), "east": _stick("right"), "west": _stick("left"),
           "take": _keys("T"), "unlock": _keys("U")}


def describe(memory):
    room, items, door = memory[ROOM], memory[ITEMS], memory[DOOR]
    carried = [name for bit, name in ((1, "key"), (2, "gem")) if items & bit]
    return ", ".join([NAMES[room & 3], *carried, *(["door open"] if door else [])])
