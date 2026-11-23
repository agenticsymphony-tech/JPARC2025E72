"""Calibration fit failures still attempt the QA that the fit produced."""
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "calibration/scripts"))
from common.lib import config, runner
import run_dcprm
import run_d5


class QABeforeStopTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.output = Path(self.temp.name)
        patcher = mock.patch.object(config, "OUTPUT_DIR", self.output)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.args = SimpleNamespace(
            bcin=False, kaon=True, all=False, debug=False, force=False,
            separate=False,
        )
        self.root = self.output / "run02977_BcOut.root"
        self.root.touch()
        self.session = {"exec_id": "test", "expected": []}

    def test_dc_fit_error_still_attempts_qa_before_returning_failure(self):
        with mock.patch.object(runner, "require_bins", return_value=("/bin/BLC_residual",)), \
             mock.patch.object(runner, "input_root", return_value=self.root), \
             mock.patch.object(run_dcprm, "_dc_session", return_value=self.session), \
             mock.patch.object(runner, "step"), \
             mock.patch.object(runner, "sh", side_effect=SystemExit(runner.EXIT_FAIL)), \
             mock.patch.object(runner, "update_param") as update, \
             mock.patch.object(run_dcprm, "after_qa_slack", return_value=runner.EXIT_FAIL) as qa:
            result = run_dcprm.fit_and_update(
                2977, "K", self.args, "BLC_residual", "residual", "resi",
            )
        self.assertEqual(result, runner.EXIT_FAIL)
        update.assert_not_called()
        qa.assert_called_once_with(2977, "resi", self.args, runner.EXIT_FAIL, session=self.session)

    def test_reso_fit_error_still_attempts_qa_and_skips_param_update(self):
        with mock.patch.object(runner, "require_bins", return_value=("/bin/BLC_pull",)), \
             mock.patch.object(runner, "input_root", return_value=self.root), \
             mock.patch.object(run_dcprm, "_dc_session", return_value=self.session), \
             mock.patch.object(runner, "step"), \
             mock.patch.object(runner, "sh", side_effect=SystemExit(runner.EXIT_FAIL)), \
             mock.patch.object(runner, "update_param") as update, \
             mock.patch.object(run_dcprm, "after_qa_slack", return_value=runner.EXIT_FAIL) as qa:
            result = run_dcprm.do_reso(2977, "K", self.args)
        self.assertEqual(result, runner.EXIT_FAIL)
        update.assert_not_called()
        qa.assert_called_once_with(2977, "reso", self.args, runner.EXIT_FAIL, session=self.session)

    def test_d5_incomplete_layer_histograms_still_generate_and_post_pdf(self):
        session = {"exec_id": "d5qa", "expected": []}
        with mock.patch.object(run_d5.qa_session, "begin", return_value=session), \
             mock.patch.object(run_d5.qa_session, "attach_params"), \
             mock.patch.object(run_d5, "layer_qa_input_error", return_value="missing layer histogram"), \
             mock.patch.object(run_d5, "make_check_pdf", return_value=0) as make_pdf, \
             mock.patch.object(run_d5, "after_qa_slack", return_value=True) as post, \
             mock.patch.object(run_d5.calib_anomaly, "remember_check_reason") as reason, \
             mock.patch.object(run_d5.runner, "warn"):
            result = run_d5.layer_qa(2977, "K")
        self.assertFalse(result)
        make_pdf.assert_called_once_with(2977, "K")
        post.assert_called_once_with(2977, "plane_resi_qa", "K", session=session)
        reason.assert_called_once_with(2977, "d5_layer_qa_incomplete: missing layer histogram")

    def test_blocked_drift_runs_debug_fit_for_qa_without_backup(self):
        commands = []
        with mock.patch.object(runner, "require_bins", return_value=("/bin/BLC_DRFT",)), \
             mock.patch.object(runner, "input_root", return_value=self.root), \
             mock.patch.object(run_dcprm, "_dc_session", return_value=self.session), \
             mock.patch.object(run_dcprm.calib_approval, "write_blocked", return_value=(True, "Hodo flag")), \
             mock.patch.object(runner, "step"), \
             mock.patch.object(runner, "sh", side_effect=lambda command, **_kw: commands.append(command)), \
             mock.patch.object(runner, "backup_file") as backup, \
             mock.patch.object(run_dcprm, "after_qa_slack", return_value=runner.EXIT_CHECK) as qa:
            result = run_dcprm.do_drift(2977, "K", self.args)
        self.assertEqual(result, runner.EXIT_CHECK)
        self.assertEqual(commands, [f"/bin/BLC_DRFT {self.root} K --debug"])
        backup.assert_not_called()
        qa.assert_called_once_with(2977, "drift", self.args, runner.EXIT_CHECK, session=self.session)


if __name__ == "__main__":
    unittest.main()
