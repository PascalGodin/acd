import pytest

from acd.l5x.catalog_numbers import CATALOG_NUMBERS

ISSUE_6 = {
    (1, 7, 10): "1756-IA32/A", (1, 7, 13): "1756-OA16", (1, 7, 12): "1756-IB32/B",
    (1, 7, 180): "1756-IG16/A", (1, 7, 181): "1756-OG16/A", (1, 10, 8): "1756-OF4/A",
    (1, 16, 17): "1756-HYD02", (1, 12, 58): "1756-ENBT/A",
    (1, 123, 104): "PowerFlex 700 Vector-400V-E", (1, 150, 9): "PowerFlex 525-EENET",
    (1, 12, 108): "1734-AENT/B", (1, 12, 196): "1734-AENTR/B", (1, 7, 216): "1734-IB8/C",
    (1, 7, 371): "1734-8CFG/C", (1, 115, 110): "1734-232ASC/C",
    (1, 10, 29): "1794-IF2XOF2I/A", (1, 12, 237): "1783-BMS10CL",
}


@pytest.mark.parametrize("key,name", sorted(ISSUE_6.items()))
def test_issue_6_catalog_numbers(key, name):
    assert CATALOG_NUMBERS[key] == name


def test_controller_catalog_number():
    assert CATALOG_NUMBERS[(1, 14, 317)] == "1756-L905TS"


def test_unparsed_tail_attribute_reads_last_attribute():
    import struct
    from types import SimpleNamespace

    from acd.l5x.elements.builders_module import _unparsed_tail_attribute

    parsed = [SimpleNamespace(value=b"\x00" * 4)] * 3
    r = SimpleNamespace(extended_records=parsed)
    off = 82 + 3 * 12
    blob = b"\x01\x00\x0e\x00=\x01"
    raw = bytes(off) + struct.pack("<II", 1, len(blob)) + blob
    assert _unparsed_tail_attribute(raw, r, 1) == blob
    # A different attribute id, or a truncated record, yields nothing.
    assert _unparsed_tail_attribute(raw, r, 2) == b""
    assert _unparsed_tail_attribute(raw[:off + 4], r, 1) == b""
