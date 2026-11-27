"""Compiled preview regressions with synthetic ROOT inputs; no calibration/Slack writes."""
import json
import math
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import numpy as np
import uproot

REPO = Path(__file__).resolve().parents[1]
BIN = Path(os.environ.get("E72_CALIB_BIN_DIR", REPO/"bin"))


@unittest.skipUnless(all((BIN/name).is_file() for name in (
    "HODO_FIT_PREVIEW", "BH2_MIP_PREVIEW", "T0_OFFSET_PREVIEW")), "build the three preview targets")
class ManualPeakQualityTests(unittest.TestCase):
    def setUp(self):
        scratch = REPO/".build"/"test_tmp"
        scratch.mkdir(parents=True, exist_ok=True)
        directory = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        self.input = self.folder/"fixture.root"
        adc_edges = np.arange(4097, dtype=float)
        adc_x = .5*(adc_edges[:-1]+adc_edges[1:])
        tdc_edges = np.linspace(0., 2097152., 4097)
        tdc_x = .5*(tdc_edges[:-1]+tdc_edges[1:])
        time_edges = np.linspace(-5., 5., 1001)
        time_x = .5*(time_edges[:-1]+time_edges[1:])
        with uproot.recreate(self.input) as root:
            tree = root.mktree("hodo", {"run_number":"uint32"})
            tree.extend({"run_number":np.array([12000], dtype=np.uint32)})
            for segment in range(8):
                center = 800000. if segment == 1 else 700000.
                counts = 2000.*np.exp(-.5*((tdc_x-center)/5000.)**2)
                root[f"KVC_TDC_seg{segment}S"] = counts, tdc_edges
            root["KVC_ADC_seg0a"] = 2000.*np.exp(-.5*((adc_x-200.)/12.)**2), adc_edges
            root["KVC_ADC_seg2a"] = np.zeros_like(adc_x), adc_edges
            counts = (1000.*np.exp(-.5*((adc_x-800.)/60.)**2)
                      + 3000.*np.exp(-.5*((adc_x-100.)/3.)**2)+.2)
            root["BH2_ADC_seg0U_K"] = counts, adc_edges
            root["BH2_ADC_seg6U_K"] = counts, adc_edges
            for segment in range(15):
                root[f"T0_seg{segment}_TimeOffset_K"] = (
                    1000.*np.exp(-.5*((time_x-.2)/.1)**2), time_edges)
        self.environment = os.environ.copy()
        for name in ("E72_HDPRM_FIT_OVERRIDE", "E72_MIP_FIT_OVERRIDE", "E72_FIT_OVERRIDE",
                     "E72_T0_FIT_OVERRIDE", "E72_CALIB_HIST_SELECTION",
                     "E72_CALIB_T0_TIME_WINDOW", "E72_CALIB_PHC_TIME_WINDOW"):
            self.environment.pop(name, None)

    def preview(self, detector, segment, side, quantity, bounds, parameters, *, function="gaussian"):
        key = f"{detector.lower()}-{segment}-{side.lower()}-{quantity}"
        legacy = detector == "BH2" and quantity == "mip"
        t0 = quantity == "t0"
        if legacy: key = f"bh2-{segment}-{side.lower()}"
        if t0: key = f"bh2-{segment}-t0"
        settings = self.folder/"settings.txt"
        padded = parameters+([0.] if len(parameters)==3 else [])
        settings.write_text(" ".join([key+":K", function, "fixed",
                                      *map(str, [*bounds,*padded])])+"\n")
        output = self.folder/"result.json"
        if legacy or t0:
            tool = BIN/("BH2_MIP_PREVIEW" if legacy else "T0_OFFSET_PREVIEW")
            command = [str(tool),str(self.input),"K",str(segment),side,str(output),str(settings)]
        else:
            command = [str(BIN/"HODO_FIT_PREVIEW"),str(self.input),"K",detector,
                       str(segment),side,quantity,str(output),str(settings)]
        completed = subprocess.run(command, env=self.environment, capture_output=True,
                                   text=True, timeout=90)
        self.assertEqual(0, completed.returncode, completed.stderr[-2000:])
        result = json.loads(output.read_text(), parse_constant=lambda value: self.fail(value))
        self.assertTrue(all(math.isfinite(x) for x in result["parameters"]+result["range"]))
        return result

    def test_interior_tdc_peak_remains_usable(self):
        result = self.preview("KVC",0,"S","tdc",[675000.,725000.],[25000000.,700000.,5000.])
        self.assertTrue(result["success"])
        self.assertGreater(len(result["curve"]), 0)
        self.assertAlmostEqual(700000., result["parameters"][1], delta=500.)
        self.assertFalse(result["rejection_reason"])

    def test_peak_outside_selected_range_cannot_be_adopted(self):
        result = self.preview("KVC",1,"S","tdc",[750000.,790000.],[25000000.,780000.,5000.])
        self.assertFalse(result["success"])
        self.assertEqual([], result["curve"])

    def test_pedestal_keeps_four_parameter_fit(self):
        result = self.preview("KVC",0,"A","pedestal",[150.,250.],[60000.,200.,12.,0.])
        self.assertTrue(result["success"])
        self.assertEqual(4, len(result["parameters"]))
        self.assertAlmostEqual(200.,result["parameters"][1],delta=.5)

    def test_empty_histogram_never_returns_adoptable_curve(self):
        result = self.preview("KVC",2,"A","pedestal",[150.,250.],[60000.,200.,12.,0.])
        self.assertFalse(result["success"])
        self.assertEqual([],result["curve"])

    def test_legacy_bh2_mip_still_fits(self):
        result = self.preview("BH2",0,"U","mip",[600.,1000.],[300000.,800.,60.,.2])
        self.assertTrue(result["success"])
        self.assertAlmostEqual(800.,result["parameters"][1],delta=2.)

    def test_t0_with_interior_peak_remains_usable(self):
        result = self.preview("BH2",0,"T0","t0",[-.3,.7],[250.,.2,.1])
        self.assertTrue(result["success"])
        self.assertAlmostEqual(.2,result["parameters"][1],delta=.01)

    def test_t0_outside_selected_range_has_no_curve(self):
        result = self.preview("BH2",0,"T0","t0",[-.3,.1],[250.,0.,.1])
        self.assertFalse(result["success"])
        self.assertEqual([],result["curve"])


if __name__ == "__main__":
    unittest.main()
