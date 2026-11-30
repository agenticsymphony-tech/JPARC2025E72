"""Completed results may be reopened only with an explicit, current QA pin."""
import copy
import json
import unittest
from unittest.mock import patch

import test_phc_adaptive as fixture
from common.lib import calib_approval, calib_slack_status
import ops

cd = fixture.cd


class CompletedReopenTests(unittest.TestCase):
    setUp = fixture.AdaptivePhcTests.setUp

    def prepare(self, status="approved"):
        self.cfg = {"run": 1, "kaon": False, "local": True, "force": False,
                    "max_iter": 10, "auto": False,
                    "steps": ["hodo_hdprm", {"hodo_hdphc_adopt": {"adopt": "auto"}}]}
        self.subject = {"revision": "original"}
        self.pin = calib_approval.subject_sha(self.subject)
        self.original = {
            "run": 1, "status": status, "finished": status == "approved",
            "index": 1, "step": "hodo_hdphc_adopt", "rc": 0,
            "opts": {"adopt": "auto"}, "plan": cd.plan_of(self.cfg),
            "steps": [{"index": 0, "step": "hodo_hdprm", "rc": 0},
                      {"index": 1, "step": "hodo_hdphc_adopt", "rc": 0}],
            "approval": {"subject_sha": self.pin, "subject": self.subject},
        }
        cd.write_state(1, self.original, lane="hodo")
        cd.write_state(1, {"status": "approved", "finished": True}, lane="d5")
        self.sibling = cd.state_path(1, lane="d5").read_bytes()

    def rewind(self, **kwargs):
        with patch.object(cd, "cfg_for_lane_resume", return_value=self.cfg), \
             patch.object(calib_approval, "build_subject", return_value=self.subject), \
             patch.object(cd, "sync_hodo_group_status"), \
             patch.object(cd, "sync_run_ledger"), \
             patch.object(calib_slack_status, "refresh_stale_action_messages",
                          return_value=(True, "mocked")):
            with self.assertRaises(SystemExit) as stopped:
                cd.do_rewind(self.cfg, "hodo", "hodo_hdphc_adopt",
                             target_index=1, **kwargs)
            return stopped.exception.code

    def assert_unchanged(self):
        self.assertEqual(self.original, cd.read_state(1, lane="hodo"))
        folder = cd.state_path(1, lane="hodo").parent / "rewind_history"
        self.assertEqual([], list(folder.glob("*.json")))

    def test_approved_lane_cannot_be_rewound_accidentally(self):
        self.prepare()
        self.assertNotEqual(0, self.rewind())
        self.assert_unchanged()

    def test_explicit_reopen_requires_a_subject_pin(self):
        self.prepare()
        self.assertNotEqual(0, self.rewind(reopen_completed=True))
        self.assert_unchanged()

    def test_stale_pin_does_not_revoke_approval(self):
        self.prepare()
        self.assertNotEqual(0, self.rewind(reopen_completed=True, expected_subject_sha="stale"))
        self.assert_unchanged()

    def test_matching_final_qa_is_archived_and_only_that_lane_reopens(self):
        self.prepare()
        self.assertEqual(0, self.rewind(reopen_completed=True, expected_subject_sha=self.pin))
        state = cd.read_state(1, lane="hodo")
        self.assertEqual("stopped", state["status"])
        self.assertFalse(state["finished"])
        self.assertNotIn("approval", state)
        self.assertEqual([0], [row["index"] for row in state["steps"]])
        self.assertEqual(1, cd.resume_start_index(state))
        self.assertTrue(state["last_rewind"]["reopened_completed"])
        archive = json.loads(fixture.Path(state["last_rewind"]["archive"]).read_text())
        self.assertEqual(self.original, archive)
        self.assertEqual(self.sibling, cd.state_path(1, lane="d5").read_bytes())

    def test_subject_is_rechecked_under_the_state_lock(self):
        self.prepare()
        with patch.object(cd, "cfg_for_lane_resume", return_value=self.cfg), \
             patch.object(calib_approval, "build_subject",
                          side_effect=[self.subject, {"revision": "changed"}]):
            with self.assertRaises(SystemExit):
                cd.do_rewind(self.cfg, "hodo", "hodo_hdphc_adopt", target_index=1,
                             reopen_completed=True, expected_subject_sha=self.pin)
        self.assert_unchanged()

    def test_running_sibling_is_not_bypassed(self):
        self.prepare()
        cd.write_state(1, {"status": "running"}, lane="d5")
        self.assertNotEqual(0, self.rewind(reopen_completed=True, expected_subject_sha=self.pin))
        self.assert_unchanged()

    def test_active_coordinator_is_not_bypassed(self):
        self.prepare()
        cd.write_state(1, {"status": "running"}, lane="")
        self.assertNotEqual(0, self.rewind(reopen_completed=True, expected_subject_sha=self.pin))
        self.assert_unchanged()

    def test_reopen_flag_cannot_claim_a_running_target(self):
        self.prepare(status="running")
        self.assertNotEqual(0, self.rewind(reopen_completed=True, expected_subject_sha=self.pin))
        self.assert_unchanged()

    def test_stopped_lane_still_uses_the_original_rewind_path(self):
        self.prepare(status="stopped")
        self.assertEqual(0, self.rewind())
        self.assertNotIn("reopened_completed", cd.read_state(1, lane="hodo")["last_rewind"])

    def test_cli_passes_an_explicit_pin_and_completed_reopen_flag(self):
        with patch("sys.argv", ["ops.py", "rewind", "1", "--lane", "hodo",
                               "--step", "hodo_hdphc_adopt", "--index", "1",
                               "--reopen-completed", "--subject-sha", "current"]):
            args = ops.parse_args()
        self.assertTrue(args.reopen_completed)
        self.assertEqual("current", args.subject_sha)


if __name__ == "__main__":
    unittest.main()
