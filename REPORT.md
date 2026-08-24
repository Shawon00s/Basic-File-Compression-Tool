# Basic File Compression Tool
## A System-Call-Driven, Multithreaded File Compressor — Project Report

**Course:** Operating Systems
**Project:** Basic File Compression Tool (Huffman Coding & Run-Length Encoding)
**Language:** Python 3 (standard library only)
**Platform tested:** Linux

---

## 1. Introduction

This report documents the design and evolution of a file compression tool
built for an Operating Systems course. The tool supports two classic
lossless algorithms — **Huffman coding** and **Run-Length Encoding (RLE)** —
exposed through both a command-line interface and a graphical interface.

What began as a simple algorithmic exercise turned into a genuine systems
engineering problem when the tool was tested against large files: the
program exhausted the machine's memory, froze the desktop environment,
and crashed VS Code. Fixing that failure properly required abandoning
Python's comfortable buffered-I/O layer and moving down to **raw POSIX
system calls**, and restructuring the whole pipeline around **kernel
threads and a worker pool**.

The report is organized as a sequence of **STAR cycles** (Situation → Task
→ Action → Result), one per major problem encountered, with emphasis on
the operating-system concepts involved at every step.

### 1.1 Final architecture at a glance

```
 Basic File Compression Tool/
 ├── compress.py     CLI entry point          ── user space front-end
 ├── gui.py          tkinter GUI              ── worker thread + event queue
 ├── huffman.py      Huffman codec            ── block encoder/decoder
 ├── rle.py          RLE codec                ── block encoder/decoder
 ├── container.py    blocked file format      ── streaming engine (HF02/RL02)
 ├── sysio.py        SYSTEM CALL layer        ── open/read/write/pread/pwrite/
 │                                              lseek/fstat/ftruncate/sendfile/
 │                                              posix_fadvise/mmap
 └── parallel.py     MULTITHREADING helper    ── ThreadPoolExecutor window
```

---

## 2. STAR Cycle 1 — The Out-of-Memory Crash (the core problem)

### Situation

The first working version of the tool was algorithmically correct: it
compressed and decompressed small text files perfectly in tests. The
failure appeared only when a realistically large file (~60 MB of text,
compressing to ~30 MB) was decompressed. Symptoms:

- RAM usage exploded from a few hundred MB into **gigabytes within seconds**.
- The entire desktop became unresponsive; **VS Code crashed** outright.
- The process was eventually killed by the kernel's **OOM killer**
  (`ENOMEM` path of `brk(2)`/`mmap(2)` when anonymous memory is exhausted).

Root cause analysis pointed at one line inside the Huffman decoder:

```python
# OLD decoder — the bug
bits = "".join(f"{b:08b}" for b in blob[offset:])[:total_bits]
window += bit          # ...then decoded one character at a time
```

Three separate memory explosions were stacked on top of each other:

| # | Problem | Memory cost |
|---|---------|-------------|
| 1 | Entire compressed payload expanded into one Python `'0'/'1'` string | ≈ 8× the archive size *at minimum* (Python string objects cost far more than 1 byte per character internally) |
| 2 | `window += bit` string concatenation in the decode loop | Repeated reallocation/copying of growing strings |
| 3 | Whole-file design (`data = f.read()`) in GUI and CLI | Input blob + bit-string + output bytes all resident simultaneously |

For the 30 MB test archive this meant roughly **30 MB × 8+ = 240+ MB just
for the bit-string alone**, on top of the input blob and the growing
output buffer — multiplied by Python's object overhead, easily gigabytes.

From an OS perspective, the process made enormous demands on the **memory
subsystem**: constant growth of the heap via `malloc`→`brk(2)`/`mmap(2)`
triggered page-fault storms, forced the kernel page allocator to work
overtime, evicted the page cache, and finally invoked the OOM killer when
no reclaimable memory was left.

### Task

1. Make decompression **memory-safe**: peak RSS must not depend on file
   size, so no file — however large — can crash the machine again.
2. Keep the on-disk format lossless and backward compatible.
3. While fixing it, satisfy the course requirement: use **real system
   calls** instead of buffered stdio wherever data touches the disk.

### Action

**a) Replaced string-based decoding with an integer bit-buffer + flat
lookup table.** Instead of materializing any bit-string, the decoder
(`huffman.py::_decode_stream`) keeps pending bits in a single integer:

```python
buf = (buf << 8) | get_byte(pos)   # feed one payload byte
entry = fast_table[(buf >> (blen - max_len)) & mask]
byte_, length = entry              # resolve a whole code at once
buf &= (1 << blen) - 1             # drop consumed bits
```

A precomputed table maps the next `max_len` bits directly to
`(symbol, code_length)`, so most symbols are resolved with **one array
index and two integer operations** — no strings anywhere. Peak memory of
the decoder itself became O(1).

**b) Streaming output via write(2).** Decoded output accumulates in a
small 1 MiB buffer that is flushed to the destination file descriptor as
soon as it fills (`sysio.write_all`, which loops over `write(2)` to handle
the kernel's legitimate *partial writes*). The output file never needs to
exist fully in memory.

**c) Lazy input via mmap(2).** Legacy single-stream archives are decoded
straight through a memory mapping (`sysio.mmap_read` → `mmap(2)`): the
kernel pages pieces in on demand and can evict them under pressure, so
even reading is bounded by RAM, not file size.

### Result

- A **61 MB text file compresses in ~6.8 s and decompresses in ~14.5 s
  with byte-identical output** (verified with `cmp(1)`).
- Decompression peak RSS dropped to **~110 MB** (interpreter + I/O
  buffers) — independent of file size.
- No crashes, no freezes, at any file size tested.
- 37 automated unit tests pass, including dedicated multi-block
  round-trips that would have destroyed the old version.

---

## 3. STAR Cycle 2 — From Buffered stdio to Raw System Calls

### Situation

Even after the decoding fix, all file access still went through Python's
buffered `open()` objects (`f.read()` / `f.write()`). For an OS course
this was unsatisfying for three reasons:

1. The buffering layer hides exactly what we were supposed to be learning
   — when data crosses the **user/kernel boundary**.
2. `f.read()` on the input still pulled everything into memory at once.
3. Several operations (copying stored-mode payloads, patching headers,
   multi-threaded reads) are awkward or impossible to express efficiently
   through the stdio abstraction.

### Task

Concentrate every byte that moves between the program and the kernel into
one auditable layer (`sysio.py`) built exclusively on raw POSIX system
calls, each documented with the syscall number-name and its role.

### Action

Each wrapper in `sysio.py` carries a `# === SYSTEM CALL ===` comment
naming the underlying kernel entry point:

| Syscall | Used for |
|---|---|
| `open(2)` / `close(2)` | acquiring/releasing descriptors (`O_RDONLY`, `O_WRONLY\|O_CREAT\|O_TRUNC`) |
| `read(2)` / `write(2)` | unbuffered chunk I/O; `write_all()` loops because the kernel may accept **partial writes** |
| `lseek(2)` | reserving header space before payload sizes are known |
| `pread(2)` / `pwrite(2)` | **positioned** I/O that does not move the shared file offset — the key to safe multithreaded access (see Cycle 3); also used to patch the block table in place after payloads are written |
| `fstat(2)` | learning the exact input size up front instead of read-to-end guessing |
| `ftruncate(2)` | discarding reserved header space when falling back to stored mode |
| `sendfile(2)` | **zero-copy** stored-mode copy — the kernel moves bytes between descriptors without them ever entering user space (no user-space buffer, half the syscalls, full CPU cache locality) |
| `posix_fadvise(2)` | `POSIX_FADV_SEQUENTIAL` hint so the kernel's read-ahead prefetches aggressively |
| `mmap(2)` | demand paging of legacy archives (Cycle 1) |
| `sysconf(_SC_NPROCESSORS_ONLN)` | sizing the thread pool to the hardware |

Two syscall behaviors worth highlighting because they were genuinely
encountered during development:

- **Partial writes.** `write(2)` is permitted to transfer fewer bytes
  than requested (e.g. when the pipe/device queue is full). Treating its
  return value carelessly silently truncates output files; `write_all()`
  exists purely because of this kernel contract.
- **Shared file offset.** A plain `read(2)`/`lseek(2)` pair mutates state
  stored *in the kernel* on the file-description object. Once multiple
  threads share one descriptor, that shared cursor becomes a race. All
  worker reads therefore go through `pread(2)`, which takes an explicit
  offset argument and leaves the cursor untouched.

### Result

- Every data movement in the tool is now visible and explainable at
  syscall level — trivially demonstrable with `strace`.
- Stored-mode copies got faster and cheaper via `sendfile(2)` zero-copy.
- The explicit-offset discipline removed an entire class of concurrency
  bugs before they could appear (Cycle 4).

---

## 4. STAR Cycle 3 — Multithreading: Parallel Block Compression

### Situation

With memory fixed, the next bottleneck was time. Compression of the
61 MB benchmark was strictly sequential: one core busy, N−1 cores idle.
The instructor's requirement — add **multithreading** for better
optimization — aligned exactly with this observation.

### Task

Parallelize compression *and* decompression across cores while keeping:
(a) memory flat (the lesson of Cycle 1), (b) output bytes deterministic,
(c) the on-disk format simple enough to explain.

### Action

**Blocked container format (HF02 / RL02).** The input is split into
fixed **4 MiB blocks**, each compressed completely independently:

```
[4B magic][u32 block count]
[block table: count x (u32 comp_len, u32 raw_len)]
[block 0 bytes][block 1 bytes]...
```

Because block *N* never depends on block *N−1*, blocks are perfect units
of parallel work with **no shared mutable state** — hence no locks.

**Worker pool (`parallel.py::windowed_map`).** Blocks are dispatched to a
`ThreadPoolExecutor` (threads created underneath by the kernel's
`clone(2)`):

```python
with ThreadPoolExecutor(max_workers=jobs) as pool:
    pending.append(pool.submit(fn, item))
    if len(pending) >= window:            # bounded in-flight tasks!
        yield pending.popleft().result()
```

The sliding window is the crucial design decision: only `jobs × 2`
unfinished futures exist at any moment, so workers cannot produce
results faster than the consumer drains them. **Peak RAM stays at a few
blocks regardless of file size** — the parallel design inherits the
memory guarantee of Cycle 1 instead of undoing it.

**Honest discussion of the GIL.** CPython's Global Interpreter Lock
means pure-Python bytecode does not execute in parallel. The threading
still pays off because:

1. Blocking syscalls (`pread(2)`, `write(2)`, `sendfile(2)`) **release
   the GIL**, so kernel I/O of one thread overlaps CPU encoding of another;
2. the pipeline keeps the page cache and CPU caches continuously fed;
3. the codecs are written against an interface (independent blocks in,
   encoded bytes out) that permits swapping the thread pool for a process
   pool later without touching algorithm code.

**Determinism.** Since each block is encoded independently and results
are consumed strictly in submission order, the thread schedule cannot
influence output bytes. This is verified by a unit test that compresses
the same input with `jobs=1` and `jobs=8` and asserts identical files.

**Kernel-side header patching.** The number of blocks isn't known until
compression finishes, so the writer seeks past the reserved table
(`lseek(2)`), streams payloads out (`write(2)`), then patches the final
table into place with `pwrite(2)` — a classic two-phase commit pattern
for file formats.

### Result

- `-j/--jobs` flag (CLI) and a worker-thread spinbox (GUI) expose the
  pool size; default follows the machine's CPU count.
- Multi-block round-trip tests pass deterministically at `jobs=1`
  versus `jobs=N`.
- The architecture keeps memory flat *and* adds parallelism without a
  single lock in application code — synchronization is delegated entirely
  to the executor's futures.

---

## 5. STAR Cycle 4 — GUI Freezing and Cross-Thread Safety

### Situation

The original tkinter GUI performed compression synchronously on the UI
thread: during a long operation the window went *"Not Responding"*, and
there was no way to observe progress. After moving work onto background
threads, two subtler defects remained:

1. **Modal dialogs opened from the wrong thread.** Validation errors
   triggered `messagebox` calls from the *worker* thread. Tkinter is not
   thread-safe; widgets and dialogs must be touched only from the thread
   that runs the Tcl interpreter (the main loop).
2. **Stuck UI on failure.** If a job raised an exception mid-run, the
   action buttons stayed disabled forever — the re-enable logic lived
   only on the success path.

Additionally, progress reporting originally spammed the log widget with
per-block messages.

### Task

A responsive GUI with correct cross-thread communication, honest progress
feedback, and guaranteed state recovery on both success and failure.

### Action

- **All jobs moved off the UI thread** (`gui.py::on_compress/on_decompress`
  validate inputs and ask for the destination *before* spawning the
  worker — dialogs now always run on the main thread).
- **Thread-safe mailbox pattern.** Workers communicate exclusively
  through a `queue.Queue`; the UI thread drains it every 80 ms via
  `root.after()` (`gui.py::_poll_queue`). Events: `log`, `progress`,
  `status`, `error`, `done`. This is the standard producer–consumer
  pattern, with the queue providing the necessary mutual exclusion.
- **Symmetric completion handling.** Both `done` and `error` events call
  `_set_busy(False)`, so buttons are always restored; the error path
  additionally resets the progress bar and logs in red.
- **Progress bar instead of log spam**: the codec's progress callback
  (invoked on the worker thread) posts `(done, total)` pairs; the UI maps
  them onto an `ttk.Progressbar`.

### Result

- The window stays interactive during multi-second operations.
- Progress is visible per-block; failures surface as dialog + red log
  line without wedging the interface.
- The GUI demonstrates, end to end, the same OS lesson as the backend:
  threads must not share un-synchronized state — here, the Tk widget tree
  plays the role of the critical section, guarded by message passing.

---

## 6. STAR Cycle 5 — Robustness Against Bad and Incompressible Data

### Situation

Real-world usage surfaced two edge categories the naive version handled
badly: **corrupted/truncated archives** (decoder crashed with raw
tracebacks or produced garbage) and **incompressible inputs** (random
data, already-compressed PDFs/ZIPs/JPEGs), where both algorithms can make
files *larger*.

### Task

Fail cleanly on corruption, and guarantee output is **never larger than
input**.

### Action

- **Explicit corruption checks.** Every parse step validates bounds
  (`truncated code table`, `truncated literal`, `dangling bits`,
  `overrun`) and raises a uniform `ValueError` instead of dying with
  `IndexError` or looping. Tests corrupt real archives by flipping bytes
  in the header/table/payload and assert clean failure.
- **Stored mode (`HF0S` / `RL0S`).** After encoding, if the total
  compressed size ≥ input size, the writer discards its work
  (`ftruncate(2)`), writes the stored-mode magic, and copies the original
  bytes with `sendfile(2)` — mirroring what `zip -0` does. Decompression
  detects the mode from the 4-byte magic and reverses it with the same
  zero-copy path.
- **Format auto-detection.** Magic headers (`HF01/HF0S/HF02`,
  `RL01/RL0S/RL02`) identify algorithm, generation, and mode, so old
  archives remain readable by the new engine (backward compatibility),
  and neither CLI nor GUI ever trusts a filename extension.

### Result

- Malformed inputs produce a friendly error, never a crash.
- Output ≤ input holds for *every* possible input (test-enforced).
- Old `.hfz`/`.rlz` files decompress correctly through the new
  mmap-backed streaming path.

---

## 7. Measured Results Summary

Benchmark: 61,008,000-byte natural-text file → HF02, default thread pool.

| Metric | Before rewrite | After rewrite |
|---|---|---|
| Decompress peak RSS | GBs → OOM killer / VS Code crash | **~110 MB**, independent of file size |
| Compress peak RSS | unbounded | ~330 MB (= a few 4 MiB blocks × pipeline window) |
| Round-trip correctness | OK (small files only) | **Byte-identical** (`cmp(1)`), incl. >4 MiB files |
| Compressed size | — | 30,880,696 B (**49.4% saved**) |
| Parallelism | none (single thread) | `ThreadPoolExecutor`, `-j` selectable, deterministic output |
| Corruption handling | raw tracebacks / garbage | uniform `ValueError`, tested |
| Test suite | few basic cases | **37 tests, all passing** |

---

## 8. Learning Outcomes

Working through these STAR cycles exercised the following OS concepts in
practice rather than theory:

1. **Processes & memory management** — diagnosing an OOM condition,
   understanding heap growth (`brk`/`mmap`), page-fault storms, the page
   cache, and the kernel's OOM killer; designing algorithms whose memory
   profile is independent of input size.
2. **File system interface** — descriptors, the shared file offset,
   partial-read/write semantics, positioned I/O (`pread`/`pwrite`),
   truncation, and atomic-ish header patching for self-describing file
   formats.
3. **I/O efficiency** — buffering vs. unbuffered I/O, `sendfile(2)`
   zero-copy transfers, kernel read-ahead hints via `posix_fadvise(2)`,
   and demand paging via `mmap(2)`.
4. **Concurrency** — kernel threads (`clone(2)`), a worker-pool
   execution model with bounded queues, why shared cursors race, why
   shared-nothing block decomposition eliminates locks, the GIL's effect
   on CPython threading, and message passing as the safe way to talk to
   a UI toolkit from a worker thread.
5. **Reliability engineering** — validating untrusted input, graceful
   degradation (stored mode), deterministic parallel output, and a test
   suite that reproduces every failure class encountered above.

---

## Appendix A — How to reproduce the measurements

```bash
cd "Basic File Compression Tool"
python3 tests/test_compression.py                  # 37 tests

# generate a ~61 MB text file, then:
/usr/bin/time -v python3 compress.py compress big.txt -o big.hfz
/usr/bin/time -v python3 compress.py decompress big.hfz -o big.out
cmp big.txt big.out                                # byte-identical check
python3 compress.py info big.hfz                   # shows block layout
```

## Appendix B — Quick format reference

```
HF02/RL02 : [4B magic][u32 count][count x (u32 comp_len, u32 raw_len)][blocks...]
HF01      : [4B "HF01"][2B symbol count][code table][1B pad bits][payload bits]
RL01      : [4B "RL01"][control/value packet stream]
HF0S/RL0S : [4B magic][raw original bytes]           (stored mode)
```

Control byte in RL01: top bit set ⇒ literal run `(n&0x7F)+1` bytes follow;
else the next byte repeats `n+2` times.
