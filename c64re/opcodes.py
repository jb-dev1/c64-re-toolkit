"""The 151 official opcodes of the 6502 and 6510, in the one table that all tools here use.

    from c64re.opcodes import OPCODES
    OPCODES[0xBD]               # Opcode(code=189, mnemonic='lda', mode='abx', length=3, cycles=4, page_cycle=True, use='read')
    OPCODES.get(0xA7)           # None: an unofficial opcode

The other 105 values are the unofficial opcodes. The manufacturer never documented them, others have; some games and
loaders use them. These tools do not handle them: they report each one as unofficial and do not decode it.

Modes: imp (no operand), acc (the accumulator), imm (#$12), zp ($12), zpx ($12,x), zpy ($12,y), izx (($12,x)),
izy (($12),y), rel (a branch), abs ($1234), abx ($1234,x), aby ($1234,y), ind (($1234)).
"""
from collections import namedtuple

# cycles: without the extra ones. page_cycle: one more if the indexed address is in another page than the base. A branch
# takes one more if it is taken, and another if it goes to a different page than that of the next instruction.
# use: what the instruction does with the address it names: read, write, modify (both), jump, call, branch, or None.
Opcode = namedtuple("Opcode", "code mnemonic mode length cycles page_cycle use")

LENGTHS = {"imp": 1, "acc": 1, "imm": 2, "zp": 2, "zpx": 2, "zpy": 2, "izx": 2, "izy": 2, "rel": 2,
           "abs": 3, "abx": 3, "aby": 3, "ind": 3}

_OFFICIAL = """
adc 69 imm, 65 zp, 75 zpx, 6d abs, 7d abx, 79 aby, 61 izx, 71 izy
and 29 imm, 25 zp, 35 zpx, 2d abs, 3d abx, 39 aby, 21 izx, 31 izy
asl 0a acc, 06 zp, 16 zpx, 0e abs, 1e abx
bcc 90 rel
bcs b0 rel
beq f0 rel
bit 24 zp, 2c abs
bmi 30 rel
bne d0 rel
bpl 10 rel
brk 00 imp
bvc 50 rel
bvs 70 rel
clc 18 imp
cld d8 imp
cli 58 imp
clv b8 imp
cmp c9 imm, c5 zp, d5 zpx, cd abs, dd abx, d9 aby, c1 izx, d1 izy
cpx e0 imm, e4 zp, ec abs
cpy c0 imm, c4 zp, cc abs
dec c6 zp, d6 zpx, ce abs, de abx
dex ca imp
dey 88 imp
eor 49 imm, 45 zp, 55 zpx, 4d abs, 5d abx, 59 aby, 41 izx, 51 izy
inc e6 zp, f6 zpx, ee abs, fe abx
inx e8 imp
iny c8 imp
jmp 4c abs, 6c ind
jsr 20 abs
lda a9 imm, a5 zp, b5 zpx, ad abs, bd abx, b9 aby, a1 izx, b1 izy
ldx a2 imm, a6 zp, b6 zpy, ae abs, be aby
ldy a0 imm, a4 zp, b4 zpx, ac abs, bc abx
lsr 4a acc, 46 zp, 56 zpx, 4e abs, 5e abx
nop ea imp
ora 09 imm, 05 zp, 15 zpx, 0d abs, 1d abx, 19 aby, 01 izx, 11 izy
pha 48 imp
php 08 imp
pla 68 imp
plp 28 imp
rol 2a acc, 26 zp, 36 zpx, 2e abs, 3e abx
ror 6a acc, 66 zp, 76 zpx, 6e abs, 7e abx
rti 40 imp
rts 60 imp
sbc e9 imm, e5 zp, f5 zpx, ed abs, fd abx, f9 aby, e1 izx, f1 izy
sec 38 imp
sed f8 imp
sei 78 imp
sta 85 zp, 95 zpx, 8d abs, 9d abx, 99 aby, 81 izx, 91 izy
stx 86 zp, 96 zpy, 8e abs
sty 84 zp, 94 zpx, 8c abs
tax aa imp
tay a8 imp
tsx ba imp
txa 8a imp
txs 9a imp
tya 98 imp
"""

_MODE_CYCLES = {"imp": 2, "acc": 2, "imm": 2, "rel": 2, "zp": 3, "zpx": 4, "zpy": 4, "izx": 6, "izy": 5,
                "abs": 4, "abx": 4, "aby": 4}
_OTHER_CYCLES = {("brk", "imp"): 7, ("jsr", "abs"): 6, ("rts", "imp"): 6, ("rti", "imp"): 6, ("jmp", "abs"): 3,
                 ("jmp", "ind"): 5, ("pha", "imp"): 3, ("php", "imp"): 3, ("pla", "imp"): 4, ("plp", "imp"): 4}
_INDEXED = ("abx", "aby", "izy")                # the modes that can cross into another page


def _opcode(code, mnemonic, mode):
    if mode in ("imp", "acc", "imm"):
        use = None
    elif mode == "rel":
        use = "branch"
    else:
        use = {"jmp": "jump", "jsr": "call", "sta": "write", "stx": "write", "sty": "write", "inc": "modify",
               "dec": "modify", "asl": "modify", "lsr": "modify", "rol": "modify", "ror": "modify"}.get(mnemonic, "read")
    cycles = _OTHER_CYCLES.get((mnemonic, mode)) or _MODE_CYCLES[mode]
    if use == "modify":
        cycles += 2
    if use in ("write", "modify") and mode in _INDEXED:
        cycles += 1                             # these always take the time of crossing a page
    return Opcode(code, mnemonic, mode, LENGTHS[mode], cycles, use == "read" and mode in _INDEXED, use)


def _table():
    table = {}
    for line in _OFFICIAL.split("\n"):
        if line:
            for entry in line[4:].split(", "):
                code, mode = entry.split()
                table[int(code, 16)] = _opcode(int(code, 16), line[:3], mode)
    return dict(sorted(table.items()))


OPCODES = _table()


def operand_value(opcode, address, data):
    """The operand of an instruction at `address`, from all its bytes: a number, or None if it has no operand. For a
    branch it is the address it goes to."""
    if opcode.length == 1:
        return None
    if opcode.length == 3:
        return data[1] | data[2] << 8
    if opcode.mode == "rel":
        return (address + 2 + (data[1] ^ 0x80) - 0x80) & 0xFFFF
    return data[1]


def reach(opcode, operand, first, last):
    """Whether an instruction uses an address from `first` to `last`: "exact" if it names one of them, "may" if it can get
    there with its index register, or None. What a pointer points to is not known, so for the modes with a pointer only
    the pointer itself counts, both its bytes."""
    mode = opcode.mode
    if opcode.use is None:
        return None
    if mode == "izy":
        touched = [operand, operand + 1 & 0xFF]
    elif mode == "ind":                         # the processor does not carry into the high byte of the pointer's address
        touched = [operand, operand & 0xFF00 | operand + 1 & 0xFF]
    else:
        touched = [operand]
    if any(first <= address <= last for address in touched):
        return "exact"
    if mode in ("zpx", "zpy", "izx"):           # the index wraps around within page zero
        return "may" if first <= 0xFF else None
    if mode in ("abx", "aby"):
        end = operand + 0xFF
        if first <= end and operand <= last or end > 0xFFFF and first <= end & 0xFFFF:
            return "may"
    return None


def main(argv=None):
    """Print the table, one opcode a line."""
    import argparse
    parser = argparse.ArgumentParser(prog="python3 -m c64re.opcodes",
                                     description="Print the table of the 151 official opcodes: the code, the instruction, "
                                                 "its mode, its length and its cycles (+ one more when a page is crossed).")
    parser.parse_args(argv)
    for code, opcode in sorted(OPCODES.items()):
        print(f"${code:02x}  {opcode.mnemonic} {opcode.mode:3}  {opcode.length} byte{'s' if opcode.length > 1 else ' '}  {opcode.cycles}"
              f"{'+' if opcode.page_cycle else ''} cycles")
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())
