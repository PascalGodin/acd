"""Connection records come in several lengths; the type code / RPI offset depends on the length."""
import base64
import struct
import zlib

from acd.l5x.elements.builders_module import _CONNECTION_TYPE_BY_CODE, _connection_type_offset

# Real connection records (zlib+base64). Identifying bytes only; nothing project specific in the test.
_RECORD_1059 = (  # Output connection, RPI 20000
    "eNo7m1b1/M9/ZgYdhkyGDMM6BgUVBiBYM4+dhwEN/AcCZLoOTe4qMwMDC5A9gRFCxytlTp0IZVf1rZKZBGXHMFSzAZkMS4Hq2RgU/BgY2hmOxDPwKADFUuIYeA4xuHgy8IBUKgBphlGABLDEC+NoqIwCmgIADUQiDQ=="
)
_RECORD_1047 = (  # Input connection, RPI 10000
    "eNrrf7Hw15//zAw6DJkMytvrGBRUGIBgyWJ2HgY08B8IkOk6NLmTzAwMQMQwgZGBgQVI63jMvTsJyl7ztacAyGRYClTAyiCgzsDQxDAjhYGHAyiW4s7Ac5RhFOACWOKCcTRURgFNAQAFXiDi"
)


def _decode(b64):
    return zlib.decompress(base64.b64decode(b64))


def _code_and_rpi(raw):
    off = _connection_type_offset(len(raw))
    return struct.unpack_from("<H", raw, off)[0], struct.unpack_from("<I", raw, off + 2)[0]


def test_1059_byte_record():
    raw = _decode(_RECORD_1059)
    assert len(raw) == 1059
    code, rpi = _code_and_rpi(raw)
    assert (_CONNECTION_TYPE_BY_CODE[code], rpi) == ("Output", 20000)


def test_1047_byte_record():
    raw = _decode(_RECORD_1047)
    assert len(raw) == 1047
    code, rpi = _code_and_rpi(raw)
    assert (_CONNECTION_TYPE_BY_CODE[code], rpi) == ("Input", 10000)


def test_original_1023_byte_layout_unchanged():
    assert _connection_type_offset(1023) == 90


def test_motion_codes_known():
    assert _CONNECTION_TYPE_BY_CODE[24] == "MotionAsync"
    assert _CONNECTION_TYPE_BY_CODE[25] == "MotionEvent"
