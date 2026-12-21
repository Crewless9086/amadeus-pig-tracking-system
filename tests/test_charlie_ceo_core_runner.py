"""Typed CORE runner boundaries with actual source and synthetic dependencies.

No product import, real environment, database, network, model, subprocess,
NativeWorktree, candidate application or Linux sandbox is executed here.
"""
import ast
import builtins
import contextlib
import copy
from datetime import datetime, timezone
from decimal import Decimal
import io
import json
from pathlib import Path
import re
import sys
import types
import unittest
import urllib.request
import urllib.error
import uuid
from unittest import mock

ROOT=Path(__file__).resolve().parents[1]
BUDGET_SOURCE=(ROOT/'modules/oom_sakkie/model_budget.py').read_bytes().decode()
PROVIDER_SOURCE=(ROOT/'modules/charlie/anthropic_provider.py').read_bytes().decode()
BRIDGE_SOURCE=(ROOT/'modules/charlie/execution_bridge.py').read_bytes().decode()
CURRENT={'allowed':True,'model_cost_limit':'1','command_id':'CMD-TEST','mission_id':'M-TEST',
 'scope_hash':'f'*64,'policy_id':'POLICY-TEST'}
CONTEXT={'mission_id':'M-TEST','command_id':'CMD-TEST','execution_id':'E-TEST','agent':'builder','attempt':1}

class Cursor:
 def __init__(self,test):self.test=test;self.rows=[]
 def execute(self,sql,params=()):
  self.test.sql.append(sql)
  if 'pg_advisory_xact_lock' in sql:self.rows=[]
  elif 'select status, coalesce(metadata_json' in sql:self.rows=[('in_progress',{'ceo_delegation':{'version':'charlie_ceo_core_delegation_v1'}},datetime(2026,12,20,tzinfo=timezone.utc))]
  elif "at time zone 'Africa/Johannesburg'" in sql:self.rows=[('2026-12-20',)]
  elif 'select review_json' in sql:
   if 'command_id' in sql:self.rows=[(copy.deepcopy(x),) for x in self.test.events if x.get('command_id')==params[2]]
   else:self.rows=[(copy.deepcopy(x),) for x in self.test.events if x['day']==params[1].split(':',1)[1]]
  elif 'insert into public.sam_live_stock_conversation_review_events' in sql:
   self.test.events.append(json.loads(params[3]));self.rows=[(params[0],)]
  else:raise AssertionError('unselected SQL:'+sql)
 def fetchone(self):return self.rows.pop(0) if self.rows else None
 def fetchall(self):result=self.rows;self.rows=[];return result

class BoundaryTests(unittest.TestCase):
 def setUp(self):
  def denied(*a,**k):raise AssertionError('REAL external IO forbidden')
  for target in ('urllib.request.urlopen','urllib.request.build_opener','socket.socket','socket.create_connection','subprocess.Popen','subprocess.run'):
   patcher=mock.patch(target,side_effect=denied);patcher.start();self.addCleanup(patcher.stop)
  self.events=[];self.sql=[];self.http=0;self.secrets=0;self.transactions=0;self.authority=True
  self.limit='1';self.reserve_authority=None;self.bad_usage=False;self.commit_unknown=False;self.runner=True
  self.fake_bridge=types.SimpleNamespace(_ceo_core_runner_current=lambda *a,**k:{'allowed':self.runner},
   _ceo_core_context_current=lambda *a,**k:{**CURRENT,'allowed':self.authority,'model_cost_limit':self.limit,'status':'current' if self.authority else 'revoked'})
  def verify(*a,**k):return self.reserve_authority if self.reserve_authority is not None else {**CURRENT,'allowed':self.authority,'model_cost_limit':self.limit}
  @contextlib.contextmanager
  def transaction(**kwargs):
   self.transactions+=1
   yield Cursor(self)
   if self.commit_unknown:
    self.commit_unknown=False
    raise RuntimeError('synthetic commit result UNKNOWN')
  self.modules={
   'modules.charlie.email_store':types.SimpleNamespace(transaction=transaction),
   'modules.charlie.executive_store':types.SimpleNamespace(verify_ceo_core_command_cursor=verify),
   'modules.charlie.execution_bridge':self.fake_bridge,
   'modules.charlie.environment':types.SimpleNamespace(env_value=lambda *a,**k:''),
   'modules.oom_sakkie.bounded_postgres_read':types.SimpleNamespace(connect_bounded_postgres=lambda **k:(_ for _ in ()).throw(AssertionError('realDB forbidden'))),
   'os':types.SimpleNamespace(environ={}),
  }
  old_import=builtins.__import__
  def importing(name,*args,**kwargs):
   if name in self.modules:return self.modules[name]
   if name.startswith('modules.') or name.startswith('scripts.'):raise AssertionError('product import forbidden:'+name)
   return old_import(name,*args,**kwargs)
  safe=dict(vars(builtins));safe['__import__']=importing
  safe['open']=lambda *a,**k:(_ for _ in ()).throw(AssertionError('filesystem forbidden'))
  self.budget={'__name__':'synthetic_budget','__builtins__':safe}
  exec(compile(BUDGET_SOURCE,'actual_budget_after.py','exec'),self.budget)
  self.modules['modules.oom_sakkie.model_budget']=types.SimpleNamespace(**self.budget)
  self.provider={'__name__':'synthetic_provider','__builtins__':safe}
  exec(compile(PROVIDER_SOURCE,'actual_provider_after.py','exec'),self.provider)
  def secret():self.secrets+=1;return 'synthetic-only'
  self.provider['anthropic_api_key']=secret
 def opener(self,request,timeout):
  self.http+=1
  # Every actual synthetic POST follows an existing durable reservation.
  self.assertTrue(any(x['state']=='reserved' for x in self.events))
  data=json.loads(request.data)
  usage={'input_tokens':20,'output_tokens':10,'cache_creation_input_tokens':0,'cache_read_input_tokens':0}
  if self.bad_usage:usage.pop('cache_creation_input_tokens')
  raw=json.dumps({'model':'claude-sonnet-5','content':[{'type':'text','text':'synthetic-result'}],'usage':usage}).encode()
  return self.budget['BufferedResponse'](raw,status=200)
 def call(self,context=None):
  return self.provider['run_anthropic_prompt']('synthetic input',model='claude-sonnet-5',
   opener=self.opener,ceo_core_context=copy.deepcopy(context or CONTEXT))
 def test_valid_real_source_reserve_before_http_then_settle(self):
  result,code=self.call();self.assertEqual(code,200);self.assertTrue(result['ceo_core_budget_settled'])
  self.assertEqual(self.http,1);self.assertEqual(self.secrets,1)
  self.assertEqual([x['state'] for x in self.events],['reserved','settled'])
  self.assertEqual(self.transactions,2)
  self.assertFalse(any('set local' in q or 'set transaction' in q for q in self.sql))
 def test_revoked_authority_blocks_secret_and_http(self):
  self.authority=False;result,code=self.call();self.assertGreaterEqual(code,400)
  self.assertEqual((self.secrets,self.http,len(self.events)),(0,0,0))
 def test_zero_and_insufficient_task_quote_block_secret(self):
  for limit in ('0','0.000001'):
   self.limit=limit;result,code=self.call();self.assertEqual(result['status'],'ceo_core_model_cost_prerequisite_denied')
  self.assertEqual((self.secrets,self.http),(0,0))
 def test_unpriced_model_blocks_secret(self):
  result,code=self.provider['run_anthropic_prompt']('input',model='unknown-model',opener=self.opener,ceo_core_context=CONTEXT)
  self.assertEqual(result['status'],'configured_model_cost_reservation_unavailable')
  self.assertEqual((self.secrets,self.http),(0,0))
 def test_daily_cap_blocks_http_without_reserving_new_attempt(self):
  self.events=[{'attempt_id':'a'*32,'policy':self.budget['POLICY_VERSION'],'state':'reserved','day':'2026-12-20',
   'model':'old-priced','purpose':'legacy','input_token_bound':1,'output_token_bound':1,'reserved_micro_usd':1000000}]
  result,code=self.call();self.assertEqual(result['status'],'farm_model_daily_budget_exhausted');self.assertEqual(self.http,0)
  self.assertEqual(len(self.events),1)
 def test_unknown_usage_retains_full_reserve_blocks_next_effect_across_days(self):
  self.bad_usage=True;result,code=self.call();self.assertEqual(code,503);self.assertEqual(self.http,1)
  self.assertEqual([x['state'] for x in self.events],['reserved'])
  self.events[0]['day']='2026-12-19'
  next_context={**CONTEXT,'agent':'reviewer','attempt':2}
  result,code=self.call(next_context)
  self.assertEqual(result['status'],'ceo_core_model_prior_attempt_unresolved');self.assertEqual(self.http,1)
 def test_reserve_commit_unknown_authorizes_zero_http_then_holds(self):
  self.commit_unknown=True;result,code=self.call();self.assertEqual(code,503);self.assertEqual(self.http,0)
  result,code=self.call();self.assertEqual(result['status'],'ceo_core_model_prior_attempt_unresolved');self.assertEqual(self.http,0)
 def test_settled_attempt_replay_cannot_spend_twice(self):
  self.call();result,code=self.call();self.assertEqual(result['status'],'ceo_core_model_stage_attempt_replayed')
  self.assertEqual(self.http,1)
 def test_distinct_settled_stage_can_spend_under_same_task_cap(self):
  self.call();result,code=self.call({**CONTEXT,'agent':'reviewer','attempt':1})
  self.assertEqual(code,200);self.assertEqual(self.http,2)
 def test_runtime_lease_refusal_blocks_http(self):
  self.runner=False;result,code=self.call();self.assertEqual(result['status'],'ceo_core_execution_lease_unavailable')
  self.assertEqual(self.http,0)
 def test_ledger_contains_no_prompt_response_or_key(self):
  self.call();encoded=json.dumps(self.events)
  self.assertNotIn('synthetic input',encoded);self.assertNotIn('synthetic-result',encoded);self.assertNotIn('synthetic-only',encoded)
 def test_actual_structured_patch_parser_binds_revision_paths(self):
  node=next(x for x in ast.parse(BRIDGE_SOURCE).body if isinstance(x,ast.FunctionDef) and x.name=='_ceo_core_structured_patch')
  scope={'json':json};exec(compile(ast.Module(body=[node],type_ignores=[]),'actual_parser','exec'),scope)
  patch={'version':'charlie_ceo_core_patch_v1','input_revision':'a'*40,'requested_paths':['modules/example.py'],
   'unified_diff':'--- a/modules/example.py\n+++ b/modules/example.py\n','summary':'synthetic','artifact':{}}
  self.assertEqual(scope[node.name](json.dumps(patch),revision='a'*40,requested_paths=['modules/example.py']),patch)
  for change in ({'input_revision':'b'*40},{'requested_paths':['../outside.py']},{'extra':True}):
   with self.assertRaises(ValueError):scope[node.name](json.dumps({**patch,**change}),revision='a'*40,requested_paths=['modules/example.py'])


 def root_scope(self,names):
  from contextvars import ContextVar,copy_context
  import subprocess
  source_ast=ast.parse(BRIDGE_SOURCE)
  body=[x for x in source_ast.body if isinstance(x,ast.FunctionDef) and x.name in names]
  scope={'__name__':'synthetic_root','Path':Path,'REPO_ROOT':Path('/original-primary'),
   '_CEO_EXECUTION_ROOT':ContextVar('test_root',default=None),'_CEO_PREPARATION_CONTEXT':ContextVar('test_preparation',default=None),
   'DEFAULT_TIMEOUT_SECONDS':600,'json':json,'re':re,'ast':ast,'subprocess':subprocess}
  exec(compile(ast.Module(body=body,type_ignores=[]),'actual_root_helpers','exec'),scope)
  return scope
 def test_context_default_concurrent_typed_untyped_and_nested(self):
  from concurrent.futures import ThreadPoolExecutor
  from contextvars import copy_context
  scope=self.root_scope({'_execution_root'})
  self.assertEqual(scope['_execution_root'](),Path('/original-primary'))
  token=scope['_CEO_EXECUTION_ROOT'].set(Path('/typed-candidate'))
  try:
   with ThreadPoolExecutor(max_workers=2) as pool:
    self.assertEqual(pool.submit(scope['_execution_root']).result(),Path('/original-primary'))
    self.assertEqual(pool.submit(copy_context().run,scope['_execution_root']).result(),Path('/typed-candidate'))
   inner=scope['_CEO_EXECUTION_ROOT'].set(Path('/nested-candidate'))
   try:self.assertEqual(scope['_execution_root'](),Path('/nested-candidate'))
   finally:scope['_CEO_EXECUTION_ROOT'].reset(inner)
   self.assertEqual(scope['_execution_root'](),Path('/typed-candidate'))
  finally:scope['_CEO_EXECUTION_ROOT'].reset(token)
  self.assertEqual(scope['_execution_root'](),Path('/original-primary'))
  self.assertEqual(scope['REPO_ROOT'],Path('/original-primary'))
 def test_actual_v2_exception_restores_scoped_context(self):
  scope=self.root_scope({'run_agent_execution_bridge_v2','_execution_root','_ceo_core_typed'})
  mission={'mission_id':'M-TEST','metadata':{'ceo_delegation':{'version':'charlie_ceo_core_delegation_v1','command_id':'CMD-TEST'}}}
  scope['consume_final_agent_artifact']=lambda *a,**k:None
  scope['_load_execution_mission']=lambda **k:(mission,200,{})
  scope['_ceo_core_prepare_workspace']=lambda *a,**k:({'command_id':'CMD-TEST','worktree':Path('/typed-candidate'),'directory':Path('/owned-evidence')},200)
  observed=[]
  def stop(*a,**k):observed.append(scope['_execution_root']());raise RuntimeError('synthetic post-loader failure')
  scope['_ensure_execution_governance']=stop
  result,code=scope['run_agent_execution_bridge_v2'](mission_id='M-TEST',execute_codex=True)
  self.assertEqual(code,503);self.assertEqual(result['status'],'ceo_core_governed_execution_unknown')
  self.assertEqual(observed,[Path('/typed-candidate')]);self.assertEqual(scope['_execution_root'](),Path('/original-primary'))
  self.assertIsNone(scope['_CEO_PREPARATION_CONTEXT'].get())
 def test_actual_v2_injected_runner_stops_before_workspace(self):
  scope=self.root_scope({'run_agent_execution_bridge_v2','_ceo_core_typed'})
  mission={'mission_id':'M-TEST','metadata':{'ceo_delegation':{'version':'charlie_ceo_core_delegation_v1','command_id':'CMD-TEST'}}}
  scope['consume_final_agent_artifact']=lambda *a,**k:None
  scope['_load_execution_mission']=lambda **k:(mission,200,{})
  scope['_ceo_core_prepare_workspace']=lambda *a,**k:self.fail('workspace must not be touched')
  result,code=scope['run_agent_execution_bridge_v2'](mission_id='M-TEST',execute_codex=True,run_subprocess=lambda:None)
  self.assertEqual(code,423);self.assertEqual(result['status'],'configured_model_cost_reservation_unavailable')
 def test_actual_static_test_ids_pytest_and_unittest_nonzero(self):
  scope=self.root_scope({'_ceo_core_static_test_ids'})
  snippets=[{'path':'tests/test_one.py','content':'def test_plain():\n    assert True\n'.replace('\\n','\n')},
   {'path':'tests/test_two.py','content':'import unittest\nclass Example(unittest.TestCase):\n def test_method(self):\n  pass\n'.replace('\\n','\n')}]
  # AST source strings use actual source newlines, never test stdout inference.
  snippets[0]['content']='def test_plain():\n    assert True\n'.replace('\\n','\n')
  snippets[1]['content']='import unittest\nclass Example(unittest.TestCase):\n def test_method(self):\n  pass\n'.replace('\\n','\n')
  class Broker:
   def __init__(self,*a,**k):pass
   def read(self,paths):return snippets
  module=types.SimpleNamespace(ContextBroker=Broker)
  previous=sys.modules.get('modules.charlie.native_runner.execution');sys.modules['modules.charlie.native_runner.execution']=module
  try:
   expected=scope['_ceo_core_static_test_ids'](Path('/fake'),[x['path'] for x in snippets])
   self.assertEqual(expected,['tests/test_one.py::test_plain','tests/test_two.py::Example::test_method'])
   snippets[0]['content']='value=1'
   with self.assertRaises(ValueError):scope['_ceo_core_static_test_ids'](Path('/fake'),['tests/test_one.py'])
  finally:
   if previous is None:sys.modules.pop('modules.charlie.native_runner.execution',None)
   else:sys.modules['modules.charlie.native_runner.execution']=previous
 def test_actual_static_test_ids_refuse_decorated_dynamic_collection(self):
  scope=self.root_scope({'_ceo_core_static_test_ids'})
  class Broker:
   def __init__(self,*a,**k):pass
   def read(self,paths):return [{'path':'tests/test_one.py','content':'@parametrize()\ndef test_dynamic():\n pass\n'.replace('\\n','\n')}]
  previous=sys.modules.get('modules.charlie.native_runner.execution');sys.modules['modules.charlie.native_runner.execution']=types.SimpleNamespace(ContextBroker=Broker)
  try:
   with self.assertRaises(ValueError):scope['_ceo_core_static_test_ids'](Path('/fake'),['tests/test_one.py'])
  finally:
   if previous is None:sys.modules.pop('modules.charlie.native_runner.execution',None)
   else:sys.modules['modules.charlie.native_runner.execution']=previous


 def test_mixed_legacy_openai_and_typed_anthropic_history_aggregate(self):
  self.call()
  legacy={'attempt_id':'b'*32,'policy':self.budget['POLICY_VERSION'],'state':'reserved','day':'2026-12-20',
   'model':'gpt-4o-mini','purpose':'existing.legacy','input_token_bound':100,'output_token_bound':20,'reserved_micro_usd':100}
  settled={**legacy,'state':'settled','charged_micro_usd':47}
  self.events.extend([legacy,settled])
  total,reservations=self.budget['_aggregate']([(x,) for x in self.events])
  self.assertEqual(total,187);self.assertEqual(len(reservations),2)
  self.assertEqual(self.budget['POLICY_VERSION'],'farm_openai_text_budget.v1.2026-09-23')


 def test_actual_governed_v2_keeps_required_roles_after_structured_builder(self):
  import hashlib,subprocess
  names={'run_agent_execution_bridge_v2','_execution_root','_ceo_core_typed','_agent_stage_paths',
   '_ceo_core_structured_patch','_auto_package_builder_changes','_complete_agent_execution_v2','_ceo_core_finish_preparation'}
  scope=self.root_scope(names)
  memory={};stages=[];quality=[];consumed=[]
  class MemoryPath:
   def __init__(self,value):self.value=str(value)
   def __str__(self):return self.value
   def __truediv__(self,name):return MemoryPath(self.value+'/'+str(name))
   def mkdir(self,*a,**k):pass
   def write_text(self,text,**kwargs):memory[self.value]=text;return len(text)
   @property
   def name(self):return self.value.rsplit('/',1)[-1]
  scope['Path']=MemoryPath
  sequence=['source_mapper','risk_agent','architect','builder','tester','reviewer','publisher']
  task={'arguments':{'requested_paths':['modules/example.py','tests/test_example.py']}}
  mission={'mission_id':'M-TEST','mission_type':'source preparation','metadata':{'ceo_delegation':{
   'version':'charlie_ceo_core_delegation_v1','command_id':'CMD-TEST'}}}
  prep={'command_id':'CMD-TEST','directory':MemoryPath('/owned'),'worktree':MemoryPath('/candidate'),
   'task':task,'requested_paths':task['arguments']['requested_paths'],'changed_files':[],'tests':None}
  root_token=scope['_CEO_EXECUTION_ROOT'].set(prep['worktree']);prep_token=scope['_CEO_PREPARATION_CONTEXT'].set(prep)
  def model_runner(command,**kwargs):
   agent=kwargs['model_assignment']['agent'];stages.append(agent)
   artifact={'summary':agent,'errors':[],'bugs':[],'commands_run':[],'confidence':0.99}
   if agent=='builder':
    value={'version':'charlie_ceo_core_patch_v1','input_revision':'a'*40,'requested_paths':task['arguments']['requested_paths'],
     'unified_diff':'--- a/modules/example.py\n+++ b/modules/example.py\n','summary':'synthetic patch','artifact':artifact}
    parsed=scope['_ceo_core_structured_patch'](json.dumps(value),revision='a'*40,requested_paths=task['arguments']['requested_paths'])
    self.assertEqual(parsed['artifact']['summary'],artifact['summary'])
    prep['changed_files']=['modules/example.py'];artifact['changed_files']=prep['changed_files']
   if agent=='tester':prep['tests']={'verified':True,'returncode':0,'receipt_sha256':'c'*64,'candidate_revision':'b'*40}
   raw=json.dumps(artifact);memory[str(kwargs['final_path'])]=raw
   return subprocess.CompletedProcess(command,0,raw,'')
  scope.update({'hashlib':hashlib,'SimpleNamespace':types.SimpleNamespace,'timezone':timezone,
   'datetime':types.SimpleNamespace(now=lambda tz:datetime(2026,12,20,tzinfo=timezone.utc)),
   'AGENT_RUNNER_VERSION':'synthetic','AGENT_NO_PROGRESS_TIMEOUT_SECONDS':300,'AGENT_BACKFLOW_LIMIT':2,
   'AGENT_MAX_STAGE_ATTEMPTS':3,'EXECUTION_DIR':MemoryPath('/unused'),
   'consume_final_agent_artifact':lambda *a,**k:None,'_load_execution_mission':lambda **k:(mission,200,{}),
   '_ceo_core_execution_gate':lambda *a,**k:{'allowed':True,'task':task,'command_id':'CMD-TEST'},
   '_ensure_execution_governance':lambda m,**k:m,'_pause_decomposed_parent':lambda *a,**k:None,
   '_execution_id':lambda *a:'E-TEST','_agent_execution_ledger':lambda *a:{'stages':[]},
   '_mission_agent_sequence':lambda *a:sequence,'_execution_start_agent':lambda *a:sequence[0],
   '_existing_agent_artifacts_for_rerun':lambda *a:{},'_targeted_agent_queue':lambda *a:(list(sequence),[]),
   '_runner_with_admission':lambda runner,admission:runner,'_run_agent_model_process':model_runner,
   '_ceo_core_bound_model_runner':lambda runner,*a,**k:runner,'_codex_executable':lambda:'never-executed',
   '_record_execution_stage':lambda *a,**k:None,'_builder_concurrency_admission':lambda *a:{'allowed':True},
   '_release_builder_concurrency_admission':lambda *a:None,'write_runner_heartbeat':lambda *a:None,
   'build_agent_stage_prompt':lambda *a:'synthetic role schema','choose_agent_model':lambda **k:{**k,'runtime_provider':'anthropic','runtime_model':'claude-sonnet-5'},
   '_ui_quality_contract_for_mission':lambda *a:{'ui_related':False},'_strict_agent_model_routing_required':lambda:True,
   '_agent_command_base':lambda *a:['never-executed'],'_append_ledger_stage':lambda *a,**k:None,
   '_write_agent_ledger':lambda *a:MemoryPath('/owned/ledger'),
   '_write_process_text':lambda path,text:memory.__setitem__(str(path),text),'_read_text':lambda path:memory.get(str(path),''),
   '_validate_agent_artifact':lambda *a:{'valid':True,'missing_keys':[]},'_primary_finding_family':lambda *a:'','_bind_publisher_revision':lambda artifact,*a:artifact,'_extract_json_object':json.loads,'_agent_artifact_from_final':lambda agent,text:json.loads(text),
   '_inherit_pr_reference':lambda agent,artifact,allartifacts:artifact,
   'implementation_source_packet':lambda *a:{},'_builder_packaging_is_terminal':lambda *a:False,
   '_ceo_core_file_scope_current':lambda *a,**k:{'allowed':True},
   '_authoritative_pr_changed_files':lambda *a:[],
   'build_candidate_manifest':lambda *a,**k:{'source_commit':'b'*40},'_release_candidate_revision_sha':lambda *a:'b'*40,
   'bind_artifact_to_candidate':lambda artifact,*a,**k:artifact,
   '_prepare_durable_artifact_contract':lambda mission,artifact,*a,**k:artifact,
   '_tail_text':lambda value,*a:value,'_truncate':lambda value,*a:value,'_targeted_recovery_prompt_context':lambda *a:{},'_record_pre_builder_plan_resolution':lambda *a,**k:{'approved':True},
   '_consume_final_artifact_with_retry':lambda consumer,mission_id,agent,*a,**k:(consumed.append(agent) or {'status':'final_artifact_consumed','claim':{'identity':agent}},200),
   '_record_acceptance_progress':lambda *a,**k:None,'_build_handoff_report':lambda *a:{},
   '_reconcile_adaptive_expansion':lambda mission,*a,**k:({'added_agents':[]},200),
   '_block_agent_stage':lambda *a,**k:(_ for _ in ()).throw(AssertionError('unexpected blocked stage')),
  })
  scope['_agent_quality_gate']=lambda agent,artifact:quality.append(agent) or {'passed':True}
  class FinalCursor:
   def execute(self,query,params):self.query=query
   def fetchone(self):return ('M-TEST',)
  @contextlib.contextmanager
  def final_transaction(**kwargs):yield FinalCursor()
  modules={'modules.charlie.email_store':types.SimpleNamespace(transaction=final_transaction),
   'modules.charlie.executive_store':types.SimpleNamespace(verify_ceo_core_command_cursor=lambda *a,**k:{'allowed':True}),
   'modules.charlie.native_runner.execution':types.SimpleNamespace(run_argv=lambda command,**k:subprocess.CompletedProcess(command,0,'b'*40+'\n' if 'rev-parse' in command else '',''))}
  previous={key:sys.modules.get(key) for key in modules};sys.modules.update(modules)
  try:
   result,code=scope['run_agent_execution_bridge_v2'](mission_id='M-TEST',execute_codex=True,output_dir=MemoryPath('/owned/stages'))
   self.assertEqual(code,200,result);self.assertEqual(stages,sequence);self.assertEqual(quality,sequence);self.assertEqual(consumed,sequence)
   self.assertEqual(result['status'],'governed_preparation_complete_pending_source_admission')
   self.assertFalse(result['business_completion_claim']);self.assertFalse(result['preparation']['published'])
  finally:
   scope['_CEO_PREPARATION_CONTEXT'].reset(prep_token);scope['_CEO_EXECUTION_ROOT'].reset(root_token)
   for key,value in previous.items():
    if value is None:sys.modules.pop(key,None)
    else:sys.modules[key]=value


 def test_lifetime_task_cap_spans_days_without_raising_daily_cap(self):
  self.limit='2'
  for i in range(6):
   event={'attempt_id':format(i+1,'032x'),'purpose':'charlie.core.engineering_prepare','model':'claude-sonnet-5',
    'provider':'anthropic','policy':self.budget['POLICY_VERSION'],'ceo_core_version':self.budget['CEO_CORE_BUDGET_VERSION'],
    'mission_id':'M-TEST','command_id':'CMD-TEST','execution_id':'OLD-'+str(i),'agent':'reviewer','attempt':1,
    'input_token_bound':70000,'output_token_bound':16000,'reserved_micro_usd':300000,
    'day':'2026-12-18' if i<3 else '2026-12-19','state':'reserved'}
   self.events.extend([event,{**event,'state':'settled','charged_micro_usd':250000}])
  result,code=self.call();self.assertEqual(code,200);self.assertEqual(self.http,1)
  total,_=self.budget['_aggregate']([(x,) for x in self.events]);self.assertEqual(total,1500140)
  self.assertEqual(self.budget['DAY_CAP_MICRO_USD'],1000000)
 def test_actual_bound_runner_uses_exact_stage_attempt_without_injection(self):
  import subprocess
  scope=self.root_scope({'_ceo_core_bound_model_runner','_ceo_core_typed','_execution_root'})
  mission={'mission_id':'M-TEST','metadata':{'ceo_delegation':{'version':'charlie_ceo_core_delegation_v1','command_id':'CMD-TEST'}}}
  prep={'command_id':'CMD-TEST','worktree':Path('/typed')}
  token=scope['_CEO_PREPARATION_CONTEXT'].set(prep);root_token=scope['_CEO_EXECUTION_ROOT'].set(prep['worktree'])
  scope['_ceo_core_execution_gate']=lambda *a,**k:{'allowed':True}
  seen=[]
  def stage(runner,args,kwargs,mission,preparation,agent,attempt,**db):
   seen.append((agent,attempt,kwargs['ceo_core_context']));return subprocess.CompletedProcess(args[0],0,'synthetic','')
  scope['_ceo_core_run_governed_stage']=stage
  try:
   wrapped=scope['_ceo_core_bound_model_runner'](lambda *a,**k:self.fail('direct runner bypass'),'E-TEST' if False else mission,'E-TEST')
   out=wrapped(['synthetic'],final_path=Path('/owned/E-TEST.builder.attempt2.final.md'),
    model_assignment={'agent':'builder','runtime_provider':'anthropic','runtime_model':'claude-sonnet-5'})
   self.assertEqual(out.returncode,0);self.assertEqual(seen[0][:2],('builder',2));self.assertEqual(seen[0][2]['command_id'],'CMD-TEST')
  finally:scope['_CEO_PREPARATION_CONTEXT'].reset(token);scope['_CEO_EXECUTION_ROOT'].reset(root_token)


 def test_actual_fair_merge_alternates_and_keeps_ordinary_relative_order(self):
  source=(ROOT/'scripts/charlie_mission_pickup.py').read_bytes().decode()
  node=next(x for x in ast.parse(source).body if isinstance(x,ast.FunctionDef) and x.name=='_ceo_core_fair_candidates')
  typed={'mission_id':'T','created_at':'2026-01-03','priority':30,'metadata':{'ceo_delegation':{'version':'charlie_ceo_core_delegation_v1'}}}
  ordinary=[{'mission_id':'O1','created_at':'2026-01-01','priority':10},{'mission_id':'O2','created_at':'2026-01-02','priority':50}]
  scope={'list_missions':lambda **k:({'missions':[typed]},200),'portfolio_priority':lambda row:row['priority']}
  exec(compile(ast.Module(body=[node],type_ignores=[]),'actual_fair_merge','exec'),scope)
  key='modules.charlie.execution_bridge';previous=sys.modules.get(key)
  store_key='modules.charlie.mission_store';previous_store=sys.modules.get(store_key)
  sys.modules[store_key]=types.SimpleNamespace(list_ceo_core_pickup_candidates=lambda **k:({'missions':[typed]},200),record_ceo_core_pickup_observation=lambda *a,**k:({'success':True},200))
  sys.modules[key]=types.SimpleNamespace(_ceo_core_execution_gate=lambda *a,**k:{'allowed':True})
  try:
   for last,expected in [('ordinary',['T','O1','O2']),('ceo_core',['O1','T','O2'])]:
    scope['_ceo_core_last_pickup_class']=lambda last=last:{'status':'qualified_actual_pickup','pickup_class':last}
    result,code=scope[node.name](ordinary,limit=10);self.assertEqual(code,200)
    self.assertEqual([x['mission_id'] for x in result['missions']],expected)
   scope['_ceo_core_last_pickup_class']=lambda:{'status':'unknown','pickup_class':None}
   result,code=scope[node.name](ordinary,limit=10);self.assertEqual(code,503)
  finally:
   if previous is None:sys.modules.pop(key,None)
   else:sys.modules[key]=previous
   if previous_store is None:sys.modules.pop(store_key,None)
   else:sys.modules[store_key]=previous_store
 def test_actual_typed_postcommit_wake_goal_has_no_fake_message(self):
  source=(ROOT/'modules/charlie/mission_store.py').read_bytes().decode()
  node=next(x for x in ast.parse(source).body if isinstance(x,ast.FunctionDef) and x.name=='_ceo_core_postcommit_wake')
  scope={'re':re};exec(compile(ast.Module(body=[node],type_ignores=[]),'actual_wake','exec'),scope)
  calls=[];key='modules.charlie.executive_store';previous=sys.modules.get(key)
  sys.modules[key]=types.SimpleNamespace(request_ceo_wake=lambda *a,**k:calls.append((a,k)))
  try:
   scope[node.name]({});scope[node.name]({'ceo_delegation':{'version':'invalid'}})
   self.assertEqual(calls,[])
   scope[node.name]({'ceo_delegation':{'version':'charlie_ceo_core_delegation_v1','source_kind':'executive_goal',
    'binding_id':'OWNER-TEST','source_message_id':None,'work_item_id':'GOAL-TEST'}})
   self.assertEqual(calls,[(('OWNER-TEST',),{'reason':'source_changed'})])
  finally:
   if previous is None:sys.modules.pop(key,None)
   else:sys.modules[key]=previous
 def test_material_wake_is_outside_commit_and_not_lease_refresh(self):
  source=(ROOT/'modules/charlie/mission_store.py').read_bytes().decode();tree=ast.parse(source)
  for name in ('consume_final_agent_artifact','finalize_owner_review_transaction','record_mission_outcome_handover'):
   node=next(x for x in tree.body if isinstance(x,ast.FunctionDef) and x.name==name)
   calls=[x for x in ast.walk(node) if isinstance(x,ast.Call) and isinstance(x.func,ast.Name) and x.func.id=='_ceo_core_postcommit_wake']
   self.assertEqual(len(calls),1)
   outer_try=next(x for x in node.body if isinstance(x,ast.Try))
   self.assertGreater(calls[0].lineno,outer_try.end_lineno)
  heartbeat=next(x for x in tree.body if isinstance(x,ast.FunctionDef) and x.name=='update_mission_vault')
  self.assertFalse(any(isinstance(x,ast.Call) and isinstance(x.func,ast.Name) and x.func.id=='_ceo_core_postcommit_wake' for x in ast.walk(heartbeat)))


 def test_same_cursor_unknown_authority_is_not_a_known_budget_wait(self):
  self.reserve_authority={'allowed':False,'status':'ceo_core_current_authority_unknown','reconciliation_required':True}
  result,code=self.call();self.assertEqual(code,503);self.assertEqual(result['status'],'ceo_core_current_authority_unknown')
  self.assertTrue(result['reconciliation_required']);self.assertEqual(self.http,0);self.assertEqual(self.events,[])
 def test_same_cursor_conclusive_denial_preserves_reason(self):
  self.reserve_authority={'allowed':False,'status':'ceo_core_policy_denied','reconciliation_required':False}
  result,code=self.call();self.assertEqual(result['status'],'ceo_core_policy_denied')
  self.assertFalse(result['reconciliation_required']);self.assertEqual(self.http,0);self.assertEqual(self.events,[])

 def fixed_test_fixture(self):
  import hashlib,subprocess
  scope=self.root_scope({'_ceo_core_fixed_tests'})
  files={};self.native_tests=0;self.revision='a'*40;self.native_failure=False
  class Handle(io.StringIO):
   def __init__(inner,path):super().__init__();inner.path=path
   def fileno(inner):return 123
   def __exit__(inner,*a):files[inner.path]=inner.getvalue();inner.close()
  class MemoryPath:
   def __init__(inner,value):inner.value=str(value)
   def __str__(inner):return inner.value
   def __truediv__(inner,name):return MemoryPath(inner.value+'/'+str(name))
   def exists(inner):return inner.value in files
   def is_symlink(inner):return False
   def read_text(inner,**k):return files[inner.value]
   def read_bytes(inner):return files[inner.value].encode()
   def unlink(inner):del files[inner.value]
   def chmod(inner,*a):pass
   def open(inner,mode,**k):
    if mode!='x' or inner.exists():raise FileExistsError(inner.value)
    files[inner.value]='';return Handle(inner.value)
   def with_suffix(inner,suffix):return MemoryPath(inner.value.rsplit('.',1)[0]+suffix)
   def rename(inner,destination):files[str(destination)]=files.pop(inner.value)
  ids=['tests/test_one.py::test_real']
  def git(command,**kwargs):
   return subprocess.CompletedProcess(command,0,self.revision+'\n' if 'rev-parse' in command else '', '')
  def stage(worktree,destination,*args):
   if str(destination) in files:raise FileExistsError(str(destination))
   files[str(destination)]='directory';files[str(destination/'tests/test_core_immutable_acceptance.py')]=''
   return destination
  def isolated(source,paths,scratch,**kwargs):
   self.native_tests+=1
   if self.native_failure:raise RuntimeError('synthetic containment result UNKNOWN')
   self.assertEqual(kwargs['expected_test_ids'],ids)
   return {'returncode':0,'containment':{'verified':True},'completion':{'verified':True,'all_passed':True,
    'expected_passed':True,'collection_errors':0,'collected':ids,'outcomes':{ids[0]:'passed'}}}
  @contextlib.contextmanager
  def temporary(**k):yield '/synthetic-tmp'
  replacements={'modules.charlie.native_runner.execution':types.SimpleNamespace(run_argv=git),
   'modules.charlie.native_runner.test_sandbox':types.SimpleNamespace(run_isolated_tests=isolated),
   'modules.charlie.native_runner.engineering_service':types.SimpleNamespace(stage_tree=stage),
   'tempfile':types.SimpleNamespace(TemporaryDirectory=temporary)}
  previous={key:sys.modules.get(key) for key in replacements};sys.modules.update(replacements)
  def restore():
   for key,value in previous.items():
    if value is None:sys.modules.pop(key,None)
    else:sys.modules[key]=value
  self.addCleanup(restore)
  scope.update(Path=MemoryPath,hashlib=hashlib,os=types.SimpleNamespace(fsync=lambda *a:None),
   _ceo_core_static_test_ids=lambda *a:ids)
  preparation={'command_id':'CMD-TEST','worktree':MemoryPath('/candidate'),'directory':MemoryPath('/owned'),
   'test_paths':['tests/test_one.py'],'baseline_test_ids':ids}
  return scope,preparation,files
 def test_actual_fixed_test_receipt_reuses_same_revision_and_new_revision_has_own_source(self):
  scope,preparation,files=self.fixed_test_fixture()
  first=scope['_ceo_core_fixed_tests'](preparation);self.assertTrue(first['verified'])
  self.assertEqual(self.native_tests,1)
  second=scope['_ceo_core_fixed_tests'](preparation);self.assertEqual(second,first);self.assertEqual(self.native_tests,1)
  self.revision='b'*40
  third=scope['_ceo_core_fixed_tests'](preparation);self.assertEqual(third['candidate_revision'],self.revision)
  self.assertEqual(self.native_tests,2)
  self.assertTrue(any('/test-source-'+self.revision in key for key in files))
 def test_actual_fixed_test_unknown_retains_pending_and_never_reexecutes(self):
  scope,preparation,files=self.fixed_test_fixture();self.native_failure=True
  with self.assertRaises(RuntimeError):scope['_ceo_core_fixed_tests'](preparation)
  self.assertEqual(self.native_tests,1);self.native_failure=False
  with self.assertRaisesRegex(ValueError,'reconciliation_required'):scope['_ceo_core_fixed_tests'](preparation)
  self.assertEqual(self.native_tests,1)
 def test_unknown_flag_cannot_become_known_unspent_by_status_name(self):
  scope=self.root_scope({'_ceo_core_known_unspent_wait'})
  class Pending:
   def rename(inner,*a):self.fail('unknown attempt must remain pending')
  self.assertFalse(scope['_ceo_core_known_unspent_wait'](Pending(),'farm_model_daily_budget_exhausted',reconciliation_required=True))

 def classification_fixture(self,metadata,*,strict_metadata=None,locked_metadata=None,authority=True,runner=True,strict_error=None,autocommit=False):
  source=(ROOT/'modules/charlie/mission_store.py').read_bytes().decode()
  nodes=[x for x in ast.parse(source).body if isinstance(x,ast.FunctionDef)
   and x.name in {'_ceo_core_review_cursor','_verify_ceo_core_review_cursor'}]
  events=[]
  class Cursor:
   def __init__(inner,kind):inner.kind=kind;inner.last=''
   def execute(inner,sql,params):inner.last=sql;events.append(('sql',inner.kind,sql,params))
   def fetchone(inner):
    if inner.kind=='legacy':
     if 'select metadata_json' in inner.last:self.fail('legacy effect contract uses fetchall only')
     if isinstance(metadata,Exception):raise metadata
     return None if metadata is None else ('in_progress',copy.deepcopy(metadata))
    current=metadata if strict_metadata is None else strict_metadata
    if inner.last.startswith('select status,metadata_json,clock_timestamp()'):
     current=current if locked_metadata is None else locked_metadata
     return ('in_progress',copy.deepcopy(current),datetime(2026,12,20,tzinfo=timezone.utc))
    return (copy.deepcopy(current),)
   def fetchall(inner):
    if isinstance(metadata,Exception):raise metadata
    return [] if metadata is None else [(copy.deepcopy(metadata),)]
  @contextlib.contextmanager
  def strict(**kwargs):
   events.append(('strict_enter',kwargs))
   try:
    if strict_error is not None:raise strict_error
    yield Cursor('strict')
   finally:events.append(('strict_exit',))
  class Connection:
   def __init__(inner):inner.autocommit=autocommit
   def __enter__(inner):events.append(('legacy_enter',));return inner
   def __exit__(inner,kind,*a):events.append(('legacy_exit',kind is None))
   @contextlib.contextmanager
   def cursor(inner):yield Cursor('legacy')
  def verify(cursor,mission,command,*,phase):
   events.append(('authority',cursor.kind,phase,command))
   if isinstance(authority,Exception):raise authority
   return {'allowed':authority}
  def current(mission,*,db_now):
   events.append(('runner',mission['metadata']))
   return {'allowed':runner}
  modules={'modules.charlie.email_store':types.SimpleNamespace(transaction=strict),
   'modules.charlie.executive_store':types.SimpleNamespace(verify_ceo_core_command_cursor=verify),
   'modules.charlie.execution_bridge':types.SimpleNamespace(_ceo_core_runner_current=current)}
  original_import=builtins.__import__
  def importing(name,*args,**kwargs):
   if name in modules:return modules[name]
   if name.startswith('modules.') or name.startswith('scripts.'):raise AssertionError('unselected product import:'+name)
   return original_import(name,*args,**kwargs)
  safe=dict(vars(builtins));safe['__import__']=importing
  scope={'_connect':lambda *a:Connection(),'json':json,'__builtins__':safe}
  exec(compile(ast.Module(body=nodes,type_ignores=[]),'actual_review_selector','exec'),scope)
  return scope,events
 def test_actual_ordinary_review_reuses_one_locked_legacy_query_and_transport(self):
  for phase in ('effect','finalize'):
   with self.subTest(phase=phase):
    scope,events=self.classification_fixture({})
    with scope['_ceo_core_review_cursor']('M-TEST',None,None,phase=phase) as (cursor,record):
     self.assertEqual(cursor.kind,'legacy');self.assertEqual(record,[({},)] if phase=='effect' else ('in_progress',{}))
     events.append(('body',))
    sql=[x for x in events if x[0]=='sql']
    self.assertEqual(len(sql),1);self.assertIn('for update',sql[0][2].lower())
    self.assertFalse(any(x[0].startswith('strict_') for x in events))
    self.assertEqual(events[-1],('legacy_exit',True))
 def test_actual_typed_review_closes_classification_before_strict_authority_and_yield(self):
  marker={'version':'charlie_ceo_core_delegation_v1','command_id':'CMD-TEST'};metadata={'ceo_delegation':marker}
  for phase in ('effect','finalize'):
   with self.subTest(phase=phase):
    scope,events=self.classification_fixture(metadata)
    with scope['_ceo_core_review_cursor']('M-TEST',None,None,phase=phase) as (cursor,record):
     self.assertEqual(cursor.kind,'strict');self.assertEqual(record,[(metadata,)] if phase=='effect' else ('in_progress',metadata))
     events.append(('body',))
    labels=[x[0] for x in events]
    self.assertLess(labels.index('legacy_exit'),labels.index('strict_enter'))
    self.assertLess(labels.index('authority'),labels.index('runner'));self.assertLess(labels.index('runner'),labels.index('body'))
    self.assertEqual(next(x for x in events if x[0]=='authority')[2:],(phase,'CMD-TEST'))
    self.assertEqual(next(x for x in events if x[0]=='strict_enter')[1],{'database_url':None,'connect_factory':None})
    self.assertTrue(all(x[2].lstrip().lower().startswith('select') for x in events if x[0]=='sql'))
    self.assertEqual(events[-1],('strict_exit',))
 def test_actual_review_missing_record_keeps_original_404_input_shapes(self):
  for phase in ('effect','finalize'):
   scope,events=self.classification_fixture(None)
   with scope['_ceo_core_review_cursor']('M-MISSING',None,None,phase=phase) as (cursor,record):
    self.assertEqual(cursor.kind,'legacy');self.assertEqual(record,[] if phase=='effect' else None)
   self.assertEqual(len([x for x in events if x[0]=='sql']),1)
   self.assertFalse(any(x[0].startswith('strict_') for x in events))
 def test_actual_review_unknown_or_invalid_family_never_yields_mutation_cursor(self):
  for metadata in ([],RuntimeError('synthetic read unknown'),{'ceo_delegation':None},{'ceo_delegation':{}}):
   scope,events=self.classification_fixture(metadata)
   with self.assertRaises((ValueError,RuntimeError)):
    with scope['_ceo_core_review_cursor']('M-TEST',None,None,phase='effect'):self.fail('unknown yielded mutation cursor')
   self.assertEqual(len([x for x in events if x[0]=='sql']),1)
   self.assertFalse(any(x[0].startswith('strict_') for x in events))
   self.assertEqual(events[-1],('legacy_exit',False))
 def test_actual_typed_review_rejects_downgrade_and_changed_marker_before_authority(self):
  metadata={'ceo_delegation':{'version':'charlie_ceo_core_delegation_v1','command_id':'CMD-TEST'}}
  for current in ({},{'ceo_delegation':None},{'ceo_delegation':{**metadata['ceo_delegation'],'command_id':'OTHER'}}):
   scope,events=self.classification_fixture(metadata,strict_metadata=current)
   with self.assertRaisesRegex(ValueError,'family_changed'):
    with scope['_ceo_core_review_cursor']('M-TEST',None,None):self.fail('changed family yielded')
   self.assertFalse(any(x[0] in ('authority','runner') for x in events));self.assertEqual(events[-1],('strict_exit',))
 def test_actual_typed_review_rechecks_exact_locked_marker_after_canonical_gate(self):
  metadata={'ceo_delegation':{'version':'charlie_ceo_core_delegation_v1','command_id':'CMD-TEST'}}
  for current in ({},{'ceo_delegation':None},{'ceo_delegation':{**metadata['ceo_delegation'],'command_id':'OTHER'}}):
   scope,events=self.classification_fixture(metadata,locked_metadata=current)
   with self.assertRaisesRegex(ValueError,'family_changed'):
    with scope['_ceo_core_review_cursor']('M-TEST',None,None):self.fail('changed locked family yielded')
   self.assertEqual(len([x for x in events if x[0]=='authority']),1)
   self.assertFalse(any(x[0]=='runner' for x in events));self.assertEqual(events[-1],('strict_exit',))
 def test_actual_review_authority_unknown_or_strict_acquisition_failure_cleans_up_without_yield(self):
  metadata={'ceo_delegation':{'version':'charlie_ceo_core_delegation_v1','command_id':'CMD-TEST'}}
  for options in ({'authority':False},{'authority':RuntimeError('synthetic authority unknown')},{'strict_error':RuntimeError('strict transport unavailable')},{'runner':False}):
   scope,events=self.classification_fixture(metadata,**options)
   with self.assertRaises((ValueError,RuntimeError)):
    with scope['_ceo_core_review_cursor']('M-TEST',None,None):self.fail('unqualified typed cursor yielded')
   self.assertIn(('legacy_exit',True),events);self.assertEqual(events[-1],('strict_exit',))
   self.assertTrue(all(x[2].lstrip().lower().startswith('select') for x in events if x[0]=='sql'))
 def test_actual_review_body_failure_and_invalid_phase_do_not_escape_cleanup(self):
  for metadata in ({},{'ceo_delegation':{'version':'charlie_ceo_core_delegation_v1','command_id':'CMD-TEST'}}):
   scope,events=self.classification_fixture(metadata)
   with self.assertRaisesRegex(RuntimeError,'synthetic body'):
    with scope['_ceo_core_review_cursor']('M-TEST',None,None):raise RuntimeError('synthetic body')
   self.assertEqual(events[-1],('strict_exit',) if metadata else ('legacy_exit',False))
  scope,events=self.classification_fixture({})
  with self.assertRaisesRegex(ValueError,'phase_invalid'):scope['_ceo_core_review_cursor']('M-TEST',None,None,phase='other')
  self.assertEqual(events,[])
  scope,events=self.classification_fixture({},autocommit=True)
  with self.assertRaisesRegex(ValueError,'transaction_required'):
   with scope['_ceo_core_review_cursor']('M-TEST',None,None):self.fail('autocommit released classification lock')
  self.assertFalse(any(x[0]=='sql' for x in events));self.assertEqual(events[-1],('legacy_exit',False))

if __name__=='__main__':
 unittest.main(verbosity=2)
