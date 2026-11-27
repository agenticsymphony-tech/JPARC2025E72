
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
# An isolated fixture must never spawn a worker, a ledger sync or a real shell.
# Individual tests replace this guard only with explicit local spawn mocks.
ops.subprocess.Popen=mock.Mock(side_effect=AssertionError("unexpected subprocess in D5 fixture"))
def expect_refusal(call):
    try:call()
    except SystemExit as e:assert e.code != 0
    else:raise AssertionError('operation was not refused')
"""


INTEGRATION = r"""
# Keep dispatcher command building, run_steps, held-state IO, plan validation,
# final-QA state, and approval real; stub only decode/fit and external services.
cd.prepare_group_user_params=mock.Mock()
cd._ensure_slack_bot_for_gates=mock.Mock()
approval.notify_awaiting_slack=mock.Mock(return_value=(True,'slack skip: isolated'))
approval.notify_exit_check_slack=mock.Mock(return_value=(True,'slack skip: isolated'))
approval.notify_stopped_slack=mock.Mock(return_value=(True,'slack skip: isolated'))
approval.notify_step_gate_slack=mock.Mock(return_value=(True,'slack skip: isolated'))
cd.wait_held_decision=mock.Mock(return_value='continue')
from common.lib import calib_anomaly
calib_anomaly.read_check_reason=mock.Mock(return_value='isolated not converged')
commands=[]
returns=[0]
def decode_fit(cmd,**kwargs):
    commands.append((cmd,kwargs))
    assert param.read_text()=='latest calibration constants\n'
    assert '--only-pass 3' in cmd and '--max-iter 3' in cmd
    assert '--local' in cmd and '--kaon' in cmd
    assert kwargs['env']['E72_CALIB_AUTO']=='0'
    marker.write_text('new convergence\n')
    return returns.pop(0),''
cd.runner.sh=mock.Mock(side_effect=decode_fit)
def resume_exit(expected):
    try:cd.do_resume(cfg,False,lane='d5')
    except SystemExit as e:assert e.code==expected,(e.code,expected)
    else:raise AssertionError('run_steps did not exit')
def approve_exit(expected_subject,expected):
    try:cd.do_approve(cfg,None,'slack','U',expected_subject)
    except SystemExit as e:assert e.code==expected,(e.code,expected)
    else:raise AssertionError('approve did not exit')
"""

class D5FinalRepeatTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        populate_dispatch_lib(REPO, self.root)
        shutil.copy2(REPO / "common/lib/calib_ops.py", self.root / "common/lib")
        shutil.copy2(REPO / "calibration/scripts/calib_slack_bot.py", self.root / "calibration/scripts")
        for name in ["local_notify_config.py", "phc_range_gate.py"]:
            (self.root / "common/lib" / name).write_text("")
        self.env = {**os.environ, "PYTHONPATH": str(self.root)}

    def check(self, code):
        proc = subprocess.run(
            [sys.executable, "-c", BOOTSTRAP + "\n" + code],
            cwd=self.root, env=self.env, text=True, capture_output=True, timeout=20,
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
import yaml
session.write_text(yaml.safe_dump(cfg))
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


    def test_real_run_steps_reaches_new_manual_qa_then_approval(self):
        self.check(INTEGRATION+r"""
new,_=cd.apply_d5_again(run,sha)
resume_exit(0)
fresh=cd.read_state(run,lane='d5')
assert fresh['status']=='awaiting_final_approval' and fresh['finished']
assert fresh['d5_review_generation']==new['d5_review_generation']
assert fresh['d5_repeat_round']==1 and fresh['rc']==0
assert fresh['plan']==plan and len(commands)==1
assert cd.wait_held_decision.call_count==0
assert approval.notify_step_gate_slack.call_count==0
assert [x['index'] for x in fresh['steps']]==[0,1,2]
assert 'approval' not in fresh and fresh.get('approval_mode')!='auto'
assert all(cd.state_path(run,lane=k).read_bytes()==v for k,v in other.items())
approve_exit(sha,1)
fresh_sha=approval.subject_sha(approval.build_subject(run,fresh))
approve_exit(fresh_sha,0)
assert cd.read_state(run,lane='d5')['status']=='approved'
""")

    def test_real_check_refit_and_continue_preserve_review_generation(self):
        self.check(INTEGRATION+r"""
new,_=cd.apply_d5_again(run,sha)
returns[:]=[3,0]
def refit(run,hold_id,**kw):
    held=cd.read_state(run)
    assert held['status']=='held'
    assert held['d5_review_generation']==new['d5_review_generation']
    return 'refit' if held['hold']['source']=='exit_check' else 'continue'
cd.wait_held_decision=mock.Mock(side_effect=refit)
resume_exit(0)
fresh=cd.read_state(run,lane='d5')
assert fresh['rc']==0 and len(commands)==2
assert fresh['status']=='awaiting_final_approval'
assert fresh['d5_repeat_round']==1
assert [x['rc'] for x in fresh['steps']][-2:]==[3,0]
# A deliberate CHECK continue is preserved as rc=3 at final QA, not made OK.
next_sha=approval.subject_sha(approval.build_subject(run,fresh))
cd.apply_d5_again(run,next_sha);returns[:]=[3]
cd.wait_held_decision=mock.Mock(return_value='continue')
resume_exit(3)
fresh=cd.read_state(run,lane='d5')
assert fresh['status']=='awaiting_final_approval' and fresh['rc']==3
assert fresh['d5_repeat_round']==2
""")

    def test_real_check_stop_does_not_claim_completion(self):
        self.check(INTEGRATION+r"""
cd.apply_d5_again(run,sha);returns[:]=[3]
cd.wait_held_decision=mock.Mock(return_value='stop')
resume_exit(3)
fresh=cd.read_state(run,lane='d5')
assert fresh['status']=='held' and not fresh['finished']
expect_refusal(lambda:cd.apply_d5_again(run,sha))
assert approval.notify_awaiting_slack.call_count==0
""")

    def test_spawn_failure_retains_recoverable_manual_repeat(self):
        self.check(INTEGRATION+r"""
session=ops.session_yml(run);session.parent.mkdir(parents=True,exist_ok=True)
import yaml
session.write_text(yaml.safe_dump(cfg))
with mock.patch.object(ops,'_spawn_background',return_value=(False,'cannot spawn')):
    ok,msg=ops.run_dispatch('d5-again',run,subject_sha=sha)
assert not ok and '準備しましたが再開できませんでした' in msg
fresh=cd.read_state(run,lane='d5')
assert fresh['status']=='stopped' and fresh['d5_repeat_round']==1
assert 'approval' not in fresh and cd.resume_start_index(fresh)==2
expect_refusal(lambda:cd.apply_d5_again(run,sha))
resume_exit(0)
assert cd.read_state(run,lane='d5')['status']=='awaiting_final_approval'
""")

    def test_failed_state_write_restores_prior_qa_marker(self):
        self.check(r"""
state['gate_waiter_pid']=123
cd.write_state(run,state,lane='d5')
before=d5path.read_bytes();before_marker=marker.read_bytes()
with mock.patch.object(cd,'write_state',side_effect=OSError('isolated write failure')):
    try:cd.apply_d5_again(run,sha)
    except OSError:pass
    else:raise AssertionError('write failure lost')
assert d5path.read_bytes()==before and marker.read_bytes()==before_marker
fresh,_=cd.apply_d5_again(run,sha)
assert 'gate_waiter_pid' not in fresh
""")

    def test_parallel_claims_create_exactly_one_repeat(self):
        self.check(r"""
import concurrent.futures,threading
barrier=threading.Barrier(4)
def claim(i):
    barrier.wait()
    try:cd.apply_d5_again(run,sha,user_id=str(i));return 'claimed'
    except SystemExit:return 'refused'
with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
    outcomes=list(pool.map(claim,range(4)))
assert outcomes.count('claimed')==1,outcomes
assert cd.read_state(run,lane='d5')['d5_repeat_round']==1
assert len(list(d5path.parent.glob('d5_repeat_history/*.json')))==1
assert all(cd.state_path(run,lane=k).read_bytes()==v for k,v in other.items())
""")

    def test_cli_approve_cannot_overwrite_concurrent_repeat(self):
        self.check(r"""
import concurrent.futures,threading
claimed=threading.Event();release=threading.Event();approve_started=threading.Event()
real_write=cd.write_state
def slow_write(number,payload,**kw):
    if payload.get('d5_review_generation') and payload.get('status')=='stopped':
        claimed.set()
        assert release.wait(5)
    return real_write(number,payload,**kw)
cd.write_state=slow_write
def repeat():
    cd.apply_d5_again(run,sha);return 'repeated'
def approve():
    approve_started.set()
    try:cd.do_approve(cfg,None,'cli','U',sha)
    except SystemExit as e:return e.code
with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
    f1=pool.submit(repeat);assert claimed.wait(5)
    f2=pool.submit(approve);assert approve_started.wait(5)
    release.set()
    assert f1.result(timeout=5)=='repeated'
    assert f2.result(timeout=5)!=0
fresh=cd.read_state(run,lane='d5')
assert fresh['status']=='stopped' and fresh['d5_repeat_round']==1
assert 'approval' not in fresh
""")


    def test_d5_intermediate_gate_and_check_remain_explicit(self):
        self.check(INTEGRATION+r"""
assert marker.is_file()
assert cd.should_gate_after_step(run,'d5_pass',0,has_next=True,automatic=False)
assert not cd.should_gate_after_step(run,'d5_pass',0,has_next=False,automatic=False)
assert not cd.should_gate_after_step(run,'d5_pass',3,has_next=False,automatic=False)
# Existing approved-state revoke behavior still uses the same subject.
cd.write_state(run,{**state,'status':'approved',
 'approval':{'subject_sha':sha,'subject':approval.build_subject(run,state)}},lane='d5')
try:cd.do_revoke(cfg,'isolated revoke',sha)
except SystemExit as e:assert e.code==0
assert cd.read_state(run,lane='d5')['status']=='awaiting_final_approval'
""")


    def test_session_mismatch_is_rejected_before_mutating_final_qa(self):
        self.check(r"""
import yaml
session=ops.session_yml(run);session.parent.mkdir(parents=True,exist_ok=True)
before=d5path.read_bytes();before_marker=marker.read_bytes()
for invalid in [{**cfg,'kaon':False},{**cfg,'run':2}]:
    session.write_text(yaml.safe_dump(invalid))
    with mock.patch.object(ops,'_spawn_background') as spawn:
        ok,msg=ops.run_dispatch('d5-again',run,subject_sha=sha)
        assert not ok and spawn.call_count==0
    assert d5path.read_bytes()==before and marker.read_bytes()==before_marker
assert not list(d5path.parent.glob('d5_repeat_history/*.json'))
# A mixed parent session resolves the saved D5 lane plan, not Hodo's steps.
session.write_text(yaml.safe_dump({**cfg,'steps':[{'hodo_t0':{}}]+cfg['steps']}))
cd.dump_lane_session(cfg,'d5',cfg['steps'])
with mock.patch.object(ops,'_spawn_background',return_value=(True,'mocked')) as spawn:
    ok,msg=ops.run_dispatch('d5-again',run,subject_sha=sha)
    assert ok and spawn.call_args.args[0][-2:]==['--lane','d5']
""")


    def test_real_refit_after_stopped_check_clears_skip_marker(self):
        self.check(INTEGRATION+r"""
cd.apply_d5_again(run,sha);returns[:]=[3]
cd.wait_held_decision=mock.Mock(return_value='stop')
resume_exit(3)
held=cd.read_state(run,lane='d5')
assert marker.exists() and held['status']=='held'
decided=cd.apply_decide(run,'refit',hold_id=held['hold']['id'],user_id='U')
assert decided['status']=='stopped'
assert marker.exists()  # decide itself only records the requested operation
real_fit=decode_fit
def require_recalculation(cmd,**kwargs):
    assert not marker.exists(),'requested pass would otherwise be skipped as converged'
    return real_fit(cmd,**kwargs)
cd.runner.sh=mock.Mock(side_effect=require_recalculation)
cd.wait_held_decision=mock.Mock(return_value='continue');returns[:]=[0]
resume_exit(0)
fresh=cd.read_state(run,lane='d5')
assert fresh['status']=='awaiting_final_approval' and fresh['d5_repeat_round']==1
assert fresh['rc']==0 and len(commands)==2
""")


    def test_legacy_top_level_final_qa_can_repeat_and_approve(self):
        self.check(INTEGRATION+r"""
cd.write_state(run,state,lane='')
d5path.unlink()  # remove only this disposable fixture's duplicate lane state
new,lane=cd.apply_d5_again(run,sha)
assert lane=='' and new['d5_repeat_round']==1
try:cd.do_resume(cfg,False)
except SystemExit as e:assert e.code==0
else:raise AssertionError('legacy resume did not finish')
fresh=cd.read_state(run,lane='')
assert fresh['status']=='awaiting_final_approval'
assert fresh['d5_review_generation']==new['d5_review_generation']
assert not cd.state_path(run,lane='d5').exists()
fresh_sha=approval.subject_sha(approval.build_subject(run,fresh))
approve_exit(fresh_sha,0)
assert cd.read_state(run,lane='')['status']=='approved'
assert all(cd.state_path(run,lane=k).read_bytes()==v for k,v in other.items())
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
