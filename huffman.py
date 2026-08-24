"""
Huffman Coding compression module.

Implements classic Huffman coding: a lossless compression algorithm that
assigns shorter bit-codes to more frequent bytes and longer codes to
rarer bytes, using an optimal prefix-free binary tree.

Two generations of file formats are supported:

Legacy (single-block, produced by the blob-level API):
    [4-byte magic "HF01"][2B code-count][code table][1B pad][payload bits]

Multithreaded (produced by compress_file, see container.py):
    [4B magic "HF02"][u32 block count][block table][independent
    (table+pad+payload) streams...] -- every block carries its own code
    table so worker threads can compress/decode blocks in parallel with
    no shared state.

Stored mode ("HF0S") keeps incompressible data raw so output never
exceeds input.

MEMORY NOTE: decoding used to expand the whole payload into an 8x-larger
'0'/'1' string, which is what crashed the machine on big files.  The
decoder below now walks the payload with a small integer bit-buffer and
a flat lookup table, so memory use no longer depends on file size.
"""

import heapq
from collections import Counter

import sysio
import container

MAGIC = b"HF01"
MAGIC_STORED = b"HF0S"   # stored mode: data was incompressible, kept raw
MAGIC_BLOCKED = b"HF02"  # multithreaded block-based format


class _Node:
    """A node in the Huffman tree. Leaf nodes hold a byte value."""

    __slots__ = ("freq", "byte", "left", "right")

    def __init__(self, freq, byte=None, left=None, right=None):
        self.freq = freq
        self.byte = byte
        self.left = left
        self.right = right

    def __lt__(self, other):
        return self.freq < other.freq


def _build_tree(data):
    """Build the Huffman tree from raw bytes. Returns the root node."""
    frequencies = Counter(data)

    # Edge case: a single distinct byte becomes a one-leaf tree ("0" code).
    heap = [_Node(freq, byte) for byte, freq in frequencies.items()]
    if len(heap) == 1:
        return heap[0]

    heapq.heapify(heap)
    while len(heap) > 1:
        left = heapq.heappop(heap)
        right = heapq.heappop(heap)
        parent = _Node(left.freq + right.freq, left=left, right=right)
        heapq.heappush(heap, parent)
    return heap[0]


def _build_codes(root):
    """Walk the tree and map each byte to its binary code string."""
    codes = {}

    def walk(node, path):
        if node.byte is not None:
            codes[node.byte] = path or "0"
            return
        walk(node.left, path + "0")
        walk(node.right, path + "1")

    walk(root, "")
    return codes


def _serialize_body(root):
    """Serialize [2B code-count][code table] (no magic, no pad byte).

    The code table stores each byte followed by its code length and the
    code packed into whole bytes, so decompression can rebuild exactly
    the same prefix map.  Callers append the [1B pad] field themselves
    (compress() and _compress_block do this), matching what
    _deserialize_codes() expects: count, table, pad, payload.
    """
    codes = _build_codes(root)
    out = bytearray()
    out += len(codes).to_bytes(2, "big")
    for byte, code in sorted(codes.items()):
        out.append(byte)
        out.append(len(code))
        padded = code + "0" * ((8 - len(code) % 8) % 8)
        for i in range(0, len(padded), 8):
            out.append(int(padded[i : i + 8], 2))
    return bytes(out)


def _deserialize_codes(body, offset=0):
    """Rebuild {byte: code} from a serialized body. Returns (codes, off)."""
    num_symbols = int.from_bytes(body[offset : offset + 2], "big")
    offset += 2
    codes = {}
    for _ in range(num_symbols):
        byte = body[offset]
        length = body[offset + 1]
        offset += 2
        n_full_bytes = (length + 7) // 8
        bits = "".join(
            f"{b:08b}" for b in body[offset : offset + n_full_bytes]
        )
        codes[byte] = bits[:length]
        offset += n_full_bytes
    pad_bits = body[offset]
    return codes, pad_bits, offset + 1


# ---------------------------------------------------------------------------
# Blob-level API (legacy HF01/HF0S format; kept for compatibility/tests).
# ---------------------------------------------------------------------------

def compress(data):
    """Compress raw bytes with Huffman coding (legacy HF01 format).

    Falls back to stored mode (HF0S) when coding would not shrink the
    data, so output is never larger than input.  For files prefer
    compress_file(), which produces the multithreaded HF02 format.
    """
    if not data:
        return MAGIC + (0).to_bytes(2, "big") + b"\x00"

    root = _build_tree(data)

    # Encode with per-block bounded strings: mapping through a dict of
    # code strings keeps peak memory proportional to the input, not 8x.
    encoded = "".join(map(_build_codes(root).__getitem__, data))
    pad_bits = (8 - len(encoded) % 8) % 8
    encoded += "0" * pad_bits
    payload = bytearray(len(encoded) // 8)
    pos = 0
    for i in range(len(payload)):
        payload[i] = int(encoded[pos : pos + 8], 2)
        pos += 8

    compressed = MAGIC + _serialize_body(root) + bytes([pad_bits]) + bytes(payload)
    if len(compressed) >= len(data):
        return MAGIC_STORED + data
    return compressed


def decompress(blob):
    """Decompress data produced by compress() or compress_file().

    Accepts HF01 / HF0S (legacy single-stream) and HF02 (blocked).
    Returns the original bytes.
    """
    if blob[:4] == MAGIC_STORED:
        return blob[4:]
    if blob[:4] == MAGIC_BLOCKED:
        return container.unpack_memory(blob[4:], _decode_block)
    if blob[:4] != MAGIC:
        raise ValueError("Not a valid Huffman-compressed file")

    if len(blob) < 7:
        raise ValueError("Corrupted Huffman stream: truncated header")
    num_symbols = int.from_bytes(blob[4:6], "big")
    if num_symbols == 0:
        return b""

    try:
        codes, pad_bits, offset = _deserialize_codes(blob, 4)
    except IndexError:
        raise ValueError("Corrupted Huffman stream: truncated code table")

    decode_map = {code: byte for byte, code in codes.items()}
    max_len = max(len(c) for c in decode_map)

    payload = blob[offset:]
    out = bytearray()
    for byte_ in _decode_stream(payload.__getitem__, len(payload),
                                pad_bits, decode_map, max_len):
        out.append(byte_)
    return bytes(out)


# ---------------------------------------------------------------------------
# Memory-bounded decoder -- the fix for the original out-of-memory crash.
# ---------------------------------------------------------------------------

def _build_fast_table(decode_map, max_len):
    """Flat lookup table: next `max_len` bits -> (symbol, code_length).

    Returns None when max_len > 16 (the table would be too big); callers
    then fall back to the slower bit-by-bit decoder.
    """
    size = 1 << max_len
    table = [None] * size
    for code, byte in decode_map.items():
        length = len(code)
        base = int(code, 2) << (max_len - length)
        step = 1 << (max_len - length)
        entry = (byte, length)
        for i in range(base, base + step):
            table[i] = entry
    return table


def _decode_stream(get_byte, n_bytes, pad_bits, decode_map, max_len):
    """Decode a Huffman payload addressed through get_byte(index).

    Instead of materialising an 8x bit-string, bits live in a small
    integer buffer; complete codes are resolved through the flat table,
    and only the final sub-max_len-bit tail is walked greedily, exactly
    like the original implementation did.

    Yields decoded bytes one at a time.
    """
    total_bits = n_bytes * 8 - pad_bits
    fast = _build_fast_table(decode_map, max_len)

    buf = 0          # integer holding pending bits (most significant first)
    blen = 0         # number of valid bits currently in buf
    pos = 0          # index of next payload byte to feed

    def refill(need):
        nonlocal buf, blen, pos
        while blen < need and pos < n_bytes:
            buf = (buf << 8) | get_byte(pos)
            pos += 1
            blen += 8

    if fast is not None:
        mask = (1 << max_len) - 1
        remaining = total_bits
        while remaining >= max_len:
            refill(max_len)
            if blen < max_len:
                raise ValueError(
                    "Corrupted Huffman stream: truncated payload")
            entry = fast[(buf >> (blen - max_len)) & mask]
            if entry is None:
                raise ValueError("Corrupted Huffman stream")
            byte_, length = entry
            yield byte_
            remaining -= length
            blen -= length                  # drop consumed top bits
            buf &= (1 << blen) - 1
            if remaining < 0:
                raise ValueError("Corrupted Huffman stream: overrun")

        # Fewer than max_len real bits are left: switch to the exact
        # greedy tail, limited to `remaining` bits so padding zeros can
        # never be mistaken for extra symbols.
        target = remaining
    else:
        target = total_bits

    window = ""
    consumed = 0
    while consumed < target:
        if blen == 0:
            if pos >= n_bytes:
                raise ValueError(
                    "Corrupted Huffman stream: truncated payload")
            refill(1)
        bit = (buf >> (blen - 1)) & 1
        blen -= 1
        buf &= (1 << blen) - 1
        consumed += 1
        window += "1" if bit else "0"
        if window in decode_map:
            yield decode_map[window]
            window = ""
        elif len(window) > max_len:
            raise ValueError("Corrupted Huffman stream")
    if window:
        raise ValueError("Corrupted Huffman stream: dangling bits")


# ---------------------------------------------------------------------------
# Block codecs for the multithreaded HF02 format. Each block is an
# independent [code table][pad][payload] stream with no magic header;
# stored-mode decisions are made by the container over the whole file.
# ---------------------------------------------------------------------------

def _compress_block(data):
    """Worker: build one self-contained Huffman block."""
    root = _build_tree(data)
    codes = _build_codes(root)
    encoded = "".join(map(codes.__getitem__, data))
    pad_bits = (8 - len(encoded) % 8) % 8
    encoded += "0" * pad_bits
    payload = bytearray(len(encoded) // 8)
    pos = 0
    for i in range(len(payload)):
        payload[i] = int(encoded[pos : pos + 8], 2)
        pos += 8
    return _serialize_body(root) + bytes([pad_bits]) + payload


def _decode_block(blob):
    """Worker: decode one independent Huffman block."""
    try:
        codes, pad_bits, offset = _deserialize_codes(blob, 0)
    except IndexError:
        raise ValueError("Corrupted Huffman stream: truncated code table")
    decode_map = {code: byte for byte, code in codes.items()}
    max_len = max(len(c) for c in decode_map)
    payload = blob[offset:]
    return bytearray(
        _decode_stream(payload.__getitem__, len(payload),
                       pad_bits, decode_map, max_len))


# ---------------------------------------------------------------------------
# File-level streaming API (system calls + multithreading live here).
# ---------------------------------------------------------------------------

def compress_file(input_path, output_path, jobs=None, progress=None):
    """Stream-compress a file into the multithreaded HF02/HF0S format.

    # === MULTITHREADING === blocks are encoded by a ThreadPoolExecutor;
    # === SYSTEM CALL === all I/O goes through sysio (open/read/write/
    # pread/pwrite/lseek/ftruncate/sendfile).

    Returns (total_raw, total_comp) bytes.
    """
    fd_in = sysio.open_read(input_path)               # open(2)
    try:
        fd_out = sysio.open_write(output_path)        # open(2)
        try:
            return container.compress_stream(
                fd_in, fd_out, MAGIC_BLOCKED, MAGIC_STORED,
                _compress_block, jobs, progress)
        finally:
            sysio.close(fd_out)                       # close(2)
    finally:
        sysio.close(fd_in)


def decompress_file(input_path, output_path, jobs=None, progress=None):
    """Stream-decompress any Huffman-format file (HF01/HF0S/HF02).

    Returns the number of raw bytes written.
    """
    fd_in = sysio.open_read(input_path)
    try:
        head = sysio.read_at(fd_in, 4, 0)             # pread(2)
        fd_out = sysio.open_write(output_path)
        try:
            if head == MAGIC_BLOCKED:
                return container.decompress_stream(
                    fd_in, fd_out, MAGIC_BLOCKED, MAGIC_STORED,
                    _decode_block, jobs, progress)
            if head == MAGIC_STORED:
                sysio.seek(fd_in, 4)
                total = sysio.file_size(fd_in) - 4
                sysio.copy_range(fd_in, fd_out, total)   # sendfile(2)
                return total
            if head == MAGIC:
                return _decompress_legacy_fd(fd_in, fd_out)
            raise ValueError("Not a valid Huffman-compressed file")
        finally:
            sysio.close(fd_out)
    finally:
        sysio.close(fd_in)


def _decompress_legacy_fd(fd_in, fd_out):
    """Decode a legacy single-block HF01 file straight from disk.

    # === SYSTEM CALL === the payload is accessed through mmap(2), so the
    # kernel pages pieces in on demand instead of one giant read(2); the
    # memory-bounded decoder then flushes output in CHUNK-sized writes,
    # keeping RAM flat no matter how large the restored file is.
    """
    mapping = sysio.mmap_read(fd_in)                  # mmap(2)
    try:
        if len(mapping) < 6:
            raise ValueError("Corrupted Huffman stream: truncated header")
        num_symbols = int.from_bytes(mapping[4:6], "big")
        if num_symbols == 0:
            return 0

        try:
            codes, pad_bits, offset = _deserialize_codes(mapping, 4)
        except IndexError:
            raise ValueError("Corrupted Huffman stream: truncated code table")

        decode_map = {code: byte for byte, code in codes.items()}
        max_len = max(len(c) for c in decode_map)
        n = len(mapping)
        payload_len = n - offset

        written = 0
        pending = bytearray()
        append = pending.append
        for byte_ in _decode_stream(lambda i: mapping[offset + i],
                                    payload_len, pad_bits,
                                    decode_map, max_len):
            append(byte_)
            if len(pending) >= sysio.CHUNK:
                sysio.write_all(fd_out, pending)      # write(2)
                written += len(pending)
                pending.clear()
        sysio.write_all(fd_out, pending)
        written += len(pending)
        return written
    finally:
        mapping.close()                               # munmap(2)
