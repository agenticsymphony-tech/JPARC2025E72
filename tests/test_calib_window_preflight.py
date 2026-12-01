"""A shared batch must configure windows before any independent DC lane starts."""
import unittest
from unittest.mock import patch
import test_phc_adaptive as fixture
import calib


class GroupWindowPreflightTests(unittest.TestCase):
    setUp = fixture.AdaptivePhcTests.setUp

    def prepare(self):
        self.path = self.root/"six.yml"
        self.path.write_text("HODO_GROUP:\n  runs: [2208, 2209]\n  representative_run: 2208\n"
            "  calib_particle: kaon\nDEFAULT:\n  hodo: true\n  d5: true\n  local: true\n"
            "  calib_particle: kaon\n  momentum: 0.735\nRUN:\n  2208: {}\n  2209: {}\n")

    def test_unset_windows_only_prepare_representative_and_do_not_launch_pool(self):
        self.prepare()
        with patch.object(calib.hodo_group, "prepare_group_user_params", return_value=[]), \
             patch.object(calib.calib_runlist, "tdc_windows_ready", return_value=(False, None, "template")), \
             patch.object(calib.hodo_btof_monitor, "hodo_root", return_value=self.root/"absent.root"), \
             patch.object(calib, "do_init", side_effect=SystemExit(0)) as initialize, \
             patch.object(calib.calib_runlist, "announce_tdc_window"), \
             patch.object(calib.calib_list, "run_caliblist_pool") as pool:
            with self.assertRaises(SystemExit) as done:
                calib.do_list(self.path)
        self.assertEqual(3, done.exception.code)
        initialize.assert_called_once_with(2208, local=True)
        pool.assert_not_called()


    def test_initial_decode_failure_is_not_reported_as_window_ready(self):
        self.prepare()
        with patch.object(calib.hodo_group, "prepare_group_user_params", return_value=[]), \
             patch.object(calib.calib_runlist, "tdc_windows_ready", return_value=(False, None, "template")), \
             patch.object(calib.hodo_btof_monitor, "hodo_root", return_value=self.root/"absent.root"), \
             patch.object(calib, "do_init", side_effect=SystemExit(1)), \
             patch.object(calib.calib_runlist, "announce_tdc_window") as announce, \
             patch.object(calib.calib_list, "run_caliblist_pool") as pool:
            with self.assertRaises(SystemExit) as done:
                calib.do_list(self.path)
        self.assertEqual(1, done.exception.code)
        announce.assert_not_called()
        pool.assert_not_called()

    def test_existing_initial_root_is_not_decoded_again_while_waiting_for_window(self):
        self.prepare()
        root = self.root/"ready.root"
        root.write_bytes(b"root")
        with patch.object(calib.hodo_group, "prepare_group_user_params", return_value=[]), \
             patch.object(calib.calib_runlist, "tdc_windows_ready", return_value=(False, None, "template")), \
             patch.object(calib.hodo_btof_monitor, "hodo_root", return_value=root), \
             patch.object(calib, "do_init") as initialize, \
             patch.object(calib.calib_runlist, "announce_tdc_window"), \
             patch.object(calib.calib_list, "run_caliblist_pool") as pool:
            with self.assertRaises(SystemExit):
                calib.do_list(self.path)
        initialize.assert_not_called()
        pool.assert_not_called()

    def test_dry_run_does_not_initialize_or_write_parameters(self):
        self.prepare()
        with patch.object(calib.hodo_group, "prepare_group_user_params") as prepare, \
             patch.object(calib, "do_init") as initialize, \
             patch.object(calib.calib_list, "run_caliblist_pool", return_value=(0, [])):
            with self.assertRaises(SystemExit) as done:
                calib.do_list(self.path, cli_dry=True)
        self.assertEqual(0, done.exception.code)
        prepare.assert_not_called()
        initialize.assert_not_called()


if __name__ == "__main__":
    unittest.main()
