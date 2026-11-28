"""Runlist defaults and workdir must not bypass calibration freshness checks."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from common.lib import input_check


class InputCheckRunlistTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.work = self.base/"work"
        self.work.mkdir()
        self.runlists = self.base/"runlists"
        self.runlists.mkdir()
        self.root = self.work/"run00012_Hodo_K.root"
        self.root.write_text("decoded")
        os.utime(self.root, (100, 100))
        self.user = self.work/"UserParam"
        self.user.write_text("user")
        os.utime(self.user, (200, 200))
        self.dc = self.work/"DCGeomParam"
        self.dc.write_text("dc")
        os.utime(self.dc, (200, 200))
        self.conf = self.work/"analyzer.conf"
        self.conf.write_text("USER: UserParam\nDCGEO: DCGeomParam\n")
        for owner, name, value in (
                (input_check, "RUNLIST_DIR", self.runlists),
                (input_check.config, "ANALYZER_DIR", self.base/"different_analyzer")):
            context = patch.object(owner, name, value)
            context.start()
            self.addCleanup(context.stop)

    def runlist(self, default_conf="analyzer.conf", entry_conf=None, root=None, name="run.yml"):
        entry = "" if entry_conf is None else f"    conf: {entry_conf}\n"
        path = self.runlists/name
        path.write_text(
            f"WORKDIR: {self.work}\nDEFAULT:\n  conf: {default_conf}\n"
            f"RUN:\n  hodo:\n    root: {root or self.root.name}\n"+entry)
        return path

    def test_default_conf_is_found_and_relevant_update_is_detected(self):
        self.runlist()
        self.assertEqual(self.conf, input_check.find_conf_for_root(self.root))
        self.assertEqual([f"USER: {self.user}"], input_check.stale_params(
            self.root, "K", keys=input_check.HODOSCOPE_PARAM_KEYS))

    def test_parameter_paths_follow_the_runlist_workdir(self):
        self.runlist(entry_conf="analyzer.conf")
        self.assertEqual([f"USER: {self.user}"], input_check.stale_params(
            self.root, "K", keys=("USER",)))

    def test_entry_conf_overrides_the_default(self):
        other = self.work/"override.conf"
        parameter = self.work/"OtherUser"
        parameter.write_text("new")
        os.utime(parameter, (300, 300))
        other.write_text("USER: OtherUser\n")
        self.runlist(entry_conf="override.conf")
        self.assertEqual(other, input_check.find_conf_for_root(self.root))
        self.assertEqual([f"USER: {parameter}"], input_check.stale_params(
            self.root, "K", keys=("USER",)))

    def test_symlink_root_uses_the_original_decode_context(self):
        self.runlist()
        link = self.base/"input.root"
        link.symlink_to(self.root)
        self.assertEqual(self.conf, input_check.find_conf_for_root(link))

    def test_dc_guard_is_preserved_when_requested(self):
        self.runlist()
        self.assertEqual([f"DCGEO: {self.dc}"], input_check.stale_params(
            self.root, "K", keys=("DCGEO",)))

    def test_unrelated_dc_update_does_not_prompt_in_hodo(self):
        self.runlist()
        os.utime(self.user, (1, 1))
        with patch.object(input_check, "_ask") as ask:
            self.assertTrue(input_check.check_input(
                self.root, "K", keys=input_check.HODOSCOPE_PARAM_KEYS))
        ask.assert_not_called()

    def test_relevant_update_still_requires_confirmation(self):
        self.runlist()
        with patch.object(input_check, "_ask", return_value=False) as ask:
            self.assertFalse(input_check.check_input(
                self.root, "K", keys=input_check.HODOSCOPE_PARAM_KEYS))
        ask.assert_called_once()

    def test_invalid_default_does_not_hide_a_later_valid_runlist(self):
        (self.runlists/"a_bad.yml").write_text(
            f"WORKDIR: {self.work}\nDEFAULT: [invalid]\nRUN:\n  bad:\n    root: {self.root.name}\n")
        self.runlist(name="z_valid.yml")
        self.assertEqual(self.conf, input_check.find_conf_for_root(self.root))


if __name__ == "__main__":
    unittest.main()
