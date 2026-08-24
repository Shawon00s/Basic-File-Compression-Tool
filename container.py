"""
Blocked container format shared by the multithreaded codecs.

New-generation formats ("HF02" for Huffman, "RL02" for RLE) store the
input as a sequence of independently compressed fixed-size blocks:

    [4B magic][u32 block count]
    [block table: n x (u32 comp_len, u32 raw_len)]
    [block 0 bytes][block 1 bytes]...

Because every block is self-contained, blocks can be compressed and
decompressed in parallel by different threads, and the decoder can
stream them one at a time without ever holding the whole file in RAM.

The write path demonstrates a classic syscall pattern:
  1. reserve space for the header (lseek past it),
  2. stream out block payloads while recording their sizes,
  3. patch the header in place with pwrite once all sizes are known,
and if the compressed result would not shrink the file at all, the
whole output is discarded and the input is copied verbatim into
"stored mode" using the kernel's zero-copy sendfile(2).
"""

import struct

import sysio
from parallel import windowed_map

# Size of one independent compression block (4 MiB).
BLOCK_SIZE = 4 * 1024 * 1024

_U32 = struct.Struct(">I")
_TABLE_ENTRY = struct.Struct(">II")   # (comp_len, raw_len), big-endian


def _default_progress(done, total, raw_done, raw_total):
    pass


def iter_blocks(fd, size):
    """Yield (offset, length) pairs covering `fd` in BLOCK_SIZE units."""
    offset = 0
    while offset < size:
        yield offset, min(BLOCK_SIZE, size - offset)
        offset += BLOCK_SIZE


def compress_stream(in_fd, out_fd, magic, stored_magic, encode_block,
                    jobs=None, progress=None):
    """Compress the whole contents of in_fd into out_fd using the blocked
    container. Falls back to stored_magic (raw copy via sendfile) when
    encoding does not shrink the input.

    # === MULTITHREADING === encode_block runs on worker threads.
    Returns (total_raw, total_comp).
    """
    progress = progress or _default_progress
    size = sysio.file_size(in_fd)
    sysio.advise_sequential(in_fd)

    offsets = list(iter_blocks(fd=in_fd, size=size))
    nblocks = len(offsets)
    data_start = 8 + 8 * nblocks          # magic + count + table

    # Reserve header space: seek(2) past where the table will go.
    sysio.seek(out_fd, data_start)

    def job(index):
        off, ln = offsets[index]
        # === SYSTEM CALL: pread(2) -- thread-safe positioned read ===
        chunk = sysio.read_at(in_fd, ln, off)
        return encode_block(chunk)

    table = bytearray()
    comp_total = 0
    raw_done = 0
    for index, encoded in enumerate(windowed_map(job, range(nblocks), jobs)):
        sysio.write_all(out_fd, encoded)              # write(2)
        comp_total += len(encoded)
        raw_done += offsets[index][1]
        table += _TABLE_ENTRY.pack(len(encoded), offsets[index][1])
        progress(index + 1, nblocks, raw_done, size)

    # Stored-mode fallback: never let output exceed input.
    if size > 0 and comp_total >= size:
        sysio.truncate(out_fd)                        # ftruncate(2)
        sysio.seek(out_fd, 0)
        sysio.write_all(out_fd, stored_magic)         # write(2)
        sysio.seek(in_fd, 0)
        # === SYSTEM CALL: sendfile(2) -- kernel-side zero-copy copy ===
        sysio.copy_range(in_fd, out_fd, size)
        return size, size + 4

    # Patch the reserved header in place now that all sizes are known.
    header = magic + _U32.pack(nblocks) + bytes(table)
    sysio.write_at(out_fd, header, 0)                 # pwrite(2)
    return size, data_start + comp_total


def decompress_stream(in_fd, out_fd, magic, stored_magic, decode_block,
                      jobs=None, progress=None):
    """Decompress a blocked-container file (or its stored-mode variant)
    from in_fd into out_fd, streaming one block at a time.

    # === MULTITHREADING === decode_block runs on worker threads.
    Returns total bytes written.
    """
    progress = progress or _default_progress
    head = sysio.read_at(in_fd, 4, 0)                 # pread(2)

    # Stored mode: payload after the magic is the raw original file.
    if head == stored_magic:
        total = sysio.file_size(in_fd) - 4
        sysio.seek(in_fd, 4)
        sysio.copy_range(in_fd, out_fd, total)        # sendfile(2)
        progress(1, 1, total, total)
        return total

    if head != magic:
        raise ValueError("Not a valid %s-compressed file"
                         % magic.decode("ascii"))

    nblocks = _U32.unpack(sysio.read_at(in_fd, 4, 4))[0]
    table = sysio.read_at(in_fd, 8 * nblocks, 8)
    entries = [_TABLE_ENTRY.unpack_from(table, i * 8) for i in range(nblocks)]

    # Precompute each block's absolute offset in the file.
    offsets = []
    pos = 8 + 8 * nblocks
    for comp_len, _raw in entries:
        offsets.append(pos)
        pos += comp_len

    def job(i):
        comp_len, raw_len = entries[i]
        blob = sysio.read_at(in_fd, comp_len, offsets[i])   # pread(2)
        decoded = decode_block(blob)
        if len(decoded) != raw_len:
            # The block table is self-describing, so tampering with the
            # file is detected here instead of producing silent garbage.
            raise ValueError("Corrupted stream: block %d size mismatch" % i)
        return decoded

    raw_total = sum(e[1] for e in entries)
    written = 0
    done = 0
    for decoded in windowed_map(job, range(nblocks), jobs):
        sysio.write_all(out_fd, decoded)                    # write(2)
        written += len(decoded)
        done += 1
        progress(done, nblocks, written, raw_total)
    return written


# ---------------------------------------------------------------------------
# In-memory variants used by the blob-level API (small files / unit tests).
# Same on-disk layout, no file descriptors involved.
# ---------------------------------------------------------------------------

def pack_memory(data, magic, stored_magic, encode_block, jobs=None):
    if not data:
        return magic + _U32.pack(0)
    blocks = [data[i:i + BLOCK_SIZE] for i in range(0, len(data), BLOCK_SIZE)]

    def job(chunk):
        return encode_block(chunk)

    encoded = list(windowed_map(job, blocks, jobs))
    comp_total = sum(len(b) for b in encoded)
    if comp_total >= len(data):
        return stored_magic + data
    table = b"".join(_TABLE_ENTRY.pack(len(b), len(c))
                     for b, c in zip(encoded, blocks))
    return magic + _U32.pack(len(encoded)) + table + b"".join(encoded)


def unpack_memory(payload, decode_block):
    """Decode the part of a blocked container that follows its 4-byte magic.
    `payload` must NOT include the magic bytes themselves."""
    if len(payload) < 4:
        raise ValueError("Truncated container header")
    nblocks = _U32.unpack(payload[:4])[0]
    if nblocks == 0:
        return b""
    table = payload[4:4 + 8 * nblocks]
    entries = [_TABLE_ENTRY.unpack_from(table, i * 8) for i in range(nblocks)]
    out = bytearray()
    pos = 4 + 8 * nblocks
    for comp_len, _raw in entries:
        out += decode_block(payload[pos:pos + comp_len])
        pos += comp_len
    return bytes(out)
