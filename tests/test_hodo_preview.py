"""Compiled pedestal preview checks; synthetic ROOT input and no calibration writes."""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import numpy as np
import uproot

REPO = Path(__file__).resolve().parents[1]
BINARY = Path(os.environ.get("E72_TEST_HODO_PREVIEW", REPO/"bin/HODO_FIT_PREVIEW"))


@unittest.skipUnless(BINARY.is_file(), "build HODO_FIT_PREVIEW first")
class HodoPreviewTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.base = Path(self.directory.name)
        self.environment = os.environ.copy()
        self.environment.pop("E72_HDPRM_FIT_OVERRIDE", None)
        self.environment.pop("E72_MIP_FIT_OVERRIDE", None)

    def run_binary(self, *args):
        process = subprocess.run([str(BINARY), *map(str, args)], capture_output=True,
                                 text=True, env=self.environment, timeout=60)
        self.assertEqual(0, process.returncode, process.stderr[-1500:])

    def make_input(self, counts, name="KVC_ADC_seg0a"):
        path = self.base/"input.root"
        with uproot.recreate(path) as root:
            root[name] = np.asarray(counts, dtype=float), np.arange(59.5, 160., 1.)
            root.mktree("hodo", {"run_number": "uint32"})
            root["hodo"].extend({"run_number": np.array([12], dtype=np.uint32)})
        return path

    def landau_counts(self):
        settings = self.base/"seed.txt"
        settings.write_text("kvc-0-a-pedestal:K landau fixed 60 159 500000 100 6 50\n")
        output = self.base/"seed.json"
        self.run_binary("--curve", settings, "kvc-0-a-pedestal:K", output, "pedestal")
        curve = np.asarray(json.loads(output.read_text())["curve"])
        np.testing.assert_allclose(curve[:, 0], np.arange(60., 160.))
        return np.rint(curve[:, 1])

    def preview(self, counts, detector="KVC", side="A", settings=None, segment=0):
        suffix = side.lower() if detector == "KVC" and side != "S" else side
        source = self.make_input(counts, f"{detector}_ADC_seg{segment}{suffix}")
        output = self.base/"preview.json"
        args = [source, "K", detector, str(segment), side, "pedestal", output]
        if settings is not None:
            path = self.base/"manual.txt"
            path.write_text(f"{detector.lower()}-{segment}-{side.lower()}-pedestal:K {settings}\n")
            args.append(path)
        self.run_binary(*args)
        return json.loads(output.read_text())

    def assert_peak_height(self, result, counts):
        self.assertTrue(result["success"])
        peak = max(point[1] for point in result["curve"])
        self.assertAlmostEqual(1., peak/max(counts), delta=.03)

    def test_auto_landau_preserves_selected_model_and_curve(self):
        counts = self.landau_counts()
        result = self.preview(counts)
        self.assertEqual("landau", result["function"])
        self.assertAlmostEqual(100., result["parameters"][1], delta=.2)
        self.assert_peak_height(result, counts)

    def test_auto_gaussian_still_exports_gaussian(self):
        x = np.arange(60., 160.)
        counts = np.rint(5000.*np.exp(-.5*((x-100.)/4.)**2)+50.)
        result = self.preview(counts)
        self.assertEqual("gaussian", result["function"])
        self.assertAlmostEqual(100., result["parameters"][1], delta=.1)
        self.assert_peak_height(result, counts)

    def test_manual_landau_still_replays_the_requested_model(self):
        counts = self.landau_counts()
        result = self.preview(counts, settings="landau fixed 75 135 450000 101 7 40")
        self.assertEqual("landau", result["function"])
        self.assert_peak_height(result, counts)

    def test_bac_automatic_pedestal_uses_the_selected_landau(self):
        counts = self.landau_counts()
        result = self.preview(counts, detector="BAC", side="U", segment=1)
        self.assertEqual("landau", result["function"])
        self.assert_peak_height(result, counts)

    def test_mode_estimate_does_not_invent_a_fit_curve(self):
        result = self.preview(self.landau_counts(), side="S")
        self.assertEqual("mode", result["function"])
        self.assertEqual([], result["curve"])
        self.assertFalse(result["fit_performed"])


if __name__ == "__main__":
    unittest.main()
