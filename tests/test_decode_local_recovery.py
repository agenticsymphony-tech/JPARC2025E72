"""Recovery selects healthy nodes and never reuses an abandoned myrun tag."""
import json
import os
import shlex
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from common.lib import decode_run


class DecodeLocalRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.yml = self.base/"hodo_run00012.yml"
        self.root = self.base/"run00012_Hodo.root"
        self.user = self.base/"UserParam"
        self.user.write_text("v1")
        (self.base/"analyzer.conf").write_text("USER: UserParam\n")
        self.yml.write_text(f"WORKDIR: {self.base}\nDEFAULT:\n  bin: ./bin/Hodoscope\nRUN:\n  hodo:\n    conf: analyzer.conf\n    root: {self.root}\n")
        self.stat = self.base/"stat"
        self.stat.mkdir()
        self.paths = []
        for owner, name, value in ((decode_run, "STAT_DIR", self.stat),
                                  (decode_run.config, "WORK_DIR", self.base/"work")):
            p = patch.object(owner, name, value)
            p.start()
            self.addCleanup(p.stop)
        p = patch.dict(os.environ, {"E72_DECODE_ATTEMPT_TAG": "recover",
                                    "E72_LOCAL_NODES": "cw01,cw03,cw08"})
        p.start()
        self.addCleanup(p.stop)

    def decoded(self, command, *, change=False, write_stat=True):
        path = next(Path(word) for word in shlex.split(command) if word.endswith(".yml"))
        self.paths.append(path)
        self.root.write_text("fresh result")
        if change:
            self.user.write_text("v2")
        if write_stat:
            decode_run.stat_path(path).write_text(json.dumps({"hodo": {"stat": "DONE"}}))
        return 0, ""

    def test_local_nodes_passed_and_batch_command_unchanged(self):
        self.assertIn("--local --nodes cw01,cw03,cw08", decode_run.decode_cmd(self.yml, local=True))
        self.assertNotIn("--nodes", decode_run.decode_cmd(self.yml))

    def test_invalid_node_is_rejected_before_dispatch(self):
        with patch.dict(os.environ, {"E72_LOCAL_NODES": "cw08;false"}):
            with self.assertRaises(SystemExit):
                decode_run.decode_cmd(self.yml, local=True)

    def test_unique_attempt_keeps_same_yaml_and_output(self):
        content = self.yml.read_bytes()
        a = decode_run.attempt_runlist(self.yml)
        b = decode_run.attempt_runlist(self.yml)
        self.assertNotEqual(a, b)
        self.assertNotEqual(a.stem, self.yml.stem)
        self.assertEqual(content, a.read_bytes())
        self.assertEqual(content, self.yml.read_bytes())
        self.assertEqual(decode_run.expected_runs_and_roots(self.yml),
                         decode_run.expected_runs_and_roots(a))

    def test_original_running_stat_is_not_faked_or_used(self):
        old = decode_run.stat_path(self.yml)
        old.write_text(json.dumps({"hodo": {"stat": "BJOB-RUNNING"}}))
        with patch.object(decode_run.runner, "sh", side_effect=lambda cmd, **k:self.decoded(cmd)):
            self.assertEqual(0, decode_run.run_decode(self.yml, local=True))
        self.assertNotEqual(self.yml, self.paths[0])
        self.assertEqual("BJOB-RUNNING", json.loads(old.read_text())["hodo"]["stat"])

    def test_old_done_cannot_substitute_for_missing_attempt_result(self):
        decode_run.stat_path(self.yml).write_text(json.dumps({"hodo": {"stat": "DONE"}}))
        with patch.object(decode_run.runner, "sh", side_effect=lambda cmd, **k:self.decoded(cmd, write_stat=False)):
            with self.assertRaises(SystemExit):
                decode_run.run_decode(self.yml, local=True)

    def test_parameter_retry_uses_another_attempt_tag(self):
        with patch.object(decode_run.runner, "sh", side_effect=lambda cmd, **k:self.decoded(cmd, change=not self.paths)):
            self.assertEqual(0, decode_run.run_decode(self.yml, local=True))
        self.assertEqual(2, len(self.paths))
        self.assertNotEqual(self.paths[0], self.paths[1])

    def test_dry_run_does_not_create_attempt_or_start_job(self):
        self.yml.unlink()
        with patch.object(decode_run, "attempt_runlist") as copied, patch.object(decode_run.runner, "sh") as shell:
            self.assertEqual(0, decode_run.run_decode(self.yml, dry_run=True, local=True))
        copied.assert_not_called()
        shell.assert_not_called()

    def test_unset_tag_preserves_original_runlist(self):
        with patch.dict(os.environ, {"E72_DECODE_ATTEMPT_TAG": ""}):
            self.assertEqual(self.yml, decode_run.attempt_runlist(self.yml))


if __name__ == "__main__":
    unittest.main()
