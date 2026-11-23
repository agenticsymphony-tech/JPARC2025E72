"""Tests for Hodo group input handling."""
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

    def test_group_stage_decodes_all_runs_with_representative_reference(self):
        calls = []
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
                2601, False, "hdprm", local=True, dry_run=False, group=self.group,
            )
        creates = [call for call in calls if call[0] == "create"]
        decodes = [call for call in calls if call[0] == "decode"]
        self.assertEqual(len(creates), 3)
        self.assertTrue(all(call[2]["ref"] == 2601 for call in creates))
        self.assertEqual(len(decodes), 3)
        self.assertTrue(all(call[2]["local"] for call in decodes))
        self.assertEqual(runlist, chain.calib_runlist.hodo_runlist_path(2601))
        self.assertEqual(merge.call_args.args[0], self.group)


if __name__ == "__main__":
    unittest.main()
