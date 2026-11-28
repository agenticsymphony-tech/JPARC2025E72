"""Representative-run input routing for the Hodo fit web."""
import importlib.util
import io
import json
from types import SimpleNamespace
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
from common.lib import input_check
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

    def test_both_refit_routes_use_hodoscope_dependencies(self):
        for http in (False, True):
            with self.subTest(http=http), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)/"run00012_Hodo.root"
                flat = Path(directory)/"settings.txt"
                with patch.dict(web.os.environ), \
                        patch.object(web.fit_overrides, "write_flat_mip_left", return_value=flat), \
                        patch.object(web.runner, "require_bins", return_value=(Path(directory)/"BH2_HDPRM",)), \
                        patch.object(web, "hodo_group_for_run", return_value=None), \
                        patch.object(web, "hodo_root", return_value=root), \
                        patch.object(web.runner, "checked_root", return_value=root) as checked, \
                        patch.object(web.subprocess, "run", return_value=SimpleNamespace(
                            returncode=0, stdout="", stderr="")):
                    if http:
                        body = json.dumps(dict(run=12, suffix="K", det="BH2", mode="hdprm")).encode()
                        handler = object.__new__(web.Handler)
                        handler.path = "/refit"
                        handler.headers = {"Content-Length": str(len(body))}
                        handler.rfile = io.BytesIO(body)
                        handler.suffix = "K"
                        responses = []
                        handler._json = lambda status, data: responses.append((status, data))
                        handler.do_POST()
                        self.assertEqual(200, responses[0][0])
                        self.assertTrue(responses[0][1]["ok"])
                    else:
                        self.assertTrue(web.refit_bh2(12, "K")[0])
                checked.assert_called_once_with(
                    root, "K", force=False, keys=input_check.HODOSCOPE_PARAM_KEYS)


if __name__ == "__main__":
    unittest.main()
