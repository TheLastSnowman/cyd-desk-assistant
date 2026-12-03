"""Just enough LevelDB to read one key out of Chromium's Local Storage, read-only.

Claude Desktop keeps a small usage record in its Local Storage (a LevelDB folder).
This reads the folder's write-ahead logs (*.log) and table files (*.ldb, blocks
optionally Snappy-compressed) and returns the newest live value for each key that
matches. It never opens the files for writing and takes no lock, so the app can keep
running; a file caught mid-write simply yields fewer entries.

Format references: leveldb's doc/log_format.md and doc/table_format.md.
"""

import os
import struct

from snappy_lite import snappy_decompress

BLOCK = 32768
TABLE_MAGIC = 0xDB4775248B80FB57


def read_varint(buf, pos):
    """(value, new_pos), or None if it runs off the end or past 10 bytes."""
    result = shift = 0
    for i in range(10):
        if pos + i >= len(buf):
            return None
        b = buf[pos + i]
        result |= (b & 0x7F) << shift
        if not b & 0x80:
            return result, pos + i + 1
        shift += 7
    return None


def _slice(buf, pos):
    """A varint length then that many bytes: (bytes, new_pos) or None."""
    r = read_varint(buf, pos)
    if r is None or r[1] + r[0] > len(buf):
        return None
    n, pos = r
    return bytes(buf[pos:pos + n]), pos + n


# ---- write-ahead log --------------------------------------------------------

def log_records(data):
    """Reassembled record payloads from a .log file (checksums not verified)."""
    out, pending = [], None
    for start in range(0, len(data), BLOCK):
        pos, end = start, min(start + BLOCK, len(data))
        while pos + 7 <= end:
            length, rtype = struct.unpack_from("<HB", data, pos + 4)
            body = data[pos + 7:pos + 7 + length]
            if rtype == 0 or pos + 7 + length > end:
                break  # zero padding / torn tail of this block
            pos += 7 + length
            if rtype == 1:
                out.append(bytes(body)); pending = None
            elif rtype == 2:
                pending = bytearray(body)
            elif rtype == 3 and pending is not None:
                pending += body
            elif rtype == 4 and pending is not None:
                pending += body; out.append(bytes(pending)); pending = None
    return out


def batch_entries(payload):
    """[(seq, key, value_or_None)] from one WriteBatch; None value = deletion."""
    if len(payload) < 12:
        return []
    seq, count = struct.unpack_from("<QI", payload, 0)
    pos, out = 12, []
    for i in range(count):
        if pos >= len(payload):
            break
        tag = payload[pos]; pos += 1
        k = _slice(payload, pos)
        if k is None:
            break
        key, pos = k
        if tag == 1:
            v = _slice(payload, pos)
            if v is None:
                break
            value, pos = v
            out.append((seq + i, key, value))
        elif tag == 0:
            out.append((seq + i, key, None))
        else:
            break
    return out


# ---- table files --------------------------------------------------------------

def _handle(buf, pos):
    """A BlockHandle (offset, size) at buf[pos:]: ((offset, size), new_pos) or None."""
    a = read_varint(buf, pos)
    b = a and read_varint(buf, a[1])
    return ((a[0], b[0]), b[1]) if b else None


def _block(data, handle):
    """Decoded contents of the block at handle = (offset, size), or None."""
    off, size = handle
    if off + size + 5 > len(data):
        return None
    raw, ctype = data[off:off + size], data[off + size]
    if ctype == 0:
        return bytes(raw)
    if ctype == 1:
        return snappy_decompress(raw)
    return None


def block_pairs(body):
    """[(key, value)] from one table block (prefix-compressed keys)."""
    if body is None or len(body) < 4:
        return []
    nrest = struct.unpack_from("<I", body, len(body) - 4)[0]
    limit = len(body) - 4 - 4 * nrest
    if limit < 0:
        return []
    out, pos, prev = [], 0, b""
    while pos < limit:
        hdr = []
        for _ in range(3):
            r = read_varint(body, pos)
            if r is None:
                return out
            hdr.append(r[0]); pos = r[1]
        shared, unshared, vlen = hdr
        if shared > len(prev) or pos + unshared + vlen > limit:
            return out
        key = prev[:shared] + body[pos:pos + unshared]; pos += unshared
        out.append((key, body[pos:pos + vlen])); pos += vlen
        prev = key
    return out


def table_entries(data):
    """[(seq, user_key, value_or_None)] from a whole .ldb file."""
    if len(data) < 48 or struct.unpack_from("<Q", data, len(data) - 8)[0] != TABLE_MAGIC:
        return []
    meta = _handle(data, len(data) - 48)          # metaindex handle (unused)
    index = meta and _handle(data, meta[1])
    if not index:
        return []
    out = []
    for _, hbytes in block_pairs(_block(data, index[0])):
        h = _handle(hbytes, 0)
        if not h:
            continue
        for ikey, value in block_pairs(_block(data, h[0])):
            if len(ikey) < 8:
                continue
            tag = struct.unpack_from("<Q", ikey, len(ikey) - 8)[0]
            out.append((tag >> 8, ikey[:-8], value if tag & 0xFF == 1 else None))
    return out


# ---- folder -------------------------------------------------------------------

def newest_values(dir_path, want):
    """{key: value} for keys where want(key) is true: the highest-sequence entry
    for each, across every .log and .ldb file; deleted keys are left out."""
    best = {}
    try:
        names = os.listdir(dir_path)
    except OSError:
        return {}
    for name in names:
        path = os.path.join(dir_path, name)
        try:
            with open(path, "rb") as f:
                data = f.read()
        except OSError:
            continue
        if name.endswith(".log"):
            entries = [e for rec in log_records(data) for e in batch_entries(rec)]
        elif name.endswith(".ldb"):
            entries = table_entries(data)
        else:
            continue
        for seq, key, value in entries:
            if want(key) and (key not in best or seq > best[key][0]):
                best[key] = (seq, value)
    return {k: v for k, (s, v) in best.items() if v is not None}
