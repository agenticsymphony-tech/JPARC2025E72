"""Cross-process serialization for stages that mutate one run's DCGEO."""
import multiprocessing
from pathlib import Path
import sys
import tempfile
import time
import unittest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
from common.lib.dcgeo_calibration_lock import lock_run  # noqa: E402


def _run_critical_section(run, output_dir, active, maximum, start):
    start.wait(timeout=5)
    with lock_run(run, output_dir=output_dir):
        with active.get_lock(), maximum.get_lock():
            active.value += 1
            maximum.value = max(maximum.value, active.value)
        time.sleep(0.15)
        with active.get_lock():
            active.value -= 1


class DCGeoCalibrationLockTests(unittest.TestCase):
    def run_pair(self, runs):
        context = multiprocessing.get_context("fork")
        with tempfile.TemporaryDirectory() as directory:
            active = context.Value("i", 0)
            maximum = context.Value("i", 0)
            start = context.Event()
            processes = [
                context.Process(
                    target=_run_critical_section,
                    args=(run, directory, active, maximum, start),
                )
                for run in runs
            ]
            for process in processes:
                process.start()
            start.set()
            for process in processes:
                process.join(timeout=10)
                self.assertFalse(process.is_alive(), "lock test child did not exit")
                self.assertEqual(process.exitcode, 0)
            return maximum.value

    def test_same_run_dcgeo_updates_are_serialized_across_processes(self):
        self.assertEqual(self.run_pair((2174, 2174)), 1)

    def test_different_runs_can_proceed_in_parallel(self):
        self.assertEqual(self.run_pair((2174, 2180)), 2)


if __name__ == "__main__":
    unittest.main()
