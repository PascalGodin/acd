"""Alias tag decoding (issues #4, #7)."""
import struct

from acd.l5x.elements.builders_tag import _find_alias_path_bytes


def _record(attrs):
    header = bytes(82)
    return header + b"".join(struct.pack("<II", i, len(v)) + v for i, v in attrs)


def _utf16(text):
    return text.encode("utf-16-le") + b"\x00\x00"


def test_alias_path_is_last_attribute():
    rec = _record([(0x1, b"x" * 6), (0x66, b"\0" * 4), (0x65, _utf16("@00d5cc47@[8]"))])
    assert _find_alias_path_bytes(rec).decode("utf-16-le").rstrip("\0") == "@00d5cc47@[8]"


def test_alias_path_followed_by_other_attributes():
    rec = _record([(0x1, b"x" * 6), (0x65, _utf16("@00d5cc47@.2")), (0x66, b"\0" * 4), (0x82, b"\0" * 4)])
    assert _find_alias_path_bytes(rec).decode("utf-16-le").rstrip("\0") == "@00d5cc47@.2"


def test_non_alias_0x65_attribute_is_ignored():
    rec = _record([(0x1, b"x" * 6), (0x65, b"?\x0f\x9a\x10"), (0x66, b"\0" * 4)])
    assert _find_alias_path_bytes(rec) is None


def test_truncated_record_does_not_crash():
    rec = _record([(0x65, _utf16("@00d5cc47@"))])[:-3]
    assert _find_alias_path_bytes(rec) is None


def test_fixture_alias_still_decodes():
    from acd.api import load_acd

    controller = load_acd("../resources/ACDTestsNonRedundant.ACD").controller
    aliases = [t for t in controller.tags if t.tag_type == "Alias"]
    assert [(t.name, t.target) for t in aliases] == [("AliasTag5000String32", "a5000_String32.LEN")]
