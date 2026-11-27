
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


if __name__ == "__main__":
    unittest.main()
