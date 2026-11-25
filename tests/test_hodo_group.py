"""Tests for Hodo group input handling."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
if str(REPO / "calibration" / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO / "calibration" / "scripts"))

from common.lib import hodo_group
import iterate_hodo_chain as chain
import adopt_hdphc_round as adopt


class HodoGroupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.group = {
            "name": "trial_group",
            "runs": [2601, 2602, 2603],
            "representative_run": 2601,
            "calib_particle": "pion",
        }

    def test_load_group_validates_and_normalizes(self):
        path = self.root / "htof.yml"
        path.write_text(
            "HODO_GROUP:\n  runs: [2601, 2602]\n  representative_run: 2601\n"
            "  calib_particle: pi\n  hdphc_iter: 2\n",
            encoding="utf-8",
        )
        loaded = hodo_group.load_group(path)
        self.assertEqual(loaded["runs"], [2601, 2602])
        self.assertEqual(loaded["calib_particle"], "pion")
        self.assertEqual(loaded["hdphc_iter"], 2)

    def test_representative_run_resolves_the_group_root(self):
        config_dir = self.root / "caliblist"
        config_dir.mkdir()
        (config_dir / "group.yml").write_text(
            "HODO_GROUP:\n  runs: [2601, 2602, 2603]\n"
            "  representative_run: 2601\n  calib_particle: pion\n",
            encoding="utf-8",
        )
        ordinary = self.root / "run02601_Hodo.root"
        old_scratch = hodo_group.config.SCRATCH_DIR
        hodo_group.config.SCRATCH_DIR = self.root / "scratch"
        self.addCleanup(setattr, hodo_group.config, "SCRATCH_DIR", old_scratch)

        resolved, group = hodo_group.resolve_representative_input(
            2601, ordinary, config_dir=config_dir,
        )

        self.assertEqual(group["name"], "group")
        self.assertEqual(resolved, self.root / "scratch" / "hodo_groups" / "group"
                         / "run02601_Hodo.root")

    def test_nonrepresentative_run_keeps_ordinary_root(self):
        config_dir = self.root / "caliblist"
        config_dir.mkdir()
        (config_dir / "group.yml").write_text(
            "HODO_GROUP:\n  runs: [2601, 2602, 2603]\n"
            "  representative_run: 2601\n  calib_particle: pion\n",
            encoding="utf-8",
        )
        ordinary = self.root / "run02602_Hodo.root"
        resolved, group = hodo_group.resolve_representative_input(
            2602, ordinary, config_dir=config_dir,
        )
        self.assertIsNone(group)
        self.assertEqual(resolved, ordinary)

    def test_parameter_setup_initializes_representative_before_members(self):
        group = dict(self.group, representative_run=2602)
        self.assertEqual(
            hodo_group.parameter_setup_order(group),
            [(2602, None), (2601, 2602), (2603, 2602)],
        )

    def test_duplicate_representative_configuration_is_rejected(self):
        config_dir = self.root / "caliblist"
        config_dir.mkdir()
        for name in ("group_a", "group_b"):
            (config_dir / f"{name}.yml").write_text(
                "HODO_GROUP:\n  runs: [2601, 2602]\n"
                "  representative_run: 2601\n  calib_particle: pion\n",
                encoding="utf-8",
            )
        with self.assertRaisesRegex(ValueError, "multiple Hodo groups"):
            hodo_group.group_for_representative_run(2601, config_dir=config_dir)

    def test_merge_inputs_is_atomic_and_uses_all_members(self):
        old_scratch = hodo_group.config.SCRATCH_DIR
        hodo_group.config.SCRATCH_DIR = self.root
        self.addCleanup(setattr, hodo_group.config, "SCRATCH_DIR", old_scratch)
        sources = []
        for run in self.group["runs"]:
            source = self.root / f"run{run}_Hodo.root"
            source.write_bytes(b"root")
            sources.append(source)
        observed = {}

        def fake_hadd(command, **_kwargs):
            observed["command"] = command
            Path(command[2]).write_bytes(b"merged-root")
            class Result:
                returncode = 0
                stdout = ""
                stderr = ""
            return Result()

        with patch.object(hodo_group.subprocess, "run", side_effect=fake_hadd):
            output = hodo_group.merge_inputs(self.group, sources)
        self.assertEqual(output.read_bytes(), b"merged-root")
        self.assertEqual(observed["command"][0:2], ["hadd", "-f"])
        self.assertEqual(observed["command"][3:], [str(path.resolve()) for path in sources])
        self.assertFalse(list(output.parent.glob("*.partial")))

    def test_group_dry_run_lists_every_decode_and_merge_without_writing(self):
        calls = []
        with patch.object(chain.calib_runlist, "run_create_runlist",
                          side_effect=lambda *args, **kwargs: calls.append(("create", args, kwargs))), \
             patch.object(chain.decode_run, "run_decode",
                          side_effect=lambda runlist, **kwargs: calls.append(("decode", runlist, kwargs))), \
             patch.object(chain.hodo_btof_monitor, "hodo_root",
                          side_effect=lambda run: self.root / f"run{run}_Hodo.root"), \
             patch.object(chain.hodo_group, "input_path", return_value=self.root / "merged.root"), \
             patch.object(chain.hodo_group, "merge_inputs") as merge:
            with patch("builtins.print") as print_line:
                chain.stage_prepare_and_decode(
                    2601, False, "hdprm", local=True, dry_run=True, group=self.group,
                )
        self.assertEqual(len([call for call in calls if call[0] == "create"]), 3)
        self.assertEqual(len([call for call in calls if call[0] == "decode"]), 3)
        merge.assert_not_called()
        self.assertTrue(any("hadd -f" in str(call.args[0]) for call in print_line.call_args_list))

    def test_group_stage_stops_when_merge_input_is_missing(self):
        runlist = self.root / "hodo_run02601.yml"
        runlist.write_text("trial\n", encoding="utf-8")
        with patch.object(chain.calib_runlist, "run_create_runlist"), \
             patch.object(chain.calib_runlist, "hodo_runlist_path", return_value=runlist), \
             patch.object(chain.decode_run, "run_decode"), \
             patch.object(chain.hodo_btof_monitor, "hodo_root",
                          side_effect=lambda run: self.root / f"missing{run}.root"), \
             patch.object(chain.hodo_group, "merge_inputs", side_effect=FileNotFoundError("missing member")), \
             patch.object(chain.runner, "fail", side_effect=SystemExit(1)) as fail:
            with self.assertRaises(SystemExit):
                chain.stage_prepare_and_decode(
                    2601, False, "hdprm", local=True, dry_run=False, group=self.group,
                )
        fail.assert_called_once()
        self.assertIn("Hodo group merge failed", fail.call_args.args[0])

    def test_merge_rejects_missing_member_input_before_hadd(self):
        sources = [self.root / "present.root", self.root / "missing.root", self.root / "third.root"]
        sources[0].write_bytes(b"root")
        sources[2].write_bytes(b"root")
        with patch.object(hodo_group.subprocess, "run") as run_hadd:
            with self.assertRaises(FileNotFoundError):
                hodo_group.merge_inputs(self.group, sources)
        run_hadd.assert_not_called()

    def test_group_stage_initializes_representative_before_referencing_members(self):
        calls = []
        group = dict(self.group, representative_run=2602)
        with patch.object(chain.calib_runlist, "run_create_runlist",
                          side_effect=lambda *args, **kwargs: calls.append(("create", args, kwargs))), \
             patch.object(chain.decode_run, "run_decode",
                          side_effect=lambda runlist, **kwargs: calls.append(("decode", runlist, kwargs))), \
             patch.object(chain.hodo_btof_monitor, "hodo_root",
                          side_effect=lambda run: self.root / f"run{run}_Hodo.root"), \
             patch.object(chain.hodo_group, "merge_inputs", return_value=self.root / "merged.root") as merge:
            for run in self.group["runs"]:
                (self.root / f"run{run}_Hodo.root").write_bytes(b"root")
            runlist = chain.stage_prepare_and_decode(
                2602, False, "hdprm", local=True, dry_run=False, group=group,
            )
        creates = [call for call in calls if call[0] == "create"]
        decodes = [call for call in calls if call[0] == "decode"]
        self.assertEqual(
            [(call[1][1], call[2]["ref"]) for call in creates],
            [(2602, None), (2601, 2602), (2603, 2602)],
        )
        self.assertEqual(len(decodes), 3)
        self.assertTrue(all(call[2]["local"] for call in decodes))
        self.assertEqual(runlist, chain.calib_runlist.hodo_runlist_path(2602))
        self.assertEqual(merge.call_args.args[0], group)
        self.assertEqual(
            merge.call_args.args[1],
            [self.root / f"run{run}_Hodo.root" for run in self.group["runs"]],
        )


    def test_adopt_refresh_initializes_representative_then_members(self):
        runlist = self.root / "member.yml"
        group = dict(self.group, representative_run=2602)
        runlist.write_text("sample\n", encoding="utf-8")
        sources = {}
        for member_run in self.group["runs"]:
            source = self.root / f"run{member_run}_Hodo.root"
            source.write_bytes(b"root")
            sources[member_run] = source
        create_calls = []
        decode_calls = []
        with patch.object(adopt.calib_runlist, "run_create_runlist",
                          side_effect=lambda *args, **kwargs: create_calls.append((args, kwargs))), \
             patch.object(adopt.calib_runlist, "hodo_runlist_path", return_value=runlist), \
             patch.object(adopt.decode_run, "run_decode",
                          side_effect=lambda path: decode_calls.append(path)), \
             patch.object(adopt.hodo_btof_monitor, "hodo_root",
                          side_effect=lambda run: sources[run]), \
             patch.object(adopt.hodo_group, "merge_inputs",
                          return_value=self.root / "merged.root") as merge:
            output = adopt.decode_after_restore(2602, "K", group=group)

        self.assertEqual(output, self.root / "merged.root")
        self.assertEqual(
            [(args[0][1], args[1]["ref"]) for args in create_calls],
            [(2602, None), (2601, 2602), (2603, 2602)],
        )
        self.assertTrue(all(args[0][0] == "--hodo" and args[0][2] == "K"
                            for args in create_calls))
        self.assertEqual(decode_calls, [runlist] * len(self.group["runs"]))
        self.assertEqual(merge.call_args.args[0], group)
        self.assertEqual(merge.call_args.args[1], [sources[run] for run in self.group["runs"]])

    def test_run_hodo_sets_group_name_and_merged_input_environment(self):
        import argparse
        import run_hodo

        merged = self.root / "merged.root"
        merged.write_bytes(b"root")
        group = {"name": "trial_group", "runs": [2601, 2602],
                 "representative_run": 2601}
        args = argparse.Namespace(input_root=None, group_name=None, mode="hdphc",
                                  runs=[2601])
        with patch.object(run_hodo.hodo_group, "resolve_representative_input",
                          return_value=(merged, group)), \
             patch.object(run_hodo.hodo_group, "group_for_name",
                          return_value=group) as find_group, \
             patch.object(run_hodo.hodo_group, "prepare_group_user_params",
                          return_value=[]) as prepare_params, \
             patch.dict("os.environ", {}, clear=True):
            run_hodo.configure_group_input(args)
            self.assertEqual(args.group_name, "trial_group")
            self.assertEqual(os.environ["E72_HODO_GROUP_INPUT_ROOT"], str(merged.resolve()))
            self.assertEqual(os.environ["E72_HODO_GROUP_NAME"], "trial_group")
        find_group.assert_called_once_with("trial_group")
        prepare_params.assert_called_once_with(group)


if __name__ == "__main__":
    unittest.main()
