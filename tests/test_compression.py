"""Round-trip and edge-case tests for the compression modules."""

import os
import random
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from huffman import compress as huff_c, decompress as huff_d, \
    compress_file as huff_cf, decompress_file as huff_df, \
    MAGIC_BLOCKED as HF02, MAGIC_STORED as HF0S
from rle import compress as rle_c, decompress as rle_d, \
    compress_file as rle_cf, decompress_file as rle_df, \
    MAGIC_BLOCKED as RL02, MAGIC_STORED as RL0S
import container


class TestHuffman(unittest.TestCase):
    def test_round_trip_text(self):
        data = b"hello huffman, hello world, hello compression!"
        self.assertEqual(huff_d(huff_c(data)), data)

    def test_empty(self):
        self.assertEqual(huff_d(huff_c(b"")), b"")

    def test_single_byte(self):
        self.assertEqual(huff_d(huff_c(b"A")), b"A")

    def test_single_repeated_byte(self):
        self.assertEqual(huff_d(huff_c(b"AAAAAA")), b"AAAAAA")

    def test_all_256_bytes(self):
        data = bytes(range(256)) * 4
        self.assertEqual(huff_d(huff_c(data)), data)

    def test_random_binary(self):
        rng = random.Random(42)
        for size in (1, 10, 1000, 10000):
            data = bytes(rng.randrange(256) for _ in range(size))
            self.assertEqual(huff_d(huff_c(data)), data)

    def test_skewed_frequencies_compresses(self):
        # Heavily skewed input should actually shrink.
        data = bytes([0] * 5000 + [1] * 50 + [2] * 5)
        self.assertLess(len(huff_c(data)), len(data))

    def test_bad_magic_raises(self):
        with self.assertRaises(ValueError):
            huff_d(b"XXXXrest")

    def test_corrupted_stream_raises(self):
        blob = bytearray(huff_c(b"aaaaaaaaaabbbbbbbbbbccccccccccdddddddddd"))
        blob[7] ^= 0xFF   # corrupt a code-length field in the table
        with self.assertRaises(ValueError):
            huff_d(bytes(blob))

    def test_incompressible_data_uses_stored_mode(self):
        # Random bytes are incompressible; output must never exceed input.
        rng = random.Random(99)
        data = bytes(rng.randrange(256) for _ in range(5000))
        blob = huff_c(data)
        self.assertEqual(blob[:4], b"HF0S")
        self.assertLessEqual(len(blob), len(data) + 4)
        self.assertEqual(huff_d(blob), data)


class TestRLE(unittest.TestCase):
    def test_round_trip_runs(self):
        data = b"aaabbbbcccccdddddd"
        self.assertEqual(rle_d(rle_c(data)), data)

    def test_round_trip_no_runs(self):
        data = bytes(range(256))
        self.assertEqual(rle_d(rle_c(data)), data)

    def test_empty(self):
        self.assertEqual(rle_d(rle_c(b"")), b"")

    def test_single_byte(self):
        self.assertEqual(rle_d(rle_c(b"Z")), b"Z")

    def test_long_run_over_max_packet(self):
        data = b"\x00" * 1000
        self.assertEqual(rle_d(rle_c(data)), data)
        self.assertLess(len(rle_c(data)), 30)

    def test_mixed_runs_and_literals(self):
        data = b"xx" + bytes(range(200)) + b"yy" + b"zzzzzzz"
        self.assertEqual(rle_d(rle_c(data)), data)

    def test_random_binary(self):
        rng = random.Random(7)
        data = bytes(rng.choice(b"ab") for _ in range(5000))
        self.assertEqual(rle_d(rle_c(data)), data)

    def test_bad_magic_raises(self):
        with self.assertRaises(ValueError):
            rle_d(b"XXXXrest")

    def test_corrupted_stream_raises(self):
        blob = bytearray(rle_c(b"aaaaaaaaaabbb"))
        # Flip the run control byte -> literal packet longer than the file.
        blob[4] ^= 0xFF
        with self.assertRaises(ValueError):
            rle_d(bytes(blob))

    def test_truncated_stream_raises(self):
        blob = rle_c(b"aaaaaaaaaabbb")[:-1]
        with self.assertRaises(ValueError):
            rle_d(blob)

    def test_incompressible_data_uses_stored_mode(self):
        # Random bytes are incompressible; output must never exceed input.
        rng = random.Random(99)
        data = bytes(rng.randrange(256) for _ in range(5000))
        blob = rle_c(data)
        self.assertEqual(blob[:4], b"RL0S")
        self.assertLessEqual(len(blob), len(data) + 4)
        self.assertEqual(rle_d(blob), data)

    def test_compressible_data_not_stored(self):
        blob = rle_c(b"a" * 1000)
        self.assertEqual(blob[:4], b"RL01")


class FileRoundTripMixin:
    """Shared helpers for the file-level (blocked, multithreaded) API."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = self._tmp.name
        self.addCleanup(self._tmp.cleanup)

    def path(self, name):
        return os.path.join(self.dir, name)

    def write_input(self, data, name="input.bin"):
        p = self.path(name)
        with open(p, "wb") as f:
            f.write(data)
        return p

    def read_output(self, p):
        with open(p, "rb") as f:
            return f.read()


class TestHuffmanFiles(FileRoundTripMixin, unittest.TestCase):
    """File-level API: HF02 blocked container + syscalls + threads."""

    def _round_trip(self, data, jobs=None):
        src = self.write_input(data)
        enc = self.path("enc.hfz")
        dec = self.path("dec.out")
        huff_cf(src, enc, jobs=jobs)
        huff_df(enc, dec, jobs=jobs)
        return enc, self.read_output(dec)

    def test_round_trip_multi_block(self):
        # > BLOCK_SIZE forces several independent blocks.
        data = (b"the quick brown fox jumps over the lazy dog. " * 300000)
        self.assertGreater(len(data), container.BLOCK_SIZE)
        enc, out = self._round_trip(data)
        self.assertEqual(out, data)
        with open(enc, "rb") as f:
            self.assertEqual(f.read(4), HF02)

    def test_round_trip_random_incompressible_stored(self):
        data = os.urandom(container.BLOCK_SIZE + 12345)   # incompressible
        enc, out = self._round_trip(data)
        self.assertEqual(out, data)
        with open(enc, "rb") as f:
            head = f.read(4)
        self.assertEqual(head, HF0S)                      # stored fallback
        self.assertLessEqual(os.path.getsize(enc), len(data) + 4)

    def test_empty_file(self):
        _, out = self._round_trip(b"")
        self.assertEqual(out, b"")

    def test_single_byte_and_sub_block(self):
        for data in (b"A", b"hello world", b"z" * 1000,
                     bytes(range(256)) * 100):
            _, out = self._round_trip(data)
            self.assertEqual(out, data)

    def test_runs_crossing_block_boundary(self):
        data = b"\x00" * (container.BLOCK_SIZE - 2) + b"\x00" * 10 + b"tail"
        _, out = self._round_trip(data)
        self.assertEqual(out, data)

    def test_jobs_parallelism_matches_serial(self):
        rng = random.Random(5)
        data = bytes(rng.choice(b"abcd") for _ in range(300000))
        src = self.write_input(data)
        one = self.path("j1.hfz")
        four = self.path("j4.hfz")
        huff_cf(src, one, jobs=1)
        huff_cf(src, four, jobs=4)
        with open(one, "rb") as f:
            b1 = f.read()
        with open(four, "rb") as f:
            b4 = f.read()
        # Block scheduling must not affect deterministic output bytes.
        self.assertEqual(b1, b4)

    def test_legacy_blob_formats_decode_via_file_api(self):
        data = b"legacy compatibility payload " * 50
        for blob in (huff_c(data), HF0S + data):
            src = self.write_input(blob, "legacy.hfz")
            dec = self.path("legacy.out")
            huff_df(src, dec)
            self.assertEqual(self.read_output(dec), data)

    def test_corrupted_blocked_stream_raises(self):
        data = b"corruption target " * 200000          # > 1 block
        enc = self.path("bad.hfz")
        huff_cf(self.write_input(data), enc)
        with open(enc, "r+b") as f:
            f.seek(12)                                 # inside block table
            f.write(b"\xff\xff\xff\xff")
        with self.assertRaises(ValueError):
            huff_df(enc, self.path("bad.out"))

    def test_bad_magic_raises(self):
        src = self.write_input(b"NOPE-not-ours")
        with self.assertRaises(ValueError):
            huff_df(src, self.path("x.out"))

    def test_progress_callback_fires(self):
        data = b"progress " * 500000                    # multi-block
        seen = []
        huff_cf(self.write_input(data), self.path("p.hfz"),
                progress=lambda d, t, r, rt: seen.append(d))
        self.assertGreater(len(seen), 0)


class TestRLEFiles(FileRoundTripMixin, unittest.TestCase):
    """File-level API: RL02 blocked container + syscalls + threads."""

    def _round_trip(self, data, jobs=None):
        src = self.write_input(data)
        enc = self.path("enc.rlz")
        dec = self.path("dec.out")
        rle_cf(src, enc, jobs=jobs)
        rle_df(enc, dec, jobs=jobs)
        return enc, self.read_output(dec)

    def test_round_trip_multi_block(self):
        # > BLOCK_SIZE forces several independent blocks; long runs keep
        # the data RLE-compressible so we exercise RL02, not stored mode.
        unit = b"a" * 400 + b"xyz" + bytes(range(64)) + b"c" * 400
        data = unit * 8000
        self.assertGreater(len(data), container.BLOCK_SIZE)
        enc, out = self._round_trip(data)
        self.assertEqual(out, data)
        with open(enc, "rb") as f:
            self.assertEqual(f.read(4), RL02)

    def test_round_trip_incompressible_stored(self):
        data = os.urandom(container.BLOCK_SIZE + 999)
        enc, out = self._round_trip(data)
        self.assertEqual(out, data)
        with open(enc, "rb") as f:
            head = f.read(4)
        self.assertEqual(head, RL0S)

    def test_empty_file(self):
        _, out = self._round_trip(b"")
        self.assertEqual(out, b"")

    def test_long_runs_across_blocks(self):
        data = b"\x07" * (container.BLOCK_SIZE * 2 + 555)
        enc, out = self._round_trip(data)
        self.assertEqual(out, data)
        # ~129 repeats per 2-byte packet => a few KB per block plus table.
        self.assertLess(os.path.getsize(enc), 300000)

    def test_jobs_parallelism_matches_serial(self):
        data = b"x" * 100 + bytes(range(128)) * 400
        src = self.write_input(data)
        one = self.path("j1.rlz")
        four = self.path("j4.rlz")
        rle_cf(src, one, jobs=1)
        rle_cf(src, four, jobs=4)
        with open(one, "rb") as f1, open(four, "rb") as f4:
            self.assertEqual(f1.read(), f4.read())


if __name__ == "__main__":
    unittest.main(verbosity=2)
