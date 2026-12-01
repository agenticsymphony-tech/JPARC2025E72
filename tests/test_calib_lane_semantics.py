"""Lane attach scope, Stop≠done, awaiting→deps, single-lane approve."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]


class LaneSemanticsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if str(REPO) not in sys.path:
            sys.path.insert(0, str(REPO))
        scripts = str(REPO / "calibration" / "scripts")
        if scripts not in sys.path:
            sys.path.insert(0, scripts)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name) / "out"
        self.out.mkdir()
        from common.lib import config

        self.cfg_mod = config
        self._old = config.OUTPUT_DIR
        config.OUTPUT_DIR = self.out
        import calib_dispatch as cd  # noqa: WPS433

        self.cd = cd

    def tearDown(self):
        self.cfg_mod.OUTPUT_DIR = self._old

    def _write_lane(self, run, lane, payload):
        path = self.cd.state_path(run, lane=lane)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, indent=2) + "\n")

    def test_do_attach_skips_stopped_starts_only_want(self):
        run = 11
        self._write_lane(run, "bcin", {
            "status": "stopped", "finished": False, "run": run,
        })
        self._write_lane(run, "bcout", {
            "status": "held", "finished": False, "run": run,
            "hold": {"decision": None, "id": "abc"},
        })
        cfg = {
            "run": run,
            "steps": [
                "hodo_hdprm",
                "dc_t0",
                {"dc_t0": {"bcin": True}},
            ],
            "session": {},
            "kaon": True,
            "local": True,
            "auto": False,
            "force": False,
            "max_iter": 10,
        }
        with mock.patch.object(
            self.cd, "run_lane_coordinator",
        ) as coord, mock.patch.object(
            self.cd, "_ensure_slack_bot_for_gates",
        ):
            self.cd.do_attach(cfg, dry_run=True, want_lanes=["hodo"])
        coord.assert_called_once()
        _args, kwargs = coord.call_args
        to_run = _args[2]
        self.assertEqual(list(to_run), ["hodo"])

    def test_wait_external_requires_both_approvals(self):
        run = 12
        self.cd.write_state(run, {
            "status": "running",
            "mode": "lane_coordinator",
            "lanes": {"bcin": "done", "bcout": "done"},
        }, lane="")
        for lane in ("bcin", "bcout"):
            self._write_lane(run, lane, {
                "status": "awaiting_final_approval",
                "finished": True,
                "run": run,
            })

        poll_count = 0

        def approve_one_lane(_seconds):
            nonlocal poll_count
            poll_count += 1
            lane = "bcout" if poll_count == 1 else "bcin"
            self._write_lane(run, lane, {
                "status": "approved",
                "finished": True,
                "run": run,
            })

        with mock.patch.object(self.cd.time, "sleep", side_effect=approve_one_lane):
            self.cd.wait_external_dc_done(
                run,
                {"bcin": ["dc_t0"], "bcout": ["dc_t0"]},
                dry_run=False,
                poll_s=0.01,
            )
        self.assertEqual(poll_count, 2)

    def test_wait_external_keeps_manual_intermediate_reviews_pending(self):
        sequence = [
            {"bcin": "held", "bcout": "running"},
            {"bcin": "awaiting_final_approval", "bcout": "held"},
            {"bcin": "approved", "bcout": "awaiting_final_approval"},
            {"bcin": "approved", "bcout": "approved"},
        ]
        with mock.patch.object(self.cd, "collect_lane_statuses", side_effect=sequence), \
             mock.patch.object(self.cd.time, "sleep") as sleep, \
             mock.patch.object(self.cd, "do_approve") as approve:
            self.cd.wait_external_dc_done(12, {}, poll_s=0.01)
        self.assertEqual(sleep.call_count, 3)
        approve.assert_not_called()

    def test_wait_external_still_exits_for_failed_or_stopped_dc(self):
        for status in ("failed", "stopped"):
            with self.subTest(status=status), \
                 mock.patch.object(self.cd, "collect_lane_statuses",
                                   return_value={"bcin": status, "bcout": "approved"}), \
                 mock.patch.object(self.cd.time, "sleep") as sleep:
                with self.assertRaises(SystemExit) as failed:
                    self.cd.wait_external_dc_done(12, {})
                self.assertEqual(failed.exception.code, 1)
                sleep.assert_not_called()

    def test_wait_external_obeys_stop_before_approvals(self):
        with mock.patch.object(self.cd, "stop_requested", return_value=True), \
             mock.patch.object(self.cd, "collect_lane_statuses",
                               return_value={"bcin": "approved", "bcout": "approved"}) as collect, \
             mock.patch.object(self.cd.time, "sleep") as sleep:
            with self.assertRaises(SystemExit) as stopped:
                self.cd.wait_external_dc_done(12, {})
            self.assertEqual(stopped.exception.code, 1)
            collect.assert_not_called()
            sleep.assert_not_called()

    def test_wait_external_auto_hold_is_still_a_blocker(self):
        with mock.patch.object(self.cd, "collect_lane_statuses",
                               return_value={"bcin": "held", "bcout": "approved"}), \
             mock.patch.object(self.cd.time, "sleep") as sleep:
            with self.assertRaises(SystemExit) as failed:
                self.cd.wait_external_dc_done(12, {}, automatic=True)
            self.assertEqual(failed.exception.code, 1)
            sleep.assert_not_called()

    def test_direct_d5_worker_requires_both_dc_approvals(self):
        run = 19
        self._write_lane(run, "bcout", {
            "status": "awaiting_final_approval", "finished": True, "run": run,
        })
        self._write_lane(run, "bcin", {
            "status": "approved", "finished": True, "run": run,
        })
        cfg = {
            "run": run, "steps": ["d5_align"], "session": {},
            "auto": False, "kaon": True, "force": False,
            "local": True, "max_iter": 10,
        }

        with mock.patch.object(self.cd.calib_lanes, "active_lane", return_value="d5"):
            with self.assertRaises(SystemExit) as caught:
                self.cd.run_steps(cfg, False, 0, [], "direct D5 worker")
        self.assertNotEqual(caught.exception.code, 0)

        self._write_lane(run, "bcout", {
            "status": "approved", "finished": True, "run": run,
        })
        with mock.patch.object(self.cd.calib_lanes, "active_lane", return_value="d5"), \
             mock.patch.object(self.cd.runner, "sh", return_value=(0, "")), \
             mock.patch.object(self.cd, "mark_awaiting_final"):
            with self.assertRaises(SystemExit) as caught:
                self.cd.run_steps(cfg, False, 0, [], "direct D5 worker")
        self.assertEqual(caught.exception.code, 0)

    def test_coordinator_starts_d5_only_after_both_approvals(self):
        run = 18
        cfg = {
            "run": run,
            "steps": ["dc_t0", {"dc_t0": {"bcin": True}}, "d5_align"],
            "session": {},
            "kaon": True,
            "local": True,
            "auto": False,
            "force": False,
            "max_iter": 10,
        }
        lane_steps = {
            "bcout": ["dc_t0"],
            "bcin": [{"dc_t0": {"bcin": True}}],
            "d5": ["d5_align"],
        }
        spawned = []

        class FakeProc:
            def poll(self):
                return 0

            def wait(self, timeout=None):
                return 0

            def terminate(self):
                return None

        def fake_spawn(_cfg, lane, _steps, _dry_run):
            spawned.append(lane)
            self._write_lane(run, lane, {
                "status": "awaiting_final_approval",
                "finished": True,
                "run": run,
            })
            if lane == "d5":
                statuses = self.cd.collect_lane_statuses(run)
                self.assertEqual(statuses.get("bcout"), "approved")
                self.assertEqual(statuses.get("bcin"), "approved")
            return FakeProc()

        poll_count = 0

        def approve_lanes(_seconds):
            nonlocal poll_count
            poll_count += 1
            if poll_count == 1:
                self._write_lane(run, "bcout", {
                    "status": "approved", "finished": True, "run": run,
                })
            elif poll_count == 2:
                self._write_lane(run, "bcin", {
                    "status": "approved", "finished": True, "run": run,
                })

        with mock.patch.object(self.cd, "spawn_lane_worker", side_effect=fake_spawn), \
             mock.patch.object(self.cd.time, "sleep", side_effect=approve_lanes), \
             mock.patch.object(self.cd, "mark_awaiting_final"):
            with self.assertRaises(SystemExit) as caught:
                self.cd.run_lane_coordinator(cfg, False, lane_steps)
        self.assertEqual(caught.exception.code, 0)
        self.assertEqual(spawned, ["bcout", "bcin", "d5"])
        self.assertGreaterEqual(poll_count, 2)

    def test_lane_approvals_finish_coordinator_without_aggregate_approval(self):
        run = 20
        parent = {
            "run": run, "mode": "lane_coordinator",
            "status": "awaiting_final_approval", "finished": True,
            "lanes": {"bcout": "approved", "bcin": "approved", "d5": "awaiting_final_approval"},
            "plan": {"steps": [{"name": "d5_pass", "opts": {}}]},
        }
        self.cd.write_state(run, parent, lane="")
        self._write_lane(run, "bcout", {"status": "approved", "finished": True, "run": run})
        self._write_lane(run, "bcin", {"status": "approved", "finished": True, "run": run})
        self._write_lane(run, "d5", {"status": "awaiting_final_approval", "finished": True, "run": run})

        self.assertFalse(self.cd.sync_coordinator_completion(run))
        self.assertEqual(self.cd.read_state(run, lane="").get("status"), "awaiting_final_approval")

        self._write_lane(run, "d5", {"status": "approved", "finished": True, "run": run})
        self.assertTrue(self.cd.sync_coordinator_completion(run))
        completed = self.cd.read_state(run, lane="")
        self.assertEqual(completed.get("status"), "done")
        self.assertTrue(completed.get("finished"))

    def test_coordinator_aggregate_approval_is_rejected(self):
        run = 21
        parent = {
            "run": run, "mode": "lane_coordinator",
            "status": "awaiting_final_approval", "finished": True,
        }
        cfg = {"run": run}
        with mock.patch.object(self.cd, "resolve_approval_state", return_value=(parent, "")):
            with self.assertRaises(SystemExit) as caught:
                self.cd.do_approve(cfg, None, "cli", None, None)
        self.assertNotEqual(caught.exception.code, 0)

    def test_coordinator_does_not_send_aggregate_approval(self):
        run = 22
        cfg = {
            "run": run,
            "steps": ["dc_t0", {"dc_t0": {"bcin": True}}, "d5_align"],
            "session": {}, "kaon": True, "local": True, "auto": False,
            "force": False, "max_iter": 10,
        }
        lane_steps = {
            "bcout": ["dc_t0"], "bcin": [{"dc_t0": {"bcin": True}}],
            "d5": ["d5_align"],
        }

        class FakeProc:
            def poll(self):
                return 0

            def wait(self, timeout=None):
                return 0

            def terminate(self):
                return None

        def fake_spawn(_cfg, lane, _steps, _dry_run):
            self._write_lane(run, lane, {
                "status": "awaiting_final_approval", "finished": True, "run": run,
            })
            return FakeProc()

        approval_waits = 0

        def approve_dc_lanes(_seconds):
            nonlocal approval_waits
            approval_waits += 1
            lane = "bcout" if approval_waits == 1 else "bcin"
            self._write_lane(run, lane, {
                "status": "approved", "finished": True, "run": run,
            })

        with mock.patch.object(self.cd, "spawn_lane_worker", side_effect=fake_spawn), \
             mock.patch.object(self.cd.time, "sleep", side_effect=approve_dc_lanes), \
             mock.patch.object(self.cd, "mark_awaiting_final") as final_approval:
            with self.assertRaises(SystemExit) as caught:
                self.cd.run_lane_coordinator(cfg, False, lane_steps)
        self.assertEqual(caught.exception.code, 0)
        final_approval.assert_not_called()
        parent = self.cd.read_state(run, lane="")
        self.assertEqual(parent.get("status"), "awaiting_final_approval")

    def test_coordinator_outcome_stop_held_not_done(self):
        run = 13
        self._write_lane(run, "bcout", {
            "status": "held",
            "finished": False,
            "hold": {"decision": "stop", "id": "x"},
            "run": run,
        })
        outcome = self.cd._coordinator_outcome_for_lane(run, "bcout", 0)
        self.assertEqual(outcome, "held")

    def test_coordinator_does_not_start_d5_after_stop(self):
        run = 14
        cfg = {
            "run": run,
            "steps": ["dc_t0", "d5_align"],
            "session": {},
            "kaon": True,
            "local": True,
            "auto": False,
            "force": False,
            "max_iter": 10,
        }
        lane_steps = {
            "bcout": ["dc_t0"],
            "d5": [{"d5_align": {"pass": 1}}],
        }
        self._write_lane(run, "bcout", {
            "status": "held",
            "finished": False,
            "hold": {"decision": "stop", "id": "s"},
            "run": run,
        })

        class FakeProc:
            def __init__(self, rc):
                self._rc = rc

            def poll(self):
                return self._rc

            def wait(self, timeout=None):
                return self._rc

            def terminate(self):
                return None

        spawned = []

        def fake_spawn(cfg_arg, lane, steps, dry_run):
            spawned.append(lane)
            return FakeProc(0)

        with mock.patch.object(
            self.cd, "spawn_lane_worker", side_effect=fake_spawn,
        ):
            with self.assertRaises(SystemExit) as caught:
                self.cd.run_lane_coordinator(cfg, dry_run=False, lane_steps=lane_steps)
        self.assertNotIn("d5", spawned)
        top = self.cd.read_state(run, lane="")
        self.assertEqual(top.get("status"), "stopped")
        self.assertEqual((top.get("lanes") or {}).get("bcout"), "held")

    def test_single_lane_approve_reads_lane_state(self):
        run = 15
        self._write_lane(run, "hodo", {
            "status": "awaiting_final_approval",
            "finished": True,
            "run": run,
            "unverified": [],
            "plan": {"steps": [{"name": "hodo_hdprm", "opts": {}}]},
            "session": {"calib_particle": "kaon"},
        })
        # No top-level state.
        cfg = {"run": run}
        with mock.patch.object(
            self.cd.calib_approval, "build_subject",
            return_value={"ok": True, "missing": []},
        ), mock.patch.object(
            self.cd.calib_approval, "subject_missing", return_value=[],
        ), mock.patch.object(
            self.cd.calib_approval, "missing_slack_qa_deliveries", return_value=[],
        ), mock.patch.object(
            self.cd.calib_approval, "subject_sha", return_value="abcd" * 4,
        ), mock.patch(
            "common.lib.channel_flags.open_needs_review", return_value=[],
        ):
            with self.assertRaises(SystemExit) as caught:
                self.cd.do_approve(cfg, None, "cli", None, None)
        self.assertEqual(caught.exception.code, 0)
        st = self.cd.read_state(run, lane="hodo")
        self.assertEqual(st.get("status"), "approved")
        self.assertIsNone(self.cd.read_state(run, lane=""))

    def test_bcin_approval_ignores_open_hodo_channel_flags(self):
        from common.lib import channel_flags

        run = 17
        self._write_lane(run, "bcin", {
            "status": "awaiting_final_approval",
            "finished": True,
            "run": run,
            "unverified": [],
            "plan": {"steps": [{"name": "dc_reso", "opts": {"bcin": True}}]},
            "session": {"calib_particle": "kaon"},
        })
        channel_flags.append_flag(
            run,
            family="hodo",
            mode="hdprm",
            det="KVC",
            channel="KVC:seg6:tdc",
            source="human",
            reason="physics-run KVC veto; low hit count accepted",
            status="needs_review",
        )
        with mock.patch.object(
            self.cd.calib_approval, "build_subject",
            return_value={"ok": True, "missing": []},
        ), mock.patch.object(
            self.cd.calib_approval, "subject_missing", return_value=[],
        ), mock.patch.object(
            self.cd.calib_approval, "missing_slack_qa_deliveries", return_value=[],
        ), mock.patch.object(
            self.cd.calib_approval, "subject_sha", return_value="abcd" * 4,
        ), mock.patch.object(
            self.cd.calib_approval, "append_approval_journal",
        ):
            with self.assertRaises(SystemExit) as caught:
                self.cd.do_approve({"run": run}, None, "cli", None, None)
        self.assertEqual(caught.exception.code, 0)
        state = self.cd.read_state(run, lane="bcin")
        self.assertEqual(state.get("status"), "approved")

    def test_approve_rejects_unposted_final_qa_pdf(self):
        run = 19
        self._write_lane(run, "bcin", {
            "status": "awaiting_final_approval",
            "finished": True,
            "run": run,
            "unverified": [],
            "plan": {"steps": [{"name": "dc_reso", "opts": {"bcin": True}}]},
            "session": {"calib_particle": "kaon"},
        })
        with mock.patch.object(
            self.cd.calib_approval, "build_subject",
            return_value={"ok": True, "missing": []},
        ), mock.patch.object(
            self.cd.calib_approval, "subject_missing", return_value=[],
        ), mock.patch.object(
            self.cd.calib_approval, "missing_slack_qa_deliveries",
            return_value=["run00019_BLC1_DRIFT_K.pdf"],
        ):
            with self.assertRaises(SystemExit) as caught:
                self.cd.do_approve({"run": run}, None, "cli", None, None)
        self.assertEqual(caught.exception.code, self.cd.runner.EXIT_FAIL)
        state = self.cd.read_state(run, lane="bcin")
        self.assertEqual(state.get("status"), "awaiting_final_approval")

    def test_resume_lane_uses_lane_session_plan(self):
        """Top session may list all lanes; resume must match lane session plan."""
        run = 16
        hodo_steps = [
            {"name": "hodo_hdprm", "opts": {}},
            {"name": "hodo_t0", "opts": {}},
        ]
        lane_plan = {
            "calib_particle": "kaon",
            "force": False,
            "kaon": True,
            "local": True,
            "max_iter": 10,
            "steps": hodo_steps,
        }
        self._write_lane(run, "hodo", {
            "status": "stopped",
            "finished": False,
            "run": run,
            "index": 0,
            "step": "hodo_hdprm",
            "opts": {},
            "rc": 0,
            "steps": [{"index": 0, "step": "hodo_hdprm", "opts": {}, "rc": 0}],
            "plan": lane_plan,
            "hold": {
                "source": "step_gate",
                "step": "hodo_hdprm",
                "index": 0,
                "decision": "continue",
                "id": "hid16",
            },
        })
        # Lane worker session (hodo-only, local).
        self.cd.dump_lane_session(
            {
                "run": run,
                "kaon": True,
                "force": False,
                "local": True,
                "auto": False,
                "max_iter": 10,
                "session": {"calib_particle": "kaon"},
            },
            "hodo",
            ["hodo_hdprm", "hodo_t0"],
        )
        # Top-level cfg as calib.py would load (extra DC steps, local false).
        top_cfg = {
            "run": run,
            "kaon": True,
            "force": False,
            "local": False,
            "auto": False,
            "max_iter": 10,
            "session": {"calib_particle": "kaon"},
            "steps": [
                "hodo_hdprm", "hodo_t0",
                "dc_t0", "dc_drift",
            ],
        }
        with mock.patch.object(self.cd, "_ensure_slack_bot_for_gates"), \
             mock.patch.object(self.cd, "run_steps") as run_steps:
            self.cd.do_resume(top_cfg, dry_run=False, lane="hodo")
        run_steps.assert_called_once()
        used_cfg = run_steps.call_args[0][0]
        self.assertTrue(used_cfg.get("local"))
        names = []
        for raw in used_cfg["steps"]:
            name, _ = self.cd.normalize_step(raw, 0)
            names.append(name)
        self.assertEqual(names, ["hodo_hdprm", "hodo_t0"])


if __name__ == "__main__":
    unittest.main()
