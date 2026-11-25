"""Entry sampling for TPCPOS residual evaluation must not double-count rows."""
from pathlib import Path
import sys
import unittest

import numpy as np

REPO = Path(__file__).resolve().parents[1]
SCRIPT_DIR = REPO / "analysis" / "scripts" / "tpcpos"
sys.path.insert(0, str(SCRIPT_DIR))
import tpcpos_iter_eval


class ResidualChunkStartTests(unittest.TestCase):
    def _read_entries(self, n_entries, starts, chunk):
        ranges = [range(int(start), min(int(start) + chunk, n_entries)) for start in starts]
        entries = [entry for part in ranges for entry in part]
        self.assertEqual(len(entries), len(set(entries)))
        return entries

    def _assert_spaced(self, starts, chunk):
        for left, right in zip(starts[:-1], starts[1:]):
            self.assertGreaterEqual(int(right) - int(left), chunk)

    def test_short_input_is_read_once_in_non_overlapping_chunks(self):
        starts = tpcpos_iter_eval.residual_chunk_starts(25_000, 20, 5_000)
        self.assertEqual([0, 5_000, 10_000, 15_000, 20_000], starts.tolist())
        self.assertEqual(list(range(25_000)), self._read_entries(25_000, starts, 5_000))

    def test_empty_input_has_no_starts(self):
        starts = tpcpos_iter_eval.residual_chunk_starts(0, 20, 5_000)
        self.assertEqual([], starts.tolist())

    def test_input_shorter_than_one_chunk_is_read_once(self):
        starts = tpcpos_iter_eval.residual_chunk_starts(4_999, 20, 5_000)
        self.assertEqual([0], starts.tolist())
        self.assertEqual(list(range(4_999)), self._read_entries(4_999, starts, 5_000))

    def test_issue_n4000_is_covered_once(self):
        starts = tpcpos_iter_eval.residual_chunk_starts(4_000, 20, 5_000)
        self.assertEqual([0], starts.tolist())
        self.assertEqual(list(range(4_000)), self._read_entries(4_000, starts, 5_000))

    def test_issue_n60000_uses_non_overlapping_arange(self):
        starts = tpcpos_iter_eval.residual_chunk_starts(60_000, 20, 5_000)
        self.assertEqual(list(range(0, 60_000, 5_000)), starts.tolist())
        self.assertEqual(list(range(60_000)), self._read_entries(60_000, starts, 5_000))

    def test_exact_sampling_budget_has_no_overlap(self):
        starts = tpcpos_iter_eval.residual_chunk_starts(100_000, 20, 5_000)
        self.assertEqual(list(range(0, 100_000, 5_000)), starts.tolist())
        self.assertEqual(list(range(100_000)), self._read_entries(100_000, starts, 5_000))

    def test_above_sampling_budget_keeps_spaced_chunks_disjoint(self):
        starts = tpcpos_iter_eval.residual_chunk_starts(100_001, 20, 5_000)
        entries = self._read_entries(100_001, starts, 5_000)
        self.assertEqual(20, len(starts))
        self._assert_spaced(starts, 5_000)
        self.assertEqual(100_000, len(entries))
        self.assertEqual(0, entries[0])
        self.assertEqual(100_000, entries[-1])

    def test_nonpositive_chunk_arguments_are_rejected(self):
        for n_chunks, chunk in ((0, 5), (5, 0)):
            with self.subTest(n_chunks=n_chunks, chunk=chunk):
                with self.assertRaises(ValueError):
                    tpcpos_iter_eval.residual_chunk_starts(100, n_chunks, chunk)


if __name__ == "__main__":
    unittest.main()
