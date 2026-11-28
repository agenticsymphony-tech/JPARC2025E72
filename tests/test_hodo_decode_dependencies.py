"""Hodoscope decode ignores DC alignment while guarding its own calibration inputs."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from common.lib import calib_anomaly, decode_run, input_check, runner


class HodoDecodeDependenciesTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.keys = ("USER", "HDPRM", "HDPHC", "DCGEO", "DCTDC", "DCDRFT", "D5MTX", "TPCPRM")
        self.parameters = {key: self.directory/key for key in self.keys}
        for path in self.parameters.values():
            path.write_text("v1")
        self.conf = self.directory/"analyzer.conf"
        self.conf.write_text("".join(f"{key}: {path}\n" for key, path in self.parameters.items()))
        self.root = self.directory/"run00012_Hodo.root"
        self.root.write_text("old decode")
        self.runlist = self.directory/"hodo.yml"
        self.runlist.write_text(
            f"WORKDIR: {self.directory}\nDEFAULT:\n  bin: ./bin/Hodoscope\n"
            f"RUN:\n  hodo:\n    conf: {self.conf}\n    root: {self.root}\n")
        self.stat_dir = self.directory/"stat"
        self.stat_dir.mkdir()
        (self.stat_dir/"hodo.json").write_text(json.dumps({"hodo": {"stat": "DONE"}}))
        self.calls = 0
        for owner, name, value in ((decode_run, "STAT_DIR", self.stat_dir),
                                    (input_check, "RUNLIST_DIR", self.directory),
                                    (runner.config, "DATA_DIR", self.directory)):
            context = patch.object(owner, name, value)
            context.start()
            self.addCleanup(context.stop)

    def decode(self, key=None, every_time=False):
        self.calls += 1
        if key and (self.calls == 1 or every_time):
            self.parameters[key].write_text(f"v{self.calls+1}")
        self.root.write_text(f"decoded{self.calls}")
        return 0, ""

    def test_d5_alignment_changes_do_not_repeat_hodoscope_decode(self):
        for key in ("DCGEO", "DCTDC", "DCDRFT", "D5MTX", "TPCPRM"):
            with self.subTest(key=key):
                self.calls = 0
                with patch.object(decode_run.runner, "sh",
                                  side_effect=lambda *a, **k: self.decode(key, every_time=True)):
                    self.assertEqual(0, decode_run.run_decode(self.runlist, local=True))
                self.assertEqual(1, self.calls)

    def test_each_hodo_input_change_requires_redecode(self):
        for key in ("USER", "HDPRM", "HDPHC"):
            with self.subTest(key=key):
                self.calls = 0
                self.parameters[key].write_text("v1")
                with patch.object(decode_run.runner, "sh",
                                  side_effect=lambda *a, **k: self.decode(key)):
                    self.assertEqual(0, decode_run.run_decode(self.runlist))
                self.assertEqual(2, self.calls)

    def test_continuous_hodo_input_change_still_stops(self):
        with patch.object(decode_run.runner, "sh",
                          side_effect=lambda *a, **k: self.decode("USER", every_time=True)):
            with self.assertRaises(SystemExit):
                decode_run.run_decode(self.runlist)
        self.assertEqual(3, self.calls)

    def test_mixed_d5_runlist_retains_dc_dependency(self):
        with self.runlist.open("a") as stream:
            stream.write(f"  d5:\n    bin: ./bin/D5Tracking\n    conf: {self.conf}\n    root: d5.root\n")
        before = decode_run.calibration_inputs(self.runlist)
        self.parameters["DCGEO"].write_text("v2")
        self.assertNotEqual(before, decode_run.calibration_inputs(self.runlist))

    def test_entry_binary_overrides_the_default_and_unknown_stays_conservative(self):
        for binary in ("D5Tracking", "CustomDecoder"):
            with self.subTest(binary=binary):
                self.runlist.write_text(
                    f"WORKDIR: {self.directory}\nDEFAULT:\n  bin: ./bin/Hodoscope\n"
                    f"RUN:\n  run:\n    bin: ./bin/{binary}\n    conf: {self.conf}\n    root: {self.root}\n")
                before = decode_run.calibration_inputs(self.runlist)
                self.parameters["DCGEO"].write_text(binary)
                self.assertNotEqual(before, decode_run.calibration_inputs(self.runlist))

    def test_fit_input_guard_ignores_dc_and_blocks_actual_hodo_changes(self):
        for path in self.parameters.values():
            os.utime(path, (1, 1))
        os.utime(self.root, (100, 100))
        os.utime(self.parameters["DCGEO"], (200, 200))
        with patch.dict(os.environ, {"E72_CALIB_DISPATCH": "1"}), \
                patch.object(calib_anomaly, "remember_check_reason"):
            self.assertEqual(self.root, runner.input_root(12, "Hodo", "K", False))
            for key in ("USER", "HDPRM", "HDPHC"):
                with self.subTest(key=key):
                    os.utime(self.parameters[key], (200, 200))
                    with self.assertRaises(SystemExit) as result:
                        runner.input_root(12, "Hodo", "K", False)
                    self.assertEqual(runner.EXIT_CHECK, result.exception.code)
                    os.utime(self.parameters[key], (1, 1))


if __name__ == "__main__":
    unittest.main()
