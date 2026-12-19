"""What others published about the NMOS 6502, written down here separately from the tools' own table and code.

CYCLES: "6502 Instruction Set", https://www.masswerk.at/6502/6502_instruction_set.html. "*" means one more cycle when a
page is crossed; "**" means one more for a branch that is taken, and two if it goes to another page.

decimal_adc and decimal_sbc: Bruce Clark, "Decimal Mode", http://www.6502.org/tutorials/decimal_mode.html, Appendix A,
the sequences 1, 2 and 3 and the table that says which flags of the NMOS 6502 come from which. They cover digits above 9.
"""

CYCLES = """
ADC: 69 imm 2, 65 zp 3, 75 zpx 4, 6D abs 4, 7D abx 4*, 79 aby 4*, 61 izx 6, 71 izy 5*
AND: 29 imm 2, 25 zp 3, 35 zpx 4, 2D abs 4, 3D abx 4*, 39 aby 4*, 21 izx 6, 31 izy 5*
ASL: 0A acc 2, 06 zp 5, 16 zpx 6, 0E abs 6, 1E abx 7
BCC: 90 rel 2**
BCS: B0 rel 2**
BEQ: F0 rel 2**
BIT: 24 zp 3, 2C abs 4
BMI: 30 rel 2**
BNE: D0 rel 2**
BPL: 10 rel 2**
BRK: 00 imp 7
BVC: 50 rel 2**
BVS: 70 rel 2**
CLC: 18 imp 2
CLD: D8 imp 2
CLI: 58 imp 2
CLV: B8 imp 2
CMP: C9 imm 2, C5 zp 3, D5 zpx 4, CD abs 4, DD abx 4*, D9 aby 4*, C1 izx 6, D1 izy 5*
CPX: E0 imm 2, E4 zp 3, EC abs 4
CPY: C0 imm 2, C4 zp 3, CC abs 4
DEC: C6 zp 5, D6 zpx 6, CE abs 6, DE abx 7
DEX: CA imp 2
DEY: 88 imp 2
EOR: 49 imm 2, 45 zp 3, 55 zpx 4, 4D abs 4, 5D abx 4*, 59 aby 4*, 41 izx 6, 51 izy 5*
INC: E6 zp 5, F6 zpx 6, EE abs 6, FE abx 7
INX: E8 imp 2
INY: C8 imp 2
JMP: 4C abs 3, 6C ind 5
JSR: 20 abs 6
LDA: A9 imm 2, A5 zp 3, B5 zpx 4, AD abs 4, BD abx 4*, B9 aby 4*, A1 izx 6, B1 izy 5*
LDX: A2 imm 2, A6 zp 3, B6 zpy 4, AE abs 4, BE aby 4*
LDY: A0 imm 2, A4 zp 3, B4 zpx 4, AC abs 4, BC abx 4*
LSR: 4A acc 2, 46 zp 5, 56 zpx 6, 4E abs 6, 5E abx 7
NOP: EA imp 2
ORA: 09 imm 2, 05 zp 3, 15 zpx 4, 0D abs 4, 1D abx 4*, 19 aby 4*, 01 izx 6, 11 izy 5*
PHA: 48 imp 3
PHP: 08 imp 3
PLA: 68 imp 4
PLP: 28 imp 4
ROL: 2A acc 2, 26 zp 5, 36 zpx 6, 2E abs 6, 3E abx 7
ROR: 6A acc 2, 66 zp 5, 76 zpx 6, 6E abs 6, 7E abx 7
RTI: 40 imp 6
RTS: 60 imp 6
SBC: E9 imm 2, E5 zp 3, F5 zpx 4, ED abs 4, FD abx 4*, F9 aby 4*, E1 izx 6, F1 izy 5*
SEC: 38 imp 2
SED: F8 imp 2
SEI: 78 imp 2
STA: 85 zp 3, 95 zpx 4, 8D abs 4, 9D abx 5, 99 aby 5, 81 izx 6, 91 izy 6
STX: 86 zp 3, 96 zpy 4, 8E abs 4
STY: 84 zp 3, 94 zpx 4, 8C abs 4
TAX: AA imp 2
TAY: A8 imp 2
TSX: BA imp 2
TXA: 8A imp 2
TXS: 9A imp 2
TYA: 98 imp 2
"""


def published_cycles():
    """{opcode: (mnemonic, mode, cycles, stars)}"""
    table = {}
    for line in CYCLES.strip().split("\n"):
        mnemonic, _, entries = line.partition(": ")
        for entry in entries.split(", "):
            code, mode, cycles = entry.split()
            table[int(code, 16)] = mnemonic.lower(), mode, int(cycles.rstrip("*")), cycles.count("*")
    return table


def binary_adc(a, b, c):
    """(accumulator, N, V, Z, C)"""
    total, signed = a + b + c, signed_byte(a) + signed_byte(b) + c
    return total % 256, total % 256 // 128, int(not -128 <= signed <= 127), int(total % 256 == 0), int(total >= 256)


def binary_sbc(a, b, c):
    total, signed = a - b + c - 1, signed_byte(a) - signed_byte(b) + c - 1
    return total % 256, total % 256 // 128, int(not -128 <= signed <= 127), int(total % 256 == 0), int(total >= 0)


def decimal_adc(a, b, c):
    low = (a & 0x0F) + (b & 0x0F) + c                               # 1a, 2a
    if low >= 0x0A:
        low = ((low + 0x06) & 0x0F) + 0x10                          # 1b, 2b
    total = (a & 0xF0) + (b & 0xF0) + low                           # 1c
    if total >= 0xA0:
        total += 0x60                                               # 1e
    signed = signed_byte(a & 0xF0) + signed_byte(b & 0xF0) + low    # 2c
    zero = binary_adc(a, b, c)[3]
    return total & 0xFF, signed >> 7 & 1, int(not -128 <= signed <= 127), zero, int(total >= 0x100)


def decimal_sbc(a, b, c):
    low = (a & 0x0F) - (b & 0x0F) + c - 1                           # 3a
    if low < 0:
        low = ((low - 0x06) & 0x0F) - 0x10                          # 3b
    total = (a & 0xF0) - (b & 0xF0) + low                           # 3c
    if total < 0:
        total -= 0x60                                               # 3d
    return total & 0xFF, *binary_sbc(a, b, c)[1:]


def signed_byte(value):
    return value - 256 if value > 127 else value
