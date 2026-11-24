"""Policy constants for the DC residual convergence loop."""
import os
from pathlib import Path
import sys
import unittest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "calibration/scripts"))
sys.path.insert(0, str(REPO))

import calib_convergence as convergence
import iterate_dc_resi


class ResidualPolicyTests(unittest.TestCase):
    def test_thresholds_are_chamber_specific(self):
        self.assertEqual(convergence.residual_threshold_mm("BLC1"), 0.005)
        self.assertEqual(convergence.residual_threshold_mm("BLC2"), 0.005)
        with self.assertRaises(ValueError):
            convergence.residual_threshold_mm("BLC3")

    def test_only_first_three_dc_ch_resi_passes_are_forced_to_write(self):
        for pass_number in (1, 2, 3):
            with self.subTest(pass_number=pass_number):
                self.assertTrue(
                    convergence.residual_minimum_write_required(
                        "dc_ch_resi", pass_number,
                    )
                )
        self.assertFalse(convergence.residual_minimum_write_required("dc_ch_resi", 4))
        self.assertFalse(convergence.residual_minimum_write_required("dc_chamber", 1))
        self.assertFalse(convergence.residual_minimum_write_required("dc_resi", 1))
        for pass_number in (1, 2, 3):
            with self.subTest(forced_pass=pass_number):
                self.assertEqual(
                    convergence.enforce_residual_minimum_writes(
                        convergence.CONVERGED, "dc_ch_resi", pass_number,
                    ),
                    convergence.WRITTEN,
                )
        self.assertEqual(
            convergence.enforce_residual_minimum_writes(
                convergence.CONVERGED, "dc_ch_resi", 4,
            ),
            convergence.CONVERGED,
        )
        self.assertEqual(
            convergence.enforce_residual_minimum_writes(
                convergence.SETTLED, "dc_ch_resi", 1,
            ),
            convergence.SETTLED,
        )

    def test_resume_requires_three_writes_and_current_chamber_threshold(self):
        def rows(lane, written_passes, final_rc=0):
            events = []
            for pass_number in range(1, written_passes + 1):
                events.append({
                    "event": "substage", "lane": lane, "step": "dc_ch_resi",
                    "stage": f"resi[pass={pass_number}]", "rc": 2,
                    "status": "running",
                })
            terminal_pass = written_passes + 1
            events.append({
                "event": "substage", "lane": lane, "step": "dc_ch_resi",
                "stage": f"resi[pass={terminal_pass}]", "rc": final_rc,
                "status": "done" if final_rc == 0 else "stopped",
            })
            return events

        good_history = ["2026-01-01T00:00:00\tBLC2\t0.004\tconverged\t"]
        valid, _ = convergence.residual_resume_validation(
            rows("bcout", 3), "bcout", "BLC2", good_history,
        )
        self.assertTrue(valid)
        bcin_valid, _ = convergence.residual_resume_validation(
            rows("bcin", 3), "bcin", "BLC1",
            ["2026-01-01T00:00:00\tBLC1\t0.0049\tconverged\t"],
        )
        self.assertTrue(bcin_valid)
        bcin_above_threshold, reason = convergence.residual_resume_validation(
            rows("bcin", 3), "bcin", "BLC1",
            ["2026-01-01T00:00:00\tBLC1\t0.0063\tconverged\t"],
        )
        self.assertFalse(bcin_above_threshold)
        self.assertIn("within 5 um", reason)

        insufficient, reason = convergence.residual_resume_validation(
            rows("bcout", 0), "bcout", "BLC2", good_history,
        )
        self.assertFalse(insufficient)
        self.assertIn("minimum is 3", reason)

        above_threshold, reason = convergence.residual_resume_validation(
            rows("bcout", 3), "bcout", "BLC2",
            ["2026-01-01T00:00:00\tBLC2\t0.0063\tconverged\t"],
        )
        self.assertFalse(above_threshold)
        self.assertIn("within 5 um", reason)

        wrong_lane, _ = convergence.residual_resume_validation(
            rows("bcin", 3), "bcout", "BLC2", good_history,
        )
        self.assertFalse(wrong_lane)

    def test_fit_environment_preserves_environment_and_marks_pass(self):
        env = iterate_dc_resi.fit_environment("dc_ch_resi", 2)
        self.assertEqual(env["E72_CALIB_STEP"], "dc_ch_resi")
        self.assertEqual(env["E72_CALIB_RESIDUAL_PASS"], "2")
        for key, value in os.environ.items():
            self.assertEqual(env[key], value)


if __name__ == "__main__":
    unittest.main()
