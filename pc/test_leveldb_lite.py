"""Tests for snappy_lite and leveldb_lite. Run with  python test_leveldb_lite.py"""

import struct
import tempfile
from pathlib import Path

import leveldb_lite as L
from snappy_lite import snappy_decompress


def test_snappy():
    assert snappy_decompress(b"\x00") == b""
    assert snappy_decompress(b"\x05\x10hello") == b"hello"
    assert snappy_decompress(b"\x0a\x00a\x15\x01") == b"a" * 10          # overlapping copy
    assert snappy_decompress(b"\x08\x08abc\x12\x03\x00") == b"abcabcab"  # 2-byte-offset copy, overlapping
    for bad in [b"", b"\x80", b"\x05\x10hel", b"\x03\x01\x01", b"\x02\x10hello", b"\x09\x10hello"]:
        assert snappy_decompress(bad) is None, bad


def _varint(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _batch(seq, ops):
    body = struct.pack("<QI", seq, len(ops))
    for key, value in ops:
        if value is None:
            body += b"\x00" + _varint(len(key)) + key
        else:
            body += b"\x01" + _varint(len(key)) + key + _varint(len(value)) + value
    return body


def _log(*payloads, split=False):
    out = b""
    for p in payloads:
        if split:  # FIRST + LAST fragments
            h = len(p) // 2
            out += b"\0\0\0\0" + struct.pack("<HB", h, 2) + p[:h]
            out += b"\0\0\0\0" + struct.pack("<HB", len(p) - h, 4) + p[h:]
        else:
            out += b"\0\0\0\0" + struct.pack("<HB", len(p), 1) + p
    return out


def test_log_and_newest_values():
    with tempfile.TemporaryDirectory() as d:
        Path(d, "000001.log").write_bytes(_log(
            _batch(10, [(b"usage:a", b"old"), (b"other", b"x")]),
            _batch(20, [(b"usage:a", b"new"), (b"usage:b", b"keep")]), split=True))
        Path(d, "000002.log").write_bytes(_log(_batch(30, [(b"usage:b", None)])))  # later deletion
        Path(d, "LOCK").write_bytes(b"")
        vals = L.newest_values(d, lambda k: k.startswith(b"usage:"))
        assert vals == {b"usage:a": b"new"}
    assert L.newest_values("Z:/definitely/not/here", lambda k: True) == {}


def test_malformed_inputs_do_not_raise():
    assert L.log_records(b"\xff" * 5) == []
    assert L.batch_entries(b"short") == []
    assert L.batch_entries(struct.pack("<QI", 1, 3) + b"\x01\x05ab") == []   # key runs off the end
    assert L.table_entries(b"\0" * 100) == []                                # no table magic
    assert L.block_pairs(b"\x01\x00\x00\x00") == []


if __name__ == "__main__":
    tests = [(n, fn) for n, fn in sorted(globals().items()) if n.startswith("test_")]
    for name, fn in tests:
        fn()
        print("ok  ", name)
    print(f"{len(tests)} passed")
