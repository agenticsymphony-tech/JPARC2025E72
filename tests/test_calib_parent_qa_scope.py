"""A coordinator verifies each chamber QA against the chamber it actually used."""
import copy
import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from common.lib import calib_approval as approval, dcgeo_scope


class CoordinatorQaScopeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.geo = Path(temporary.name) / "DCGeomParam_run00001_K"
        self.geometry("0.1", "0.2")
        self.original_sha = self.digest()
        self.scopes = dcgeo_scope.manifest_scope(self.geo)

    def digest(self):
        return hashlib.sha256(self.geo.read_bytes()).hexdigest()

    def geometry(self, bcin, bcout):
        self.geo.write_text(
            f"1 BLC1a-X1 0 0 0 0 0 0 0 0.2 1 1 {bcin}\n"
            f"1001 BLC2a-X1 0 0 0 0 0 0 0 0.2 1 1 {bcout}\n")

    def check(self, *, chamber="bcout", family="dc", mode="reso",
              scope=True, declared=None, input_token="fixed"):
        meta = {"family": family, "mode": mode}
        if scope:
            meta["dcgeo_scope"] = copy.deepcopy(self.scopes if declared is None else declared)
        manifest = {"meta": meta, "input_token": input_token,
                    "params": [{"name": self.geo.name, "sha": self.original_sha}]}
        row = {"family": family, "mode": mode, "chamber": chamber,
               "required": True, "manifest": "test.json"}
        current = {"name": self.geo.name, "sha": self.digest(), "path": str(self.geo)}
        dec_key = "D5" if family == "d5" else ("BcIn" if chamber == "bcin" else "BcOut")
        with patch.object(approval.qa_session, "load_manifest", return_value=manifest), \
             patch.object(approval.qa_session, "resolve_sealed_outputs", return_value=(True, "ok", [])):
            missing = approval._qa_correspondence_missing(
                1, "kaon", [row], [current], [{"key": dec_key, "token": "fixed"}],
                final_keys={(family, mode, chamber)})
        return missing, row

    def test_bcin_update_does_not_invalidate_current_bcout_qa_in_parent(self):
        self.geometry("0.3", "0.2")
        missing, row = self.check()
        self.assertEqual([], missing)
        self.assertTrue(row["checks_ok"])

    def test_bcout_update_does_not_invalidate_current_bcin_qa_in_parent(self):
        self.geometry("0.1", "0.3")
        missing, row = self.check(chamber="bcin")
        self.assertEqual([], missing)
        self.assertTrue(row["checks_ok"])

    def test_target_chamber_update_is_still_rejected(self):
        self.geometry("0.1", "0.3")
        missing, row = self.check()
        self.assertIn("qa_param:dc:reso:bcout:"+self.geo.name, missing)
        self.assertFalse(row["checks_ok"])

    def test_legacy_manifest_without_scope_keeps_full_file_comparison(self):
        self.geometry("0.3", "0.2")
        missing, _ = self.check(scope=False)
        self.assertTrue(missing)

    def test_legacy_manifest_still_accepts_identical_geometry(self):
        missing, row = self.check(scope=False)
        self.assertEqual([], missing)
        self.assertTrue(row["checks_ok"])

    def test_wrong_row_count_is_not_accepted(self):
        declared = copy.deepcopy(self.scopes)
        declared["chambers"]["BcOut"]["row_count"] = 99
        missing, _ = self.check(declared=declared)
        self.assertTrue(missing)

    def test_missing_requested_scope_is_not_replaced_by_full_file_hash(self):
        declared = copy.deepcopy(self.scopes)
        del declared["chambers"]["BcOut"]
        missing, _ = self.check(declared=declared)
        self.assertTrue(missing)

    def test_changed_input_root_is_still_rejected(self):
        missing, _ = self.check(input_token="old")
        self.assertIn("qa_input:dc:reso:bcout", missing)

    def test_d5_still_checks_the_full_geometry(self):
        self.geometry("0.3", "0.2")
        missing, _ = self.check(family="d5", mode="pos_review", chamber="")
        self.assertIn("qa_param:d5:pos_review:"+self.geo.name, missing)


if __name__ == "__main__":
    unittest.main()
