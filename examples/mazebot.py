"""A bot for the made-up maze of maze.py, which plays through the gate of c64re.fairplay: it loads the game, walks to the
store, takes the key, unlocks the door in the hall, and takes the gem in the vault.

    python3 -m c64re.fairplay run emulator.ini examples/maze-fairplay.json run1 --disk maze=maze.g64 --rom chargen \
        -- python3 examples/mazebot.py
"""
import sys

from c64re.fairplay import Client

gate = Client()


def until(text, times=1, most=20000):
    """Wait until the screen shows a text so many times."""
    while sum(line.count(text) for line in gate.text()) < times:
        gate.wait(25)
        most -= 25
        if most < 0:
            sys.exit(f"the screen never showed {text!r}")


def room():
    """The room, as the gate gives it: only while the screen shows it, and the same at two looks."""
    for _ in range(50):
        gate.wait(1)
        value = gate.fact("room")
        if value is not None:
            return value
    sys.exit("the room was never shown")


def walk(step, direction):
    gate.step(step, "walk")
    gate.joystick(direction)
    gate.wait(3)
    gate.joystick()
    gate.wait(5)
    gate.claim(room=room())


def key(step, action, key):
    gate.wait(1)                # a frame to see the room before acting on it, as c64re.clues checks by default
    gate.step(step, action)
    gate.tap(key, hold=2, after=4)


until("READY.")
gate.type('LOAD"MAZE",8,1\n')
until("READY.", 2)
gate.type("SYS49152\n")
gate.claim(room=room())
walk(1, "right")                # to the store
key(2, "take", "T")
walk(3, "left")                 # back to the hall
key(4, "unlock", "U")
walk(5, "up")                   # into the vault
key(6, "take", "T")
gate.claim(carried=3, door=1)
print("done at frame", gate.frame, file=sys.stderr)
