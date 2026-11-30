"""Short runs can reference approved calibrations without inventing a fit approval."""
import copy
import json
import unittest
from unittest.mock import patch
import test_phc_adaptive as fixture
from common.lib import calib_reference as ref, calib_approval, calib_snapshot, config, run_ledger
from common.lib.calib_state_io import write_json


class CalibrationReferenceTests(unittest.TestCase):
    def setUp(self):
        fixture.AdaptivePhcTests.setUp(self)
        self.analyzer = self.root / "analyzer"
        patcher = patch.object(config, "ANALYZER_DIR", self.analyzer)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.subject = {"particle": "kaon", "families": ["dc", "d5"],
                        "missing": [], "unverified": [], "open_channel_flags": []}
        patcher = patch.object(calib_approval, "build_subject", side_effect=lambda *a: copy.deepcopy(self.subject))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.source_paths = []
        for key, name in {"DCTDC": "DCTdcParam_run02208_K",
                          "DCDRFT": "DCDriftParam_run02208_K.root",
                          "DCGEO": "DCGeomParam_run02208_K",
                          "TM": "D5TransferMatrix_run02208"}.items():
            path = config.PARAM_DIR / key / config.SUB_DIR / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(("source-"+key).encode())
            self.source_paths.append(path)
        self.user = config.PARAM_DIR / "USER" / config.SUB_DIR / "UserParam_run02209"
        self.user.parent.mkdir(parents=True)
        self.user.write_text("target user settings")
        self.approve_source()
        self.doc = ref.write_plan(2209, 2208, particle="kaon", momentum=0.735)

    def approve_source(self):
        for lane in ref.LANES:
            state = {"status": "approved", "finished": True, "rc": 0,
                     "approval": {"via": "slack", "at": "2026-01-01T00:00:00Z",
                                  "subject": copy.deepcopy(self.subject),
                                  "subject_sha": calib_approval.subject_sha(self.subject)}}
            path = config.OUTPUT_DIR / "calib/run02208/lanes" / lane / "calib_dispatch_state.json"
            write_json(path, state)

    def create(self, flag, run, suffix, **opts):
        lane = flag.removeprefix("--")
        self.assertEqual(2209, run)
        self.assertEqual(2208, opts["ref"])
        conf = self.analyzer / "param/conf/e72" / f"reference_{lane}.conf"
        conf.parent.mkdir(parents=True, exist_ok=True)
        rows = [f"{key}: {path}\n" for key, path in zip(("DCTDC", "DCDRFT", "DCGEO"), self.source_paths[:3])]
        rows += [f"USER: {self.user}\n"]
        if lane == "d5":
            self.assertEqual(0.735, opts["mom"])
            rows += [f"D5MTX: {self.source_paths[3].with_name('D5TransferMatrix_run02209')}\n"]
        conf.write_text("".join(rows))
        runlist = self.analyzer / "runmanager/runlist" / config.SUB_DIR / f"{lane}_run02209.yml"
        runlist.parent.mkdir(parents=True, exist_ok=True)
        ref.yaml.safe_dump({"RUN": {f"run02209_{suffix}": {"conf": str(conf)}}}, runlist.open("w"))
        return conf

    def prepare(self, creator=None):
        with patch.object(ref.calib_runlist, "run_create_runlist", side_effect=creator or self.create) as make:
            result = ref.prepare(2209)
        return result, make

    def test_plan_has_no_parameter_writes_or_fake_approval(self):
        states = ref.snapshot_lanes(2209, ref.record_path(2209).parent)
        self.assertEqual(set(ref.LANES), set(states))
        self.assertTrue(all(s["status"] == "pending" for s in states.values()))
        self.assertFalse(list((config.OUTPUT_DIR/"calib/run02209/lanes").glob("*")))

    def test_preparation_preserves_source_and_uses_explicit_reference_for_all_lanes(self):
        before = {str(p): p.read_bytes() for p in self.source_paths}
        record, calls = self.prepare()
        self.assertEqual("prepared", record["status"])
        self.assertEqual(3, calls.call_count)
        self.assertEqual(before, {str(p): p.read_bytes() for p in self.source_paths})
        target = self.source_paths[3].with_name("D5TransferMatrix_run02209")
        self.assertEqual(self.source_paths[3].read_bytes(), target.read_bytes())
        self.assertFalse(list((config.OUTPUT_DIR/"calib/run02209/lanes").glob("*")))

    def test_unapproved_source_cannot_generate_reference_configs(self):
        path = config.OUTPUT_DIR/"calib/run02208/lanes/bcin/calib_dispatch_state.json"
        state = json.loads(path.read_text())
        state["status"] = "awaiting_final_approval"
        write_json(path, state)
        with patch.object(ref.calib_runlist, "run_create_runlist") as make:
            with self.assertRaisesRegex(ValueError, "manual approval"):
                ref.prepare(2209)
        make.assert_not_called()

    def test_changed_source_qa_is_rejected(self):
        self.subject["missing"] = ["qa_input:dc:reso:bcin"]
        with self.assertRaisesRegex(ValueError, "not current"):
            self.prepare()

    def test_stale_source_approval_is_rejected(self):
        self.subject["revision"] = "changed"
        with self.assertRaisesRegex(ValueError, "approval differs"):
            self.prepare()

    def test_active_source_lane_blocks_configuration(self):
        path = config.OUTPUT_DIR/"calib/run02208/lanes/hodo/calib_dispatch_state.json"
        write_json(path, {"status": "running"})
        with self.assertRaisesRegex(ValueError, "active"):
            self.prepare()

    def test_existing_independent_target_is_never_replaced(self):
        path = config.OUTPUT_DIR/"calib/run02209/lanes/bcin/calib_dispatch_state.json"
        write_json(path, {"status": "running", "step": "dc_t0"})
        before = path.read_bytes()
        with self.assertRaisesRegex(ValueError, "own calibration"):
            self.prepare()
        self.assertEqual(before, path.read_bytes())

    def test_existing_different_matrix_is_not_overwritten(self):
        target = self.source_paths[3].with_name("D5TransferMatrix_run02209")
        target.write_bytes(b"independently tuned")
        with self.assertRaisesRegex(ValueError, "matrix differs"):
            self.prepare()
        self.assertEqual(b"independently tuned", target.read_bytes())

    def test_template_fallback_does_not_become_a_prepared_reference(self):
        def fallback(flag, run, suffix, **opts):
            conf = self.create(flag, run, suffix, **opts)
            text = conf.read_text().replace(str(self.source_paths[2]), "/unapproved/example")
            conf.write_text(text)
        with self.assertRaisesRegex(ValueError, "fell back"):
            self.prepare(fallback)
        self.assertEqual("planned", json.loads(ref.record_path(2209).read_text())["status"])

    def test_prepared_reference_is_labelled_as_borrowed_values(self):
        self.prepare()
        entries = ref.snapshot_lanes(2209, ref.record_path(2209).parent)
        self.assertTrue(all(s["status"] == "approved" for s in entries.values()))
        self.assertTrue(all("参照" in s["label"] and "02208" in s["label"] for s in entries.values()))
        self.assertTrue(all(s["raw_status"] == "reference" for s in entries.values()))

    def test_new_valid_source_approval_requires_reference_reverification(self):
        self.prepare()
        self.subject["revision"] = "new valid source"
        self.approve_source()
        entries = ref.snapshot_lanes(2209, ref.record_path(2209).parent)
        self.assertTrue(all("要確認" in s["approval"] for s in entries.values()))

    def test_changed_conf_or_parameter_invalidates_reference(self):
        record, _ = self.prepare()
        conf = next(r for r in record["artifacts"] if r["path"].endswith(".conf"))
        fixture.Path(conf["path"]).write_text("changed")
        entries = ref.snapshot_lanes(2209, ref.record_path(2209).parent)
        self.assertTrue(all("要確認" in s["approval"] for s in entries.values()))

    def test_corrupt_reference_does_not_crash_snapshot(self):
        ref.record_path(2209).write_text("{")
        snapshot = calib_snapshot.snapshot_run(2209)
        self.assertTrue(snapshot["consistent"])
        self.assertTrue(all(s["status"] == "unknown" for s in snapshot["lanes"].values()))

    def test_actual_target_lane_state_takes_precedence(self):
        path = config.OUTPUT_DIR/"calib/run02209/lanes/bcin/calib_dispatch_state.json"
        write_json(path, {"status": "running", "step": "dc_t0"})
        snap = calib_snapshot.snapshot_run(2209)
        self.assertEqual("running", snap["lanes"]["bcin"]["status"])

    def test_ledger_records_reference_use_separately_from_own_fit_approval(self):
        self.prepare()
        with patch.object(run_ledger, "hodo_group_memberships", return_value={}):
            ledger = run_ledger.build_ledger([], runs=[2209])
        records = ledger["runs"]["2209"]["completion_records"]
        self.assertTrue(all(row["status"] == "参照値使用" for row in records.values()))

    def test_incomplete_artifact_record_is_not_verified(self):
        self.prepare()
        path = ref.record_path(2209)
        document = json.loads(path.read_text())
        document["artifacts"] = [row for row in document["artifacts"] if not row["path"].endswith(".conf")]
        write_json(path, document)
        states = ref.snapshot_lanes(2209, path.parent)
        self.assertTrue(all("要確認" in row["approval"] for row in states.values()))

    def test_rehashed_config_cannot_point_to_template_parameters(self):
        self.prepare()
        path = ref.record_path(2209)
        document = json.loads(path.read_text())
        row = next(row for row in document["artifacts"] if row["path"].endswith(".conf"))
        conf = fixture.Path(row["path"])
        conf.write_text(conf.read_text().replace(str(self.source_paths[2]), "/unapproved/example"))
        row["sha"] = ref.qa_session.file_sha256(conf)
        write_json(path, document)
        states = ref.snapshot_lanes(2209, path.parent)
        self.assertTrue(all("要確認" in row["approval"] for row in states.values()))

    def test_snapshot_is_read_only(self):
        self.prepare()
        before = ref.record_path(2209).read_bytes()
        calib_snapshot.snapshot_run(2209)
        self.assertEqual(before, ref.record_path(2209).read_bytes())


if __name__ == "__main__":
    unittest.main()
