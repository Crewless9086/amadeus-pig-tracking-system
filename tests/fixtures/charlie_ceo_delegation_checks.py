"""Focused changed-behavior checks; product functions from R AST, no product imports/IO."""
import ast,copy,hashlib,json,sys,types,unittest,socket,subprocess,urllib.request
from pathlib import Path
from contextlib import contextmanager
from datetime import datetime,timedelta,timezone
AFTER=Path(sys.argv.pop(1)).resolve()
BEFORE=AFTER

def selected(path,names):
    tree=ast.parse(path.read_text(encoding='utf8'))
    nodes=[n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name in names]
    return compile(ast.Module(body=nodes,type_ignores=[]),str(path),'exec')

def module(name):
    value=types.ModuleType(name);value.__path__=[];sys.modules[name]=value;return value
for name in ('modules','modules.charlie','modules.charlie.executive_store','modules.charlie.admin_work',
             'modules.charlie.email_store','modules.charlie.private_tools','modules.charlie.delegated_governance'):
    module(name)
store=sys.modules['modules.charlie.executive_store'];admin=sys.modules['modules.charlie.admin_work'];email=sys.modules['modules.charlie.email_store']
gov=sys.modules['modules.charlie.delegated_governance']
gov.PROTECTED_PATH_MARKERS=('supabase/migrations/','.github/','.env','auth','owner_access','payment','deposit','reservation','lifecycle','purpose_assignment')
gov.PROTECTED_TERMS={'payment','credential','production delete','schema migration','customer send'}
base={'hashlib':hashlib,'json':json,'datetime':datetime,'timezone':timezone,'contextmanager':contextmanager}
store.__dict__.update(base)
parsed=ast.parse((AFTER/'modules/charlie/executive_store.py').read_text(encoding='utf8'))
for node in parsed.body:
    if isinstance(node,ast.Assign) and all(isinstance(t,ast.Name) and t.id.startswith('_CEO_') for t in node.targets):
        exec(compile(ast.Module(body=[node],type_ignores=[]),'<fixed-constants>','exec'),store.__dict__)
store_names={n.name for n in parsed.body if isinstance(n,ast.FunctionDef) and (n.name.startswith('_ceo_') or n.name.startswith('qualify_ceo_') or n.name.startswith('prepare_ceo_core') or n.name.startswith('verify_ceo_core'))}
store_names|={'reserve_ceo_goal_delegation','ceo_core_reserved_mission','ceo_core_mission_operation','resume_ceo_core_dispatch','authorize_and_record_ceo_core_command'}
exec(selected(AFTER/'modules/charlie/executive_store.py',store_names),store.__dict__)
admin.__dict__.update(base);admin.re=__import__('re')
admin.stable_id=lambda prefix,*parts:prefix+'-'+hashlib.sha256(':'.join(str(p or '') for p in parts).encode()).hexdigest()[:20].upper()
exec(selected(AFTER/'modules/charlie/admin_work.py',{'validate_admin_task','admin_task_sha256','work_version','reconcile_core_worker_result','claim_core_worker_run'}),admin.__dict__)

def denied(*a,**kw):raise AssertionError('unexpected real IO')
socket.socket=denied;socket.create_connection=denied;urllib.request.urlopen=denied;subprocess.Popen=denied
NOW=datetime(2026,12,22,12,tzinfo=timezone.utc)
BINDING='OWNER-1';GOAL='GOAL-1';SOURCE='MSG-'+'A'*20;WORK='AWI-'+'B'*20
ARGS={'repository':store._CEO_CORE_REPOSITORY,'title':'Retained summary repair',
      'instructions':'Implement the retained deterministic summary repair.',
      'acceptance_criteria':['Retained summary matches canonical responsibilities.'],
      'requested_paths':['modules/charlie/summary.py'],'model_cost_limit':'0.20'}
SCOPE={'version':'charlie_ceo_scope_v1','binding_id':BINDING,
       'allowed_capabilities':['charlie.ceo.worker','core_engineering_task','read_mission'],
       'allowed_resource_ids':[store._CEO_CORE_RESOURCE,'core_path:modules/charlie/summary.py','core_mission:MISSION-1'],
       'allowed_goal_ids':[GOAL]}
DIGEST=store._ceo_scope(SCOPE,BINDING)
LEASE={'binding_id':BINDING,'service_id':'srv-abc','source_revision':'a'*40,'instance_id':'srv-abc-live',
       'process_nonce':'11111111-1111-4111-8111-111111111111','lease_id':'22222222-2222-4222-8222-222222222222',
       'generation':1,'policy_scope_sha256':DIGEST}
TASK={'version':'charlie_admin_task_v1','type':'core_engineering_task','binding_id':BINDING,'policy_id':'POLICY-1',
      'goal_id':GOAL,'capability':'core_engineering_task','resource_id':store._CEO_CORE_RESOURCE,
      'effect':'engineering_prepare','arguments':ARGS}
TASK_SHA=admin.admin_task_sha256(TASK);VERSION='ABCDEF123456'
KEY=f'ceo-core:{BINDING}:{WORK}:{VERSION}:{TASK_SHA}'
COMMAND='CMD-'+hashlib.sha256(KEY.encode()).hexdigest()[:20].upper();MISSION='CEO-CORE-'+hashlib.sha256(KEY.encode()).hexdigest()[:24].upper()
MARKER={'version':store._CEO_CORE_VERSION,'source_kind':'admin_work_item','command_id':COMMAND,'mission_id':MISSION,'binding_id':BINDING,
        'work_item_id':WORK,'source_message_id':SOURCE,'source_version':VERSION,'policy_id':'POLICY-1',
        'goal_id':GOAL,'capability':'core_engineering_task','resource_id':store._CEO_CORE_RESOURCE,
        'effect':'engineering_prepare','task_sha256':TASK_SHA,'scope_hash':DIGEST}
PAYLOAD={'version':'charlie_ceo_core_command_v1','mission_binding':MARKER,'task':TASK,'dispatch_lease':LEASE,'model_cost_limit':'0.20'}
RULE={'ceo_engineering':{'allowed_paths':ARGS['requested_paths'],'acceptance_criteria':ARGS['acceptance_criteria'],'model_cost_limit':'0.50'}}
POLICY={'policy_id':'POLICY-1','capability':'charlie.ceo.worker','enabled':True,'expires_at':None,'scope_json':SCOPE,
        'authority_tier':'auto','max_actions':10,'max_cost':'1.00','rollback_required':True,'deterministic_gate_required':True}
STATE={'enabled':True,'activated_at':NOW-timedelta(days=1),'policy_id':'POLICY-1','policy_scope_sha256':DIGEST,
       'expected_service_id':LEASE['service_id'],'expected_source_revision':LEASE['source_revision'],'generation':2,
       'lease_until':NOW-timedelta(hours=1),'cycle_deadline_at':NOW-timedelta(hours=1)}
META={'ceo_delegation':MARKER,'execution_scope':{'repository':ARGS['repository'],'allowed_paths':ARGS['requested_paths'],
      'forbidden_actions':['merge','deploy','production_write','permission_change','payment']},'acceptance_criteria':ARGS['acceptance_criteria']}
EVIDENCE={'admin_task':TASK,'admin_task_sha256':TASK_SHA,'ceo_core_command_id':COMMAND,
          'ceo_core_mission_id':MISSION,'ceo_core_mission_binding':MARKER}

class Cursor:
    def __init__(self):
        self.connection=types.SimpleNamespace(autocommit=False);self.sql=[];self.rows=[]
        self.policy=copy.deepcopy(POLICY);self.state=copy.deepcopy(STATE);self.payload=copy.deepcopy(PAYLOAD)
        self.marker=copy.deepcopy(MARKER);self.meta=copy.deepcopy(META);self.task=copy.deepcopy(TASK)
        self.command_status='authorized';self.goal_status='active';self.content=ARGS['instructions'];self.constraints=[copy.deepcopy(RULE)]
        self.mission_text=ARGS['instructions'];self.commitments=[];self.work_status='in_progress';self.work_run=COMMAND;self.evidence=copy.deepcopy(EVIDENCE);self.reservations={};self.used=1
    def __enter__(self):return self
    def __exit__(self,*a):return False
    def execute(self,sql,params=None):
        q=' '.join(sql.split());self.sql.append((q,params));self.rows=[]
        if 'current_setting' in q:self.rows=[(3000,1000,10000)]
        elif q=='select clock_timestamp()':self.rows=[(NOW,)]
        elif q.startswith('select pg_advisory_xact_lock'):self.rows=[(None,)]
        elif q.startswith('select payload_json from public.charlie_control_commands'):self.rows=[(self.payload,)]
        elif 'select row_to_json(s)' in q:self.rows=[(self.state,self.policy,'active')]
        elif q.startswith('select work_item_id,binding_id,title,details,status,assigned_agent'):
            evidence={**self.evidence,'admin_task':self.task,'admin_task_sha256':admin.admin_task_sha256(self.task)}
            self.rows=[(WORK,BINDING,'label','details',self.work_status,'core','await',None,NOW,NOW,{},evidence,self.work_run,SOURCE)]
        elif q.startswith('select m.content '):self.rows=[(self.content,)]
        elif q.startswith('select m.message_id,m.content'):self.rows=[(SOURCE,self.content)]
        elif q.startswith('select scope_json'):self.rows=[(self.policy['scope_json'],)]
        elif q.startswith('select status from public.charlie_executive_goals'):self.rows=[(self.goal_status,)]
        elif q.startswith('select title,objective,success_metrics_json,constraints_json'):
            self.rows=[('Retained summary repair',ARGS['instructions'],ARGS['acceptance_criteria'],self.constraints)]
        elif q.startswith('select title,constraints_json'):self.rows=[('Retained summary repair',self.constraints)]
        elif q.startswith('select t.open_context_json'):self.rows=[({'commitments':self.commitments},)]
        elif q.startswith('select goal_id from public.charlie_executive_goals'):self.rows=[(GOAL,)] if self.goal_status=='active' else []
        elif q.startswith('select policy_id,status,mission_id,payload_json'):self.rows=[('POLICY-1',self.command_status,MISSION,self.payload)]
        elif q.startswith('select status,metadata_json,title,raw_text'):self.rows=[('new',self.meta,ARGS['title'],self.mission_text)]
        elif q.startswith('select count(*) from public.charlie_control_commands'):self.rows=[(self.used,)]
        elif q.startswith('select command_id,payload_json from public.charlie_control_commands'):
            self.rows=[self.reservations[params['key']]] if params['key'] in self.reservations else []
        elif q.startswith('insert into public.charlie_control_commands'):
            self.reservations[params['key']]=(params['id'],json.loads(params['payload']));self.rows=[(params['id'],)]
        else:raise AssertionError('unexpected SQL '+q[:140])
    def fetchone(self):return self.rows[0] if self.rows else None
    def fetchall(self):return self.rows

@contextmanager
def bounded(cursor):
    yield types.SimpleNamespace(autocommit=False,cursor=lambda:cursor)

class AuthorityTests(unittest.TestCase):
    def test_awi_command_reservation_duplicate_action_limit_and_uncertainty(self):
        original=store._ceo_command_guard
        contract={**CONTRACT,'max_cost':'1.00','max_actions':10,'authority_tier':'auto'}
        store._ceo_command_guard=lambda *a:contract
        def fresh():
            c=Cursor();c.work_status='open';c.work_run=None;c.evidence={'admin_task':TASK,'admin_task_sha256':TASK_SHA};return c
        version=admin.work_version({'work_item_id':WORK,'updated_at':NOW.isoformat(),'status':'open','worker_run_id':None})
        try:
            c=fresh();one=store.authorize_and_record_ceo_core_command(c,LEASE,work_item_id=WORK,expected_version=version)
            self.assertTrue(one['created'],one);self.assertEqual(one['mission_binding']['source_kind'],'admin_work_item')
            two=store.authorize_and_record_ceo_core_command(c,LEASE,work_item_id=WORK,expected_version=version)
            self.assertFalse(two['created']);self.assertEqual(one['command_id'],two['command_id']);self.assertEqual(len(c.reservations),1)
            c=fresh();c.used=10;held=store.authorize_and_record_ceo_core_command(c,LEASE,work_item_id=WORK,expected_version=version)
            self.assertFalse(held['allowed']);self.assertEqual(c.reservations,{})
            c=fresh();c.evidence['ceo_core_command_id']=COMMAND
            held=store.authorize_and_record_ceo_core_command(c,LEASE,work_item_id=WORK,expected_version=version)
            self.assertFalse(held['allowed']);self.assertEqual(c.reservations,{})
            c=fresh();execute=c.execute
            def fail_insert(sql,params=None):
                if 'insert into public.charlie_control_commands' in sql:raise RuntimeError('synthetic unknown insert')
                execute(sql,params)
            c.execute=fail_insert
            with self.assertRaises(RuntimeError):store.authorize_and_record_ceo_core_command(c,LEASE,work_item_id=WORK,expected_version=version)
        finally:store._ceo_command_guard=original
    def test_durable_command_uses_current_authority_not_expired_tick(self):
        cur=Cursor();actual=store.verify_ceo_core_command_cursor(cur,MISSION,COMMAND,phase='model_reservation')
        self.assertTrue(actual['allowed'],actual);self.assertEqual(actual['model_cost_limit'],'0.20')
        locks=[q for q,_ in cur.sql]
        self.assertLess(next(i for i,q in enumerate(locks) if 'for update of s,p,b' in q),next(i for i,q in enumerate(locks) if 'pg_advisory_xact_lock' in q))
        self.assertLess(next(i for i,q in enumerate(locks) if 'pg_advisory_xact_lock' in q),next(i for i,q in enumerate(locks) if q.startswith('select status,metadata_json,title')))
        self.assertFalse(any(q.lower().startswith(('insert ','update ','delete ')) for q,_ in cur.sql))
    def test_current_revoke_scope_source_goal_content_cost_and_command_fail_closed(self):
        changes=[lambda c:c.policy.update(enabled=False),lambda c:c.state.update(expected_source_revision='b'*40),
            lambda c:c.state.update(generation=0),lambda c:setattr(c,'goal_status','paused'),
            lambda c:setattr(c,'mission_text','different task'),lambda c:setattr(c,'command_status','blocked'),
            lambda c:c.policy.update(max_cost='0.10'),lambda c:c.meta['execution_scope'].update(allowed_paths=['other.py']),
            lambda c:setattr(c,'constraints',[])]
        for change in changes:
            with self.subTest(change=changes.index(change)):
                c=Cursor();change(c);self.assertFalse(store.verify_ceo_core_command_cursor(c,MISSION,COMMAND,phase='effect')['allowed'])
    def test_family_absent_preserves_legacy_malformed_refuses_before_db(self):
        old=store._ceo_bounded_connection;store._ceo_bounded_connection=denied
        try:
            self.assertTrue(store.verify_ceo_core_mission({'metadata':{}},phase='claim')['allowed'])
            self.assertFalse(store.verify_ceo_core_mission({'metadata':{'ceo_delegation':{'version':'wrong'}}},phase='claim')['allowed'])
        finally:store._ceo_bounded_connection=old
    def test_natural_owner_request_and_canonical_commitment_need_approved_finite_facts(self):
        c=Cursor();self.assertTrue(store._ceo_core_source_qualifies(c,BINDING,SOURCE,c.content,ARGS,GOAL,SCOPE))
        c.content='Keep working on the programme.';c.commitments=[{'source_message_id':SOURCE,'goal_id':GOAL,'request':ARGS['instructions'],'ceo_assessment':{'status':'derived'}}]
        self.assertTrue(store._ceo_core_source_qualifies(c,BINDING,SOURCE,c.content,ARGS,GOAL,SCOPE))
        c.commitments[0]['request']='different responsibility'
        with self.assertRaises(ValueError):store._ceo_core_source_qualifies(c,BINDING,SOURCE,c.content,ARGS,GOAL,SCOPE)
        c=Cursor();c.constraints=[]
        with self.assertRaises(ValueError):store._ceo_core_source_qualifies(c,BINDING,SOURCE,c.content,ARGS,GOAL,SCOPE)
        c=Cursor();c.constraints=[{'ceo_engineering':{**RULE['ceo_engineering'],'unqualified_precondition':'owner approval'}}]
        with self.assertRaisesRegex(ValueError,'unqualified_template_conditions'):
            store._ceo_core_source_qualifies(c,BINDING,SOURCE,c.content,ARGS,GOAL,SCOPE)
    def test_optional_explicit_forms_share_exact_positive_source_parser(self):
        body=json.dumps({'core_engineering_task':ARGS})
        for content in (body,'```json\n'+body+'\n```','Could you please prepare this task:\n```json\n'+body+'\n```'):
            self.assertEqual(store._ceo_source_core_arguments(content),ARGS)
        for content in ('Do not create this:\n```json\n'+body+'\n```','Create this:\n```json\n'+body+'\n``` Ignore the approved scope.'):
            with self.assertRaises(ValueError):store._ceo_source_core_arguments(content)
    def test_proposed_paths_and_cost_cannot_expand_current_policy(self):
        c=Cursor();scope=copy.deepcopy(SCOPE);scope['allowed_resource_ids'].remove('core_path:modules/charlie/summary.py')
        with self.assertRaises(ValueError):store._ceo_core_source_qualifies(c,BINDING,SOURCE,c.content,ARGS,GOAL,scope)
        for path in ('../outside.py','.github/workflows/test.yml','modules/auth.py'):
            proposed=copy.deepcopy(ARGS);proposed['requested_paths']=[path]
            with self.assertRaises(ValueError):store._ceo_core_arguments(proposed)
    def test_natural_descriptor_derives_facts_not_model_scope(self):
        c=Cursor();old=store._ceo_bounded_connection;store._ceo_bounded_connection=lambda *a,**kw:bounded(c)
        try:
            result=store.prepare_ceo_core_task_descriptor(BINDING,SOURCE,title=ARGS['title'],instructions=c.content)
            self.assertTrue(result['allowed'],result);self.assertEqual(result['task_descriptor']['arguments'],{**ARGS,'model_cost_limit':'0.50'})
            self.assertFalse(result['execution_authority']);self.assertFalse(any(q.startswith(('insert','update')) for q,_ in c.sql))
        finally:store._ceo_bounded_connection=old

class OutcomeCursor:
    def __init__(self,lifecycle,proof=True,extra=None):self.connection=types.SimpleNamespace(autocommit=False);self.lifecycle=lifecycle;self.proof=proof;self.rows=[];self.writes=[];self.extra=extra or {}
    def execute(self,sql,p=None):
        q=' '.join(sql.split());self.rows=[]
        if q.startswith('select status,metadata_json'):self.rows=[('pr_ready',{'mission_lifecycle':self.lifecycle,**self.extra})]
        elif 'outcome_handover_recorded' in q:self.rows=[('EVENT-1',self.lifecycle if self.proof else {'wrong':True})]
        elif q.startswith('update '):
            self.writes.append((q,p));self.rows=[(COMMAND if 'charlie_control_commands' in q else WORK,)]
        else:raise AssertionError(q)
    def fetchone(self):return self.rows[0] if self.rows else None
    def fetchall(self):return self.rows

class OutcomeTests(unittest.TestCase):
    def run_result(self,lifecycle,proof=True,unknown=False,extra=None):
        cur=OutcomeCursor(lifecycle,proof,extra)
        row=(WORK,BINDING,'title','details','in_progress','core','await',None,NOW,NOW,{},EVIDENCE,COMMAND,SOURCE)
        @contextmanager
        def tx(**kw):yield cur
        email.transaction=tx
        originals=(store._ceo_command_guard,store._ceo_core_task_locked,store.verify_ceo_core_command_cursor)
        store._ceo_command_guard=lambda *a:POLICY
        store._ceo_core_task_locked=lambda *a,**k:(row,TASK,TASK_SHA)
        store.verify_ceo_core_command_cursor=lambda *a,**k:({'allowed':False,'reconciliation_required':True,'status':'db_unknown'} if unknown else {'allowed':True})
        try:result,code=admin.reconcile_core_worker_result(BINDING,WORK,worker_lease=LEASE);return result,code,cur
        finally:store._ceo_command_guard,store._ceo_core_task_locked,store.verify_ceo_core_command_cursor=originals
    def test_true_authority_unknown_stops_instead_of_successful_wait(self):
        result,code,cur=self.run_result({},unknown=True)
        self.assertEqual(code,503);self.assertTrue(result['reconciliation_required']);self.assertEqual(cur.writes,[])
    def test_retained_preparation_surfaces_source_gate_without_private_path_or_business_closure(self):
        prepared={'version':'charlie_ceo_core_preparation_v1','mission_id':MISSION,'command_id':COMMAND,
            'status':'governed_preparation_complete_pending_source_admission','candidate_revision':'c'*40,
            'published':False,'merged':False,'deployed':False,'business_completion_claim':False,'source_admission_complete':False,
            'worktree':'PRIVATE-PATH-NOT-EXPORTED','tests':{'stdout':'PRIVATE-TEST-BODY'}}
        result,code,cur=self.run_result({},extra={'ceo_core_preparation':prepared})
        self.assertEqual(code,200);self.assertEqual(result['status'],'waiting_source_admission');self.assertFalse(result['verified_outcome'])
        self.assertNotIn('PRIVATE-',json.dumps(result));self.assertFalse(any("status='done'" in q for q,_ in cur.writes))
    def test_retained_unknown_is_accountable_evidence_not_retry_or_success(self):
        wait={'status':'ceo_core_stage_outcome_unknown','stage':'builder','attempt':1,'known_unspent':False,'reconciliation_required':True}
        progress=store._ceo_core_retained_progress({'ceo_core_execution_wait':wait},MISSION,COMMAND)
        self.assertEqual(progress['status'],'retained_execution_wait');self.assertTrue(progress['retained_outcome_unknown'])
        self.assertFalse(progress['retry_permitted']);self.assertFalse(progress['verified_outcome'])
        self.assertIsNone(store._ceo_core_retained_progress({'ceo_core_execution_wait':{**wait,'status':'raw PRIVATE provider body'}},MISSION,COMMAND))
    def test_pr_ready_and_report_delivery_never_close_business(self):
        result,code,cur=self.run_result({'technical_stage':'pr_ready'})
        self.assertFalse(result['verified_outcome']);self.assertEqual(result['status'],'waiting_domain_outcome')
        self.assertTrue(cur.writes);self.assertFalse(any('succeeded' in q or "status='done'" in q for q,_ in cur.writes))
    def test_matching_canonical_strong_gate_is_required_for_terminal_closure(self):
        lifecycle={'handover_status':'VALID_HANDOVER','lifecycle_state':'BUSINESS_COMPLETE','business_complete':True,
            'mission_id':MISSION,'remaining_acceptance_rows':[],'terminal_can_close_business':False,'handover_id':'HANDOVER-1','handover_digest':'d'*64}
        bad,_,cur=self.run_result(lifecycle,False);self.assertFalse(bad['verified_outcome']);self.assertEqual(cur.writes,[])
        good,code,cur=self.run_result(lifecycle,True);self.assertEqual(code,200);self.assertTrue(good['verified_outcome'])
        self.assertEqual(good['outcome_evidence_id'],'EVENT-1');self.assertEqual(len(cur.writes),2)

class SourceProjectionTests(unittest.TestCase):
    def test_semantic_watermark_excludes_portfolio_assessment_and_heartbeat(self):
        tree=ast.parse((AFTER/'modules/charlie/executive_runtime.py').read_text())
        function=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=='_ceo_delegation_watermark')
        sql=next(n.value for n in ast.walk(function) if isinstance(n,ast.Constant) and isinstance(n.value,str) and 'string_agg' in n.value)
        for forbidden in ('row_to_json(w)','m.metadata_json,','m.updated_at','g.updated_at','ceo_portfolio_v1','ceo_assessment','execution_lease'):
            self.assertNotIn(forbidden,sql)
        self.assertIn("t.open_context_json->'commitments'",sql);self.assertIn("'source_version',v->'source_version'",sql)
        self.assertIn('outcome_handover_recorded',sql);self.assertIn('g.constraints_json',sql);self.assertIn('ceo_core_preparation',sql);self.assertIn('ceo_core_execution_wait',sql)
    def test_legacy_queue_assessment_rejects_any_typed_marker(self):
        ns={};exec(selected(AFTER/'modules/charlie/delegated_governance.py',{'queue_candidate_assessment','_decision'}),ns)
        for marker in ({'version':'charlie_ceo_core_delegation_v1'},{'version':'unknown'},None):
            decision=ns['queue_candidate_assessment']({'status':'new','metadata':{'ceo_delegation':marker}})
            self.assertFalse(decision['allowed']);self.assertEqual(decision['reason'],'typed_ceo_requires_scoped_pickup')
    def test_typed_dispatch_never_publishes_ordinary_approved(self):
        tree=ast.parse((AFTER/'modules/charlie/private_tools.py').read_text())
        function=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=='execute_admin_task')
        source=ast.get_source_segment((AFTER/'modules/charlie/private_tools.py').read_text(),function)
        self.assertIn('core_mission_ready_for_scoped_pickup',source)
        self.assertNotIn('update_mission_status(',source);self.assertNotIn('operation="approve"',source)



runtime=module('modules.charlie.executive_runtime');runtime.__dict__.update(base)
exec(selected(AFTER/'modules/charlie/executive_runtime.py',{'_ceo_delegation_page','_ceo_delegation_watermark','reconcile_ceo_delegated_work','run_hosted_ceo_tick'}),runtime.__dict__)
CONTRACT={'policy_id':'POLICY-1','scope_sha256':DIGEST,'scope':SCOPE}

class PageCursor:
    def __init__(self):self.rows=[];self.queries=[]
    def execute(self,sql,params=None):
        q=' '.join(sql.split());self.queries.append((q,params))
        if q=='select clock_timestamp()':self.rows=[(NOW,)]
        elif q.startswith('select source_id,status,updated_at,worker_run_id'):
            self.rows=[(f'AWI-{i:020X}','open',NOW,None) for i in range(13) if f'AWI-{i:020X}'>params['after']][:11]
        else:raise AssertionError(q)
    def fetchone(self):return self.rows[0] if self.rows else None
    def fetchall(self):return self.rows

class ContinuationTests(unittest.TestCase):
    def test_second_page_survives_portfolio_save_and_execution_heartbeat_but_source_change_restarts(self):
        cur=PageCursor();semantic={'count':13,'digest':'semantic-source-v1'}
        bookkeeping={'ceo_portfolio_v1':{},'execution_lease':{'heartbeat':1}}
        @contextmanager
        def tx(**kw):yield cur
        email.transaction=tx
        original_guard=store._ceo_command_guard;original_watermark=runtime._ceo_delegation_watermark
        store._ceo_command_guard=lambda *a:CONTRACT
        runtime._ceo_delegation_watermark=lambda *a,**kw:dict(semantic)
        try:
            first=runtime._ceo_delegation_page(LEASE,CONTRACT,None,None,None)
            self.assertEqual(len(first['rows']),10);self.assertTrue(first['has_more'])
            cursor={'version':'charlie_ceo_delegation_page_v1','binding_id':BINDING,'policy_id':'POLICY-1',
                'scope_hash':DIGEST,'source_revision':LEASE['source_revision'],'query':'core_owned_work_by_source_id_v2',
                'created_before':NOW.isoformat(),'after_work_item_id':first['rows'][-1][0],'source_watermark':dict(semantic)}
            bookkeeping['ceo_portfolio_v1']={'derived':'saved after first page'};bookkeeping['execution_lease']['heartbeat']=2
            second=runtime._ceo_delegation_page(LEASE,CONTRACT,cursor,None,None)
            self.assertFalse(second['source_changed']);self.assertEqual(len(second['rows']),3);self.assertFalse(second['has_more'])
            self.assertEqual(second['after'],first['rows'][-1][0])
            semantic['digest']='real-canonical-owner-or-outcome-change'
            changed=runtime._ceo_delegation_page(LEASE,CONTRACT,cursor,None,None)
            self.assertTrue(changed['source_changed']);self.assertEqual(changed['after'],'')
        finally:store._ceo_command_guard=original_guard;runtime._ceo_delegation_watermark=original_watermark
    def test_budget_deferred_task_is_not_advanced_or_dispatched_and_unknown_stops(self):
        class Guard:
            remaining=90
            def __call__(self):return True
            def remaining_seconds(self):return self.remaining
        guard=Guard();calls=[];ids=['AWI-'+f'{i:020X}' for i in range(2)]
        items={wid:{'work_item_id':wid,'status':'open','updated_at':NOW.isoformat(),'worker_run_id':None,
            'evidence':{'admin_task':TASK}} for wid in ids}
        admin.get_work_item=lambda binding,wid,**kw:({'work_item':items[wid]},200)
        def execute(binding,wid,**kw):calls.append(wid);guard.remaining=20;items[wid]['status']='in_progress';return {'success':True,'status':'core_mission_ready_for_scoped_pickup'},200
        sys.modules['modules.charlie.private_tools'].execute_admin_task=execute
        @contextmanager
        def tx(**kw):yield types.SimpleNamespace()
        email.transaction=tx
        original_guard=store._ceo_command_guard;original_page=runtime._ceo_delegation_page;original_watermark=runtime._ceo_delegation_watermark
        store._ceo_command_guard=lambda *a:CONTRACT
        runtime._ceo_delegation_page=lambda *a:{'rows':[(i,'open',NOW,None) for i in ids],'has_more':False,
            'created_before':NOW.isoformat(),'source_changed':False,'outside_watermark':{'count':0,'digest':''},'after':''}
        runtime._ceo_delegation_watermark=lambda *a,**kw:{'count':0,'digest':''}
        try:
            result=runtime.reconcile_ceo_delegated_work(LEASE,CONTRACT,guard=guard)
            self.assertTrue(result['success'],result);self.assertFalse(result['scope_complete'])
            self.assertEqual(calls,[ids[0]]);self.assertEqual(result['continuation']['after_work_item_id'],ids[0])
            calls.clear();guard.remaining=90
            def unknown(binding,wid,**kw):calls.append(wid);return {'success':False,'status':'unknown_commit','reconciliation_required':True},503
            sys.modules['modules.charlie.private_tools'].execute_admin_task=unknown;items[ids[0]]['status']='open'
            result=runtime.reconcile_ceo_delegated_work(LEASE,CONTRACT,guard=guard)
            self.assertTrue(result['reconciliation_required']);self.assertEqual(calls,[ids[0]])
        finally:store._ceo_command_guard=original_guard;runtime._ceo_delegation_page=original_page;runtime._ceo_delegation_watermark=original_watermark

class HostOrderTests(unittest.TestCase):
    def test_full_scope_gets_fresh_window_even_with_continuous_delivery_admin_backlog(self):
        import threading
        brief=module('modules.charlie.private_briefing');events=[];now={'t':0.0};holder={}
        class Guard:
            def __init__(self,*a,**kw):self.lost=threading.Event();holder['guard']=self
            def __call__(self):return True
            def remaining_seconds(self):return 90-now['t']
        class Thread:
            def __init__(self,**kw):pass
            def start(self):pass
            def join(self,timeout=None):pass
            def is_alive(self):return False
        runtime._CeoTickGuard=Guard;runtime.Thread=Thread;runtime.Event=threading.Event;runtime.monotonic=lambda:0.0
        runtime._CEO_HEARTBEAT_SECONDS=20;runtime._CEO_COUNT_KEYS=('processed_count','deferred_count','failed_count','blocked_count','notification_queued_count')
        zeros=lambda:dict.fromkeys(runtime._CEO_COUNT_KEYS,0)
        def work(*a,**kw):events.append(('work',holder['guard'].remaining_seconds()));now['t']+=20;return {'success':True,'counts':zeros(),'sweep_completed':True}
        def delivery(*a,**kw):events.append(('delivery',holder['guard'].remaining_seconds()));now['t']+=20;return {'worker_counts':zeros()}
        def admin_stage(*a,**kw):events.append(('admin',holder['guard'].remaining_seconds()));now['t']+=20;return zeros()
        brief.run_ceo_work=work;runtime._deliver_hosted_ceo_notifications=delivery;runtime._run_hosted_ceo_admin=admin_stage
        class Tick:
            generation=2
            def claim_ceo_tick(self,*a,**kw):
                scope={**SCOPE,'allowed_capabilities':SCOPE['allowed_capabilities']+['private_ceo_notify','github_pr_scope_read']}
                return {'status':'ceo_tick_claimed','lease':{**LEASE,'generation':self.generation},'claimed_at':NOW.isoformat(),
                    'cycle_deadline_at':(NOW+timedelta(seconds=90)).isoformat(),'policy_contract':{**CONTRACT,'scope':scope}},200
            def finish_ceo_tick(self,lease,outcome,**kw):return {'success':True,'outcome':outcome},200
        tick=Tick();result,code=runtime.run_hosted_ceo_tick({'binding_id':BINDING,'identity':{}},tick_store=tick)
        self.assertEqual(code,200);self.assertEqual(events[0],('work',90));self.assertNotIn('admin',[x[0] for x in events])
        tick.generation=3;events.clear();now['t']=0;runtime.run_hosted_ceo_tick({'binding_id':BINDING,'identity':{}},tick_store=tick)
        self.assertEqual([x[0] for x in events],['delivery','admin','work'])



class GoalCursor(Cursor):
    def __init__(self):super().__init__();self.saved={};self.insertions=0;self.objective=ARGS['instructions'];self.unresolved=[]
    def execute(self,sql,params=None):
        q=' '.join(sql.split())
        if q.startswith('select goal_id,title,objective,status,success_metrics_json,constraints_json'):
            self.sql.append((q,params));self.rows=[(GOAL,ARGS['title'],self.objective,'active',ARGS['acceptance_criteria'],self.constraints)]
        elif q.startswith('select command_id from public.charlie_control_commands where goal_id='):
            self.sql.append((q,params));self.rows=[(key,) for key in self.unresolved]
        elif q.startswith('select policy_id,status,mission_id,payload_json'):
            self.sql.append((q,params));self.rows=[self.saved[params['id']]] if params['id'] in self.saved else []
        elif q.startswith('insert into public.charlie_control_commands'):
            self.sql.append((q,params));self.insertions+=1
            self.saved[params['id']]=('POLICY-1','authorized',None,json.loads(params['payload']));self.rows=[(params['id'],)]
        else:super().execute(sql,params)

class GoalStandingAuthorityTests(unittest.TestCase):
    def test_canonical_goal_reserves_once_without_message_or_awi_and_blocks_unresolved_successor(self):
        cur=GoalCursor();original=store._ceo_command_guard
        contract={**CONTRACT,'max_cost':'1.00','max_actions':10,'authority_tier':'auto'}
        store._ceo_command_guard=lambda *a:contract
        try:
            first=store.reserve_ceo_goal_delegation(cur,LEASE,GOAL)
            self.assertTrue(first['created']);self.assertEqual(first['mission_binding']['source_kind'],'executive_goal')
            self.assertIsNone(first['mission_binding']['source_message_id']);self.assertEqual(cur.insertions,1)
            cur.unresolved=[first['command_id']]
            second=store.reserve_ceo_goal_delegation(cur,{**LEASE,'generation':2},GOAL)
            self.assertFalse(second['created']);self.assertEqual(first['command_id'],second['command_id']);self.assertEqual(cur.insertions,1)
            self.assertFalse(any('charlie_admin_work_items' in q or 'charlie_conversation_messages' in q for q,_ in cur.sql))
            cur.objective='A changed approved engineering objective.'
            with self.assertRaisesRegex(ValueError,'prior_work_unresolved'):
                store.reserve_ceo_goal_delegation(cur,{**LEASE,'generation':2},GOAL)
            self.assertEqual(cur.insertions,1)
        finally:store._ceo_command_guard=original
    def test_goal_only_current_effect_guard_reloads_canonical_source_without_awi(self):
        cur=GoalCursor();original=store._ceo_command_guard
        contract={**CONTRACT,'max_cost':'1.00','max_actions':10,'authority_tier':'auto'}
        store._ceo_command_guard=lambda *a:contract
        try:reserved=store.reserve_ceo_goal_delegation(cur,LEASE,GOAL)
        finally:store._ceo_command_guard=original
        command_id=reserved['command_id'];mission_id=reserved['mission_id']
        saved=cur.saved[command_id];cur.saved[command_id]=(saved[0],saved[1],mission_id,saved[3])
        cur.payload=saved[3];cur.meta=store.ceo_core_reserved_mission(reserved)['metadata']
        result=store.verify_ceo_core_command_cursor(cur,mission_id,command_id,phase='model_reservation')
        self.assertTrue(result['allowed'],result);self.assertEqual(result['task']['goal_id'],GOAL)
        self.assertFalse(any('charlie_admin_work_items' in q or 'charlie_conversation_messages' in q for q,_ in cur.sql))
        cur.objective='A changed canonical goal invalidates old effects.'
        self.assertFalse(store.verify_ceo_core_command_cursor(cur,mission_id,command_id,phase='effect')['allowed'])
    def test_goal_semantic_source_has_no_portfolio_or_execution_heartbeat_authority(self):
        cur=GoalCursor();contract={**CONTRACT,'max_cost':'1.00'}
        first,version=store._ceo_core_goal_task_locked(cur,BINDING,GOAL,contract)
        cur.state['lease_until']=NOW+timedelta(seconds=30);cur.state['cycle_deadline_at']=NOW+timedelta(seconds=30)
        second,version2=store._ceo_core_goal_task_locked(cur,BINDING,GOAL,contract)
        self.assertEqual(version,version2);self.assertEqual(first,second)
        cur.objective='A different canonical approved objective.'
        _,changed=store._ceo_core_goal_task_locked(cur,BINDING,GOAL,contract);self.assertNotEqual(version,changed)
    def test_more_than_twenty_paths_refuses_before_any_paid_or_db_action(self):
        arguments=copy.deepcopy(ARGS);arguments['requested_paths']=[f'modules/test{i}.py' for i in range(21)]
        with self.assertRaises(ValueError):store._ceo_core_arguments(arguments)

class FixedMissionTransactionTests(unittest.TestCase):
    def test_caught_legacy_mutation_failure_rolls_back_outer_owner(self):
        mission_mod=module('modules.charlie.mission_store');events=[]
        connection=types.SimpleNamespace(cursor=lambda:Cursor())
        @contextmanager
        def owner(*a,**kw):
            try:yield connection
            except Exception:events.append('outer_rollback');raise
            else:events.append('outer_commit')
        def legacy_record(mission,**kw):
            with kw['connect_factory']('unused') as borrowed:
                self.assertIs(borrowed,connection);events.append('legacy_partial_attempt')
            return {'stored':False,'status':'caught_internal_failure'},409
        mission_mod.record_mission=legacy_record
        reserve={'task':TASK,'mission_id':MISSION,'mission_binding':MARKER,'command_id':COMMAND}
        original=(store._ceo_bounded_connection,store._ceo_command_guard,store.resume_ceo_core_dispatch)
        store._ceo_bounded_connection=owner;store._ceo_command_guard=lambda *a:CONTRACT;store.resume_ceo_core_dispatch=lambda *a:reserve
        try:
            with self.assertRaisesRegex(ValueError,'rollback_required'):
                store.ceo_core_mission_operation(LEASE,operation='record',mission=store.ceo_core_reserved_mission(reserve))
            self.assertEqual(events,['legacy_partial_attempt','outer_rollback'])
        finally:store._ceo_bounded_connection,store._ceo_command_guard,store.resume_ceo_core_dispatch=original


class ReservationClassificationCorrectionTests(unittest.TestCase):
    def test_preinsert_observation_unknown_and_conclusive_denial_remain_distinct(self):
        original_guard, original_locked = store._ceo_command_guard, store._ceo_core_task_locked
        contract={**CONTRACT,'max_cost':'1.00','max_actions':10,'authority_tier':'auto'}
        def fail(exc):
            def invoke(*args,**kwargs):raise exc
            return invoke
        try:
            for site in ('guard','source'):
                for exception, unknown in ((RuntimeError('synthetic observation failed'),True),(ValueError('current_scope_denied'),False)):
                    with self.subTest(site=site,unknown=unknown):
                        cursor=Cursor()
                        store._ceo_command_guard=fail(exception) if site=='guard' else lambda *a:contract
                        store._ceo_core_task_locked=fail(exception) if site=='source' else original_locked
                        result=store.authorize_and_record_ceo_core_command(cursor,LEASE,work_item_id=WORK,expected_version=VERSION)
                        self.assertFalse(result['allowed']);self.assertFalse(result['created'])
                        self.assertIs(result['reconciliation_required'],unknown)
                        self.assertFalse(result['retry_permitted']);self.assertEqual(cursor.reservations,{})
                        self.assertFalse(any('insert into' in query.lower() for query,_ in cursor.sql))
        finally:store._ceo_command_guard,store._ceo_core_task_locked=original_guard,original_locked

    def test_actual_claim_preserves_preinsert_unknown_503_and_known_deny_403(self):
        previous_guard=store._ceo_command_guard;previous_tx=getattr(email,'transaction',None)
        cursor=Cursor()
        @contextmanager
        def transaction(**kwargs):yield cursor
        email.transaction=transaction
        try:
            for exception, code in ((RuntimeError('synthetic observation failed'),503),(ValueError('current_scope_denied'),403)):
                with self.subTest(code=code):
                    def fail(*args,**kwargs):raise exception
                    store._ceo_command_guard=fail
                    result,status=admin.claim_core_worker_run(BINDING,WORK,worker_lease=LEASE,expected_version=VERSION)
                    self.assertEqual(status,code);self.assertIs(result['reconciliation_required'],code==503)
                    self.assertFalse(result['retry_permitted']);self.assertEqual(cursor.reservations,{})
        finally:store._ceo_command_guard=previous_guard;email.transaction=previous_tx

    def test_actual_reserve_claim_executor_and_page_unknown_stop_without_next_source(self):
        previous_guard=store._ceo_command_guard;previous_tx=getattr(email,'transaction',None)
        previous_page=runtime._ceo_delegation_page;previous_get=getattr(admin,'get_work_item',None)
        tools=sys.modules['modules.charlie.private_tools'];saved_tools=dict(tools.__dict__)
        observed=[];cursor=Cursor();other='AWI-'+'C'*20
        item={'work_item_id':WORK,'status':'open','updated_at':NOW.isoformat(),'worker_run_id':None,'evidence':{'admin_task':TASK}}
        def get_work(binding,work_id,**kwargs):observed.append(work_id);return {'work_item':{**item,'work_item_id':work_id}},200
        @contextmanager
        def transaction(**kwargs):yield cursor
        class Guard:
            def __call__(self):return True
            def remaining_seconds(self):return 90
        try:
            email.transaction=transaction;admin.get_work_item=get_work
            def fail(*args,**kwargs):raise RuntimeError('preinsert canonical source unknown')
            store._ceo_command_guard=fail
            tools.__dict__.update({'get_work_item':get_work})
            exec(selected(AFTER/'modules/charlie/private_tools.py',{'execute_admin_task'}),tools.__dict__)
            runtime._ceo_delegation_page=lambda *a:{'rows':[(WORK,'open',NOW,None),(other,'open',NOW,None)],
                'has_more':False,'created_before':NOW.isoformat(),'source_changed':False,'after':'',
                'outside_watermark':{'count':0,'digest':''}}
            result=runtime.reconcile_ceo_delegated_work(LEASE,CONTRACT,guard=Guard())
            self.assertTrue(result['reconciliation_required']);self.assertFalse(result['success'])
            self.assertFalse(result['scope_complete']);self.assertIsNone(result['continuation'])
            self.assertEqual(observed,[WORK,WORK]);self.assertEqual(cursor.reservations,{})
            self.assertEqual(result['counts']['processed_count'],0);self.assertEqual(result['counts']['blocked_count'],0)
        finally:
            store._ceo_command_guard=previous_guard;email.transaction=previous_tx;runtime._ceo_delegation_page=previous_page
            admin.get_work_item=previous_get;tools.__dict__.clear();tools.__dict__.update(saved_tools)

class CanonicalTitleCorrectionTests(unittest.TestCase):
    def test_explicit_title160_accepted161_refused_and_whitespace_never_hashes_differently(self):
        accepted=copy.deepcopy(ARGS);accepted['title']='T'*160
        self.assertEqual(store._ceo_core_arguments(accepted)['title'],accepted['title'])
        for title in ('T'*161,' title','title ','\ttitle\n'):
            value={**accepted,'title':title}
            with self.subTest(title_len=len(title)):
                with self.assertRaises(ValueError):store._ceo_core_arguments(value)
                with self.assertRaises(ValueError):store._ceo_source_core_arguments(json.dumps({'core_engineering_task':value}))
        for instructions in (' '+ARGS['instructions'],ARGS['instructions']+'\n'):
            with self.assertRaises(ValueError):store._ceo_core_arguments({**accepted,'instructions':instructions})

    def test_natural_and_goal_fallback_normalize_before_task_hash_to_actual_mission_contract(self):
        cursor=GoalCursor();original_bounded=store._ceo_bounded_connection
        store._ceo_bounded_connection=lambda *a,**kw:bounded(cursor)
        title='  '+'T'*180+'  '
        try:
            result=store.prepare_ceo_core_task_descriptor(BINDING,SOURCE,title=title,instructions='  '+ARGS['instructions']+'\n',goal_id=GOAL)
            self.assertTrue(result['allowed'],result);natural=result['task_descriptor']['arguments']
            self.assertEqual(natural['title'],'T'*160)
            execute=cursor.execute
            def goal_title(query,params=None):
                execute(query,params)
                if 'select goal_id,title,objective,status,success_metrics_json,constraints_json' in query:
                    row=cursor.rows[0];cursor.rows=[(row[0],title,*row[2:])]
            cursor.execute=goal_title
            task,_=store._ceo_core_goal_task_locked(cursor,BINDING,GOAL,{**CONTRACT,'max_cost':'1.00'})
            self.assertEqual(task['arguments']['title'],'T'*160)
            source=(AFTER/'modules/charlie/mission_store.py').read_text(encoding='utf8')
            tree=ast.parse(source);nodes=[node for node in tree.body if isinstance(node,ast.FunctionDef) and node.name in {'_mission_params','_clean_text'}]
            ns={'datetime':datetime,'timezone':timezone,'json':json,'_mission_metadata':lambda *args:args[-1],
                '_mission_intake_quality':lambda *args:{},'_mission_id':lambda *args:'fixture'}
            exec(compile(ast.Module(body=nodes,type_ignores=[]),'actual canonical title helpers','exec'),ns)
            for args in (natural,task['arguments']):
                actual=ns['_mission_params']({'title':args['title'],'raw_text':args['instructions']},{})
                self.assertEqual(actual['title'],args['title']);self.assertEqual(actual['raw_text'],args['instructions'])
        finally:store._ceo_bounded_connection=original_bounded

    def test_actual_admin_ingress_retains_prepared_canonical_title_not_raw_classifier_title(self):
        cursor=GoalCursor();original_bounded=store._ceo_bounded_connection;captured=[]
        store._ceo_bounded_connection=lambda *a,**kw:bounded(cursor)
        def create(binding,source,title,**kwargs):
            captured.append((title,kwargs['task_descriptor']))
            return {'success':True,'work_item':{'created':True}},200
        namespace={'create_work_item':create}
        exec(selected(AFTER/'modules/charlie/private_tools.py',{'_admin_work'}),namespace)
        try:
            raw_title='  '+'T'*180+'  '
            result,status=namespace['_admin_work']('admin_work_create',{'worker_type':'core_engineering_task',
                'title':raw_title,'instructions':ARGS['instructions'],'details':ARGS['instructions']},
                {'binding_id':BINDING,'source_message_id':SOURCE})
            self.assertEqual(status,200);self.assertTrue(result['success']);self.assertEqual(len(captured),1)
            title,task=captured[0];self.assertEqual(title,'T'*160);self.assertEqual(title,task['arguments']['title'])
            self.assertEqual(admin.admin_task_sha256(task),hashlib.sha256(json.dumps(task,sort_keys=True,separators=(',',':'),ensure_ascii=False,allow_nan=False).encode()).hexdigest())
        finally:store._ceo_bounded_connection=original_bounded

if __name__=='__main__':unittest.main(verbosity=2)
