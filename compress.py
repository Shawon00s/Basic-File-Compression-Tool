#!/usr/bin/env python3
"""
Basic File Compression Tool

Command-line utility that compresses and decompresses files using either
Huffman coding or Run-Length Encoding (RLE).

Large files are processed as independent 4 MiB blocks by a pool of
worker threads (see container.py), and all disk I/O goes through raw
system calls (see sysio.py).

Usage:
    python compress.py compress <input_file> [-a huffman|rle] [-o output] [-j jobs]
    python compress.py decompress <input_file> [-o output] [-j jobs]
    python compress.py info <compressed_file>
"""

import argparse
import os
import sys

import sysio
import container
from huffman import compress_file as huffman_compress_file, \
    decompress_file as huffman_decompress_file, \
    MAGIC as HUFFMAN_MAGIC, MAGIC_STORED as HUFFMAN_STORED, \
    MAGIC_BLOCKED as HUFFMAN_BLOCKED
from rle import compress_file as rle_compress_file, \
    decompress_file as rle_decompress_file, \
    MAGIC as RLE_MAGIC, MAGIC_STORED as RLE_STORED, \
    MAGIC_BLOCKED as RLE_BLOCKED


def _read_head(path, size=4):
    """Read just the first bytes of a file (via pread) to sniff the magic."""
    try:
        fd = sysio.open_read(path)
    except FileNotFoundError:
        sys.exit(f"Error: file not found: {path}")
    except PermissionError:
        sys.exit(f"Error: permission denied: {path}")
    except IsADirectoryError:
        sys.exit(f"Error: '{path}' is a directory")
    try:
        return sysio.read_at(fd, size, 0)
    finally:
        sysio.close(fd)


def detect_algorithm(head):
    """Identify which algorithm a compressed blob uses from its magic header."""
    if head[:4] in (HUFFMAN_MAGIC, HUFFMAN_STORED, HUFFMAN_BLOCKED):
        return "huffman"
    if head[:4] in (RLE_MAGIC, RLE_STORED, RLE_BLOCKED):
        return "rle"
    return None


def _progress_printer(label):
    """Build a progress callback that overwrites one terminal line."""
    state = {"last": -1}

    def report(done, total, raw_done, raw_total):
        if total <= 1:
            return
        pct = done * 100 // total
        if pct == state["last"]:
            return
        state["last"] = pct
        sys.stdout.write("\r  %s: %3d%% (%d/%d blocks)" %
                         (label, pct, done, total))
        sys.stdout.flush()

    def finish():
        if state["last"] >= 0:
            sys.stdout.write("\n")

    return report, finish


def cmd_compress(args):
    try:
        fd = sysio.open_read(args.input)
        original = sysio.file_size(fd)
        sysio.close(fd)
    except FileNotFoundError:
        sys.exit(f"Error: file not found: {args.input}")
    except PermissionError:
        sys.exit(f"Error: permission denied: {args.input}")

    output = args.output
    if not output:
        output = args.input + (".hfz" if args.algorithm == "huffman" else ".rlz")

    compress_file = huffman_compress_file if args.algorithm == "huffman" \
        else rle_compress_file
    report, finish = _progress_printer("compressing")
    # === MULTITHREADING === jobs worker threads encode blocks in parallel.
    _, result = compress_file(args.input, output, jobs=args.jobs,
                              progress=report)
    finish()

    ratio = (1 - result / original) * 100 if original else 0.0
    print(f"Compressed '{args.input}' -> '{output}' using {args.algorithm}")
    print(f"  Original:   {original:,} bytes")
    print(f"  Compressed: {result:,} bytes")
    print(f"  Saved:      {ratio:.1f}%")


def cmd_decompress(args):
    head = _read_head(args.input)

    algorithm = detect_algorithm(head)
    if algorithm is None:
        sys.exit("Error: unrecognized file format (missing magic header)")

    output = args.output
    if not output:
        base = args.input
        for ext in (".hfz", ".rlz"):
            if base.endswith(ext):
                base = base[: -len(ext)]
                break
        output = base + ".out"

    decompress_file = huffman_decompress_file if algorithm == "huffman" \
        else rle_decompress_file
    report, finish = _progress_printer("decompressing")
    # === MULTITHREADING === blocks are decoded by worker threads in order.
    written = decompress_file(args.input, output, jobs=args.jobs,
                              progress=report)
    finish()
    print(f"Decompressed '{args.input}' -> '{output}' ({written:,} bytes)")


def cmd_info(args):
    head = _read_head(args.input)
    algorithm = detect_algorithm(head)
    if algorithm is None:
        sys.exit("Error: unrecognized file format")
    print(f"File:     {args.input}")
    fmt = {
        HUFFMAN_MAGIC: "Huffman coding (legacy single-block)",
        HUFFMAN_STORED: "Huffman (stored, incompressible)",
        HUFFMAN_BLOCKED: "Huffman coding (multithreaded blocks)",
        RLE_MAGIC: "Run-Length Encoding (legacy single-block)",
        RLE_STORED: "RLE (stored, incompressible)",
        RLE_BLOCKED: "Run-Length Encoding (multithreaded blocks)",
    }
    print(f"Format:   {fmt.get(head[:4], 'unknown')}")

    if head[:4] in (HUFFMAN_BLOCKED, RLE_BLOCKED):
        import struct
        fd = sysio.open_read(args.input)
        nblocks = struct.unpack(">I", sysio.read_at(fd, 4, 4))[0]
        sysio.close(fd)
        print(f"Blocks:   {nblocks:,} x up to "
              f"{container.BLOCK_SIZE // (1024 * 1024)} MiB")

    try:
        fd = sysio.open_read(args.input)
        size = sysio.file_size(fd)
        sysio.close(fd)
    except OSError:
        size = 0
    print(f"Size:     {size:,} bytes")


def main():
    parser = argparse.ArgumentParser(
        prog="compress.py",
        description="Basic file compression tool (Huffman coding / RLE)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    default_jobs = sysio.worker_count()

    p_comp = sub.add_parser("compress", help="Compress a file")
    p_comp.add_argument("input", help="Path to the input file")
    p_comp.add_argument("-a", "--algorithm", choices=["huffman", "rle"],
                        default="huffman", help="Compression algorithm (default: huffman)")
    p_comp.add_argument("-o", "--output", help="Output path (default: input + .hfz/.rlz)")
    p_comp.add_argument("-j", "--jobs", type=int, default=default_jobs,
                        help="Worker threads (default: %(default)s)")
    p_comp.set_defaults(func=cmd_compress)

    p_dec = sub.add_parser("decompress", help="Decompress a file")
    p_dec.add_argument("input", help="Path to the compressed file")
    p_dec.add_argument("-o", "--output", help="Output path")
    p_dec.add_argument("-j", "--jobs", type=int, default=default_jobs,
                       help="Worker threads (default: %(default)s)")
    p_dec.set_defaults(func=cmd_decompress)

    p_info = sub.add_parser("info", help="Show info about a compressed file")
    p_info.add_argument("input", help="Path to the compressed file")
    p_info.set_defaults(func=cmd_info)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
