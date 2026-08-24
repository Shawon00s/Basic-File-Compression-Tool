"""
Low-level I/O layer built directly on operating-system calls.

Every function here is a thin wrapper around a raw POSIX system call,
exposed through Python's `os` module.  Working at this level (instead
of the buffered open()/file-object layer) lets the compression tool:

  * read/write exact-sized chunks without hidden buffering,
  * position reads/writes explicitly (pread/pwrite) so several threads
    can share one file descriptor safely,
  * ask the kernel to move data with zero user-space copies (sendfile),
  * tell the kernel about our access pattern (posix_fadvise).

Each wrapper carries a "# === SYSTEM CALL ===" comment naming the
underlying syscall and what the kernel does with it.
"""

import os

# Default size for one read(2)/write(2) round trip (1 MiB). Decoded
# output is flushed to disk in chunks of this size so memory stays flat.
CHUNK = 1024 * 1024


# === SYSTEM CALL: open(2) ===
# Asks the kernel for a file descriptor. O_RDONLY = read-only access.
def open_read(path):
    return os.open(path, os.O_RDONLY)


# === SYSTEM CALL: open(2) ===
# O_WRONLY | O_CREAT | O_TRUNC: create-or-truncate the output file.
# 0o644 is the permission mask applied when the file is newly created.
def open_write(path):
    return os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)


# === SYSTEM CALL: close(2) ===
# Releases the kernel file descriptor.
def close(fd):
    os.close(fd)


# === SYSTEM CALL: read(2) ===
# Reads up to `size` bytes from the current file offset. Returns b"" at EOF.
def read_chunk(fd, size=CHUNK):
    return os.read(fd, size)


# === SYSTEM CALL: write(2) ===
# write(2) may accept fewer bytes than requested (partial write); loop
# until every byte is handed over to the kernel.
def write_all(fd, data):
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        view = view[written:]


# === SYSTEM CALL: lseek(2) ===
# Repositions the file offset (SEEK_SET / SEEK_CUR / SEEK_END).
def seek(fd, offset, whence=os.SEEK_SET):
    return os.lseek(fd, offset, whence)


# === SYSTEM CALL: fstat(2) ===
# Queries file metadata (size here) from the kernel without reading data.
def file_size(fd):
    return os.fstat(fd).st_size


# === SYSTEM CALL: ftruncate(2) ===
# Shrinks/grows the file to exactly `length` bytes in place. Used to
# throw away reserved header space when we fall back to stored mode.
def truncate(fd, length=0):
    os.ftruncate(fd, length)


# === SYSTEM CALL: pread(2) ===
# Like read(2) but at an explicit offset -- crucially it does NOT touch
# the descriptor's shared file offset, which makes it safe to call from
# multiple worker threads on the same descriptor.
def read_at(fd, size, offset):
    return os.pread(fd, size, offset)


# === SYSTEM CALL: pwrite(2) ===
# Positional write that also leaves the shared offset untouched; used to
# patch the block table into the header after payloads are on disk.
def write_at(fd, data, offset):
    return os.pwrite(fd, data, offset)


# === SYSTEM CALL: sendfile(2) ===
# Zero-copy transfer: the kernel moves bytes from one descriptor to
# another without the data ever entering user space. Used for stored
# mode, where the input must be copied verbatim into the output.
def copy_range(src_fd, dst_fd, count, chunk=CHUNK):
    sent = 0
    while sent < count:
        # None as offset -> advance src_fd's own file offset.
        n = os.sendfile(dst_fd, src_fd, None, min(chunk, count - sent))
        if n == 0:          # premature EOF
            break
        sent += n
    return sent


# === SYSTEM CALL: posix_fadvise(2) ===
# POSIX_FADV_SEQUENTIAL hints the page cache that we will read the whole
# file front-to-back, so it can prefetch aggressively. Optional on
# platforms that lack the call.
def advise_sequential(fd):
    try:
        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_SEQUENTIAL)
    except (AttributeError, OSError):
        pass


# === SYSTEM CALL: mmap(2) ===
# Maps the file into the process address space; subsequent accesses are
# plain memory reads serviced lazily by the kernel page cache -- no
# read(2) calls needed. Used to walk legacy single-block payloads
# efficiently without loading them up front. Returns None for empty files.
def mmap_read(fd):
    import mmap
    if file_size(fd) == 0:
        return None
    return mmap.mmap(fd, 0, access=mmap.ACCESS_READ)


# === SYSTEM CALL: sysconf(_SC_NPROCESSORS_ONLN) ===
# Asks the kernel how many CPUs are online; used to size the worker
# thread pool.
def worker_count():
    return max(1, os.cpu_count() or 1)
