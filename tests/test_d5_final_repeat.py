
"""Final D5 review repetition in a hermetic dispatch tree; no real jobs or Slack."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from dispatch_isolation import populate_dispatch_lib

REPO = Path(__file__).resolve().parents[1]
BOOTSTRAP = r"""
import json, os, sys, types, runpy
from pathlib import Path
from unittest import mock
sys.path.insert(0, str(Path.cwd() / 'calibration/scripts'))
import calib_dispatch as cd
from common.lib import calib_approval as approval, calib_ops as ops, calib_lanes
run = 1
cfg = {'run':run, 'kaon':True, 'force':False, 'local':True, 'max_iter':3, 'auto':True,
       'steps':[{'d5_pass':{'pass':i,'allow_skip':True}} for i in [1,2,3]]}
plan = cd.plan_of(cfg)
d5path = cd.state_path(run, lane='d5')
d5path.parent.mkdir(parents=True, exist_ok=True)
state = {'run':run,'lane':'d5','status':'awaiting_final_approval','finished':True,
         'index':2,'step':'d5_pass','opts':dict(plan['steps'][2]['opts']),
         'rc':0,'plan':plan,'updated_at':'2026-11-28T00:00:00Z',
         'steps':[{'index':i,'step':'d5_pass','rc':0,'opts':dict(row['opts'])}
                  for i,row in enumerate(plan['steps'])],
         'unverified':[]}
cd.write_state(run,state,lane='d5')
for lane,status,step in [('bcin','approved','dc_reso'),('bcout','approved','dc_reso'),
                         ('hodo','running','hodo_t0')]:
    path=cd.state_path(run,lane=lane);path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text(json.dumps({'run':run,'lane':lane,'status':status,
                               'step':step,'finished':status=='approved'}))
other={lane:cd.state_path(run,lane=lane).read_bytes() for lane in ['bcin','bcout','hodo']}
marker=cd.d5_converged_path(run);marker.parent.mkdir(parents=True,exist_ok=True)
marker.write_text('converged pass 3\n')
param=Path('param/DCGEO/e72/DCGeomParam_run00001_K')
param.parent.mkdir(parents=True,exist_ok=True);param.write_text('latest calibration constants\n')
approval.build_subject=lambda run,st: {'scope':st.get('step'),'generation':st.get('d5_review_generation'),'missing':[]}
sha=approval.subject_sha(approval.build_subject(run,state))
approval.append_approval_journal=mock.Mock()
cd.append_progress=mock.Mock()
cd.sync_run_ledger=mock.Mock()
cd.sync_hodo_group_status=mock.Mock()
cd.sync_coordinator_completion=mock.Mock(return_value=False)
approval.missing_slack_qa_deliveries=mock.Mock(return_value=[])
def expect_refusal(call):
    try:call()
    except SystemExit as e:assert e.code != 0
    else:raise AssertionError('operation was not refused')
"""

class D5FinalRepeatTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        populate_dispatch_lib(REPO, self.root)
        (self.root / "calibration/scripts/calib_session.py").write_text("")
        shutil.copy2(REPO / "common/lib/calib_ops.py", self.root / "common/lib")
        shutil.copy2(REPO / "calibration/scripts/calib_slack_bot.py", self.root / "calibration/scripts")
        for name in ["local_notify_config.py", "phc_range_gate.py"]:
            (self.root / "common/lib" / name).write_text("")
        self.env = {**os.environ, "PYTHONPATH": str(self.root)}

    def check(self, code):
        proc = subprocess.run(
            [sys.executable, "-c", BOOTSTRAP + "\n" + code],
            cwd=self.root, env=self.env, text=True, capture_output=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_claim_repeats_last_pass_with_current_params_and_preserves_other_lanes(self):
        self.check(r"""
before=param.read_bytes()
new,lane=cd.apply_d5_again(run,sha,user_id='U')
assert lane=='d5'
assert new['index']==2 and new['opts']==plan['steps'][2]['opts']
assert cd.resume_start_index(new)==2
assert new['status']=='stopped' and new['finished'] is False
assert new['d5_repeat_round']==1 and new['d5_review_generation']
assert not marker.exists() and param.read_bytes()==before
assert [x['index'] for x in new['steps']]==[0,1]
assert list(d5path.parent.glob('d5_repeat_history/*.json'))
assert list(d5path.parent.glob('d5_repeat_history/*.converged.txt'))
assert all(cd.state_path(run,lane=k).read_bytes()==v for k,v in other.items())
assert cd.append_progress.call_args.kwargs['stage'].startswith('additional iteration 1')
""")

    def test_stale_subject_and_double_click_are_rejected_without_marker_reset(self):
        self.check(r"""
before=d5path.read_bytes()
expect_refusal(lambda:cd.apply_d5_again(run,'stale'))
assert d5path.read_bytes()==before and marker.exists()
new,lane=cd.apply_d5_again(run,sha)
expect_refusal(lambda:cd.apply_d5_again(run,sha))
assert len(list(d5path.parent.glob('d5_repeat_history/*.json')))==1
# Even identical artifacts get a new subject after a repeated pass.
new.update(status='awaiting_final_approval',finished=True,rc=0)
cd.write_state(run,new,lane='d5');marker.write_text('new convergence')
expect_refusal(lambda:cd.apply_d5_again(run,sha))
assert marker.exists()
next_sha=approval.subject_sha(approval.build_subject(run,new))
second,_=cd.apply_d5_again(run,next_sha)
assert second['d5_repeat_round']==2
""")

    def test_active_or_approved_lane_and_revoked_dc_dependency_are_not_repeated(self):
        self.check(r"""
for status in ['running','held','approved']:
    changed={**state,'status':status,'finished':status=='approved'}
    cd.write_state(run,changed,lane='d5')
    expect_refusal(lambda:cd.apply_d5_again(run,sha))
    assert marker.exists()
cd.write_state(run,state,lane='d5')
path=cd.state_path(run,lane='bcin')
path.write_text(json.dumps({'status':'awaiting_final_approval'}))
expect_refusal(lambda:cd.apply_d5_again(run,sha))
assert marker.exists()
""")

    def test_resume_keeps_plan_and_forces_manual_final_qa(self):
        self.check(r"""
new,lane=cd.apply_d5_again(run,sha)
cd.prepare_group_user_params=mock.Mock()
cd.cfg_for_lane_resume=mock.Mock(return_value=cfg)
cd.validate_residual_before_resume=mock.Mock()
cd._ensure_slack_bot_for_gates=mock.Mock()
cd.run_steps=mock.Mock()
cd.do_resume(cfg,False,lane='d5')
args=cd.run_steps.call_args.args
assert args[0]['auto'] is False
assert args[0]['local'] is True and args[0]['kaon'] is True
assert args[2]==2
# auto is not part of the persisted fingerprint.
cd.require_resume_plan(args[0],new)
with mock.patch.dict(os.environ,{calib_lanes.LANE_ENV:'d5'}):
    payload=cd.make_payload(run,2,'d5_pass',new['opts'],0,True,
                            new['steps'],approval.STATUS_AWAITING,plan=plan)
    assert payload['d5_review_generation']==new['d5_review_generation']
    assert payload['d5_repeat_round']==1
    approval.notify_awaiting_slack=mock.Mock(return_value=(True,'slack skip: test'))
    cd.mark_awaiting_final(run,payload,automatic=False)
fresh=cd.read_state(run,lane='d5')
assert fresh['status']=='awaiting_final_approval' and 'approval' not in fresh
""")

    def test_old_approval_stays_invalid_and_new_manual_approval_still_works(self):
        self.check(r"""
new,lane=cd.apply_d5_again(run,sha)
new.update(status='awaiting_final_approval',finished=True,rc=0)
cd.write_state(run,new,lane='d5')
expect_refusal(lambda:cd.do_approve(cfg,None,'slack','U',sha))
fresh_sha=approval.subject_sha(approval.build_subject(run,new))
try:cd.do_approve(cfg,None,'slack','U',fresh_sha)
except SystemExit as e:assert e.code==0
else:raise AssertionError('approve should exit0')
assert cd.read_state(run,lane='d5')['status']=='approved'
""")

    def test_ops_starts_only_one_d5_resume_and_requires_subject(self):
        self.check(r"""
session=ops.session_yml(run);session.parent.mkdir(parents=True,exist_ok=True)
session.write_text('run: 1\nsteps:\n  - d5_pass: {pass: 3}\n')
spawn=mock.Mock(return_value=(True,'resume mocked'))
with mock.patch.object(ops,'_spawn_background',spawn):
    ok,msg=ops.run_dispatch('d5-again',run,subject_sha=sha,user_id='U')
    assert ok and '追加反復1回目' in msg
    command=spawn.call_args.args[0]
    assert command[2]=='resume' and command[-2:]==['--lane','d5']
    ok,msg=ops.run_dispatch('d5-again',run,subject_sha=sha,user_id='U')
    assert not ok and spawn.call_count==1
op,number,error,extras=ops.parse_calib_text('d5-again 1:subject')
assert (op,number,error,extras)==('d5-again',1,'',{'subject_sha':'subject'})
ok,msg=ops.run_dispatch('d5-again',run)
assert not ok
""")

    def test_final_ui_and_exit_check_make_d5_choices_explicit(self):
        self.check(r"""
blocks=approval.awaiting_action_blocks(run,sha,state)
buttons=blocks[1]['elements']
assert [b['action_id'] for b in buttons]==['calib_approve_run','calib_d5_again']
assert '承認して完了' in buttons[0]['text']['text']
assert buttons[1]['value']=='1:'+sha
assert '\n承認して完了' in blocks[0]['text']['text']
held=approval.exit_check_action_blocks(run,'d5_pass',2,hold_id='h',
                                     lane='d5',reason='EXIT_CHECK rc=3')
assert held[1]['elements'][0]['text']['text']=='要確認を残して次へ'
assert '最終QA' in held[0]['text']['text'] and '承認・収束扱いにはしません' in held[0]['text']['text']
hodo={**state,'step':'hodo_hdprm','lane':'hodo'}
buttons=approval.awaiting_action_blocks(run,sha,hodo)[1]['elements']
assert [b['action_id'] for b in buttons]==['calib_approve_run','calib_revoke_run']
""")

    def test_invalid_final_index_does_not_rewind_or_clear_convergence(self):
        self.check(r"""
state['index']=1
cd.write_state(run,state,lane='d5')
before=d5path.read_bytes()
expect_refusal(lambda:cd.apply_d5_again(run,sha))
assert d5path.read_bytes()==before and marker.exists()
""")

    def test_slack_d5_action_is_registered_and_does_not_approve(self):
        self.check(r"""
class App:
    def __init__(self,**kw):self.handlers={}
    def command(self,name):return lambda fn:fn
    def action(self,name):
        def deco(fn):self.handlers[name]=fn;return fn
        return deco
    def view(self,name):return lambda fn:fn
sys.modules['slack_bolt']=types.SimpleNamespace(App=App)
bot=runpy.run_path('calibration/scripts/calib_slack_bot.py')
app=bot['build_app']({'token':'fake'})
assert 'calib_d5_again' in app.handlers
fn=app.handlers['calib_d5_again']
fn.__globals__['handle_calib_request']=mock.Mock(return_value=(True,'accepted',False))
from common.lib import slack_notify
slack_notify.colored_notice=lambda text,blocks:{'blocks':blocks}
respond=mock.Mock()
fn(mock.Mock(),{'user':{'id':'U'},'channel':{'id':'C'},
 'actions':[{'value':'1:subject','text':{'text':'D5 再度iter'}}]},respond)
request=fn.__globals__['handle_calib_request'].call_args.args[-1]
assert request=='d5-again 1:subject'
assert '新しいQA' in respond.call_args.kwargs['text']
assert respond.call_args.kwargs['replace_original'] is True
""")

    def test_actual_subject_generation_changes_even_when_artifacts_do_not(self):
        self.check(r"""
# Reload the real subject builder in the same isolated tree.
import importlib
approval=importlib.reload(approval)
old=approval.build_subject(run,state)
fresh=approval.build_subject(run,{**state,'d5_review_generation':'new-round'})
assert 'd5_review_generation' not in old
assert fresh['d5_review_generation']=='new-round'
assert approval.subject_sha(old)!=approval.subject_sha(fresh)
""")

if __name__ == "__main__":
    unittest.main()
