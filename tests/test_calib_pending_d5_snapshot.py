"""Not-yet-started planned D5 is pending, while lost lane evidence stays unknown."""
import copy
import unittest
from unittest.mock import patch
import test_phc_adaptive as fixture
from common.lib import calib_snapshot, config, run_ledger
from common.lib.calib_state_io import write_json


class PlannedD5SnapshotTests(unittest.TestCase):
    setUp = fixture.AdaptivePhcTests.setUp

    def prepare(self):
        self.folder = config.OUTPUT_DIR/"calib/run00001"
        self.parent = {"mode": "lane_coordinator", "status": "running",
            "lanes": {"bcin": "running", "d5": "pending"},
            "plan": {"calib_particle": "kaon", "steps": [
                {"name": "dc_t0", "opts": {"bcin": True}},
                {"name": "d5_pass", "opts": {"pass": 1}}]}}
        write_json(self.folder/"lanes/bcin/calib_dispatch_state.json",
                   {"status": "running", "step": "dc_t0"})

    def snapshot(self):
        write_json(self.folder/"calib_dispatch_state.json", self.parent)
        return calib_snapshot.snapshot_run(1, subject_builder=lambda *args: {"params": [], "missing": []})

    def test_explicitly_planned_d5_is_pending_and_not_a_read_failure(self):
        self.prepare()
        snapshot = self.snapshot()
        d5 = snapshot["lanes"]["d5"]
        self.assertEqual("pending", d5["status"])
        self.assertEqual("kaon", d5["particle"])
        self.assertFalse(d5["process_complete"])
        self.assertNotIn("error", d5)
        with patch.object(run_ledger, "hodo_group_memberships", return_value={}):
            ledger = run_ledger.build_ledger([], runs=[1], snapshotter=lambda run: snapshot)
        self.assertEqual([], ledger["runs"]["1"]["stale_lanes"])
        self.assertEqual([], ledger["runs"]["1"]["issues"])

    def test_missing_approved_lane_is_still_unknown(self):
        self.prepare()
        self.parent["lanes"]["d5"] = "approved"
        self.assertEqual("unknown", self.snapshot()["lanes"]["d5"]["status"])

    def test_missing_running_lane_is_not_claimed_pending(self):
        self.prepare()
        self.parent["lanes"]["d5"] = "running"
        self.assertEqual("unknown", self.snapshot()["lanes"]["d5"]["status"])

    def test_pending_map_without_matching_plan_is_unknown(self):
        self.prepare()
        self.parent["plan"]["steps"].pop()
        self.assertEqual("unknown", self.snapshot()["lanes"]["d5"]["status"])

    def test_finished_coordinator_cannot_use_pending_exception(self):
        self.prepare()
        self.parent["status"] = "done"
        self.assertEqual("unknown", self.snapshot()["lanes"]["d5"]["status"])

    def test_noncoordinator_cannot_supply_placeholder_lane(self):
        self.prepare()
        del self.parent["mode"]
        self.assertEqual("unknown", self.snapshot()["lanes"]["d5"]["status"])

    def test_real_d5_state_takes_precedence_over_pending_map(self):
        self.prepare()
        write_json(self.folder/"lanes/d5/calib_dispatch_state.json",
                   {"status": "held", "step": "d5_pass"})
        self.assertEqual("held", self.snapshot()["lanes"]["d5"]["status"])


if __name__ == "__main__":
    unittest.main()
