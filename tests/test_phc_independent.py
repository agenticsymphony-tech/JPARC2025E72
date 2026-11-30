"""Independent PHC selection and mixed adoption must protect the BTOF replay."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import test_phc_quality as fixtures
from common.lib import config, hodo_hdphc_rounds as rounds, phc_independent as independent
from common.lib import phc_comparison, phc_quality, qa_session
import iterate_hodo_chain as iterator


def score(index=0, btof=.5, t1=.5):
    value = fixtures.score()
    context = value["scoring_context"]
    context.update(version=3, quality_policy=phc_quality.policy(version=3),
                   fixed_parameters={"HDPRM": "fixed", "USER": "fixed"},
                   required_detectors=["BHT", "BH2", "T1"])
    value.update(round=index)
    value["per_det"] = {}
    for name, prefix, tag, sigma in (("BHT", "BHT", "CBTOF", btof),
                                      ("BH2", "T0", "CBTOF", btof),
                                      ("T1", "T1", "CTOF", t1)):
        row = fixtures.segment(name=f"{prefix}_seg0U_{tag}_vs_DeltaE_Pi", sigma=sigma)
        value["per_det"][name] = {"segments": [row], "tof_edges": fixtures.EDGES,
            "width": row["width"], "n_entries": 8000., "n_seg": 1,
            "time_validity": {"n_cmt": 8000, "n_events": 8000,
                             "raw_hit_signature": "raw-" + name, "nonfinite_keys": []}}
        value["per_det"][name]["global_tof"] = phc_quality.aggregate(value["per_det"][name])
    value["n_entries"] = 24000.
    value["width"] = value["per_det"]["BHT"]["global_tof"]["half68"]
    value["input_integrity"] = phc_quality.integrity_from_score(value)
    return value


def history():
    first = score()
    values = [first, score(1, .3, .55), score(2, .32, .2)]
    for value in values[1:]:
        value["input_integrity"] = copy.deepcopy(first["input_integrity"])
    return values


def parameter(index):
    return (f"# parameter round {index}\n"
            f"1 0 0 0 1 3 {index} 0 0\n"
            f"3 0 0 0 1 3 {index + 10} 0 0\n"
            f"7 0 0 0 1 3 {index + 20} 0 0\n"
            "99 0 0 0 1 3 999 0 0\n")


class IndependentSelectionTests(unittest.TestCase):
    def test_secondary_worsening_does_not_veto_valid_btof(self):
        journal = history()
        journal[1]["per_det"]["T1"]["segments"] = [fixtures.segment(
            name="T1_seg0U_CTOF_vs_DeltaE_Pi", sigma=2.)]
        result = phc_comparison.compare_candidates(journal)[1]
        self.assertTrue(result["comparable"], result["reasons"])
        self.assertFalse(result["groups"]["T1"]["comparable"])
        self.assertTrue(result["groups"]["T1"]["reasons"])
        self.assertIn("T1: 要確認", "\n".join(phc_quality.summary_lines(result)))

    def test_selection_and_adaptive_patience_follow_btof(self):
        journal = history()
        plan = independent.selection_plan(journal)
        self.assertEqual(1, plan["groups"]["BTOF"]["round"])
        self.assertEqual(2, plan["groups"]["T1"]["round"])
        self.assertEqual(1, rounds.pick_round(journal, "auto"))
        later = copy.deepcopy(journal[-1])
        later["round"] = 3
        progress = rounds.adaptive_progress([*journal, later], patience=2)
        self.assertTrue(progress["finished"])
        self.assertEqual(1, progress["best_round"])

    def test_secondary_without_measurable_width_retains_initial(self):
        journal = history()
        for entry in journal:
            entry["per_det"]["T1"]["segments"] = []
        for entry in journal:
            entry["input_integrity"] = phc_quality.integrity_from_score(journal[0])
        plan = independent.selection_plan(journal)
        self.assertEqual(1, plan["groups"]["BTOF"]["round"])
        self.assertEqual(0, plan["groups"]["T1"]["round"])
        self.assertEqual("retained_initial_unmeasured", plan["groups"]["T1"]["status"])

    def test_missing_primary_definition_cannot_be_made_valid_by_projection(self):
        journal = history()
        for entry in journal:
            entry["scoring_context"]["primary_detectors"] = []
            entry["input_integrity"]["scoring_context"]["primary_detectors"] = []
        self.assertFalse(phc_comparison.compare_candidates(journal)[0]["comparable"])
        with self.assertRaises(ValueError):
            independent.selection_plan(journal)

    def test_ftof_ranking_retains_its_existing_contract(self):
        journal = history()
        for entry in journal:
            entry["scoring_context"]["ftof"] = True
            entry["scoring_context"]["primary_detectors"] = ["BHT", "CVC"]
            entry["scoring_context"]["required_detectors"] = ["BHT", "BH2", "CVC"]
            entry["per_det"]["CVC"] = entry["per_det"].pop("T1")
            entry["per_det"]["CVC"]["segments"][0]["histogram"] = "CVC_seg0U_CFTOF_vs_DeltaE_Pi"
        for entry in journal:
            entry["input_integrity"] = phc_quality.integrity_from_score(journal[0])
        self.assertEqual(phc_quality.compare(journal), phc_comparison.compare_candidates(journal))
        self.assertNotIn("groups", phc_comparison.compare_candidates(journal)[0])

    def test_split_adoption_requires_an_initial_snapshot(self):
        with self.assertRaisesRegex(ValueError, "initial parameter snapshot"):
            independent.selection_plan(history()[1:])

    def test_slack_caption_names_each_adopted_block(self):
        from common.lib import slack_notify
        with tempfile.TemporaryDirectory() as directory, patch.object(
                slack_notify, "post_pdf", return_value=(True, "mocked")) as post:
            ok, _ = slack_notify.post_hodo_qa(
                1, "hdphc", pdf_path=Path(directory) / "qa.pdf",
                manifest={"meta": {"adopted_round": 1, "phc_adoption": "independent",
                    "phc_quality_warnings": ["small primary migration"],
                    "phc_adoption_lines": ["BTOF: 第1ラウンド", "T1: 更新前の値を維持"]}})
        self.assertTrue(ok)
        caption = post.call_args.args[3]
        self.assertIn("BTOF: 第1ラウンド", caption)
        self.assertIn("T1: 更新前の値を維持", caption)
        self.assertNotIn("【採用後 QA】第1", caption)
        self.assertIn("BTOF側の小さな", caption)
        self.assertIn("T1は別判定", caption)

    def test_pdf_cover_records_the_applied_blocks_and_verification_status(self):
        import matplotlib.pyplot as plt
        plan = independent.selection_plan(history())
        record = {"groups": plan, "final_comparison": independent.compare(history())[-1]}
        real_close = plt.close
        with tempfile.TemporaryDirectory() as directory, patch.object(plt, "close") as close:
            path = independent.adoption_cover_pdf(record, Path(directory) / "cover.pdf", verified=False)
            fig = close.call_args.args[0]
            text = "\\n".join(item.get_text() for ax in fig.axes for item in ax.texts)
            self.assertIn("BTOF: round 1", text)
            self.assertIn("T1: round 2", text)
            self.assertIn("NOT VERIFIED", text)
            self.assertNotIn("Metrics from the final", text)
            self.assertTrue(path.read_bytes().startswith(b"%PDF"))
        real_close(fig)

    def test_bh2_integrity_failure_still_blocks_btof(self):
        journal = history()
        journal[1]["per_det"]["BH2"]["time_validity"]["raw_hit_signature"] = "different"
        result = phc_comparison.compare_candidates(journal)[1]
        self.assertFalse(result["comparable"])
        self.assertTrue(result["groups"]["T1"]["comparable"])

    def test_context_change_is_not_hidden_by_projection(self):
        journal = history()
        journal[1]["scoring_context"]["required_detectors"].remove("T1")
        result = phc_comparison.compare_candidates(journal)[1]
        self.assertFalse(result["comparable"])
        self.assertFalse(result["groups"]["T1"]["comparable"])

    def test_parameter_blocks_are_not_averaged_or_crossed(self):
        plan = independent.selection_plan(history())
        merged = independent.compose_parameters(parameter(0), {i: parameter(i) for i in range(3)}, plan)
        self.assertIn("1 0 0 0 1 3 1 0 0", merged)
        self.assertIn("3 0 0 0 1 3 11 0 0", merged)
        self.assertIn("7 0 0 0 1 3 22 0 0", merged)
        self.assertIn("99 0 0 0 1 3 999 0 0", merged)
        self.assertTrue(merged.startswith("# parameter round 0"))

    def test_missing_duplicate_or_nonfinite_rows_are_rejected(self):
        plan = independent.selection_plan(history())
        for damaged in (parameter(1).replace("3 0 0 0 1 3 11 0 0\n", ""),
                        parameter(1) + "1 0 0 0 1 3 0 0 0\n",
                        parameter(1).replace("11 0 0", "nan 0 0")):
            with self.subTest(damaged=damaged), self.assertRaises(ValueError):
                independent.compose_parameters(parameter(0), {0: parameter(0), 1: damaged, 2: parameter(2)}, plan)

    def test_primary_validation_allows_secondary_clock_response_but_not_btof_changes(self):
        journal = history()
        plan = independent.selection_plan(journal)
        actual = score(1, .3, .8)
        self.assertEqual([], independent.validate_primary(journal, plan, actual))
        actual["per_det"]["BHT"]["segments"][0]["tof_counts"][50] += 1
        self.assertTrue(independent.validate_primary(journal, plan, actual))

    def test_secondary_is_rechecked_with_adopted_reference(self):
        baseline = score(1, .3, .5)
        improved = score(2, .3, .2)
        worse = score(2, .3, .8)
        self.assertTrue(independent.secondary_quality(baseline, improved, ["T1"])["accepted"])
        self.assertFalse(independent.secondary_quality(baseline, worse, ["T1"])["accepted"])


class IndependentAdoptionTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.root = Path(self.scratch.name)
        for name, path in (("OUTPUT_DIR", self.root / "out"), ("PARAM_DIR", self.root / "param")):
            override = patch.object(config, name, path)
            override.start()
            self.addCleanup(override.stop)
        self.journal = history()
        live = rounds.hdphc_param_path(1, "Pi")
        live.parent.mkdir(parents=True)
        for entry in self.journal:
            live.write_text(parameter(entry["round"]))
            rounds.snapshot_round(1, entry["round"], "Pi", entry)
        self.journal = rounds.load_journal(1)
        self.live = live
        self.input = self.root / "hodo.root"
        self.input.write_bytes(b"test input")
        self.args = SimpleNamespace(run=1, kaon=False, ftof=False, force=False,
                                    local=True, adopt="auto", group=None)

    def execute(self, scores):
        with patch.object(iterator, "stage_prepare_and_decode", return_value=self.root / "runlist.yml") as decode, \
             patch.object(iterator, "group_input_path", return_value=self.input), \
             patch.object(iterator.hodo_btof_monitor, "parameters_from_runlist", return_value={}), \
             patch.object(iterator.hodo_btof_monitor, "score_btof", side_effect=scores), \
             patch.object(iterator, "run_hodo_ok") as qa:
            try:
                iterator.run_hdphc_adopt_stage(self.args)
            finally:
                qa.assert_called_once()
            return decode.call_count

    def test_independent_adoption_redecodes_and_records_each_block(self):
        self.assertEqual(2, self.execute([score(1, .3, .5), score(2, .3, .2)]))
        record = json.loads((rounds.rounds_dir(1) / "adoption_validation.json").read_text())
        self.assertTrue(record["matches"])
        self.assertEqual("independent", record["decision"])
        self.assertEqual(1, record["groups"]["groups"]["BTOF"]["round"])
        self.assertEqual(2, record["groups"]["groups"]["T1"]["round"])
        self.assertEqual(record["param_sha"], qa_session.file_sha256(self.live))
        self.assertIn("7 0 0 0 1 3 22 0 0", self.live.read_text())
        self.assertIn("BTOF: 第1ラウンド", rounds.summary_path(1).read_text())

    def test_secondary_failure_falls_back_once_without_discarding_btof(self):
        baseline = score(1, .3, .5)
        self.assertEqual(3, self.execute([baseline, score(2, .3, .8), baseline]))
        record = json.loads((rounds.rounds_dir(1) / "adoption_validation.json").read_text())
        self.assertTrue(record["matches"])
        self.assertEqual(1, record["groups"]["groups"]["BTOF"]["round"])
        self.assertEqual(0, record["groups"]["groups"]["T1"]["round"])
        self.assertIn("7 0 0 0 1 3 20 0 0", self.live.read_text())

    def test_primary_mismatch_sends_qa_and_stops_without_secondary_attempt(self):
        with self.assertRaises(SystemExit) as stopped:
            self.execute([score(1, .4, .5)])
        self.assertEqual(3, stopped.exception.code)
        record = json.loads((rounds.rounds_dir(1) / "adoption_validation.json").read_text())
        self.assertFalse(record["matches"])

    def test_corrupt_secondary_snapshot_does_not_replace_live_file(self):
        before = self.live.read_bytes()
        snapshot = rounds.round_dir(1, 2) / self.live.name
        snapshot.write_text("corrupt")
        with self.assertRaises(ValueError):
            independent.restore(1, "Pi", self.journal, independent.selection_plan(self.journal))
        self.assertEqual(before, self.live.read_bytes())


if __name__ == "__main__":
    unittest.main()
