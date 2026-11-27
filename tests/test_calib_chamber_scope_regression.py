
"""A DC approval follows its chamber and its pinned final QA evidence."""
import copy
import hashlib
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
from common.lib import calib_approval as approval


class BcinScopeRegressionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.geometry = Path(temporary.name) / "DCGeomParam_run987654_K"
        self.set_geometry("0.1", "0.2")
        self.state = {
            "plan": {"calib_particle": "kaon", "steps": [
                {"name": "dc_reso", "opts": {"bcin": True}},
            ]},
            "steps": [{"index": 0, "step": "dc_reso", "rc": 0}],
        }
        self.patches = [
            mock.patch.object(approval, "_param_entry", side_effect=self.parameter),
            mock.patch.object(approval, "_decode_entry", return_value={
                "key": "BcIn", "token": "fixed-input", "missing": False,
            }),
            mock.patch.object(approval, "_latest_qa_manifests", return_value=([], [])),
            mock.patch.object(approval, "_qa_correspondence_missing", return_value=[]),
            mock.patch("common.lib.channel_flags.open_needs_review", return_value=[]),
        ]
        for patch in self.patches:
            patch.start()
            self.addCleanup(patch.stop)

    def set_geometry(self, bcin_offset, bcout_offset):
        self.geometry.write_text(
            f"1 BLC1a-X1 0 0 0 0 0 0 0 0.2 1 1 {bcin_offset}\n"
            f"1001 BLC2a-X1 0 0 0 0 0 0 0 0.2 1 1 {bcout_offset}\n"
        )

    def parameter(self, run, category, prefix, suffix, **kwargs):
        return {"key": kwargs.get("key"), "name": self.geometry.name,
                "path": str(self.geometry), "missing": False,
                "sha": hashlib.sha256(self.geometry.read_bytes()).hexdigest()}

    def test_bcin_approval_survives_only_bcout_geometry_update(self):
        before = approval.build_subject(987654, self.state)
        self.assertEqual("BcIn", before["params"][0]["scope"]["chamber"])
        self.set_geometry("0.1", "0.3")
        after = approval.build_subject(987654, self.state)
        self.assertEqual(approval.subject_sha(before), approval.subject_sha(after))

    def test_actual_bcin_change_invalidates_approval(self):
        before = approval.build_subject(987654, self.state)
        self.set_geometry("0.15", "0.2")
        after = approval.build_subject(987654, self.state)
        self.assertNotEqual(approval.subject_sha(before), approval.subject_sha(after))

    def test_combined_chamber_plan_uses_the_full_geometry(self):
        state = copy.deepcopy(self.state)
        state["plan"]["steps"].append({"name": "dc_reso", "opts": {}})
        before = approval.build_subject(987654, state)
        self.assertNotIn("scope", before["params"][0])
        self.set_geometry("0.1", "0.3")
        after = approval.build_subject(987654, state)
        self.assertNotEqual(approval.subject_sha(before), approval.subject_sha(after))


class LegacyBcinEvidenceTests(unittest.TestCase):
    def setUp(self):
        digest = "a" * 64
        self.saved = {
            "families": ["dc"],
            "plan": {"steps": [{"name": "dc_reso", "opts": {"bcin": True}}]},
            "params": [{"key": "DCGEO", "name": "DCGeomParam_run987654_K",
                        "sha": "b" * 64,
                        "scope": {"chamber": "BcOut", "row_count": 16, "sha256": "b" * 64}}],
            "qa_final": [{"family": "dc", "mode": "reso", "chamber": "bcin"}],
            "qa_manifests": [{
                "family": "dc", "mode": "reso", "chamber": "bcin",
                "required": True, "final": True, "checks_ok": True,
                "dcgeo_scope": {"schema": 1, "chamber": {"row_count": 16, "sha256": digest}},
                "param_shas": [{"name": "DCGeomParam_run987654_K",
                               "sha": digest, "role": "fit_input"}],
            }],
        }
        self.current = copy.deepcopy(self.saved)
        self.current["params"][0].update({
            "sha": digest, "scope": {"chamber": "BcIn", "row_count": 16, "sha256": digest},
        })

    def pinned(self, subject):
        return {"subject": copy.deepcopy(subject),
                "subject_sha": approval.subject_sha(subject)}

    def test_legacy_bcin_scope_is_compared_without_modifying_the_record(self):
        record = self.pinned(self.saved)
        original = copy.deepcopy(record)
        self.assertTrue(approval.approval_subject_matches(record, self.current))
        self.assertEqual(original, record)

    def test_changed_target_chamber_is_rejected(self):
        current = copy.deepcopy(self.current)
        current["params"][0]["sha"] = "c" * 64
        current["params"][0]["scope"]["sha256"] = "c" * 64
        self.assertFalse(approval.approval_subject_matches(self.pinned(self.saved), current))

    def test_tampered_stored_body_cannot_use_legacy_normalization(self):
        record = self.pinned(self.saved)
        record["subject"]["params"][0]["sha"] = "c" * 64
        record["subject"]["params"][0]["scope"]["sha256"] = "c" * 64
        self.assertFalse(approval.approval_subject_matches(record, self.current))

    def test_missing_or_unbound_qa_scope_cannot_recover_legacy_approval(self):
        for mutate in (
            lambda row: row.pop("dcgeo_scope"),
            lambda row: row["param_shas"][0].update(sha="c" * 64),
            lambda row: row.update(required=False),
            lambda row: row.update(checks_ok=False),
        ):
            saved = copy.deepcopy(self.saved)
            mutate(saved["qa_manifests"][0])
            self.assertFalse(approval.approval_subject_matches(self.pinned(saved), self.current))



class PendingNotificationRecoveryTests(unittest.TestCase):
    def setUp(self):
        from common.lib import slack_notify
        self.slack = slack_notify
        self.subject = {"missing": []}
        self.sha = approval.subject_sha(self.subject)
        self.state = {"status": approval.STATUS_AWAITING, "finished": True}
        self.key = "awaiting_final_approval:" + self.sha[:8]
        self.previous = {"failures": {self.key: {
            "ts": "test-ts", "text": "【状態更新・再実行により無効】",
        }}}
        patches = [
            mock.patch.object(approval, "build_subject", return_value=self.subject),
            mock.patch.object(approval, "ensure_slack_qa_deliveries", return_value=[]),
            mock.patch("common.lib.final_qa_index.index_from_subject", return_value={"n_pdf": 1}),
            mock.patch.object(approval, "awaiting_stage_summary", return_value="test stage"),
            mock.patch.object(approval, "awaiting_title", return_value="test lane"),
            mock.patch.object(approval, "awaiting_action_blocks", return_value=[{"type": "actions"}]),
            mock.patch.object(slack_notify, "load_state", return_value=self.previous),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.update = mock.patch.object(
            slack_notify, "try_update_failure_message", return_value=(True, "updated failure"),
        ).start()
        self.post = mock.patch.object(slack_notify, "try_notify_failure").start()
        self.addCleanup(mock.patch.stopall)

    def test_verified_pending_qa_restores_its_invalidated_controls(self):
        approval.notify_awaiting_slack(987654, self.sha, self.state)
        self.update.assert_called_once()
        self.assertEqual([{"type": "actions"}], self.update.call_args.kwargs["blocks"])

    def test_a_stale_requested_digest_cannot_restore_controls(self):
        key = "awaiting_final_approval:" + ("f" * 16)[:8]
        self.previous["failures"][key] = self.previous["failures"][self.key]
        approval.notify_awaiting_slack(987654, "f" * 16, self.state)
        self.update.assert_not_called()
        self.post.assert_not_called()

    def test_incomplete_qa_cannot_restore_controls(self):
        self.subject["missing"].append("qa_param:dc:reso:bcin")
        sha = approval.subject_sha(self.subject)
        self.previous["failures"]["awaiting_final_approval:" + sha[:8]] = self.previous["failures"][self.key]
        approval.notify_awaiting_slack(987654, sha, self.state)
        self.update.assert_not_called()
        self.post.assert_not_called()

    def test_failed_pdf_delivery_cannot_restore_controls(self):
        with mock.patch.object(approval, "ensure_slack_qa_deliveries", return_value=["missing.pdf"]):
            approval.notify_awaiting_slack(987654, self.sha, self.state)
        self.update.assert_not_called()
        self.post.assert_not_called()

    def test_an_actual_approval_or_cancel_remains_terminal(self):
        for text in ("【承認済み】", "【中止】", "【置き換え済み・旧スレッド】"):
            self.previous["failures"][self.key]["text"] = text
            approval.notify_awaiting_slack(987654, self.sha, self.state)
        self.update.assert_not_called()
        self.post.assert_not_called()

    def test_a_completed_decision_cannot_be_reopened_by_pending_refresh(self):
        state = dict(self.state, status=approval.STATUS_APPROVED)
        approval.notify_awaiting_slack(987654, self.sha, state)
        self.update.assert_not_called()
        self.post.assert_not_called()

    def test_status_refresh_requests_revalidation_of_an_invalidated_pending_post(self):
        from common.lib import calib_slack_status
        with mock.patch.object(approval, "notify_awaiting_slack", return_value=(True, "updated failure")) as notify, \
             mock.patch.object(approval, "append_approval_journal"), \
             mock.patch("common.lib.calib_anomaly.read_check_reason", return_value=""):
            updated, errors = calib_slack_status._refresh_current_approval_posts(
                987654, {}, [("bcin", self.state)], self.previous["failures"],
            )
        self.assertEqual([], errors)
        self.assertEqual(["updated failure"], updated)
        notify.assert_called_once_with(987654, self.sha, self.state)


if __name__ == "__main__":
    unittest.main()
