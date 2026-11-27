"""Recovery boundaries: no live calibration, Slack, or ledger operations."""
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import test_mip_web as fixtures
import test_calib_slack_parallel as parallel
from common.lib import calib_lanes, calib_ops
web = fixtures.web


class WebRecoveryTests(unittest.TestCase):
    setUp = fixtures.MipWebTests.setUp
    staged = fixtures.MipWebTests.staged
    install_gate = fixtures.MipWebTests.install_gate

    def job(self, state=None, **extra):
        self.staged()
        path, hold = self.install_gate()
        doc = self.app.document()
        doc["job"] = dict(status="running", hold_id=hold["id"], state_path=str(path),
                          started_at=1., **extra)
        web.write_json(self.app.staging_path, doc)
        if state is not None:
            web.write_json(path, state)
        return path

    def test_missing_state_eventually_unblocks_web_without_spawning(self):
        path=self.job()
        path.unlink()
        with patch.object(web.time,"time",return_value=100.), patch.object(calib_ops,"run_dispatch") as launch:
            self.assertEqual("running",self.app.state()["job"]["status"])
            launch.assert_not_called()
        with patch.object(web.time,"time",return_value=221.):
            self.assertEqual("failed",self.app.state()["job"]["status"])
        self.assertFalse(path.exists())

    def test_transient_missing_state_can_recover_to_real_new_qa(self):
        path=self.job()
        path.unlink()
        with patch.object(web.time,"time",return_value=100.):
            self.app.state()
        web.write_json(path,dict(status="held",hold=dict(id="new",step="hodo_hdprm",rc=0)))
        with patch.object(web.time,"time",return_value=105.):
            result=self.app.state()
        self.assertEqual("done",result["job"]["status"])
        self.assertNotIn("state_error_at",result["job"])

    def test_broken_state_shapes_are_reported_and_time_out(self):
        for index,content in enumerate(("{broken","[]",'{"status":"running","hold":[]}','{"status":"unknown"}')):
            with self.subTest(content=content):
                self.app.cache.clear()
                self.app.staging_path.unlink(missing_ok=True)
                path=self.job()
                path.write_text(content)
                with patch.object(web.time,"time",return_value=100.):
                    self.assertEqual("running",self.app.document()["job"]["status"])
                with patch.object(web.time,"time",return_value=221.):
                    self.assertEqual("failed",self.app.document()["job"]["status"])

    def test_stop_on_original_hold_is_immediate_failure(self):
        self.job(dict(status="held",hold=dict(id="hold-1",decision="stop",step="hodo_hdprm",rc=0)))
        self.assertEqual("failed",self.app.state()["job"]["status"])

    def test_dead_local_worker_is_not_infinite_running_or_restarted(self):
        owner=calib_lanes.process_identity()
        owner["start_ticks"]=str(int(owner["start_ticks"])+1)
        self.job(dict(status="running",step="hodo_hdprm",worker=owner))
        with patch.object(calib_ops,"run_dispatch") as launch:
            current=self.app.state()
        self.assertEqual("failed",current["job"]["status"])
        self.assertIn("worker",current["job"]["message"])
        launch.assert_not_called()

    def test_live_and_remote_workers_do_not_time_out_by_duration(self):
        for identity in (calib_lanes.process_identity(),{"host":"another-node","pid":1,"start_ticks":"1"}):
            with self.subTest(identity=identity):
                self.app.staging_path.unlink(missing_ok=True)
                self.job(dict(status="running",step="hodo_hdprm",worker=identity))
                self.assertEqual("running",self.app.state()["job"]["status"])

    def test_web_restart_recovers_persisted_receipt_without_resending_write(self):
        path=self.job()
        restored=web.App(12)
        restored.fingerprint=self.app.fingerprint
        restored.gate=self.app.gate
        web.write_json(path,dict(status="held",hold=dict(id="new",step="hodo_hdprm",rc=0)))
        with patch.object(calib_ops,"run_dispatch") as launch:
            self.assertEqual("done",restored.state()["job"]["status"])
        launch.assert_not_called()

    def test_preparation_receipt_exists_before_settings_are_modified(self):
        staged=self.staged()
        self.install_gate()
        original=web.fit_overrides.save
        def save(run,overrides):
            job=web.read_json(self.app.staging_path)["job"]
            self.assertEqual("saving",job["phase"])
            self.assertFalse(job["settings_saved"])
            return original(run,overrides)
        with patch.object(web.fit_overrides,"save",side_effect=save), patch.object(calib_ops,"run_dispatch",return_value=(True,"accepted")):
            result=self.app.write({**self.request,"revision":staged["revision"],"hold_id":"hold-1"})
        self.assertTrue(result["job"]["settings_saved"])

    def test_save_failure_never_starts_replay_or_claims_settings_saved(self):
        staged=self.staged()
        self.install_gate()
        with patch.object(web.fit_overrides,"save",side_effect=OSError("disk unavailable")), patch.object(calib_ops,"run_dispatch") as launch:
            result=self.app.write({**self.request,"revision":staged["revision"],"hold_id":"hold-1"})
        self.assertEqual("failed",result["job"]["status"])
        self.assertFalse(result["job"]["settings_saved"])
        launch.assert_not_called()
        self.assertFalse(web.fit_overrides.overrides_path(12).exists())

    def test_crash_before_saving_preserves_staged_work_for_explicit_retry(self):
        self.job(phase="saving",settings_saved=False)
        current=self.app.state()
        self.assertEqual("failed",current["job"]["status"])
        self.assertIn("bh2-3-u",current["staged"])
        self.assertFalse(web.fit_overrides.overrides_path(12).exists())

    def test_lost_reply_cannot_launch_duplicate_write(self):
        staged=self.staged()
        self.install_gate()
        request={**self.request,"revision":staged["revision"],"hold_id":"hold-1"}
        with patch.object(calib_ops,"run_dispatch",return_value=(True,"accepted")) as launch:
            self.app.write(request)  # Simulate discarding this HTTP response.
            with self.assertRaisesRegex(ValueError,"再実行中"):
                self.app.write(request)
        launch.assert_called_once()


    def test_legacy_running_state_uses_worker_bound_at_write(self):
        self.job(dict(status="running",step="hodo_hdprm"))
        doc=web.read_json(self.app.staging_path)
        owner=calib_lanes.process_identity()
        owner["start_ticks"]=str(int(owner["start_ticks"])+1)
        doc["job"]["worker"]=owner
        web.write_json(self.app.staging_path,doc)
        self.assertEqual("failed",self.app.state()["job"]["status"])

    def test_transient_unreadable_remote_heartbeat_gets_recovery_grace(self):
        heartbeat=Path(web.config.OUTPUT_DIR)/"calib/run00012/worker_heartbeat.json"
        owner=dict(host="another-node",pid=42,start_ticks="123",heartbeat=str(heartbeat))
        self.job(dict(status="running",step="hodo_hdprm",worker=owner))
        with patch.object(web.time,"time",return_value=100.):
            self.assertEqual("running",self.app.state()["job"]["status"])
        web.write_json(heartbeat,dict(owner=owner,status="active",epoch=105.))
        with patch.object(web.time,"time",return_value=105.):
            result=self.app.state()
        self.assertEqual("running",result["job"]["status"])
        self.assertNotIn("heartbeat_error_at",result["job"])
        self.assertIn("復旧",result["job"]["message"])

    def test_remote_heartbeat_loss_unblocks_web_without_claiming_process_death(self):
        heartbeat=Path(web.config.OUTPUT_DIR)/"calib/run00012/lanes/hodo/worker_heartbeat.json"
        owner=dict(host="another-node",pid=42,start_ticks="123",heartbeat=str(heartbeat))
        path=self.job(dict(status="running",step="hodo_hdprm",worker=owner))
        before=path.read_bytes()
        web.write_json(heartbeat,dict(owner=owner,status="active",epoch=100.))
        with patch.object(web.time,"time",return_value=150.):
            self.assertEqual("running",self.app.state()["job"]["status"])
        with patch.object(web.time,"time",return_value=221.), patch.object(calib_ops,"run_dispatch") as launch:
            result=self.app.state()
        self.assertEqual("failed",result["job"]["status"])
        self.assertIn("断定せず",result["job"]["message"])
        launch.assert_not_called()
        self.assertEqual(before,path.read_bytes())


class HeartbeatTests(unittest.TestCase):
    setUp=fixtures.MipWebTests.setUp

    def test_pulse_continues_while_work_blocks_and_stops_on_exit(self):
        import threading
        path=calib_lanes.worker_heartbeat_path(12)
        @calib_lanes.with_worker_heartbeat
        def work(cfg,dry_run):
            first=json.loads(path.read_text())
            self.assertEqual("active",first["status"])
            threading.Event().wait(10.5)
            latest=json.loads(path.read_text())
            self.assertGreater(latest["epoch"],first["epoch"])
            return 42
        self.assertEqual(42,work({"run":12},False))
        self.assertEqual("stopped",json.loads(path.read_text())["status"])

    def test_exception_closes_heartbeat_and_dry_run_has_no_file(self):
        @calib_lanes.with_worker_heartbeat
        def work(cfg,dry_run):
            if not dry_run:
                raise RuntimeError("fixture child error")
            return 7
        self.assertEqual(7,work({"run":13},True))
        self.assertFalse(calib_lanes.worker_heartbeat_path(13).exists())
        with self.assertRaisesRegex(RuntimeError,"fixture child"):
            work({"run":12},False)
        self.assertEqual("stopped",json.loads(calib_lanes.worker_heartbeat_path(12).read_text())["status"])


class WorkerIdentityTests(unittest.TestCase):
    setUp=fixtures.MipWebTests.setUp

    def test_legacy_waiter_is_bound_only_to_its_matching_run(self):
        root=Path(self.directory.name)
        script=root/"calib_dispatch.py"
        script.write_text("import time; time.sleep(10)")
        session=root/"run00012"/"session.yml"
        proc=subprocess.Popen([sys.executable,str(script),str(session)])
        try:
            state=dict(gate_waiter=True,gate_waiter_pid=proc.pid)
            # Wait for exec to replace the forked test interpreter.
            import threading
            for _ in range(50):
                owner=calib_lanes.waiter_identity(state,12)
                if owner:break
                threading.Event().wait(.01)
            self.assertIsNotNone(owner)
            self.assertEqual("alive",calib_lanes.process_status(owner))
            self.assertIsNone(calib_lanes.waiter_identity(state,13))
        finally:
            proc.terminate()
            proc.wait(timeout=5)
        self.assertEqual("dead",calib_lanes.process_status(owner))

    def test_pid_reuse_is_dead_but_foreign_or_missing_identity_is_unknown(self):
        identity=calib_lanes.process_identity()
        self.assertEqual("alive",calib_lanes.process_status(identity))
        changed={**identity,"start_ticks":str(int(identity["start_ticks"])+1)}
        self.assertEqual("dead",calib_lanes.process_status(changed))
        self.assertEqual("unknown",calib_lanes.process_status({**changed,"host":"another-node"}))
        self.assertEqual("unknown",calib_lanes.process_status({"pid":os.getpid()}))

    def test_real_child_exit_is_detected(self):
        proc=subprocess.Popen([sys.executable,"-c","import time; time.sleep(10)"])
        try:
            identity=calib_lanes.process_identity()
            identity.update(pid=proc.pid,start_ticks=calib_lanes._process_snapshot(proc.pid)[1])
            self.assertEqual("alive",calib_lanes.process_status(identity))
        finally:
            proc.terminate()
            proc.wait(timeout=5)
        self.assertEqual("dead",calib_lanes.process_status(identity))


class WaiterRecoveryTests(unittest.TestCase):
    setUp=parallel.ParallelSlackTests.setUp
    lane_hold=parallel.ParallelSlackTests.lane_hold

    def test_explicit_retry_replaces_provably_dead_waiter_only_in_target_lane(self):
        path=self.lane_hold(True)
        state=json.loads(path.read_text())
        owner=calib_lanes.process_identity()
        owner["start_ticks"]=str(int(owner["start_ticks"])+1)
        state.update(gate_waiter_owner=owner,gate_waiter_pid=owner["pid"])
        web.write_json(path,state)
        with patch.object(calib_ops.subprocess,"Popen",return_value=type("P",(),dict(pid=42))()) as spawn:
            ok,message=calib_ops.run_dispatch("retry",2977,hold_id="phc-hold")
        self.assertTrue(ok,message)
        self.assertEqual(["--lane","hodo"],spawn.call_args.args[0][-2:])
        final=json.loads(path.read_text())
        self.assertFalse(final.get("gate_waiter"))
        self.assertEqual("refit",final["hold"]["decision"])

    def test_explicit_retry_keeps_live_waiter_and_does_not_spawn(self):
        path=self.lane_hold(True)
        state=json.loads(path.read_text())
        state["gate_waiter_owner"]=calib_lanes.process_identity()
        web.write_json(path,state)
        with patch.object(calib_ops.subprocess,"Popen") as spawn:
            ok,message=calib_ops.run_dispatch("retry",2977,hold_id="phc-hold")
        self.assertTrue(ok,message)
        spawn.assert_not_called()

    def test_cli_continue_restarts_only_after_dead_waiter_decision(self):
        path=self.lane_hold(True)
        state=json.loads(path.read_text())
        owner=calib_lanes.process_identity()
        owner["start_ticks"]=str(int(owner["start_ticks"])+1)
        state["gate_waiter_owner"]=owner
        web.write_json(path,state)
        with patch.object(parallel.cd,"do_resume") as resume:
            parallel.calib._resume_held_lane({"run":2977},"hodo",False)
        resume.assert_called_once_with({"run":2977},False,lane="hodo")
