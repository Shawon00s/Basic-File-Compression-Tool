# Basic File Compression Tool

A file compression/decompression utility implemented in pure Python
(standard library only), featuring two classic lossless algorithms:

- **Huffman coding** — variable-length prefix codes; shorter codes for
  frequent bytes, built with a min-heap priority queue and a binary tree.
- **Run-Length Encoding (RLE)** — replaces runs of repeated bytes with
  compact `(count, value)` packets.

Built for an **operating systems course**: all disk I/O goes through raw
POSIX system calls (`sysio.py`) and large files are processed as
independent blocks by a pool of worker threads (`container.py` +
`parallel.py`).

## Project Structure

```
Basic File Compression Tool/
├── compress.py            # CLI entry point
├── gui.py                 # tkinter GUI (worker thread + progress log)
├── huffman.py             # Huffman coding implementation
├── rle.py                 # Run-Length Encoding implementation
├── sysio.py               # === SYSTEM CALL layer (os.open/read/write/...)
├── container.py           # blocked container format + streaming engine
├── parallel.py            # === MULTITHREADING worker-pool helper
├── REPORT.md / .docx      # project report (STAR format)
└── tests/
    └── test_compression.py  # Round-trip & edge-case unit tests
```

## Usage

### GUI

```bash
python3 gui.py
```

The window has a file picker, algorithm radio buttons (Huffman / RLE),
Compress and Decompress buttons, and a log area that shows byte counts,
the compression ratio, and per-block progress. Work runs on a background
thread and communicates with the GUI only through a thread-safe queue.
Decompression auto-detects the algorithm from the file header.

### Command line

```bash
# Compress (Huffman is the default algorithm)
python3 compress.py compress myfile.txt
python3 compress.py compress myfile.txt -a rle

# Decompress (algorithm auto-detected from the file's magic header)
python3 compress.py decompress myfile.txt.hfz

# Limit worker threads (default: one per CPU core)
python3 compress.py compress myfile.txt -j 4

# Inspect a compressed file
python3 compress.py info myfile.txt.hfz
```

Options:

| Flag | Description |
|------|-------------|
| `-a huffman\|rle` | Choose compression algorithm (default: `huffman`) |
| `-o PATH` | Explicit output path |
| `-j N` | Worker threads for block compression/decompression |

Default output extensions: `.hfz` (Huffman) and `.rlz` (RLE).

## Running the Tests

```bash
python3 tests/test_compression.py
```

## File Formats

Every format starts with a 4-byte magic header so decompression can
detect the algorithm automatically.

**Blocked formats — HF02 / RL02 (default, multithreaded):**

```
[4B magic][u32 block count]
[block table: n x (u32 comp_len, u32 raw_len)]
[block 0 bytes][block 1 bytes]...
```

Input is split into independent 4 MiB blocks; each block is compressed
by a separate worker thread and carries everything needed to decode it
(its own code table for Huffman, its own packet stream for RLE). The
writer reserves header space with `lseek`, streams payloads with
`write`, then patches the table in place with `pwrite` once all sizes
are known.

**Legacy single-stream formats (still fully supported):**

- Huffman `HF01`: `[4B "HF01"][2B symbol count][code table][1B pad][payload bits]`
- RLE `RL01`: `[4B "RL01"][control/value packet stream]`
  - control ≥ 0x80: next `(control & 0x7F) + 1` bytes are literals
  - control < 0x80: next byte repeats `control + 2` times

**Stored mode (`HF0S` / `RL0S`):**

When an algorithm cannot shrink a file (PDFs, JPEGs, ZIPs and other
already-compressed data have almost no redundancy left), the tool falls
back to stored mode: the magic header followed by a verbatim copy of the
input transferred with the kernel's zero-copy `sendfile(2)`. Output is
**never larger than the input** — mirroring what `zip -0` does.

## OS Concepts Covered

### System calls (`sysio.py`)

Every disk access in the tool funnels through this layer; search the
code for `=== SYSTEM CALL ===` comments:

| Syscall | Wrapper | Used for |
|---------|---------|----------|
| `open(2)` | `sysio.open_read/open_write` | raw unbuffered file descriptors |
| `read(2)` | `sysio.read_chunk` | sequential chunk reads |
| `pread(2)` | `sysio.read_at` | thread-safe positioned reads (no shared cursor) |
| `write(2)` | `sysio.write_all` | writes with partial-write retry loop |
| `pwrite(2)` | `sysio.write_at` | patching headers/block tables in place |
| `lseek(2)` | `sysio.seek` | reserving header space before streaming |
| `ftruncate(2)` | `sysio.truncate` | discarding speculative output (stored mode) |
| `sendfile(2)` | `sysio.copy_range` | zero-copy stored-mode transfer |
| `mmap(2)` | `sysio.mmap_read` | paging legacy files in lazily |
| `fstat(2)` | `sysio.file_size` | sizing inputs without path races |
| `posix_fadvise(2)` | `sysio.advise_sequential` | read-ahead hint |
| `os.cpu_count()` | `sysio.worker_count` | sizing the thread pool |

### Multithreading (`container.py`, `parallel.py`)

Search the code for `=== MULTITHREADING ===` comments. Key points:

- **Shared-nothing work units**: each 4 MiB block compresses/decodes
  independently, so workers need no locks — futures are the only
  synchronization.
- **Bounded scheduling** (`parallel.windowed_map`): a sliding window of
  at most `jobs × 2` in-flight futures keeps peak memory flat no matter
  how large the input is.
- **Ordered output**: results are yielded strictly in submission order,
  so the compressed format is deterministic regardless of thread timing
  (verified by `test_jobs_parallelism_matches_serial`).
- **GIL honesty**: CPython's Global Interpreter Lock prevents linear
  speedups on the pure-Python encode/decode loops, but the pool still
  overlaps CPU work with kernel I/O (syscall wrappers release the GIL
  while blocking) and is a drop-in seam for process-based workers.

### Memory safety (the original bug)

Earlier versions expanded an entire compressed payload into an ~8×-larger
string of `'0'`/`'1'` characters while decoding, which exhausted memory
on large files. The decoder now walks raw bytes with a small integer
bit-buffer plus a flat lookup table (`huffman._decode_stream`) and every
pipeline stage streams fixed-size chunks, so RAM use stays bounded
regardless of file size.

## Which Algorithm Should I Use?

| Data type | Huffman | RLE |
|-----------|---------|-----|
| Natural text / code | Good (typically 30–50% savings) | Poor or negative |
| Long repeated runs (logs, sprites) | Good | Excellent |
| Random / already-compressed data | Slight growth → stored mode | Growth → stored mode |
