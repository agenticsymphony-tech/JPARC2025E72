"""Detector-wide HDPRM review boundaries; no live calibration or Slack writes."""
import copy
import importlib.util
import math
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import numpy as np

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
from common.lib import channel_flags, fit_overrides, hodo_tuning
SPEC = importlib.util.spec_from_file_location("hodo_web_test", REPO/"calibration/mip_web/mip_web.py")
web = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(web)


class HodoReviewTests(unittest.TestCase):
    def setUp(self):
        scratch = REPO/".build"/"test_tmp"
        scratch.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        for name in ("OUTPUT_DIR", "WORK_DIR", "PARAM_DIR", "DATA_DIR"):
            patcher = patch.object(web.config, name, self.folder/name)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.app = web.HodoApp(12, "K", "KVC", "tdc")
        self.app.fingerprint = lambda: "same-source"
        self.app.gate = lambda: (_ for _ in ()).throw(ValueError("no gate"))
        self.settings = dict(parameters=[20000., 1000000., 20000.],
                             range=[900000., 1100000.], function="gaussian", range_mode="fixed")
        self.result = dict(success=True, status=0, covariance=3, ndf=20,
                           curve=[[990000., 5.], [1000000., 10.]], rebin=1,
                           function="gaussian", parameters=self.settings["parameters"],
                           range=self.settings["range"], origin="test")
        self.configure(self.app)

    def configure(self, app):
        app.fingerprint = self.app.fingerprint
        app.gate = self.app.gate
        app.bounds = lambda key: [0., 2000000.] if app.quantity == "tdc" else [0., 4096.]
        app.execute_preview = lambda *a, **k: copy.deepcopy(self.result)
        app.automatic = lambda *a: copy.deepcopy(self.result)
        return app

    def request(self, key="kvc-5-s-tdc", **extra):
        return dict(fingerprint="same-source", key=key, **extra)

    def staged(self, key="kvc-5-s-tdc"):
        result = self.app.fit(self.request(key, settings=self.settings))
        return self.app.stage(self.request(key, receipt=result["receipt"]))

    def flag(self, channel, source="auto"):
        return channel_flags.append_flag(12, family="hodo", mode="hdprm", det="KVC",
                                         channel=channel, source=source)

    def install_gate(self):
        state_path = self.app.base/"lanes/hodo/calib_dispatch_state.json"
        state = {"status": "held", "hold": {"id": "held", "step": "hodo_hdprm", "rc": 3}}
        web.write_json(state_path, state)
        self.app.gate = lambda: (state_path, state, state["hold"])

    def test_catalog_roundtrip_and_sum_channel(self):
        for detector, quantities in hodo_tuning.DETECTOR_QUANTITIES.items():
            for quantity in quantities:
                for segment, side in hodo_tuning.channels(detector, quantity):
                    key = hodo_tuning.key(detector, segment, side, quantity)
                    self.assertEqual((detector, segment, side, quantity), hodo_tuning.parse_key(key))
        self.assertEqual([(4, "U")], hodo_tuning.channels("BAC", "tdc"))
        self.assertEqual(5, len(hodo_tuning.channels("BAC", "pedestal")))
        self.assertEqual("KVC_ADC_seg5a", hodo_tuning.histogram("KVC", 5, "A", "pedestal"))
        self.assertEqual("bh2-3-u", hodo_tuning.key("BH2", 3, "U", "mip"))
        for value in ("kvc-05-s-tdc", "bac-4-d-tdc", "kvc-8-s-tdc", "bh2-0-u-mip"):
            with self.assertRaises(ValueError):
                hodo_tuning.parse_key(value)

    def test_export_particle_and_quantity_validation(self):
        line = fit_overrides.hdprm_fit_line("kvc-5-s-tdc", "K", self.settings)
        self.assertEqual(9, len(line.split()))
        self.assertTrue(line.startswith("kvc-5-s-tdc:K gaussian fixed "))
        self.assertEqual("0", line.split()[-1])
        doc = {"fit": {"KVC": {"hdprm": {"kvc-5-s-tdc": {"tdc_fit": {"K": self.settings}}}}}}
        fit_overrides.save(12, doc)
        self.assertIn(line, fit_overrides.flat_hdprm_fit_path(12).read_text())
        self.assertNotIn(":Pi", fit_overrides.flat_hdprm_fit_path(12).read_text())
        for change in (dict(parameters=[1., math.nan, 2.]), dict(function="mean"), dict(range=[4., 3.])):
            with self.assertRaises(ValueError):
                fit_overrides.hdprm_fit_line("kvc-5-s-tdc", "K", {**self.settings, **change})
        saved = fit_overrides.load(12)
        wrong = copy.deepcopy(doc)
        wrong["fit"]["KVC"]["hdprm"]["kvc-5-s-tdc"] = {"mip_fit": {"K": self.settings}}
        with self.assertRaises(ValueError):
            fit_overrides.save(12, wrong)
        self.assertEqual(saved, fit_overrides.load(12))

    def test_cross_detector_staging_is_shared_and_review_labels_are_exact(self):
        self.staged()
        other = self.configure(web.HodoApp(12, "K", "BAC", "tdc"))
        self.app.peers[("BAC", "tdc")] = other
        other.peers[("KVC", "tdc")] = self.app
        result = other.fit(self.request("bac-4-u-tdc", settings=self.settings))
        other.stage(self.request("bac-4-u-tdc", receipt=result["receipt"]))
        rows = self.app.review(self.request())["rows"]
        self.assertEqual({"KVC", "BAC"}, {row["detector"] for row in rows})
        self.assertEqual(2, len(self.app.state()["staged"]))
        self.assertEqual(other.staging_path, self.app.staging_path)

    def test_unknown_human_and_untuned_flags_block_write(self):
        self.staged()
        self.flag("KVC:seg5:tdc")
        self.flag("KVC:seg6:tdc")
        self.flag("custom-human", "human")
        self.install_gate()
        state = self.app.state()
        with patch("common.lib.calib_ops.run_dispatch") as launch:
            with self.assertRaisesRegex(ValueError, "未調整"):
                self.app.write(self.request(revision=state["revision"], hold_id="held"))
            launch.assert_not_called()
        self.assertFalse(fit_overrides.overrides_path(12).exists())
        self.assertEqual(3, len(channel_flags.open_needs_review(12)))

    def test_successful_write_resolves_exact_flags_as_refit_only(self):
        self.flag("KVC:seg5:tdc")
        current = self.staged()
        self.install_gate()
        with patch("common.lib.calib_ops.run_dispatch", return_value=(True, "accepted")) as launch:
            self.app.write(self.request(revision=current["revision"], hold_id="held"))
        launch.assert_called_once_with("retry", 12, hold_id="held", background_resume=True)
        self.assertFalse(channel_flags.open_needs_review(12))
        row = channel_flags.read_all(12)[-1]
        self.assertEqual("refit", row["resolution"])
        self.assertEqual("cleared", row["status"])
        stored = fit_overrides.load(12)["fit"]["KVC"]["hdprm"]
        self.assertEqual(["kvc-5-s-tdc"], list(stored))
        self.assertEqual(["K"], list(stored["kvc-5-s-tdc"]["tdc_fit"]))

    def test_forged_and_failed_receipt_never_clear_flags(self):
        self.flag("KVC:seg5:tdc")
        with self.assertRaises(ValueError):
            self.app.stage(self.request(receipt="invented"))
        self.result["success"] = False
        self.assertNotIn("receipt", self.app.fit(self.request(settings=self.settings)))
        self.assertEqual(1, len(channel_flags.open_needs_review(12)))

    def test_manual_production_failure_cannot_silently_keep_old_value(self):
        fit_overrides.save(12, {"fit": {"KVC": {"hdprm": {
            "kvc-5-s-tdc": {"tdc_fit": {"K": self.settings}}}}}})
        tree = {"ch": np.arange(8), "tdc_fit_valid": [[True]]*8,
                "tdc_fit_method": [["manual_gaussian"]]*8, "tdc_ok": [True]*8}
        self.assertEqual([], hodo_tuning.manual_fit_failures(12, "KVC", "K", tree))
        tree["tdc_ok"][5] = False
        self.assertEqual(["KVC:seg5:tdc"], hodo_tuning.manual_fit_failures(12, "KVC", "K", tree))
        self.assertEqual([], hodo_tuning.manual_fit_failures(12, "KVC", "Pi", tree))

    def test_qa_input_identity_is_required_without_modifying_live_results(self):
        import uproot
        source = Path(web.config.DATA_DIR)/"run00012_Hodo.root"
        source.parent.mkdir(parents=True, exist_ok=True)
        with uproot.recreate(source) as root:
            for segment in range(8):
                root[f"KVC_TDC_seg{segment}S"] = (np.ones(10), np.linspace(0., 2000000., 11))
        self.app.root = source
        self.app.hodo_group = None
        output = self.app.fit_output()
        output.parent.mkdir(parents=True, exist_ok=True)
        with uproot.recreate(output) as root:
            root["test"] = (np.ones(2), np.array([0., 1., 2.]))
        stat = source.stat()
        manifest = dict(finished_at="2026-11-28T00:00:00Z",
                        input_token=f"{source.name}:{stat.st_size}:{stat.st_mtime_ns}",
                        meta=dict(family="hodo", mode="hdprm", particle="kaon"))
        path = self.app.base/"qa_manifests/qa.json"
        web.write_json(path, manifest)
        self.assertEqual(source.resolve(), self.app.fit_input())
        row=self.app.overview(self.request(page=0))["channels"][0]
        self.assertEqual(np.linspace(0.,2000000.,11).tolist(),row["edges"])
        self.assertEqual([1.]*10,row["counts"])
        self.assertEqual(100000.,row["x"][0])
        manifest["input_token"] += "-changed"
        web.write_json(path, manifest)
        with self.assertRaisesRegex(ValueError, "一致"):
            self.app.fit_input()

    def test_preview_does_not_require_an_override_before_first_write(self):
        self.app.fit_input = lambda: Path("fixture.root")
        def preview(command, **kwargs):
            self.assertNotIn("E72_HDPRM_FIT_OVERRIDE", kwargs["env"])
            web.write_json(Path(command[7]), self.result)
            return type("Result", (), dict(returncode=0))()
        with patch.object(web.subprocess, "run", side_effect=preview):
            actual = web.HodoApp.execute_preview(self.app, "kvc-5-s-tdc")
        self.assertTrue(actual["success"])

    def test_slack_review_links_open_the_exact_detector_quantity(self):
        from common.lib import calib_approval
        self.flag("KVC:seg5:tdc")
        text = calib_approval.channel_review_context(12, "hdprm")["elements"][0]["text"]
        self.assertIn("detector=KVC&quantity=tdc&channel=kvc-5-s-tdc", text)
        self.assertIn("試fit", text)
        self.assertIn("改めて承認", text)

    def test_refit_resolution_does_not_authorize_retaining_a_bad_fit(self):
        spec = importlib.util.spec_from_file_location("hodo_update_test", REPO/"calibration/scripts/update_param.py")
        update = importlib.util.module_from_spec(spec)
        with patch.object(sys, "path", [str(REPO/"calibration/scripts"), *sys.path]):
            spec.loader.exec_module(update)
        self.flag("KVC:seg5:tdc")
        channel_flags.clear_channel(12, mode="hdprm", det="KVC", channel="KVC:seg5:tdc", resolution="refit")
        self.assertFalse(update._hdprm_channels_cleared_by_user(12, "KVC", ["KVC:seg5:tdc"]))
        channel_flags.clear_channel(12, mode="hdprm", det="KVC", channel="KVC:seg5:tdc", resolution="retain_existing")
        self.assertTrue(update._hdprm_channels_cleared_by_user(12, "KVC", ["KVC:seg5:tdc"]))

    def test_http_detector_routing_keeps_tokens_separate(self):
        import json
        import threading
        from urllib.request import Request, urlopen
        from urllib.error import HTTPError
        raw = Path(web.config.DATA_DIR)/"run00012_Hodo.root"
        raw.parent.mkdir(parents=True, exist_ok=True)
        raw.write_bytes(b"fixture")
        portal = web.Portal()
        kquery = dict(run=["12"], particle=["K"], mode=["hdprm"], detector=["KVC"], quantity=["tdc"])
        bquery = {**kquery, "detector": ["BAC"], "quantity": ["pedestal"]}
        kvc, bac = portal.resolve(kquery), portal.resolve(bquery)
        self.configure(kvc)
        self.configure(bac)
        self.assertNotEqual(kvc.token, bac.token)
        server = web.ThreadingHTTPServer(("127.0.0.1", 0), web.handler(portal=portal))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            endpoint = f"http://127.0.0.1:{server.server_port}"
            query = "?run=12&particle=K&mode=hdprm&detector=KVC&quantity=tdc"
            with urlopen(endpoint+"/"+query) as response:
                html = response.read().decode()
            self.assertIn("id=\"detector\"", html)
            self.assertNotIn("__DETECTOR__", html)
            self.assertNotIn("__QUANTITY__", html)
            body = json.dumps(self.request(settings=self.settings)).encode()
            wrong = Request(endpoint+"/fit"+query, data=body,
                            headers={"Content-Type":"application/json","X-MIP-Token":bac.token})
            with self.assertRaises(HTTPError) as rejected:
                urlopen(wrong)
            self.assertEqual(403, rejected.exception.code)
            right = Request(endpoint+"/fit"+query, data=body,
                            headers={"Content-Type":"application/json","X-MIP-Token":kvc.token})
            with urlopen(right) as response:
                self.assertTrue(json.loads(response.read())["success"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_required_t0_failures_do_not_accept_a_numeric_optimizer_success(self):
        tree = dict(ch=[0,1], valid=[False,True], success=[False,True],
                    method=["gaussian","moments"], fit_required=[True,False])
        self.assertEqual(["BH2:seg0:T0"], hodo_tuning.t0_fit_failures(12,"K",tree))
        tree["fit_required"] = [False,False]
        self.assertEqual([], hodo_tuning.t0_fit_failures(12,"K",tree))

    def test_saved_manual_t0_requires_a_successful_matching_result(self):
        settings = dict(parameters=[100.,0.,.2],range=[-.5,.5],
                        function="gaussian",range_mode="fixed")
        fit_overrides.save(12, {"fit":{"BH2":{"t0":{"bh2-3-t0":{"gaussian_fit":{"K":settings}}}}}})
        self.assertEqual(["BH2:seg3:T0"], hodo_tuning.t0_fit_failures(12,"K",{}))
        self.assertEqual([], hodo_tuning.t0_fit_failures(12,"Pi",{}))
        tree = dict(ch=[3],valid=[True],success=[True],method=["gaussian"])
        self.assertEqual([], hodo_tuning.t0_fit_failures(12,"K",tree))

    def test_t0_collector_blocks_all_writes_but_keeps_failed_result_for_qa(self):
        import uproot
        from types import SimpleNamespace
        spec = importlib.util.spec_from_file_location("t0_collect_test", REPO/"calibration/scripts/update_param.py")
        update = importlib.util.module_from_spec(spec)
        with patch.object(sys,"path",[str(REPO/"calibration/scripts"),*sys.path]):
            spec.loader.exec_module(update)
        result = self.folder/"failed_t0.root"
        with uproot.recreate(result) as root:
            tree = root.mktree("t0_fit", {"ch":"int32","valid":"bool","success":"bool",
                                        "method":"string","fit_required":"bool"})
            tree.extend(dict(ch=np.array([0],dtype=np.int32),
                             valid=np.array([False]),success=np.array([False]),
                             method=["gaussian"],fit_required=np.array([True])))
        args = SimpleNamespace(run=12,suffix="K")
        with patch.object(update,"fresh_outputs",return_value={"T0_Offset":result}), \
             patch.object(update,"decode",return_value=self.folder/"input.root"), \
             patch.object(update.update_hdprm,"make_t0_offset_dictdata") as prepare:
            data, states = update.collect_t0(args,None)
        self.assertEqual({},data)
        self.assertEqual([update.conv.SETTLED],states)
        prepare.assert_not_called()
        self.assertTrue(result.is_file())
        self.assertIn("write_blocked",update.calib_anomaly.read_check_reason(12))

    def test_requested_manual_row_cannot_disappear_after_quality_filtering(self):
        mip = dict(parameters=[12000.,300.,30.,0.],range=[200.,400.],
                   function="gaussian",range_mode="fixed")
        fit_overrides.save(12, {"fit":{"BH2":{"hdprm":{"bh2-3-u":{"mip_fit":{"K":mip}}}},
                                           "T1":{"hdprm":{"t1-0-u":{"mip_left":123}}}}})
        # A valid MIP cannot be written if its prerequisite pedestal was rejected.
        self.assertEqual(["BH2:seg3:U:mip"],
                         hodo_tuning.missing_manual_updates(12,"BH2","K",{"3-0-3-1-0":[0.,1.]}))
        self.assertEqual([],hodo_tuning.missing_manual_updates(12,"BH2","K",{"3-0-3-0-0":[100.,200.]}))
        self.assertEqual({},hodo_tuning.manual_targets(12,"T1","K"))

    def test_locked_staged_target_cannot_write_or_clear_its_review_flag(self):
        self.flag("KVC:seg5:tdc")
        fit_overrides.save(12, {"calib_locks":{"KVC":{"hdprm":["6-0-5-1-4"]}}})
        current = self.staged()
        self.install_gate()
        with patch("common.lib.calib_ops.run_dispatch") as launch:
            with self.assertRaisesRegex(ValueError,"固定"):
                self.app.write(self.request(revision=current["revision"],hold_id="held"))
            launch.assert_not_called()
        self.assertEqual(1,len(channel_flags.open_needs_review(12)))
        self.assertNotIn("KVC",fit_overrides.load(12).get("fit",{}))
        self.assertEqual("4-0-4-1-0",hodo_tuning.parameter_key("bac-4-u-tdc"))
        self.assertEqual("3-0-3-1-2",hodo_tuning.parameter_key("bh2-3-t0",mode="t0"))

    def test_saved_locked_preferences_preserve_other_channel_progress(self):
        fit_overrides.save(12, {"fit":{"KVC":{"hdprm":{"kvc-5-s-tdc":{"tdc_fit":{"K":self.settings}}}}},
                                "calib_locks":{"KVC":{"hdprm":["6-0-5-1-4"]},
                                               "BH2":{"t0":["3-0-3-1-2"]}}})
        self.assertEqual([],hodo_tuning.manual_fit_failures(12,"KVC","K",{"ch":[]}))
        self.assertEqual([],hodo_tuning.missing_manual_updates(12,"KVC","K",{}))
        self.assertEqual([],hodo_tuning.t0_fit_failures(12,"K",
            dict(ch=[3],fit_required=[True],valid=[False],success=[False],method=["gaussian"])))

    def test_lock_added_during_replay_cannot_report_requested_change_done(self):
        self.staged()
        doc = self.app.document()
        path = self.app.base/"lanes/hodo/calib_dispatch_state.json"
        doc["job"] = dict(status="running",state_path=str(path),hold_id="old",started_at=0)
        web.write_json(self.app.staging_path,doc)
        fit_overrides.set_calib_lock(12,"KVC","6-0-5-1-4",True)
        web.write_json(path,dict(status="held",hold=dict(id="new",step="hodo_hdprm",rc=0)))
        current = self.app.document()
        self.assertEqual("failed",current["job"]["status"])
        self.assertIn("固定",current["job"]["message"])

    def test_skip_ratio_excludes_only_explicitly_retained_rows(self):
        import uproot
        from types import SimpleNamespace
        spec=importlib.util.spec_from_file_location("locked_skip_test",REPO/"calibration/scripts/update_param.py")
        update=importlib.util.module_from_spec(spec)
        with patch.object(sys,"path",[str(REPO/"calibration/scripts"),*sys.path]):
            spec.loader.exec_module(update)
        path=self.folder/"locked_kvc.root"
        with uproot.recreate(path) as root:
            tree=root.mktree("tree",{"ch":"int32","tdc_ok":"bool"})
            tree.extend({"ch":np.arange(8,dtype=np.int32),"tdc_ok":np.array([False,False]+[True]*6)})
        fit_overrides.set_calib_lock(12,"KVC","6-0-0-1-4",True)
        with patch.object(update.calib_anomaly,"decide_ratio",return_value=None) as decide:
            self.assertIsNone(update._hdprm_skip_anomaly(SimpleNamespace(run=12),"KVC",path))
        self.assertEqual((1,7),decide.call_args.args[1:3])
        self.assertEqual(["KVC:seg1:tdc"],decide.call_args.args[4])

    def test_bad_legacy_fit_keys_fail_before_export(self):
        mip=dict(parameters=[12000.,300.,30.,0.],range=[200.,400.],
                 function="gaussian",range_mode="fixed")
        for key in ("bh2-99-u","bh2-3-x","t1-0-u-mip"):
            with self.assertRaises(ValueError):
                fit_overrides.mip_fit_line(key,"K",mip)
        for key in ("bh2-99-t0","bh2-3-u","unknown"):
            with self.assertRaises(ValueError):
                fit_overrides.t0_fit_line(key,"K",self.settings)

    def test_declared_channels_and_automatic_settings_are_public(self):
        state = self.app.state()
        self.assertEqual(8, len(state["channel_keys"]))
        edited = self.app.edit(self.request())
        self.assertEqual("fixed", edited["automatic_initial"]["range_mode"])
        self.assertEqual("KVC", edited["detector"])
        self.assertEqual(3, edited["parameter_count"])


if __name__ == "__main__":
    unittest.main()
