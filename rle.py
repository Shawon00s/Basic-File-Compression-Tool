"""
Run-Length Encoding (RLE) compression module.

A simple lossless technique that replaces runs of repeated bytes with
a (count, value) pair. Works well on data with long runs (e.g. simple
images, logs) but can expand highly varied data.

Two generations of file formats are supported:

Legacy (single-block, produced by the blob-level API):
    [4-byte magic "RL01"][payload of control/value packets]

Multithreaded (produced by compress_file, see container.py):
    [4B magic "RL02"][u32 block count][block table][independent packet
    streams...] -- each block is RLE-coded on its own so worker threads
    can process blocks in parallel with no shared state.

Stored mode ("RL0S") keeps incompressible data raw so output never
exceeds input. MEMORY NOTE: decompression now streams fixed-size chunks
instead of accumulating the entire output in one bytearray.
"""

import sysio
import container

MAGIC = b"RL01"
MAGIC_STORED = b"RL0S"   # stored mode: data was incompressible, kept raw
MAGIC_BLOCKED = b"RL02"  # multithreaded block-based format
MAX_RUN = 129            # 127 + 2 encoded repeats per run packet
MAX_LITERAL = 128        # literal packet carries up to 128 raw bytes


def _encode_packets(data):
    """RLE-encode raw bytes into a control/value packet stream."""
    out = bytearray()
    i = 0
    n = len(data)

    while i < n:
        # Measure the current run of identical bytes.
        run_len = 1
        while i + run_len < n and data[i + run_len] == data[i] and run_len < MAX_RUN:
            run_len += 1

        if run_len >= 3:
            # Worth encoding as a repeat packet.
            out.append(run_len - 2)          # control: 0..0x7F
            out.append(data[i])
            i += run_len
        else:
            # Collect literals until a real run appears.
            lit_start = i
            i += run_len
            while i < n:
                lookahead = 1
                while i + lookahead < n and data[i + lookahead] == data[i] and lookahead < MAX_RUN:
                    lookahead += 1
                if lookahead >= 3 or i - lit_start >= MAX_LITERAL:
                    break
                i += lookahead
            lit = data[lit_start:i]
            out.append(0x80 | (len(lit) - 1))   # control with top bit set
            out.extend(lit)
    return bytes(out)


def _decode_packets(blob):
    """Decode an RLE packet stream back into raw bytes."""
    out = bytearray()
    i = 0
    n = len(blob)

    while i < n:
        control = blob[i]
        i += 1
        if control & 0x80:
            length = (control & 0x7F) + 1
            if i + length > n:
                raise ValueError("Corrupted RLE stream: truncated literal")
            out.extend(blob[i : i + length])
            i += length
        else:
            count = control + 2
            if i >= n:
                raise ValueError("Corrupted RLE stream: missing run value")
            out.extend(bytes([blob[i]]) * count)
            i += 1

    return bytes(out)


# ---------------------------------------------------------------------------
# Blob-level API (legacy formats; kept for compatibility and unit tests).
# ---------------------------------------------------------------------------

def compress(data):
    """Compress raw bytes using RLE. Returns bytes in RL01 format.

    Falls back to stored mode (RL0S) when RLE would expand the data,
    so the output is never larger than the input.
    """
    out = MAGIC + _encode_packets(data)
    if len(out) >= len(data) + 4:
        return MAGIC_STORED + data
    return out


def decompress(blob):
    """Decompress data produced by compress(). Returns original bytes."""
    if blob[:4] == MAGIC_STORED:
        return blob[4:]
    if blob[:4] != MAGIC:
        raise ValueError("Not a valid RLE-compressed file")
    return _decode_packets(blob[4:])


# ---------------------------------------------------------------------------
# Block codecs for the multithreaded RL02 format. Each block is an
# independent packet stream with no magic header of its own; stored-mode
# decisions are made by the container over the whole file.
# ---------------------------------------------------------------------------

def _compress_block(data):
    return _encode_packets(data)


def _decode_block(blob):
    return _decode_packets(blob)


# ---------------------------------------------------------------------------
# File-level streaming API (system calls + multithreading live here).
# ---------------------------------------------------------------------------

def compress_file(input_path, output_path, jobs=None, progress=None):
    """Stream-compress a file into the multithreaded RL02/RL0S format.

    # === MULTITHREADING === blocks are encoded by a ThreadPoolExecutor;
    # === SYSTEM CALL === all I/O goes through sysio (open/read/write/
    pread/pwrite/lseek/ftruncate/sendfile).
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
    """Stream-decompress any RLE-format file (RL01/RL0S/RL02).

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
            raise ValueError("Not a valid RLE-compressed file")
        finally:
            sysio.close(fd_out)
    finally:
        sysio.close(fd_in)


def _decompress_legacy_fd(fd_in, fd_out):
    """Decode a legacy single-block RL01 file straight from disk.

    # === SYSTEM CALL === the payload is accessed through mmap(2); decoded
    output is flushed to the destination in 1 MiB chunks so memory stays
    flat no matter how large the restored file is.
    """
    mapping = sysio.mmap_read(fd_in)                  # mmap(2)
    try:
        written = 0
        pending = bytearray()
        FLUSH = sysio.CHUNK
        i = 4
        n = len(mapping)
        while i < n:
            control = mapping[i]
            i += 1
            if control & 0x80:
                length = (control & 0x7F) + 1
                if i + length > n:
                    raise ValueError("Corrupted RLE stream: truncated literal")
                pending.extend(mapping[i : i + length])
                i += length
            else:
                count = control + 2
                if i >= n:
                    raise ValueError("Corrupted RLE stream: missing run value")
                pending.extend(bytes([mapping[i]]) * count)
                i += 1
            if len(pending) >= FLUSH:
                sysio.write_all(fd_out, pending)
                written += len(pending)
                pending.clear()
        sysio.write_all(fd_out, pending)
        written += len(pending)
        return written
    finally:
        mapping.close()
