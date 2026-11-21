"""Covariance propagation for the windowed Lambda Gaussian yield."""
from pathlib import Path
import importlib.util
import unittest
from types import SimpleNamespace

import numpy as np

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "analysis/scripts/tpc/tpc_helix_lambda_mass_fit.py"
)
SPEC = importlib.util.spec_from_file_location("tpc_helix_lambda_mass_fit", SCRIPT)
MASS_FIT = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MASS_FIT)


class LambdaMassFitUncertaintyTests(unittest.TestCase):
    def _fit_result(self):
        names = ("area", "center", "sigma", "slope", "intercept")
        scales = np.array([2.0, 0.001, 0.002, 0.5, 3.0])
        correlations = np.eye(len(names))
        correlations[0, 1] = correlations[1, 0] = 0.35
        correlations[0, 2] = correlations[2, 0] = -0.25
        correlations[1, 2] = correlations[2, 1] = 0.4
        correlations[0, 3] = correlations[3, 0] = 0.1
        covariance = np.outer(scales, scales) * correlations
        return SimpleNamespace(
            success=True,
            errorbars=True,
            var_names=list(names),
            covar=covariance,
            best_values={
                "area": 100.0,
                "center": 1.115,
                "sigma": 0.003,
                "slope": 2.0,
                "intercept": 20.0,
            },
        )

    def test_window_yield_uses_full_named_covariance(self):
        result = self._fit_result()
        lower, upper = 1.09, 1.12
        actual = MASS_FIT.gaussian_yield_stderr_from_cov(result, lower, upper)

        values = np.array([100.0, 1.115, 0.003, 2.0, 20.0])
        steps = np.array([1e-4, 1e-8, 1e-8, 1e-3, 1e-3])
        gradient = np.zeros(len(values))
        for index, step in enumerate(steps):
            plus = values.copy()
            minus = values.copy()
            plus[index] += step
            minus[index] -= step
            gradient[index] = (
                MASS_FIT.gaussian_yield_in_window(
                    plus[0], plus[1], plus[2], lower, upper
                )
                - MASS_FIT.gaussian_yield_in_window(
                    minus[0], minus[1], minus[2], lower, upper
                )
            ) / (2.0 * step)
        expected = np.sqrt(gradient @ result.covar @ gradient)
        diagonal_only = np.sqrt(gradient @ np.diag(np.diag(result.covar)) @ gradient)

        self.assertAlmostEqual(actual, expected, places=6)
        self.assertNotAlmostEqual(actual, diagonal_only, places=4)
        self.assertAlmostEqual(
            MASS_FIT.gaussian_yield_in_window(
                100.0, 1.115, 0.003, lower, upper
            ),
            100.0 * MASS_FIT.gaussian_window_fraction(1.115, 0.003, lower, upper),
            places=12,
        )

    def test_unavailable_fit_or_covariance_has_no_stderr(self):
        result = self._fit_result()
        cases = (
            SimpleNamespace(**{**vars(result), "success": False}),
            SimpleNamespace(**{**vars(result), "errorbars": False}),
            SimpleNamespace(**{**vars(result), "covar": None}),
            SimpleNamespace(
                **{
                    **vars(result),
                    "var_names": ["area", "sigma", "slope", "intercept"],
                    "covar": result.covar[np.ix_([0, 2, 3, 4], [0, 2, 3, 4])],
                }
            ),
        )
        for failed in cases:
            with self.subTest(success=failed.success, errorbars=failed.errorbars):
                self.assertIsNone(
                    MASS_FIT.gaussian_yield_stderr_from_cov(failed, 1.09, 1.12)
                )
                self.assertEqual(MASS_FIT.format_stderr(None), "unavailable")

    def test_nonfinite_covariance_is_unavailable(self):
        result = self._fit_result()
        result.covar[0, 0] = np.nan
        self.assertIsNone(
            MASS_FIT.gaussian_yield_stderr_from_cov(result, 1.09, 1.12)
        )


if __name__ == "__main__":
    unittest.main()
