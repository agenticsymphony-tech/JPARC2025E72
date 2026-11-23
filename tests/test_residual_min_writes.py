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
        self.assertEqual(convergence.residual_threshold_mm("BLC1"), 0.010)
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

    def test_fit_environment_preserves_environment_and_marks_pass(self):
        env = iterate_dc_resi.fit_environment("dc_ch_resi", 2)
        self.assertEqual(env["E72_CALIB_STEP"], "dc_ch_resi")
        self.assertEqual(env["E72_CALIB_RESIDUAL_PASS"], "2")
        for key, value in os.environ.items():
            self.assertEqual(env[key], value)


if __name__ == "__main__":
    unittest.main()
