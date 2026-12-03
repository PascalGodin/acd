"""Module Inhibited flag (acd/l5x/elements/builders_module.py::module_inhibited).

The headers are the first 32 bytes of extended attribute 0x1 read from real modules whose Inhibited value was
confirmed by a Studio 5000 L5X export.
"""
import pytest

from acd.l5x.elements.builders_module import module_inhibited

_HEADERS = {
    # case: (attribute 0x1 header, Inhibited in the L5X export)
    "inhibited_ethernet_drive": ("00020100 7b006800 89011f00 00000000 00000000 04007675 00000200 00000000", "true"),
    "enabled_ethernet_drive": ("00020100 96000900 87011f00 00000000 00000000 00007675 00000200 ffffffff", "false"),
    "enabled_ethernet_bridge": ("09010100 0c003a00 84081f00 00000000 00000000 00000100 00000100 01000000", "false"),
    "enabled_io_module": ("01030100 07009c00 81011f00 00000000 00000000 00008ff6 00000100 00000000", "false"),
}


@pytest.mark.parametrize("case", list(_HEADERS))
def test_matches_l5x_export(case):
    header, expected = _HEADERS[case]
    assert module_inhibited(bytes.fromhex(header.replace(" ", ""))) == expected


def test_short_or_missing_attribute_is_not_inhibited():
    assert module_inhibited(b"") == "false"
    assert module_inhibited(bytes(0x14)) == "false"
