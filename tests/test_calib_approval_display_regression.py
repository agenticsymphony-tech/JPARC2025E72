"""Approval and hold messages show the relevant detector and parameter target."""
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tests"))

from common.lib import calib_approval, config  # noqa: E402
import test_calib_approval_subject as subject_fixtures  # noqa: E402


class ApprovalDisplayRegressionTests(unittest.TestCase):
    setUp = subject_fixtures.BuildSubjectTests.setUp
    tearDown = subject_fixtures.BuildSubjectTests.tearDown
    _write_param = subject_fixtures.BuildSubjectTests._write_param
    _sealed_manifest = subject_fixtures.BuildSubjectTests._sealed_manifest
    _seed_dc_chamber = subject_fixtures.BuildSubjectTests._seed_dc_chamber

    def test_dc_approval_subject_excludes_hodo_channel_flags(self):
        self._seed_dc_chamber(bcin=True)
        state = {
            "plan": {"calib_particle": "kaon", "steps": [
                {"name": "dc_chamber", "opts": {"bcin": True}},
            ]},
            "steps": [],
        }
        flags = [
            {"family": "hodo", "mode": "hdprm", "det": "KVC", "channel": "seg5"},
            {"family": "dc", "mode": "reso", "det": "BLC1", "channel": "U1"},
        ]
        with mock.patch(
            "common.lib.channel_flags.open_needs_review", return_value=flags,
        ):
            subject = calib_approval.build_subject(1, state)

        self.assertEqual(subject["open_channel_flags"], [
            {"mode": "reso", "det": "BLC1", "channel": "U1"},
        ])

    def test_kaon_parameter_suffix_comes_from_saved_session(self):
        output_dir = Path(self.tmp.name) / "out"
        state_path = output_dir / "calib/run00001/lanes/bcin/calib_dispatch_state.json"
        state_path.parent.mkdir(parents=True)
        state_path.write_text(json.dumps({
            "step": "dc_reso",
            "index": 0,
            "opts": {"bcin": True},
            "plan": {
                "calib_particle": "kaon",
                "steps": [{"name": "dc_reso", "opts": {"bcin": True}}],
            },
        }), encoding="utf-8")
        previous_output = config.OUTPUT_DIR
        config.OUTPUT_DIR = output_dir
        try:
            text = calib_approval.gate_context(1, "dc_reso", 0, lane="bcin")
        finally:
            config.OUTPUT_DIR = previous_output

        self.assertIn("DCGeomParam_runXXXXX_K", text)
        self.assertNotIn("DCGeomParam_runXXXXX_Pi", text)

    def test_kvc_hold_names_channels_and_does_not_point_to_bh2_editor(self):
        flags = [
            {"family": "hodo", "mode": "hdprm", "det": "KVC", "channel": f"seg{i}"}
            for i in (5, 6, 7)
        ]
        reason = "write_blocked: channel needs_review (hdprm/KVC/seg5; +2 more)"
        with mock.patch(
            "common.lib.channel_flags.open_needs_review", return_value=flags,
        ):
            blocks = calib_approval.exit_check_action_blocks(
                2177, "hodo_hdprm", 0, "hold-id", lane="hodo", reason=reason,
            )

        rendered = json.dumps(blocks, ensure_ascii=False)
        for channel in ("seg5", "seg6", "seg7"):
            self.assertIn(channel, rendered)
        self.assertIn("再実行だけではフラグは解除されません", rendered)
        self.assertNotIn("8767", rendered)
        actions = next(block for block in blocks if block.get("type") == "actions")
        self.assertNotIn(
            "calib_step_proceed", [button["action_id"] for button in actions["elements"]],
        )


if __name__ == "__main__":
    unittest.main()
