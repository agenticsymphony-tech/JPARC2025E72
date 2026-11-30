"""Shared Hodo windows write atomically to members from the representative UI."""
import json
import sys
import threading
import unittest
import urllib.request
from unittest.mock import patch
import test_phc_adaptive as fixture
from common.lib.param import ParamFile
from common.lib import calib_runlist, config

REPO = fixture.REPO
sys.path.insert(0, str(REPO / "calibration/tdc_window_web"))
import tdc_window_web as web


class SharedTdcWindowTests(unittest.TestCase):
    def setUp(self):
        fixture.AdaptivePhcTests.setUp(self)
        for name, value in (("USER_DIR", config.PARAM_DIR/"USER"/config.SUB_DIR), ("TRIAL_DIR", self.root/"trial"),
                            ("BACKUP_BASE", self.root/"backup")):
            override = patch.object(web, name, value)
            override.start()
            self.addCleanup(override.stop)
        self.runs = list(range(2208, 2214))
        self.group = {"runs": self.runs, "representative_run": 2208, "name": "six_runs"}
        override = patch.object(web.hodo_group, "group_for_run",
                                side_effect=lambda run: self.group if run in self.runs else None)
        override.start()
        self.addCleanup(override.stop)
        for run in self.runs:
            self.seed(run)
        self.request = {"det": "BHT", "lo": 10, "hi": 90, "sep": 45}

    def seed(self, run):
        path = web.real_param(run)
        path.parent.mkdir(parents=True, exist_ok=True)
        extra = "".join(f"{key} 0 100\n" for key in calib_runlist.HODO_TDC_KEYS
                        if key not in ("BHT_TDC", "BHT_TDC_Pi", "BHT_TDC_K"))
        path.write_text(f"# run-specific fields\nBHT_TDC 0 100\nBHT_TDC_Pi 0 50\nBHT_TDC_K 50 100\nOther {run}\n"+extra)

    def originals(self):
        return {run: web.real_param(run).read_bytes() for run in self.runs}

    def test_representative_save_updates_all_members_and_retains_other_fields(self):
        backups = {}
        result = web.write_window(2208, True, backups, self.request)
        self.assertEqual(self.runs, result["runs"])
        self.assertEqual(18, result["updated_rows"])
        for run in self.runs:
            values = ParamFile(web.real_param(run)).get_data_dict()
            self.assertEqual(["10", "90"], values["BHT_TDC"])
            self.assertEqual(["45", "90"], values["BHT_TDC_K"])
            self.assertEqual([str(run)], values["Other"])
            self.assertTrue((fixture.Path(backups[run])/web.real_param(run).name).exists())

    def test_saved_windows_pass_the_group_resume_consistency_check(self):
        web.write_window(2208, True, {}, self.request)
        self.assertEqual([], web.hodo_group.prepare_group_user_params(self.group))

    def test_nonrepresentative_cannot_save_shared_values(self):
        before = self.originals()
        with self.assertRaisesRegex(ValueError, "02208"):
            web.write_window(2209, True, {}, self.request)
        self.assertEqual(before, self.originals())

    def test_missing_key_in_any_member_rejects_every_write(self):
        path = web.real_param(2210)
        path.write_text(path.read_text().replace("BHT_TDC_K 50 100\n", ""))
        before = self.originals()
        with self.assertRaisesRegex(ValueError, "missing"):
            web.write_window(2208, True, {}, self.request)
        self.assertEqual(before, self.originals())

    def test_partial_publication_failure_rolls_back_members(self):
        before = self.originals()
        atomic = web._write_text_atomic
        calls = []
        def fail_second(path, text):
            calls.append(path)
            if len(calls) == 2:
                raise OSError("simulated publication failure")
            atomic(path, text)
        with patch.object(web, "_write_text_atomic", side_effect=fail_second):
            with self.assertRaisesRegex(OSError, "simulated"):
                web.write_window(2208, True, {}, self.request)
        self.assertEqual(before, self.originals())

    def test_trial_group_write_preserves_all_live_userparams(self):
        before = self.originals()
        result = web.write_window(2208, False, {}, self.request)
        self.assertEqual(before, self.originals())
        self.assertEqual(6, len(result["targets"]))
        for run in self.runs:
            self.assertEqual(["10", "90"], ParamFile(web.target_param(run, False)).get_data_dict()["BHT_TDC"])

    def test_single_run_still_updates_only_itself(self):
        self.seed(2300)
        before = self.originals()
        result = web.write_window(2300, True, {}, self.request)
        self.assertIsNone(result["group"])
        self.assertEqual([2300], result["runs"])
        self.assertEqual(3, result["updated_rows"])
        self.assertEqual(before, self.originals())

    def test_invalid_range_and_nonfinite_values_do_not_write(self):
        before = self.originals()
        for changes in ({"lo": 20, "hi": 20}, {"sep": 1000}, {"lo": float("nan")},
                        {"hi": float("inf")}, {"det": "unknown"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                web.write_window(2208, True, {}, dict(self.request, **changes))
        self.assertEqual(before, self.originals())

    def test_representative_uses_merged_root(self):
        merged = self.root/"merged.root"
        merged.write_bytes(b"merged")
        with patch.object(web.hodo_group, "resolve_representative_input", return_value=(merged, self.group)):
            self.assertEqual(merged, web.hodo_root(2208))

    def test_initial_window_preview_uses_completed_representative_until_merge_is_ready(self):
        data_dir = self.root/"data"
        data_dir.mkdir()
        representative = data_dir/"run02208_Hodo.root"
        representative.write_bytes(b"initial-root")
        merged = self.root/"not-yet-merged.root"
        with patch.object(config, "DATA_DIR", data_dir), \
             patch.object(web.hodo_group, "resolve_representative_input", return_value=(merged, self.group)), \
             patch.object(web, "load_run", return_value={}):
            self.assertEqual(representative, web.hodo_root(2208))
            data = web.App(2208, False).data(2208)
        self.assertEqual("representative", data["input_scope"])
        self.assertEqual(self.runs, data["write_runs"])

    def test_data_exposes_write_scope_and_refreshes_changed_root(self):
        merged = self.root/"merged.root"
        merged.write_bytes(b"root")
        app = web.App(2208, False)
        with patch.object(web, "hodo_root", return_value=merged), \
             patch.object(web, "load_run", return_value={}) as loader:
            first = app.data(2208)
            app.data(2208)
            merged.write_bytes(b"new-root-content")
            second = app.data(2208)
        self.assertEqual(self.runs, first["write_runs"])
        self.assertEqual("six_runs", second["group"])
        self.assertEqual(2, loader.call_count)

    def test_invalid_http_requests_return_json_errors_without_parameter_changes(self):
        before = self.originals()
        app = web.App(2208, True)
        server = web.ThreadingHTTPServer(("127.0.0.1", 0), web.make_handler(app, "test"))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/write"
            for body in (b"{", json.dumps(dict(self.request, run=2209)).encode(),
                         json.dumps(dict(self.request, run=2208, hi=float("nan"))).encode()):
                request = urllib.request.Request(url, data=body, method="POST")
                with urllib.request.urlopen(request, timeout=5) as response:
                    result = json.load(response)
                self.assertIn("error", result)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)
        self.assertEqual(before, self.originals())


if __name__ == "__main__":
    unittest.main()
