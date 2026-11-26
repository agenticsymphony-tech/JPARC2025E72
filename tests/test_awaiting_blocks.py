"""Awaiting Slack Block Kit (#25 Phase E)."""
import sys
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]


class AwaitingBlocksTests(unittest.TestCase):
    def setUp(self):
        if str(REPO) not in sys.path:
            sys.path.insert(0, str(REPO))
        from common.lib import calib_approval

        self.approval = calib_approval

    def test_blocks_have_approve_revoke(self):
        blocks = self.approval.awaiting_action_blocks(42, "abcdefghijklmnop")
        self.assertEqual(len(blocks), 2)
        actions = blocks[1]["elements"]
        ids = {e["action_id"] for e in actions}
        self.assertEqual(ids, {"calib_approve_run", "calib_revoke_run"})
        self.assertEqual(actions[0]["value"], "42:abcdefghijklmnop")
        self.assertEqual(actions[1]["value"], "42:abcdefghijklmnop")

    def test_final_approval_scope_appears_in_title_buttons_and_confirmations(self):
        cases = [
            ({"step": "dc_reso", "opts": {"bcin": True}}, "BcIn", "DC 分解能補正"),
            ({"step": "dc_reso", "opts": {}}, "BcOut", "DC 分解能補正"),
            ({"step": "hodo_hdphc", "opts": {"hdphc_round": 2}}, "Hodo", "Hodo PHC 第2ラウンド"),
        ]
        for state, lane, stage in cases:
            with self.subTest(lane=lane):
                blocks = self.approval.awaiting_action_blocks(42, "sha123", state)
                title = blocks[0]["text"]["text"]
                self.assertIn("run00042", title)
                self.assertIn(lane, title)
                self.assertIn(stage, title)
                for button in blocks[1]["elements"]:
                    label = button["text"]["text"]
                    confirm = button["confirm"]
                    self.assertIn("run00042", label)
                    self.assertIn(lane, label)
                    self.assertIn(stage, label)
                    self.assertIn("run00042", confirm["title"]["text"])
                    self.assertIn(lane, confirm["title"]["text"])
                    self.assertIn(stage, confirm["title"]["text"])
                    self.assertIn("run00042", confirm["text"]["text"])
                    self.assertIn(lane, confirm["text"]["text"])
                    self.assertIn(stage, confirm["text"]["text"])

    def test_existing_pending_approval_is_updated_in_place(self):
        from common.lib import final_qa_index, slack_notify

        state = {"step": "dc_reso", "opts": {"bcin": True}}
        key = "awaiting_final_approval:12345678"
        previous = {"failures": {key: {"text": "old pending text", "ts": "123.456"}}}
        pdf_index = {
            "n_pdf": 1,
            "pdfs": [{
                "name": "run00042_BLC1_DRIFT_K.pdf",
                "exec_id": "exec-1",
                "sha": "pdf-sha-1",
            }],
        }
        previous["posts"] = {
            "drift|K|run00042_BLC1_DRIFT_K.pdf": {
                "pdf": "run00042_BLC1_DRIFT_K.pdf",
                "exec_id": "exec-1",
                "pdf_sha": "pdf-sha-1",
            },
        }
        with mock.patch.object(slack_notify, "load_state", return_value=previous), \
             mock.patch.object(final_qa_index, "index_from_subject", return_value=pdf_index), \
             mock.patch.object(slack_notify, "try_update_failure_message", return_value=(True, "updated")) as update, \
             mock.patch.object(slack_notify, "try_notify_failure") as post:
            ok, message = self.approval.notify_awaiting_slack(42, "12345678abcdef", state)
        self.assertTrue(ok)
        self.assertEqual(message, "updated")
        update.assert_called_once()
        post.assert_not_called()
        self.assertIn("run00042 BcIn DC 分解能補正", update.call_args.args[2])
        self.assertIsNotNone(update.call_args.kwargs["blocks"])

    def test_unchanged_approval_notice_refreshes_its_buttons(self):
        from common.lib import final_qa_index, slack_notify

        state = {"step": "dc_reso", "opts": {"bcin": True}}
        subject = {"run": 42}
        subject_sha = "12345678abcdef"
        key = f"awaiting_final_approval:{subject_sha[:8]}"
        pdf_index = {
            "n_pdf": 1,
            "pdfs": [{
                "name": "run00042_BLC1_DRIFT_K.pdf",
                "exec_id": "exec-1",
                "sha": "pdf-sha-1",
            }],
        }
        text = (
            "*run00042 BcIn DC分解能補正｜最終承認待ち*\n"
            "QA detail\n"
            "subject_sha=12345678… QA PDF=1件。"
            "/calib approve 42  (Web: final_approval_web port 8766)"
        )
        previous = {
            "failures": {key: {"text": text, "ts": "123.456"}},
            "posts": {
                "drift|K|run00042_BLC1_DRIFT_K.pdf": {
                    "pdf": "run00042_BLC1_DRIFT_K.pdf",
                    "exec_id": "exec-1",
                    "pdf_sha": "pdf-sha-1",
                },
            },
        }
        with mock.patch.object(self.approval, "build_subject", return_value=subject), \
             mock.patch.object(self.approval, "subject_sha", return_value=subject_sha), \
             mock.patch.object(self.approval, "awaiting_title", return_value="run00042 BcIn DC分解能補正"), \
             mock.patch.object(self.approval, "awaiting_stage_summary", return_value="QA detail"), \
             mock.patch.object(final_qa_index, "index_from_subject", return_value=pdf_index), \
             mock.patch.object(slack_notify, "load_state", return_value=previous), \
             mock.patch.object(slack_notify, "try_notify_failure", return_value=(True, "updated failure")) as notify, \
             mock.patch.object(slack_notify, "try_update_failure_message") as update:
            ok, message = self.approval.notify_awaiting_slack(42, subject_sha, state)

        self.assertTrue(ok)
        self.assertEqual(message, "updated failure")
        notify.assert_called_once()
        self.assertEqual(notify.call_args.args[1], key)
        self.assertIsNotNone(notify.call_args.kwargs["blocks"])
        update.assert_not_called()

    def test_missing_final_pdf_is_resent_from_sealed_manifest(self):
        from common.lib import qa_delivery, slack_notify

        pdf_index = {
            "pdfs": [{
                "name": "run00042_BLC1_DRIFT_K.pdf",
                "exec_id": "exec-1",
                "sha": "pdf-sha-1",
            }],
        }
        uploaded = {"posts": {}}

        def load_state(_run):
            return {"posts": {}} if not upload_calls else uploaded

        upload_calls = []
        manifest = {"exec_id": "exec-1"}

        def fake_post(_run, _manifest, _paths):
            upload_calls.append(True)
            uploaded["posts"]["drift|K|run00042_BLC1_DRIFT_K.pdf"] = {
                "pdf": "run00042_BLC1_DRIFT_K.pdf",
                "exec_id": "exec-1",
                "pdf_sha": "pdf-sha-1",
            }
            return True, "uploaded"

        with mock.patch.object(slack_notify, "load_state", side_effect=load_state), \
             mock.patch.object(qa_delivery, "manifest_for_resend", return_value=(True, "ok", manifest, [Path("sealed.pdf")])), \
             mock.patch.object(qa_delivery, "post_sealed_qa", side_effect=fake_post) as post:
            missing = self.approval.ensure_slack_qa_deliveries(
                42, {}, pdf_index=pdf_index,
            )
        self.assertEqual(missing, [])
        self.assertEqual(upload_calls, [True])
        post.assert_called_once_with(42, manifest, [Path("sealed.pdf")])

    def test_missing_final_pdf_suppresses_approval_buttons(self):
        from common.lib import final_qa_index, slack_notify

        state = {"step": "dc_reso", "opts": {"bcin": True}}
        pdf_index = {
            "n_pdf": 1,
            "pdfs": [{
                "name": "run00042_BLC1_DRIFT_K.pdf",
                "exec_id": "exec-1",
                "sha": "pdf-sha-1",
            }],
        }
        sent = []

        def fake_notify(run, key, text, *, blocks=None):
            sent.append((run, key, text, blocks))
            return True, "posted"

        with mock.patch.object(final_qa_index, "index_from_subject", return_value=pdf_index), \
             mock.patch.object(slack_notify, "load_state", return_value={"posts": {}}), \
             mock.patch.object(slack_notify, "try_notify_failure", side_effect=fake_notify):
            ok, message = self.approval.notify_awaiting_slack(
                42, "12345678abcdef", state,
            )
        self.assertTrue(ok)
        self.assertEqual(message, "posted")
        self.assertEqual(len(sent), 1)
        self.assertIsNone(sent[0][3])
        self.assertIn("QA図の投稿失敗", sent[0][2])
        self.assertIn("run00042_BLC1_DRIFT_K.pdf", sent[0][2])

    def test_step_gate_blocks_have_three_actions(self):
        blocks = self.approval.step_gate_action_blocks(
            7, "hodo", 0, hold_id="abc12def",
        )
        self.assertEqual(len(blocks), 2)
        actions = blocks[1]["elements"]
        ids = [e["action_id"] for e in actions]
        self.assertEqual(
            ids,
            ["calib_step_proceed", "calib_step_refit", "calib_step_stop"],
        )
        self.assertEqual({e["value"] for e in actions}, {"7:abc12def"})

    def test_d5_gate_labels_an_extra_alignment_round(self):
        blocks = self.approval.step_gate_action_blocks(
            7, "d5_pass", 1, hold_id="d5hold", opts={"pass": 2},
        )
        actions = blocks[1]["elements"]
        refit = next(
            button for button in actions
            if button["action_id"] == "calib_step_refit"
        )
        self.assertEqual(refit["text"]["text"], "もう一周位置合わせ")

    def test_only_successful_phc_gates_offer_adopt_and_finish(self):
        blocks=self.approval.step_gate_action_blocks(7,"hodo_hdphc",0,hold_id="current")
        actions=blocks[1]["elements"]
        finish=next(button for button in actions if button["action_id"]=="calib_phc_finish")
        self.assertEqual(finish["value"],"7:current")
        stopped=next(button for button in actions if button["action_id"]=="calib_step_stop")
        self.assertEqual(stopped["text"]["text"],"一時停止")
        check=self.approval.exit_check_action_blocks(7,"hodo_hdphc",0,reason="phc_no_update: invalid")
        self.assertNotIn("calib_phc_finish",[button["action_id"] for button in check[1]["elements"]])

    def test_notify_step_gate_key_includes_hold_id(self):
        from common.lib import slack_notify

        keys = []

        def fake_try_notify(run, key, text, *, blocks=None):
            keys.append(key)
            return True, "ok"

        with mock.patch.object(
            slack_notify, "try_notify_failure", side_effect=fake_try_notify,
        ):
            ok, _msg = self.approval.notify_step_gate_slack(
                7, "hodo_hdprm", 0, hold_id="deadbeef",
            )
        self.assertTrue(ok)
        self.assertEqual(keys, ["step_gate:0:hodo_hdprm:deadbeef"])


if __name__ == "__main__":
    unittest.main()
