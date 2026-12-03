"""Structured view of ladder (RLL) rung text.

Rung text is stored as Studio 5000 writes it, e.g. `[XIC(a) ,XIC(b) ]XIC(c)OTE(d);`: instructions are
`NAME(operand,operand,...)`, branches are `[ ... , ... ]`, and the rung ends with `;`. `parse_instructions()`
returns the instructions in text order with their operands split at top-level commas (commas inside brackets,
parentheses or quotes do not split), and `operand_tags()` pulls the tag references out of one operand, including
those inside an expression such as `CPT(dest,a+b*Scale.Factor)`.

`Rung` is a `str` subclass, so existing code that treats a rung as its text keeps working.
"""
import re
from typing import List, NamedTuple, Optional, Tuple

_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# A tag reference: name, optionally module-style ":N" segments, then .member / [index] / .bit steps.
_TAG_RE = re.compile(r"\\?[A-Za-z_][A-Za-z0-9_]*(?::[A-Za-z0-9_]+)*(?:\.[A-Za-z0-9_]+|\[[^\]]*\])*")

# Operand positions an instruction writes (0-based). Anything not listed only reads its operands.
# "rw" instructions both read and write the operand (timers, counters, one-shot storage bits).
_WRITES = {
    "OTE": {0}, "OTL": {0}, "OTU": {0}, "CLR": {0}, "RES": {0}, "CPT": {0},
    "MOV": {1}, "MOVE": {1}, "MVM": {2}, "EXPT": {2}, "XPY": {2}, "LN": {1}, "LOG": {1}, "SIN": {1}, "COS": {1},
    "TAN": {1}, "ASIN": {1}, "ACOS": {1}, "ATAN": {1}, "DEG": {1}, "RAD": {1}, "FRD": {1}, "TOD": {1}, "NEG": {1}, "NOT": {1}, "ABS": {1}, "SQR": {1}, "SQRT": {1}, "SWPB": {1},
    "ADD": {2}, "SUB": {2}, "MUL": {2}, "DIV": {2}, "MOD": {2}, "AND": {2}, "OR": {2}, "XOR": {2},
    "BTD": {2}, "COP": {1}, "CPS": {1}, "FLL": {1}, "CONCAT": {2}, "MID": {3}, "DTOS": {1}, "STOD": {1},
    "RTOS": {1}, "STOR": {1}, "DELETE": {2}, "INSERT": {3}, "FIND": {3}, "TRN": {1}, "SCL": {4},
}
_READ_WRITE = {
    "TON": {0}, "TOF": {0}, "RTO": {0}, "CTU": {0}, "CTD": {0}, "ONS": {0}, "OSR": {0}, "OSF": {0},
    "OSRI": {0}, "OSFI": {0}, "MSG": {0}, "GSV": {1}, "SSV": {1}, "FFL": {1}, "FFU": {1}, "LFL": {1},
    "LFU": {1}, "BSL": {0}, "BSR": {0}, "SQO": {0}, "SQI": {0}, "SQL": {0}, "PID": {0}, "PIDE": {0},
}


class Instruction(NamedTuple):
    name: str
    operands: Tuple[str, ...]
    text: str   # the instruction as written, e.g. "XIC(a.1)"


def _skip_quoted(text: str, i: int) -> int:
    """`text[i]` is a quote character; return the index just past the matching close quote."""
    quote = text[i]
    i += 1
    while i < len(text):
        if text[i] == "$":
            i += 2
            continue
        if text[i] == quote:
            return i + 1
        i += 1
    return i


def _split_operands(body: str) -> Tuple[str, ...]:
    parts: List[str] = []
    depth = 0
    start = 0
    i = 0
    while i < len(body):
        ch = body[i]
        if ch in "'\"":
            i = _skip_quoted(body, i)
            continue
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append(body[start:i].strip())
            start = i + 1
        i += 1
    last = body[start:].strip()
    if parts or last:
        parts.append(last)
    return tuple(parts)


def parse_instructions(text: str) -> List[Instruction]:
    """Every instruction in `text` (one rung), in text order. Unparseable fragments are skipped, not raised on."""
    found: List[Instruction] = []
    i, n = 0, len(text)
    while i < n:
        m = _NAME_RE.match(text, i)
        if m is None:
            i += 1
            continue
        j = m.end()
        if j >= n or text[j] != "(":
            i = j
            continue
        depth, k = 0, j
        while k < n:
            ch = text[k]
            if ch in "'\"":
                k = _skip_quoted(text, k)
                continue
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    break
            k += 1
        if depth != 0:
            break
        found.append(Instruction(m.group(0), _split_operands(text[j + 1:k]), text[i:k + 1]))
        i = k + 1
    return found


def operand_tags(operand: str) -> List[str]:
    """Tag references inside one operand: the operand itself for a plain tag/bit/element, the tags it uses for
    an expression. Numeric literals and instruction keywords are not returned."""
    if operand.startswith(("'", '"')):
        return []
    return [m.group(0) for m in _TAG_RE.finditer(operand)
            if operand[m.end():m.end() + 1] != "("]  # skip function calls such as SIN(x) in expressions


def access_of(instruction: str, operand_index: int) -> str:
    """"write", "readwrite" or "read" for operand `operand_index` of `instruction`, by instruction semantics
    (not by data flow: a MOV destination is "write" even if the value is unchanged)."""
    name = instruction.upper()
    if operand_index in _WRITES.get(name, ()):
        return "write"
    if operand_index in _READ_WRITE.get(name, ()):
        return "readwrite"
    return "read"


class Rung(str):
    """One rung: the text itself (it IS a `str`), plus `.rung_index`, `.comment`, `.routine`, `.program` and the parsed
    `.instructions`."""

    rung_index: int
    comment: Optional[str]
    routine: str
    program: str

    def __new__(cls, text: str, rung_index: int = 0, comment: Optional[str] = None, routine: str = "",
                program: str = ""):
        obj = super().__new__(cls, text)
        obj.rung_index = rung_index
        obj.comment = comment
        obj.routine = routine
        obj.program = program
        return obj

    @property
    def text(self) -> str:
        return str(self)

    @property
    def instructions(self) -> List[Instruction]:
        return parse_instructions(str(self))

    def operands(self) -> List[str]:
        """Every tag reference used on this rung, de-duplicated, in order of first use."""
        seen = {}
        for ins in self.instructions:
            for op in ins.operands:
                for tag in operand_tags(op):
                    seen.setdefault(tag, None)
        return list(seen)
