"""Approval scope isolation across parallel detector calibration lanes."""
import copy
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_calib_approval_subject as fixtures
from common.lib import calib_approval


class ApprovalScopeIsolationTests(unittest.TestCase):
    setUp = fixtures.BuildSubjectTests.setUp
    tearDown = fixtures.BuildSubjectTests.tearDown
    _write_param = fixtures.BuildSubjectTests._write_param
    _sealed_manifest = fixtures.BuildSubjectTests._sealed_manifest
    _seed_dc_chamber = fixtures.BuildSubjectTests._seed_dc_chamber

    def _state(self, bcin=False):
        return {"plan": {"calib_particle": "pion", "steps": [
            {"name": "dc_chamber", "opts": {"bcin": True} if bcin else {}},
        ]}, "steps": []}

    def _other_qa(self, geo, bcin):
        root = self.data / ("run00001_BcIn.root" if bcin else "run00001_BcOut.root")
        root.write_bytes(b"independent-chamber-input")
        self._sealed_manifest(
            "independent_qa", "dc", "reso", bcin=bcin,
            decode_path=root, param_paths=[geo],
            finished_at="2026-01-02T00:00:00Z",
        )

    def test_bcout_subject_does_not_change_when_bcin_posts_qa(self):
        _, _, geo, _ = self._seed_dc_chamber(bcin=False)
        state = self._state()
        before = calib_approval.build_subject(1, state)
        self._other_qa(geo, bcin=True)
        after = calib_approval.build_subject(1, state)
        self.assertEqual(after["missing"], [])
        self.assertEqual(calib_approval.subject_sha(before), calib_approval.subject_sha(after))
        self.assertTrue(all(row["chamber"] == "bcout" for row in after["qa_manifests"]))

    def test_bcin_subject_does_not_change_when_bcout_posts_qa(self):
        _, _, geo, _ = self._seed_dc_chamber(bcin=True)
        state = self._state(bcin=True)
        before = calib_approval.build_subject(1, state)
        self._other_qa(geo, bcin=False)
        after = calib_approval.build_subject(1, state)
        self.assertEqual(after["missing"], [])
        self.assertEqual(calib_approval.subject_sha(before), calib_approval.subject_sha(after))

    def test_requested_chamber_qa_change_still_invalidates_approval(self):
        _, _, geo, root = self._seed_dc_chamber()
        state = self._state()
        before = calib_approval.build_subject(1, state)
        approval = {"subject": before, "subject_sha": calib_approval.subject_sha(before)}
        self._sealed_manifest(
            "new_requested_qa", "dc", "reso", decode_path=root, param_paths=[geo],
            finished_at="2026-01-03T00:00:00Z", seal_bytes=b"%PDF changed requested QA",
        )
        after = calib_approval.build_subject(1, state)
        self.assertEqual(after["missing"], [])
        self.assertFalse(calib_approval.approval_subject_matches(approval, after))

    def test_unrelated_qa_cannot_replace_missing_required_qa(self):
        _, _, geo, _ = self._seed_dc_chamber()
        manifest_dir = self.out / "calib/run00001/qa_manifests"
        (manifest_dir / "dc_out_reso.json").unlink()
        self._other_qa(geo, bcin=True)
        subject = calib_approval.build_subject(1, self._state())
        self.assertIn("qa_manifest:dc:reso:bcout", subject["missing"])

    def _legacy_pair(self):
        _, _, _, _ = self._seed_dc_chamber()
        current = calib_approval.build_subject(1, self._state())
        legacy = copy.deepcopy(current)
        legacy["qa_manifests"].append({
            "family": "dc", "mode": "reso", "chamber": "bcin",
            "required": False, "exec_id": "old-independent-qa",
            "final": False, "checks_ok": True, "sealed": [],
        })
        return current, legacy

    def test_verified_legacy_subject_keeps_approval_after_scope_canonicalization(self):
        current, legacy = self._legacy_pair()
        pinned = calib_approval.subject_sha(legacy)
        approval = {"subject": legacy, "subject_sha": pinned}
        unchanged = copy.deepcopy(approval)
        self.assertTrue(calib_approval.approval_subject_matches(approval, current))
        self.assertEqual(approval, unchanged)

    def test_tampered_legacy_subject_is_rejected(self):
        current, legacy = self._legacy_pair()
        approval = {"subject": copy.deepcopy(legacy),
                    "subject_sha": calib_approval.subject_sha(legacy)}
        approval["subject"]["qa_manifests"][-1]["exec_id"] = "tampered"
        self.assertFalse(calib_approval.approval_subject_matches(approval, current))

    def test_legacy_unknown_required_flag_is_not_ignored(self):
        current, legacy = self._legacy_pair()
        del legacy["qa_manifests"][-1]["required"]
        approval = {"subject": legacy, "subject_sha": calib_approval.subject_sha(legacy)}
        self.assertFalse(calib_approval.approval_subject_matches(approval, current))

    def test_legacy_required_scope_change_is_rejected(self):
        current, legacy = self._legacy_pair()
        approval = {"subject": legacy, "subject_sha": calib_approval.subject_sha(legacy)}
        current["qa_required"].append({"family": "dc", "mode": "reso", "chamber": "bcin"})
        self.assertFalse(calib_approval.approval_subject_matches(approval, current))


if __name__ == "__main__":
    unittest.main()
