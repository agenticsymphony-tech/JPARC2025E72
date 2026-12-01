"""Initial drift maps retain both chambers; invalid drift cannot be adopted."""
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch
import uproot
import test_dcgeo_runlist as fixture
from common.lib import input_check, calib_approval
import run_dcprm


class DriftSeedTests(unittest.TestCase):
    setup_run = fixture.DcgeoRunlistTests.setup_run
    def setUp(self):
        fixture.DcgeoRunlistTests.setUp(self)
        directory = fixture.create.config.PARAM_DIR
        self.drift_template = directory/"DCDRFT/example/DCDriftParam_e72_example.root"
        self.drift_template.parent.mkdir(parents=True)
        with uproot.recreate(self.drift_template) as root:
            root["BLC1_seed"] = "initial BcIn correction"
            root["BLC2_seed"] = "initial BcOut correction"
        conf = directory/"conf/example/analyzer_e72_example1.conf"
        conf.write_text(conf.read_text()+"DCDRFT: param/DCDRFT/example/DCDriftParam_e72_example.root\n")
        self.drift_target = directory/"DCDRFT/e72/DCDriftParam_run00012_K.root"

    def drift_source(self, mode="bcin", ref=None):
        self.setup_run(mode=mode, stage="drift", ref=ref)
        path = fixture.create.config.PARAM_DIR/f"conf/e72/analyzer_run00012_{mode}_K.conf"
        return input_check.read_conf_params(path)["DCDRFT"]

    def test_seeded_drift_contains_both_chambers_before_first_decode(self):
        target = self.drift_source()
        self.assertEqual(self.drift_target, target)
        self.assertEqual(self.drift_template.read_bytes(), target.read_bytes())
        with uproot.open(target) as root:
            self.assertEqual({"BLC1_seed", "BLC2_seed"}, set(root.keys(cycle=False)))

    def test_first_chamber_update_keeps_the_other_chamber_available(self):
        target = self.drift_source()
        with uproot.update(target) as root:
            root["BLC1_seed"] = "updated BcIn"
        self.assertEqual(target, self.drift_source("bcout"))
        with uproot.open(target) as root:
            self.assertEqual("initial BcOut correction", str(root["BLC2_seed"]))
            self.assertEqual("updated BcIn", str(root["BLC1_seed"]))

    def test_existing_drift_is_not_silently_overwritten(self):
        target = self.drift_source()
        before = target.read_bytes()
        self.drift_source("bcout")
        self.assertEqual(before, target.read_bytes())

    def test_explicit_reference_does_not_seed_a_destination_map(self):
        reference = self.drift_target.with_name("DCDriftParam_run00011_K.root")
        reference.parent.mkdir(parents=True)
        reference.write_bytes(self.drift_template.read_bytes())
        self.assertEqual(reference, self.drift_source(ref=11))
        self.assertFalse(self.drift_target.exists())


class DriftInvalidInputTests(unittest.TestCase):
    def test_invalid_native_input_is_qa_only_and_keeps_its_refit_reason(self):
        args = SimpleNamespace(debug=False, force=False, bcin=False, kaon=True)
        session = {"meta": {}, "exec_id": "invalid"}
        with patch.object(run_dcprm.runner, "require_bins", return_value=("BLC_DRFT",)), \
             patch.object(run_dcprm.runner, "input_root", return_value="input.root"), \
             patch.object(run_dcprm, "_dc_session", return_value=session), \
             patch.object(run_dcprm.calib_approval, "write_blocked", return_value=(False, "")), \
             patch.object(run_dcprm, "exclusive_param_lock") as lock, \
             patch.object(run_dcprm.dc_qa_slack, "param_path", return_value=fixture.Path("/not-used")), \
             patch.object(run_dcprm.runner, "backup_file"), \
             patch.object(run_dcprm.runner, "sh", side_effect=SystemExit(3)), \
             patch("common.lib.calib_anomaly.remember_check_reason") as reason, \
             patch("common.lib.calib_anomaly.drift_graph_anomaly") as anomaly, \
             patch.object(run_dcprm, "after_qa_slack", return_value=3) as post:
            self.assertEqual(3, run_dcprm.do_drift(1, "K", args))
        self.assertTrue(session["meta"]["qa_only"])
        self.assertTrue(session["meta"]["input_invalid"])
        self.assertIn("drift_input_invalid:", reason.call_args.args[1])
        anomaly.assert_not_called()
        post.assert_called_once()

    def test_invalid_input_has_no_continue_action(self):
        reason = "drift_input_invalid: empty plane; DCDRFT not updated"
        self.assertIn("定数は更新していません", calib_approval.continue_block_reason(1, {"reason": reason}))

    def test_resending_qa_cannot_make_invalid_input_acceptable(self):
        reason = "drift_input_invalid: no maps; qa_delivery_failed: retry"
        self.assertTrue(calib_approval.continue_block_reason(1, {"reason": reason}))


if __name__ == "__main__":
    unittest.main()
