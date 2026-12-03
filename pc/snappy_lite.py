"""Raw Snappy block decompression (the format LevelDB uses for table blocks).

Reference: https://github.com/google/snappy/blob/main/format_description.txt
Returns None for any malformed input instead of raising.
"""


def _read_varint(buf, pos):
    result = 0
    for i in range(5):
        if pos + i >= len(buf):
            return None
        b = buf[pos + i]
        result |= (b & 0x7F) << (7 * i)
        if not b & 0x80:
            return (result, pos + i + 1) if result < 2 ** 32 else None
    return None


def snappy_decompress(buf):
    buf = bytes(buf)
    r = _read_varint(buf, 0)
    if r is None:
        return None
    want, pos = r
    out = bytearray()
    n = len(buf)
    while pos < n:
        tag = buf[pos]; pos += 1
        kind = tag & 3
        if kind == 0:  # literal
            length = tag >> 2
            if length >= 60:
                extra = length - 59
                if pos + extra > n:
                    return None
                length = int.from_bytes(buf[pos:pos + extra], "little")
                pos += extra
            length += 1
            if pos + length > n or len(out) + length > want:
                return None
            out += buf[pos:pos + length]
            pos += length
            continue
        if kind == 1:
            if pos + 1 > n:
                return None
            length = 4 + ((tag >> 2) & 7)
            offset = ((tag >> 5) << 8) | buf[pos]
            pos += 1
        else:
            size = 2 if kind == 2 else 4
            if pos + size > n:
                return None
            length = 1 + (tag >> 2)
            offset = int.from_bytes(buf[pos:pos + size], "little")
            pos += size
        if offset == 0 or offset > len(out) or len(out) + length > want:
            return None
        start = len(out) - offset
        for i in range(length):  # byte by byte: source may overlap what we write
            out.append(out[start + i])
    return bytes(out) if len(out) == want else None
