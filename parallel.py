"""
Multithreading helpers for the compression tool.

# === MULTITHREADING ===
Compression work is split into independent fixed-size blocks that are
distributed across a pool of worker threads (ThreadPoolExecutor).
Each block is completely self-contained -- it carries its own code
table / packet stream -- so workers share no mutable state and need no
locks: the only synchronization points are the executor's internal
futures.

A note on the GIL: Python's Global Interpreter Lock means pure-Python
byte crunching does not scale linearly with thread count.  We still win
because (a) the pipeline overlaps CPU decoding with kernel I/O
(syscalls such as os.pread / os.write release the GIL while blocking),
and (b) `windowed_map` bounds how many decoded blocks sit in RAM at
once, which is what keeps memory flat on multi-gigabyte files.
"""

import os
from collections import deque
from concurrent.futures import ThreadPoolExecutor

import sysio


def windowed_map(fn, items, jobs=None, lookahead=None):
    """Run fn(item) for every item in a thread pool, yielding results in
    order, while keeping only a bounded number of tasks in flight.

    This is like ThreadPoolExecutor.map() but *lazy*: only `lookahead`
    unfinished futures exist at any moment, so peak memory stays at
    lookahead x block_size regardless of input length.

    # === MULTITHREADING ===
    The sliding window is the scheduling policy: workers stay busy on
    future blocks while the consumer drains finished ones in submission
    order.
    """
    if jobs is None:
        jobs = sysio.worker_count()
    jobs = max(1, int(jobs))
    if lookahead is None:
        lookahead = max(2, jobs * 2)

    if jobs == 1:
        # No threads needed: plain sequential map.
        for item in items:
            yield fn(item)
        return

    with ThreadPoolExecutor(max_workers=jobs) as pool:
        pending = deque()
        stream = iter(items)
        for item in stream:
            pending.append(pool.submit(fn, item))
            if len(pending) >= lookahead:
                yield pending.popleft().result()
        # Drain whatever is still queued once input is exhausted.
        while pending:
            yield pending.popleft().result()
