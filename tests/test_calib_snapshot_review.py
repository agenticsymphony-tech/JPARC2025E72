"""A matching human approval of EXIT_CHECK is valid; failures remain failures."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from common.lib import calib_snapshot,calib_approval,runner,run_ledger


class ApprovedReviewSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.scratch=tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.folder=Path(self.scratch.name)
        self.subject={"families":["d5"],"missing":[],"unverified":[],
                      "open_channel_flags":[],"params":[],"steps":[]}
        self.state={"status":"approved","finished":True,"rc":runner.EXIT_CHECK,
                    "step":"d5_pass","updated_at":"2026-11-28T17:44:09Z",
                    "plan":{"steps":[{"name":"d5_pass","opts":{}}]},
                    "approval":{"at":"2026-11-28T17:44:09Z","via":"slack",
                                "subject_sha":calib_approval.subject_sha(self.subject)}}

    def snapshot(self,state=None,subject=None):
        path=self.folder/"lanes/d5/calib_dispatch_state.json"
        path.parent.mkdir(parents=True,exist_ok=True)
        payload=state or self.state
        path.write_text(json.dumps(payload))
        before=path.read_bytes()
        result=calib_snapshot.snapshot_run(1,folder=self.folder,
                                          subject_builder=lambda run,st:copy.deepcopy(subject or self.subject))
        self.assertEqual(before,path.read_bytes(),"Snapshot must not rewrite approval state")
        return result

    def test_matching_manual_check_approval_is_completed_and_verified(self):
        result=self.snapshot()
        row=result["lanes"]["d5"]
        self.assertEqual("照合済み",row["approval"])
        self.assertIn("要確認結果を手動承認",row["label"])
        self.assertEqual(self.state["approval"]["at"],row["completed_at"])
        self.assertEqual("対象範囲の承認済み",result["label"])

    def test_completion_record_is_retained_for_a_verified_check_approval(self):
        snap=self.snapshot()
        with patch.object(run_ledger, "hodo_group_memberships", return_value={}):
            ledger=run_ledger.build_ledger([],runs=[1],snapshotter=lambda run:snap)
        row=ledger["runs"]["1"]
        self.assertEqual("承認記録",row["completion_records"]["d5"]["status"])
        self.assertEqual(self.state["approval"]["at"],row["completion_records"]["d5"]["at"])
        self.assertNotIn("d5: 検証不能",run_ledger.sheet_row(row)["要確認"])

    def test_stale_approval_is_not_promoted(self):
        subject=copy.deepcopy(self.subject);subject["params"]=[{"key":"DCGEO","sha":"changed"}]
        row=self.snapshot(subject=subject)["lanes"]["d5"]
        self.assertNotEqual("照合済み",row["approval"])
        self.assertIsNone(row["completed_at"])

    def test_missing_qa_is_not_promoted(self):
        for field,value in (("missing",["qa_input:d5:pos_review:"]),
                            ("unverified",[2]),("open_channel_flags",[{"channel":"bad"}]),
                            ("families",[])):
            with self.subTest(field=field):
                subject=copy.deepcopy(self.subject);subject[field]=value
                state=copy.deepcopy(self.state)
                state["approval"]["subject_sha"]=calib_approval.subject_sha(subject)
                row=self.snapshot(state,subject)["lanes"]["d5"]
                self.assertNotEqual("照合済み",row["approval"])
                self.assertIsNone(row["completed_at"])

    def test_failure_exit_is_not_promoted_even_with_matching_approval(self):
        state=copy.deepcopy(self.state);state["rc"]=runner.EXIT_FAIL
        row=self.snapshot(state)["lanes"]["d5"]
        self.assertEqual("状態不整合・要確認",row["label"])
        self.assertNotEqual("照合済み",row["approval"])

    def test_pending_check_is_not_shown_as_approved(self):
        state=copy.deepcopy(self.state);state["status"]="awaiting_final_approval";state.pop("approval")
        row=self.snapshot(state)["lanes"]["d5"]
        self.assertNotEqual("照合済み",row["approval"])

    def test_missing_or_automatic_approval_provenance_does_not_bypass_review(self):
        for field,value in (("via","auto"),("via",None),("at",None)):
            with self.subTest(field=field):
                state=copy.deepcopy(self.state);state["approval"][field]=value
                row=self.snapshot(state)["lanes"]["d5"]
                self.assertNotEqual("照合済み",row["approval"])
                self.assertIsNone(row["completed_at"])

    def test_normal_successful_approval_is_unchanged(self):
        state=copy.deepcopy(self.state);state["rc"]=runner.EXIT_OK
        row=self.snapshot(state)["lanes"]["d5"]
        self.assertEqual("対象範囲の承認済み",row["label"])
        self.assertEqual("照合済み",row["approval"])


if __name__=="__main__":
    unittest.main()
