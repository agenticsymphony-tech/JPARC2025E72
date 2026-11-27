"""Coordinator stop requests remain sticky and prevent later lane spawns."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "calibration" / "scripts"
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from common.lib import config
import calib_dispatch


class CoordinatorStopTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.output_dir = Path(self.temp_dir.name) / "results"
        self.output_dir.mkdir()
        self.old_output_dir = config.OUTPUT_DIR
        config.OUTPUT_DIR = self.output_dir
        self.addCleanup(setattr, config, "OUTPUT_DIR", self.old_output_dir)
        self.run = 987654
        self.cfg = {
            "run": self.run,
            "steps": ["dc_t0", "d5_align"],
            "session": {},
            "kaon": True,
            "local": True,
            "auto": False,
            "force": False,
            "max_iter": 10,
        }
        self.lane_steps = {
            "bcout": ["dc_t0"],
            "bcin": ["dc_t0"],
            "d5": ["d5_align"],
        }

    def test_explicit_coordinator_resume_clears_old_stop_before_start(self):
        steps = ["hodo_hdprm", "dc_t0", {"dc_t0": {"bcin": True}}, {"d5_pass": {"pass": 1}}]
        cfg = {
            "run": self.run,
            "steps": steps,
            "auto": False,
            "force": False,
            "kaon": True,
            "local": True,
            "session": {"calib_particle": "kaon"},
        }
        calib_dispatch.write_state(self.run, {
            "run": self.run,
            "status": "stopped",
            "mode": "lane_coordinator",
            "stop_requested": True,
            "lanes": {"hodo": "stopped", "bcout": "stopped", "bcin": "stopped", "d5": "stopped"},
        }, lane="")
        lane_states = {
            lane: {"run": self.run, "status": "stopped", "steps": [], "index": -1}
            for lane in ("hodo", "bcout", "bcin", "d5")
        }
        statuses = {lane: "stopped" for lane in lane_states}

        def coordinator_started(*_args, **_kwargs):
            parent = calib_dispatch.read_state(self.run, lane="")
            self.assertFalse(parent["stop_requested"])
            raise SystemExit(0)

        with mock.patch.object(calib_dispatch, "prepare_group_user_params"), \
             mock.patch.object(calib_dispatch, "collect_lane_statuses", return_value=statuses), \
             mock.patch.object(
                 calib_dispatch, "read_state",
                 side_effect=lambda run, lane=None: (
                     calib_dispatch.read_state_file(calib_dispatch.state_path(run, lane=""))
                     if lane == "" else lane_states.get(lane)
                 ),
             ), \
             mock.patch.object(calib_dispatch, "cfg_for_lane_resume", side_effect=lambda cfg, lane: cfg), \
             mock.patch.object(calib_dispatch, "require_resume_plan"), \
             mock.patch.object(calib_dispatch, "resume_start_index", return_value=0), \
             mock.patch.object(calib_dispatch, "validate_residual_before_resume"), \
             mock.patch.object(calib_dispatch, "_ensure_slack_bot_for_gates"), \
             mock.patch.object(calib_dispatch, "run_lane_coordinator", side_effect=coordinator_started) as start:
            with self.assertRaises(SystemExit):
                calib_dispatch.do_resume(cfg, False)

        start.assert_called_once()
        self.assertFalse(calib_dispatch.read_state_file(calib_dispatch.state_path(self.run, lane=""))["stop_requested"])

    def test_stop_already_requested_prevents_any_lane_start(self):
        calib_dispatch.write_state(self.run, {
            "run": self.run,
            "status": "running",
            "mode": "lane_coordinator",
            "stop_requested": True,
            "lanes": {},
        }, lane="")
        spawned = []

        class FakeProc:
            def poll(self):
                return 0

            def wait(self, timeout=None):
                return 0

            def terminate(self):
                return None

        def fake_spawn(_cfg, lane, *_args, **_kwargs):
            spawned.append(lane)
            return FakeProc()

        with mock.patch.object(
            calib_dispatch, "spawn_lane_worker", side_effect=fake_spawn,
        ):
            with self.assertRaises(SystemExit):
                calib_dispatch.run_lane_coordinator(self.cfg, False, self.lane_steps)

        self.assertEqual([], spawned)
        parent = calib_dispatch.read_state(self.run, lane="")
        self.assertEqual("stopped", parent["status"])
        self.assertTrue(parent["stop_requested"])

    def test_stop_between_dc_approval_and_d5_start_is_not_cleared(self):
        ready_to_exit = [False]
        stop_sent = [False]
        spawned = []

        class FakeProc:
            def __init__(self, lane):
                self.lane = lane

            def poll(self):
                if not ready_to_exit[0]:
                    return None
                calib_dispatch.write_state(self_run, {
                    "run": self_run,
                    "status": "approved" if self.lane in {"bcout", "bcin"}
                    else "awaiting_final_approval",
                    "finished": True,
                }, lane=self.lane)
                return 0

            def wait(self, timeout=None):
                return 0

            def terminate(self):
                return None

        self_run = self.run

        def fake_spawn(_cfg, lane, *_args, **_kwargs):
            spawned.append(lane)
            return FakeProc(lane)

        def request_stop(_seconds):
            if stop_sent[0]:
                return
            stop_sent[0] = True
            calib_dispatch.broadcast_flag(self.run, "stop_requested", True)
            ready_to_exit[0] = True

        with mock.patch.object(calib_dispatch, "spawn_lane_worker", side_effect=fake_spawn), \
             mock.patch.object(calib_dispatch.time, "sleep", side_effect=request_stop):
            with self.assertRaises(SystemExit):
                calib_dispatch.run_lane_coordinator(self.cfg, False, self.lane_steps)

        self.assertEqual(["bcout", "bcin"], spawned)
        parent = calib_dispatch.read_state(self.run, lane="")
        self.assertEqual("stopped", parent["status"])
        self.assertTrue(parent["stop_requested"])
        self.assertEqual("stopped", parent["lanes"]["d5"])


if __name__ == "__main__":
    unittest.main()
