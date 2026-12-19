"""Made-up programs that set up the video chip, for the tests of c64re.pictures and c64re.screentext against the emulator.

The program and everything that changes while it runs lie at $1000-$1fff, which the video chip never sees: there it sees the
character ROM. Only the processor writes to the stack, always the same three bytes."""

CODE = 0x1000
FLAG = 0x1F00                   # which of the two bands comes next
DRAWN = (0x11, 0x16, 0x18, *range(0x20, 0x2F), *range(0x00, 0x11), 0x15, 0x17, 0x1B, 0x1C, 0x1D)


def stores(registers, bank, line):
    """lda #value, sta $d0xx for every register that matters for the picture. Bit 7 of $d011 is the high bit of `line`, the
    next line for an interrupt."""
    code = bytearray()
    for number in DRAWN:
        value = registers[number]
        if number == 0x11:
            value = value & 0x7F | (line >> 8) << 7
        code += bytes([0xA9, value, 0x8D, number, 0xD0])
    return code + bytes([0xA9, bank, 0x8D, 0x00, 0xDD])


def program(first, second=None, split=None, back=None):
    """The bytes for $1000: set up the registers of `first`, a pair (registers, bank), and with `second`, change to it at
    line `split` and back at line `back` in every frame, through interrupts of the video chip. Then wait for ever."""
    irq = CODE + 0x400
    code = bytearray(bytes.fromhex("78 a97f 8d0ddc 8d0ddd ad0ddc ad0ddd a935 8501 a903 8d02dd"))
    code += stores(*first, split or 0)
    if second:
        code += bytes([0xA9, irq & 0xFF, 0x8D, 0xFE, 0xFF, 0xA9, irq >> 8, 0x8D, 0xFF, 0xFF,
                       0xA9, 0, 0x8D, FLAG & 0xFF, FLAG >> 8,
                       0xA9, split & 0xFF, 0x8D, 0x12, 0xD0, 0xA9, 1, 0x8D, 0x1A, 0xD0, 0xA9, 0xFF, 0x8D, 0x19, 0xD0, 0x58])
    loop = CODE + len(code)
    code += bytes([0x4C, loop & 0xFF, loop >> 8])
    code = code.ljust(0x400, b"\xea")
    if second:
        # irq: lda flag, eor #1, sta flag, beq to the first band, else the second; then acknowledge, rti
        to_second, to_first = stores(*second, back), stores(*first, split)
        handler = bytearray(bytes([0xAD, FLAG & 0xFF, FLAG >> 8, 0x49, 1, 0x8D, FLAG & 0xFF, FLAG >> 8]))
        handler += bytes([0xD0, 3, 0x4C]) + (irq + len(handler) + 5 + len(to_second) + 11).to_bytes(2, "little")
        handler += to_second + bytes([0xA9, back & 0xFF, 0x8D, 0x12, 0xD0, 0xA9, 0xFF, 0x8D, 0x19, 0xD0, 0x40])
        handler += to_first + bytes([0xA9, split & 0xFF, 0x8D, 0x12, 0xD0, 0xA9, 0xFF, 0x8D, 0x19, 0xD0, 0x40])
        code += handler
    return bytes(code)


def random_registers(rng, modes=None):
    """Registers for a random screen: any mode, scroll, window, colours, and eight sprites."""
    registers = bytearray(rng.randbytes(47))
    control = rng.choice(modes) if modes else rng.randrange(8) << 5
    control |= 0x10 if rng.random() < 0.95 else 0                       # sometimes the screen is switched off
    registers[0x11] = control | rng.randrange(8) | rng.choice((0, 8))
    registers[0x16] = rng.randrange(256) & 0xDF
    registers[0x15] = rng.randrange(256)
    return registers
