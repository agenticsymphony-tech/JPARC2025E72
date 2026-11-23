"""Representative-run input routing for the Hodo fit web."""
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
SPEC = importlib.util.spec_from_file_location(
    "hodo_fit_web", REPO / "calibration/hodo_fit_web/hodo_fit_web.py"
)
web = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(web)


class HodoFitWebGroupTests(unittest.TestCase):
    def test_representative_uses_merged_group_input(self):
        with tempfile.TemporaryDirectory() as directory:
            merged = Path(directory) / "run02601_Hodo.root"
            group = {"name": "beam_group", "representative_run": 2601,
                     "runs": [2601, 2602]}
            with patch.object(web.hodo_group, "resolve_representative_input",
                              return_value=(merged, group)) as resolve:
                self.assertEqual(web.hodo_root(2601, "K"), merged)
            self.assertEqual(resolve.call_args.args[0], 2601)


if __name__ == "__main__":
    unittest.main()
