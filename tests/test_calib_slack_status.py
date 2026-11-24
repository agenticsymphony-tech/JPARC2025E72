"""Slack parent status mirrors durable lane state without changing calibration."""
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
from common.lib import calib_slack_status as status, config, slack_notify
from common.lib.calib_state_io import locked_path, write_json

class ParentStatusTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.output = Path(self.scratch.name)
        patch = mock.patch.object(config, 'OUTPUT_DIR', self.output)
        patch.start(); self.addCleanup(patch.stop)
        self.directory = self.output / 'calib/run02977'
        self.directory.mkdir(parents=True)
        self.cfg = {'token': 'test', 'channel_id': 'C1'}
        patch = mock.patch.object(slack_notify, 'load_slack_config', return_value=(self.cfg, 'ok'))
        patch.start(); self.addCleanup(patch.stop)

    def lane(self, name, **fields):
        payload = {'status': 'running', 'step': 'hodo_hdphc',
                   'opts': {'hdphc_round': 3}, 'updated_at': '2026-11-13T06:00:00Z', **fields}
        write_json(self.directory / f'lanes/{name}/calib_dispatch_state.json', payload)
        return payload

    def thread(self, **fields):
        write_json(slack_notify.state_path(2977), {'thread_ts': '100.001', 'channel_id': 'C1', 'posts': {}, **fields})

    def test_automatic_completion_is_not_human_approval_or_waiting(self):
        self.lane('hodo', status='done', approval_mode='auto')
        text = status.summary_text(2977)
        self.assertIn('自動処理完了（承認不要）', text)
        self.assertNotIn('承認待ち', text)
        self.assertNotIn('承認済み', text)
        self.assertEqual(slack_notify.status_color(text), '#2E9D63')

    def test_user_stopped_successful_round_is_not_waiting_or_complete(self):
        self.lane('hodo', status='held', rc=0, hold={'decision': 'stop'})
        text = status.summary_text(2977)
        self.assertIn('停止中（ユーザー操作）', text)
        self.assertIn('第3ラウンド', text)
        self.assertNotIn('確認待ち', text)
        self.assertIn('11/13 15:00 JST', text)

    def test_actual_lanes_override_old_coordinator_and_d5_skipped_pass_number(self):
        write_json(self.directory/'calib_dispatch_state.json', {'status':'running', 'lanes':{'d5':'running'}})
        self.lane('d5', status='awaiting_final_approval', step='d5_pass', opts={'pass':10})
        (self.directory/'d5_converged.txt').write_text('pass=2\n')
        text = status.summary_text(2977)
        self.assertIn('第2周回で収束', text)
        self.assertIn('最終承認待ち', text)
        self.assertNotIn('第10', text)
        self.assertNotIn('実行中', text)
        self.assertNotIn('✅ 承認済み', text)

    def test_final_approval_covers_completed_lanes_but_not_restarted_work(self):
        write_json(self.directory/'calib_dispatch_state.json', {'status':'approved'})
        self.lane('hodo', status='awaiting_final_approval')
        self.assertIn('✅ 承認済み', status.summary_text(2977))
        self.lane('hodo', status='running')
        self.assertNotIn('✅ 承認済み', status.summary_text(2977))

    def test_other_finished_lanes_do_not_hide_stopped_hodo(self):
        self.lane('hodo', status='stopped')
        self.lane('bcin', status='awaiting_final_approval', step='dc_reso', opts={})
        text = status.summary_text(2977)
        self.assertIn('停止中・処理完了のレーンあり', text.splitlines()[0])
        self.assertIn('BcIn / BLC1', text)

    def test_revoked_final_approval_is_not_shown_as_approved(self):
        journal = self.directory / "approval_journal.jsonl"
        journal.write_text(
            '{"event":"approve","subject_sha":"abcdef012345","lane":"bcin"}\n'
            '{"event":"revoke","subject_sha":"abcdef012345","lane":"bcin",'
            '"reason":"rewound to dc_ch_resi"}\n',
            encoding="utf-8",
        )
        label = status._archived_action_status(2977, "awaiting_final_approval:abcdef01")
        self.assertIn("承認無効", label)
        self.assertNotIn("承認済み", label)

    def test_completed_coordinator_is_shown_as_calibration_complete(self):
        write_json(self.directory / 'calib_dispatch_state.json', {
            'status': 'done', 'finished': True, 'mode': 'lane_coordinator',
            'lanes': {'bcout': 'approved', 'bcin': 'approved', 'd5': 'approved'},
        })
        for lane in ('bcout', 'bcin', 'd5'):
            self.lane(lane, status='approved', step='d5_pass')
        text = status.summary_text(2977)
        self.assertIn('— ✅ 較正完了', text.splitlines()[0])
        self.assertNotIn('最終承認待ち', text)

    def test_old_coordinator_approval_action_is_invalidated(self):
        parent = {
            'status': 'awaiting_final_approval', 'finished': True,
            'mode': 'lane_coordinator', 'step': 'lanes',
        }
        with mock.patch.object(status.calib_approval, 'build_subject', return_value={}), \
             mock.patch.object(status.calib_approval, 'subject_sha', return_value='12345678abcd'):
            label = status._action_status(
                2977, 'awaiting_final_approval:12345678', parent, [('', parent)],
            )
        self.assertEqual(label, '全体承認は不要・各レーンで承認')

    def test_parent_update_uses_original_ts_and_deduplicates(self):
        self.lane('hodo')
        self.thread()
        path = self.directory/'lanes/hodo/calib_dispatch_state.json'
        before = path.read_bytes()
        with mock.patch.object(slack_notify,'_api',return_value=(True,{},'ok')) as api:
            self.assertEqual(status.refresh_parent(2977),(True,'updated'))
            self.assertEqual(status.refresh_parent(2977),(True,'unchanged'))
        api.assert_called_once()
        self.assertEqual(api.call_args.args[0],'chat.update')
        self.assertEqual(api.call_args.args[2]['ts'],'100.001')
        self.assertEqual(path.read_bytes(),before)

    def test_state_change_refreshes_the_same_parent(self):
        self.lane('hodo'); self.thread()
        with mock.patch.object(slack_notify, '_api', return_value=(True, {}, 'ok')) as api:
            status.refresh_parent(2977)
            self.lane('hodo', status='held', rc=0, hold={'decision':None})
            status.refresh_parent(2977)
        self.assertEqual(api.call_count, 2)
        self.assertTrue(all(call.args[0] == 'chat.update' for call in api.call_args_list))
        self.assertTrue(all(call.args[2]['ts'] == '100.001' for call in api.call_args_list))
        self.assertIn('確認待ち', api.call_args.args[2]['text'])

    def test_failure_retries_and_no_thread_is_created(self):
        self.lane('hodo')
        with mock.patch.object(slack_notify,'_api') as api:
            self.assertTrue(status.refresh_parent(2977)[0])
        api.assert_not_called()
        self.assertFalse(slack_notify.state_path(2977).exists())
        self.thread()
        with mock.patch.object(slack_notify,'_api',return_value=(False,{},'rate limit')):
            self.assertEqual(status.refresh_parent(2977),(False,'rate limit'))
        self.assertNotIn('header_status',slack_notify.load_state(2977))
        with mock.patch.object(slack_notify,'_api',return_value=(True,{},'ok')) as api:
            self.assertTrue(status.refresh_parent(2977)[0])
        api.assert_called_once()

    def test_parent_message_update_uses_global_outbound_gate(self):
        self.lane('hodo')
        self.thread()
        with mock.patch.object(
            slack_notify, 'outbound_transaction',
            wraps=slack_notify.outbound_transaction,
        ) as outbound, mock.patch.object(
            slack_notify, '_api', return_value=(True, {}, 'ok'),
        ):
            ok, message = status.refresh_parent(2977)
        self.assertTrue(ok, message)
        outbound.assert_called_once()

    def test_concurrent_pdf_receipt_is_preserved_and_not_blocked_by_network(self):
        self.lane('hodo'); self.thread()
        finished = threading.Event()
        def upload():
            with locked_path(slack_notify.state_path(2977)):
                state = slack_notify.load_state(2977)
                state['posts']['current'] = {'pdf':'new.pdf'}
                slack_notify.save_state(2977,state)
            finished.set()
        def api(*args):
            worker = threading.Thread(target=upload)
            worker.start()
            self.assertTrue(finished.wait(2), 'parent update blocked PDF state lock during network call')
            worker.join()
            return True,{},'ok'
        with mock.patch.object(slack_notify,'_api',side_effect=api):
            self.assertTrue(status.refresh_parent(2977)[0])
        self.assertEqual(slack_notify.load_state(2977)['posts']['current']['pdf'],'new.pdf')

    def test_only_the_active_undecided_gate_is_recolored_once(self):
        hold={'id':'live','source':'step_gate','step':'hodo_hdphc','index':0,'decision':None}
        self.lane('hodo',status='held',index=0,rc=0,hold=hold)
        key='step_gate:0:hodo_hdphc:hodo:live'
        self.thread(failures={key:{'text':'run02977 Hodo\n【確認待ち】完了','ts':'101.2'}})
        path=self.directory/'lanes/hodo/calib_dispatch_state.json'
        before=path.read_bytes()
        with mock.patch.object(slack_notify,'_api',return_value=(True,{},'ok')) as api:
            status.refresh_review_colors(2977)
            status.refresh_review_colors(2977)
        api.assert_called_once()
        payload=api.call_args.args[2]
        self.assertEqual(payload['ts'],'101.2')
        self.assertEqual(payload['attachments'][0]['color'],'#E3A008')
        actions=next(b for b in payload['attachments'][0]['blocks'] if b['type']=='actions')
        self.assertTrue(all(e['value']=='2977:live' for e in actions['elements']))
        self.assertEqual(path.read_bytes(),before)
        self.thread(failures={key:{'text':'old','ts':'101.2'}})
        hold['decision']='stop'
        self.lane('hodo',status='held',index=0,hold=hold)
        with mock.patch.object(slack_notify,'_api') as api:
            status.refresh_review_colors(2977)
        api.assert_not_called()

    def test_old_channel_is_never_updated(self):
        self.lane('hodo'); self.thread(channel_id='OLD')
        with mock.patch.object(slack_notify,'_api') as api:
            self.assertIn('current channel',status.refresh_parent(2977)[1])
        api.assert_not_called()

    def test_cancelled_final_approval_is_shown_as_user_consultation_wait(self):
        lane = self.lane('bcin', status='awaiting_final_approval', step='dc_reso', opts={})
        subject_sha = status.calib_approval.subject_sha(
            status.calib_approval.build_subject(2977, lane),
        )
        key = f"awaiting_final_approval:{subject_sha[:8]}"
        self.thread(failures={key: {"text": "*run02977* 【中止】", "ts": "101.2"}})
        text = status.summary_text(2977)
        self.assertIn("中止・ユーザー相談待ち", text.splitlines()[0])
        self.assertIn("承認投稿を中止", text)
        self.assertNotIn("対応する最新の確認メッセージ", text)

    def test_cancelled_approval_subject_is_not_reposted(self):
        lane = self.lane('bcin', status='awaiting_final_approval', step='dc_reso', opts={})
        subject = status.calib_approval.build_subject(2977, lane)
        subject_sha = status.calib_approval.subject_sha(subject)
        key = f"awaiting_final_approval:{subject_sha[:8]}"
        failures = {key: {"text": "*run02977* 【中止】", "ts": "101.2"}}
        with mock.patch.object(status.calib_approval, 'notify_awaiting_slack') as notify:
            updated, errors = status._refresh_current_approval_posts(
                2977, {}, [("bcin", lane)], failures,
            )
        self.assertEqual(updated, [])
        self.assertEqual(errors, [])
        notify.assert_not_called()

if __name__ == '__main__': unittest.main()
