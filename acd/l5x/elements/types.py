# Auto-split from the former acd/l5x/elements.py -- see CLAUDE.md's structural-cleanup notes.
from typing import TYPE_CHECKING, Dict

if TYPE_CHECKING:  # model.py imports this module, so only import for annotations
    from .model import DataType, Member


_STRING_SIZE = 88

_PRIM = {
    'BOOL':  ('B',   1),
    'SINT':  ('<b',  1),
    'INT':   ('<h',  2),
    'DINT':  ('<i',  4),
    'LINT':  ('<q',  8),
    'BYTE':  ('B',   1),
    'WORD':  ('<H',  2),
    'DWORD': ('<I',  4),
    'LWORD': ('<Q',  8),
    'REAL':  ('<f',  4),
    'LREAL': ('<d',  8),
    # Unsigned integer types -- same raw byte format/size as their
    # BYTE/WORD/DWORD/LWORD siblings above (same bit pattern, just
    # Rockwell's "typed integer" naming rather than its "bit string"
    # naming), simply missing from this table entirely until a real report
    # traced a USINT-typed AOI member (LastErrorClass/LastErrorState on
    # Lib_ParseTDSResponse) silently decoding to an empty dict `{}`
    # instead of a real int. Root cause: with no _PRIM entry,
    # _decode_scalar_member() fell through to `data_types_map.get("USINT")`
    # -- which resolves to a REAL, but EMPTY (cls="ProductDefined", zero
    # members), DataType object (ControllerBuilder seeds every
    # RxDataTypeCollection entry, not just user ones -- Rockwell's own
    # Comps.Dat has placeholder entries for primitive type names like this)
    # -- so _decode_single_udt_element() ran its member loop over zero
    # members and returned `{}`. Downstream, _udt_scalar_to_xml() then took
    # `isinstance(val, dict)` as "nested UDT", recursed with data_type
    # "USINT" (not a real struct), got back an empty string, and silently
    # dropped the member from Decorated output entirely -- while
    # _get_type_size()'s identical fallback meant any USINT/UINT/UDINT/
    # ULINT-typed array or struct-size calculation was also silently
    # wrong (always 0). Affects every one of these four types project-wide,
    # not just this one AOI -- _PRIMITIVE_RADIX/_PRIMITIVE_L5K_ZERO/
    # _PRIMITIVE_DECORATED_ZERO (rendering.py) already had entries for all
    # four, so the rendering *shape* was always ready; only the raw-byte
    # decode table itself was missing them.
    'USINT': ('B',   1),
    'UINT':  ('<H',  2),
    'UDINT': ('<I',  4),
    'ULINT': ('<Q',  8),
}

def _is_bit_overlay(member: "Member") -> bool:
    """True for a BIT-overlay pseudo-member (e.g. TIMER.EN/TT/DN,
    COUNTER.CU/CD/DN/OV/UN) -- aliases one bit of a sibling member (via
    `member.target`/`member.bit_number`) rather than having storage of its
    own in the data table.

    This exact check (`member.data_type == "BIT"`) is the "skip this member
    when walking a struct's own raw bytes/backing storage" rule shared by
    every one of this codebase's three independent member-tree walks
    (decode.py's `_decode_single_udt_element`, rendering.py's
    `_l5k_udt_literal`/`_zero_value_for_member`, and this module's own
    `_get_type_size`) -- named here as a single shared predicate so a future
    change to the rule only needs to happen once, rather than relying on
    five separate call sites independently staying in sync (the historical
    class of bug this whole file's docstrings are full of). Deliberately
    does NOT also fold in `member.hidden` -- that's a *different*, Decorated-
    XML-specific visibility rule (a BIT-overlay member IS shown in Decorated
    output, as a real BOOL; its hidden backing field is what's NOT shown),
    not a variant of this one.
    """
    return member.data_type == "BIT"


def _is_string_family_type(type_name: str, data_types_map: Dict[str, 'DataType']) -> bool:
    """Return True if type_name is the built-in STRING type or a custom
    string-family DataType (e.g. STRING20, STRING64, ...).

    Custom string-family types are detected generically via the DataType's own
    ``family`` flag (read from extended record 0x6C in the ACD binary by
    DataTypeBuilder), not by matching against a hardcoded name -- so any
    project-defined string type of any name/length is recognized correctly.
    """
    t = type_name.upper()
    if t == "STRING":
        return True
    dt = data_types_map.get(t)
    return dt is not None and dt.family == "StringFamily"

def _clamped_string_len(length: int, capacity: int) -> int:
    """A string's LEN as written into L5K/L5X: the stored value limited to 0..capacity. Reads report the stored
    value as is (it can be garbage); an out-of-range LEN is not importable, so writers clamp it."""
    return max(0, min(length, capacity))


def _string_family_capacity(type_name: str, data_types_map: Dict[str, 'DataType']) -> int:
    """Return the configured character capacity of a string-family type.

    82 for the built-in STRING type. For a custom string-family type, reads
    the dimension of its DATA member from the ACD's own type definition
    (rather than assuming the default 82-character length).
    """
    t = type_name.upper()
    if t == "STRING":
        return 82
    dt = data_types_map.get(t)
    if dt is not None:
        for m in dt.members:
            if m.name.upper() == "DATA":
                return m.dimension
    return 82

def _get_type_size(type_name: str, data_types_map: Dict[str, 'DataType']) -> int:
    """Return the byte size of a DataType (primitive, STRING, or UDT).

    For UDTs, computes max(byte_offset + elem_size * max(dimension,1))
    across non-hidden non-BIT members, then rounds up to the next multiple
    of 4 -- Rockwell always declares a UDT's total size this way (confirmed
    directly against Studio 5000's own "Data Type Size" field, shown in a
    UDT's Properties dialog, and directly stated by the user: "UDT can only
    have a multiple of 4 byte total size"). Returns 0 for unknown types.

    A real bug lived here for a while despite this being documented
    correctly: the actual rounding was `max_end + (max_end % 2)` (round up
    to even), not a true multiple-of-4 round-up -- a genuine typo-class
    slip between the intent (and this very docstring/commit message) and
    the code, undetected because the *test case cited when "fixing" this*
    (a real UDT whose members summed to 263 bytes -> 264) happens to round
    to the same result either way (264 is both the next even number and the
    next multiple of 4 above 263), so it couldn't distinguish the two rules.
    Found via a different real project (a UDT whose members summed to 13
    bytes): the old code returned 14 (even, wrong) instead of 16 (multiple
    of 4, correct), silently making every *array* of same-sized structs use
    a 2-byte-too-small stride -- confirmed via a real Studio 5000 "Tag Name
    Collision" dialog showing every element of that array beyond index 0
    decoded with every field shifted by one position relative to the real
    project's existing values. Lesson worth repeating from elsewhere in
    this file: a fix verified against only one real-world example that
    happens to be ambiguous between two candidate rules is not verified at
    all -- the previous investigation's own whole-project sweep (see
    CLAUDE.md) apparently never happened to include an ODD-remainder struct
    whose size was also used as an ARRAY element's stride, which is exactly
    the combination needed to expose this.

    Deliberately does NOT add dt._dead_member_bytes here -- an earlier
    version of this function did, on the (untested) assumption that a
    deleted member's persisting footprint would also affect an *array*
    element's stride the same way it affects a scalar struct member's
    trailing siblings (see _apply_dead_member_byte_corrections(), which
    handles that latter case directly). Verified against a real array of
    the exact UDT this was found on (a 200-element array): the true
    per-element stride is the plain max(offset+size) value with NO dead-byte
    addition -- confirmed by finding two known-consecutive elements' own
    values at their real, empirically-located byte offsets 568 bytes apart.
    Adding dead-member bytes here would have silently corrupted every
    array-of-that-struct tag project-wide; don't reinstate it without
    re-verifying against a real array case specifically, not just the
    scalar case this field was originally added for.
    """
    t = type_name.upper()
    prim = _PRIM.get(t)
    if prim is not None:
        return prim[1]
    if t == "STRING":
        return _STRING_SIZE
    dt = data_types_map.get(t)
    if dt is None:
        return 0
    max_end = 0
    for m in dt.members:
        # Skip only BIT-overlay pseudo-members (no storage of their own).
        # A hidden non-BIT member (e.g. TIMER/COUNTER's own "Control" DINT)
        # still occupies real bytes in the struct and must count toward the
        # total size, or a struct whose hidden member happens to be its
        # largest-offset field would be undersized.
        if _is_bit_overlay(m):
            continue
        if m.data_type.upper() == "BOOL" and m.dimension > 0:
            # BOOL arrays are bit-packed into DINT-sized (4-byte) words, 32
            # bits per word -- NOT one byte per element. Verified against a
            # real UDT whose true total size only matches when a
            # trailing BOOL[32] member is sized as 4 bytes, not 32; without
            # this, every member/struct size computed *after* a BOOL array
            # member is wrong, corrupting offsets for any subsequent element
            # in an array of that struct.
            member_end = m._byte_offset + (((m.dimension + 31) // 32) * 4)
        else:
            elem_sz = _get_type_size(m.data_type, data_types_map)
            if elem_sz == 0:
                continue
            member_end = m._byte_offset + (elem_sz * max(m.dimension, 1))
        max_end = max(max_end, member_end)
    if max_end == 0:
        return 0
    return -(-max_end // 4) * 4  # round up to the next multiple of 4
