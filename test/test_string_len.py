"""STRING LEN is reported as stored on reads and clamped to the capacity only when writing L5K/L5X."""
import struct

from acd.l5x.elements.decode import _decode_string_family_value
from acd.l5x.elements.rendering import _l5k_udt_literal
from acd.l5x.elements.types import _clamped_string_len


def _blob(length, text=b"ab"):
    return struct.pack("<i", length) + text.ljust(82, b"\x00") + bytes(2)


def test_garbage_len_is_reported_as_stored_but_text_is_limited():
    value = _decode_string_family_value(_blob(808464432), 0, "STRING", {})
    assert value["LEN"] == 808464432
    assert len(value["DATA"]) == 82
    assert _decode_string_family_value(_blob(-83886080), 0, "STRING", {})["LEN"] == -83886080
    assert _decode_string_family_value(_blob(2), 0, "STRING", {}) == {"LEN": 2, "DATA": "ab"}


def test_writers_clamp_len():
    assert [_clamped_string_len(n, 82) for n in (808464432, -5, 10, 82)] == [82, 0, 10, 82]
    literal = _l5k_udt_literal("STRING", {"LEN": 808464432, "DATA": "ab"}, {})
    assert literal.startswith("[82,")
