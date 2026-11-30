"""Regenerate completed DC QA without another parameter-writing calibration."""
import copy
import json
import sys
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

import test_phc_adaptive as fixture
from common.lib import calib_approval, calib_slack_status, calib_yaml_io
import iterate_dc_chamber as iterator
import ops
import run_dcprm

cd = fixture.cd


class DcQaRefreshTests(unittest.TestCase):
    setUp = fixture.AdaptivePhcTests.setUp

    def prepare(self):
        cfg = {"run": 1, "kaon": True, "local": True, "force": False,
               "max_iter": 10, "auto": False, "steps": [
                   {"dc_t0": {"bcin": True}}, {"dc_drift": {"bcin": True}},
                   {"dc_ch_resi": {"bcin": True}}, {"dc_reso": {"bcin": True}}]}
        self.session = cd.lane_session_path(1, "bcin")
        calib_yaml_io.write_yaml_atomic(self.session, cfg)
        _, self.cfg = cd.load_config(self.session)
        self.subject = {"revision": "current"}
        self.pin = calib_approval.subject_sha(self.subject)
        self.original = {
            "run": 1, "status": "approved", "finished": True, "index": 3,
            "step": "dc_reso", "rc": 0, "opts": {"bcin": True},
            "plan": cd.plan_of(self.cfg),
            "steps": [{"index": i, "step": name, "rc": 0} for i, name in
                      enumerate(("dc_t0", "dc_drift", "dc_ch_resi", "dc_reso"))],
            # The old approval may no longer match current geometry/ROOT.
            "approval": {"subject_sha": "old", "subject": {"revision": "old"}},
        }
        cd.write_state(1, self.original, lane="bcin")
        cd.write_state(1, {"status": "approved", "finished": True}, lane="d5")
        self.sibling = cd.state_path(1, lane="d5").read_bytes()
        self.session_before = self.session.read_bytes()
        self.parameter = self.root / "param/DCGEO/current"
        self.parameter.parent.mkdir(parents=True)
        self.parameter.write_bytes(b"preserve me")

    def mocks(self):
        stack = ExitStack()
        stack.enter_context(patch.object(calib_approval, "build_subject", return_value=self.subject))
        stack.enter_context(patch.object(cd, "sync_hodo_group_status"))
        stack.enter_context(patch.object(cd, "sync_run_ledger"))
        stack.enter_context(patch.object(calib_slack_status, "refresh_stale_action_messages",
                                        return_value=(True, "mocked")))
        return stack

    def rewind(self, **kw):
        defaults = dict(target_index=3, reopen_completed=True,
                        expected_subject_sha=self.pin, qa_only=True)
        defaults.update(kw)
        with self.mocks(), self.assertRaises(SystemExit) as halted:
            cd.do_rewind(self.cfg, "bcin", "dc_reso", **defaults)
        return halted.exception.code

    def assert_unchanged(self):
        self.assertEqual(self.original, cd.read_state(1, lane="bcin"))
        self.assertEqual(self.session_before, self.session.read_bytes())

    def test_refresh_archives_old_approval_and_session_and_preserves_parameters(self):
        self.prepare()
        self.assertEqual(0, self.rewind())
        st = cd.read_state(1, lane="bcin")
        self.assertEqual("stopped", st["status"])
        self.assertNotIn("approval", st)
        self.assertTrue(st["opts"]["qa_only"])
        self.assertTrue(st["plan"]["steps"][3]["opts"]["qa_only"])
        self.assertEqual([0, 1, 2], [r["index"] for r in st["steps"]])
        archive = fixture.Path(st["last_rewind"]["archive"])
        self.assertEqual(self.original, json.loads(archive.read_text()))
        self.assertEqual(self.session_before, archive.with_suffix(".session.yml").read_bytes())
        self.assertEqual(self.sibling, cd.state_path(1, lane="d5").read_bytes())
        self.assertEqual(b"preserve me", self.parameter.read_bytes())

    def test_saved_session_keeps_qa_only_on_resume_and_retry(self):
        self.prepare()
        self.assertEqual(0, self.rewind())
        cfg = cd.cfg_for_lane_resume(self.cfg, "bcin")
        st = cd.read_state(1, lane="bcin")
        cd.require_resume_plan(cfg, st)
        name, opts = cd.normalize_step(cfg["steps"][3], 3)
        self.assertEqual("dc_reso", name)
        self.assertTrue(opts["qa_only"])
        self.assertEqual(3, cd.resume_start_index(st))

    def test_stale_pin_does_not_change_state_or_session(self):
        self.prepare()
        self.assertNotEqual(0, self.rewind(expected_subject_sha="stale"))
        self.assert_unchanged()

    def test_active_other_lane_is_rejected(self):
        self.prepare()
        cd.write_state(1, {"status": "running"}, lane="d5")
        self.assertNotEqual(0, self.rewind())
        self.assert_unchanged()

    def test_qa_only_cannot_be_applied_to_nonfinal_resolution(self):
        self.prepare()
        self.cfg["steps"].append({"dc_t0": {"bcin": True}})
        doc = calib_yaml_io.read_yaml_retry(self.session)
        doc["steps"] = self.cfg["steps"]
        calib_yaml_io.write_yaml_atomic(self.session, doc)
        self.original["plan"] = cd.plan_of(self.cfg)
        cd.write_state(1, self.original, lane="bcin")
        self.session_before = self.session.read_bytes()
        self.assertNotEqual(0, self.rewind())
        self.assert_unchanged()

    def test_failed_state_publication_restores_session_and_old_approval(self):
        self.prepare()
        original_write = cd.write_state
        def fail_new(run, state, **kw):
            if state.get("last_rewind"):
                raise OSError("simulated state publication failure")
            return original_write(run, state, **kw)
        with self.mocks(), patch.object(cd, "write_state", side_effect=fail_new):
            with self.assertRaisesRegex(OSError, "simulated"):
                cd.do_rewind(self.cfg, "bcin", "dc_reso", target_index=3,
                             reopen_completed=True, expected_subject_sha=self.pin,
                             qa_only=True)
        self.assert_unchanged()

    def test_qa_only_is_not_accepted_for_other_stages(self):
        with self.assertRaises(SystemExit):
            cd.normalize_step({"dc_t0": {"bcin": True, "qa_only": True}}, 0)

    def test_dispatch_command_propagates_qa_only_only_when_requested(self):
        self.prepare()
        normal = cd.step_cmd("dc_reso", {"bcin": True}, self.cfg, False)
        refreshed = cd.step_cmd("dc_reso", {"bcin": True, "qa_only": True}, self.cfg, False)
        self.assertNotIn("--qa-only", normal)
        for flag in ("--qa-only", "--only reso", "--bcin", "--local", "--kaon"):
            self.assertIn(flag, refreshed)

    def test_iterator_qa_only_decodes_then_runs_one_qa_without_fit_loop(self):
        args = SimpleNamespace(run=1, bcin=True, kaon=True, force=False,
            max_iter=10, local=True, dry_run=True, only="reso", qa_only=True,
            skip_t0=False, skip_drift=False, skip_resi=False, skip_reso=False,
            separate=False)
        order = []
        with patch.object(iterator, "parse_args", return_value=args), \
             patch.object(iterator, "lock_run", return_value=ExitStack()), \
             patch.object(iterator, "prepare_stage", side_effect=lambda *a, **k: order.append("decode")), \
             patch.object(iterator, "run_oneshot", side_effect=lambda *a, **k: order.append(k["qa_only"]) or 0), \
             patch.object(iterator.dc_fit, "run_fit_loop") as fit:
            with self.assertRaises(SystemExit) as done:
                iterator.main()
        self.assertEqual(0, done.exception.code)
        self.assertEqual(["decode", True], order)
        fit.assert_not_called()
        self.assertIn("--qa-only", iterator.oneshot_cmd(1, "reso", True, True, False, qa_only=True))

    def test_existing_resolution_iteration_remains_default(self):
        args = SimpleNamespace(run=1, bcin=True, kaon=True, force=False,
            max_iter=10, local=True, dry_run=True, only="reso", qa_only=False,
            skip_t0=False, skip_drift=False, skip_resi=False, skip_reso=False,
            separate=False)
        with patch.object(iterator, "parse_args", return_value=args), \
             patch.object(iterator, "lock_run", return_value=ExitStack()), \
             patch.object(iterator, "prepare_stage", return_value="runlist"), \
             patch.object(iterator, "run_oneshot") as once, \
             patch.object(iterator.dc_fit, "run_fit_loop", return_value=0) as fit:
            with self.assertRaises(SystemExit):
                iterator.main()
        fit.assert_called_once()
        once.assert_not_called()

    def test_qa_only_fit_never_writes_parameters_and_still_posts_qa(self):
        args = SimpleNamespace(all=False, bcin=True, force=False,
                               qa_only=True, separate=False, debug=False)
        session = {"meta": {}}
        with patch.object(run_dcprm.runner, "require_bins", return_value=("BLC_pull",)), \
             patch.object(run_dcprm.runner, "input_root", return_value="input.root"), \
             patch.object(run_dcprm, "_dc_session", return_value=session), \
             patch.object(run_dcprm.runner, "sh"), \
             patch.object(run_dcprm.runner, "update_param") as update, \
             patch.object(run_dcprm, "after_qa_slack", return_value=0) as post:
            self.assertEqual(0, run_dcprm.do_reso(1, "K", args))
        update.assert_not_called()
        self.assertTrue(session["meta"]["qa_only"])
        post.assert_called_once()

    def cli(self, extra=(), rewind_code=0):
        argv = ["ops.py", "refresh-qa", "1", "--lane", "bcin", *extra]
        stack = self.mocks()
        stack.enter_context(patch("sys.argv", argv))
        stack.enter_context(patch.object(ops, "resolve_cfg", return_value=(self.session, self.cfg)))
        rewind = stack.enter_context(patch.object(cd, "do_rewind", side_effect=SystemExit(rewind_code)))
        resume = stack.enter_context(patch.object(cd, "do_resume"))
        return stack, rewind, resume

    def test_cli_refresh_rewinds_then_resumes_only_selected_lane(self):
        self.prepare()
        stack, rewind, resume = self.cli(("--local",))
        with stack:
            ops.main()
        self.assertTrue(rewind.call_args.kwargs["qa_only"])
        self.assertTrue(rewind.call_args.kwargs["reopen_completed"])
        self.assertEqual(self.pin, rewind.call_args.kwargs["expected_subject_sha"])
        resume.assert_called_once_with(self.cfg, False, lane="bcin")

    def test_cli_failed_rewind_does_not_resume(self):
        self.prepare()
        stack, rewind, resume = self.cli(rewind_code=1)
        with stack, self.assertRaises(SystemExit):
            ops.main()
        resume.assert_not_called()

    def test_cli_auto_mode_rejected_without_rewind(self):
        self.prepare()
        self.cfg["auto"] = True
        stack, rewind, resume = self.cli()
        with stack, self.assertRaises(SystemExit):
            ops.main()
        rewind.assert_not_called()
        resume.assert_not_called()
        self.assert_unchanged()

    def test_cli_dry_run_does_not_mutate_or_resume(self):
        self.prepare()
        stack, rewind, resume = self.cli(("--dry",))
        with stack:
            ops.main()
        rewind.assert_not_called()
        resume.assert_not_called()
        self.assert_unchanged()

    def test_cli_stale_explicit_pin_rejected(self):
        self.prepare()
        stack, rewind, resume = self.cli(("--subject-sha", "stale"))
        with stack, self.assertRaises(SystemExit):
            ops.main()
        rewind.assert_not_called()
        resume.assert_not_called()

    def test_final_approval_target_uses_particle_from_saved_plan(self):
        self.prepare()
        st = copy.deepcopy(self.original)
        st["status"] = "awaiting_final_approval"
        st["opts"]["qa_only"] = True
        blocks = calib_approval.awaiting_action_blocks(1, self.pin, st)
        text = json.dumps(blocks, ensure_ascii=False)
        self.assertIn("DCGeomParam_runXXXXX_K", text)
        self.assertIn("定数更新なし", text)
        self.assertNotIn("DCGeomParam_runXXXXX_Pi", text)

    def test_slack_description_says_current_constants_are_not_written(self):
        title = calib_approval.stage_title("dc_reso", {"qa_only": True})
        target = calib_approval.parameter_target_summary(
            "bcin", "dc_reso", {"qa_only": True, "kaon": True})
        self.assertIn("定数更新なし", title)
        self.assertIn("確認対象:", target)
        self.assertIn("_K", target)
        self.assertNotIn("更新対象:", target)
