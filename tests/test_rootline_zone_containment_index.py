import importlib.util,json,ast
from pathlib import Path
from types import SimpleNamespace
import pytest,psycopg
from psycopg import sql
from tests.test_rootline_auxiliary_inventory_index import db,connect as connection,NOW
import os
from scripts import rootline_accounting_index as index, run_render_production_migrations as rail
from modules.telemetry import rootline_irrigation_execution_store as store
ITEM=next(item for item in rail.ALLOWLIST if item.migration_id==index.CONTAINMENT_MIGRATION_ID)

def test_real_concurrent_build_exact_catalog_rollback_and_verification_only_migration(db,monkeypatch):
    # All names redirected into this test's unique owned schema, never public state.
    native_contracts=index._contracts
    mapped=tuple((name,db.query(definition),db.query(create),error) for name,definition,create,error in native_contracts(index.CONTAINMENT_MIGRATION_ID))
    monkeypatch.setattr(index,'_contracts',lambda identity:mapped if identity==index.CONTAINMENT_MIGRATION_ID else native_contracts(identity))
    schema=db.query('public.').rstrip('.')
    class Scoped:
        def __init__(self,c):self.c=c
        @property
        def autocommit(self):return self.c.autocommit
        @property
        def info(self):return self.c.info
        def execute(self,query,params=None):return self.c.execute(query.replace("n.nspname='public'","n.nspname='"+schema+"'"),params)
    with connection() as c:
        c.autocommit=True
        assert index.prepare_index(Scoped(c),index.CONTAINMENT_MIGRATION_ID)=='created_exact_valid'
        assert index.prepare_index(Scoped(c),index.CONTAINMENT_MIGRATION_ID)=='existing_exact_valid'
        actual=c.execute('select pg_get_indexdef(%s::regclass)',(schema+'.'+index.CONTAINMENT_INDEX_NAME,)).fetchone()[0]
        assert actual==mapped[0][1]
        assert c.execute("show statement_timeout").fetchone()[0]=='3s'
        c.execute('create table '+schema+'.migration_log(migration_id text primary key,description text)')
    migration=db.query(rail._load_sql(ITEM)).replace('app_private.migration_log',schema+'.migration_log')
    class Rollback(Exception):pass
    with connection() as c:
        with pytest.raises(Rollback):
            with c.transaction():c.execute(migration);raise Rollback()
        assert c.execute('select count(*) from '+schema+'.migration_log').fetchone()[0]==0
        assert index.verify_index(Scoped(c),migration_id=index.CONTAINMENT_MIGRATION_ID)
        c.execute(migration);c.execute(migration)
        assert c.execute('select migration_id,description from '+schema+'.migration_log').fetchall()==[(index.CONTAINMENT_MIGRATION_ID,index.CONTAINMENT_DESCRIPTION)]
    # A conflicting existing log cannot be adopted or silently rewritten.
    with connection() as c:
        with pytest.raises(psycopg.errors.RaiseException, match='migration_log_mismatch'):
            with c.transaction():
                c.execute('update '+schema+".migration_log set description='conflicting existing record'")
                c.execute(migration)
        assert c.execute('select description from '+schema+'.migration_log').fetchone()[0]==index.CONTAINMENT_DESCRIPTION
    # Wrong existing same-name index is not repaired or logged.
    with connection() as c:
        c.execute('drop index '+schema+'.'+index.CONTAINMENT_INDEX_NAME)
        c.execute('create index '+index.CONTAINMENT_INDEX_NAME+' on '+schema+'.sam_live_stock_conversation_review_events(created_at)')
    with connection() as c:
        c.autocommit=True
        with pytest.raises(RuntimeError,match='definition_or_state_mismatch'):index.prepare_index(Scoped(c),index.CONTAINMENT_MIGRATION_ID)
        assert c.execute('select pg_get_indexdef(%s::regclass)',(schema+'.'+index.CONTAINMENT_INDEX_NAME,)).fetchone()[0]!=mapped[0][1]

@pytest.mark.parametrize('mode',['auto','force_custom_plan','force_generic_plan'])
def test_original_query_parity_and_unforced_access(db,mode):
    query="select created_at,review_json->'rootline_execution' from public.sam_live_stock_conversation_review_events where event_source=%s and review_json->'rootline_execution'->>'zone_id'=%s and review_json->'rootline_execution'->>'action' in ('contain_zone','release_zone_containment') order by created_at desc limit 1"
    with connection() as c:
        c.execute(db.query("""insert into public.sam_live_stock_conversation_review_events select 'row-'||n,'rootline_irrigation_execution',%s::timestamptz+n*interval '1 second',jsonb_build_object('rootline_execution',jsonb_build_object('zone_id',case when n<20 then 'A12345' else 'B12345' end,'action',case when n=19 then 'release_zone_containment' when n<20 then 'contain_zone' else 'record_notification_delivery' end,'opaque',repeat('x',2048))) from generate_series(1,37405)n"""),(NOW,))
        c.execute(db.query('analyze public.sam_live_stock_conversation_review_events'))
        before=c.execute(db.query(query),('rootline_irrigation_execution','A12345')).fetchall()
        original=query
        query=query.replace('where event_source=%s',"where event_source=%s and event_source='rootline_irrigation_execution'").replace('limit 1','limit 2')
        literals=[n.value for n in ast.walk(ast.parse(Path(store.__file__).read_text(encoding='utf-8'))) if isinstance(n,ast.Constant) and isinstance(n.value,str)]
        actual,=[q for q in literals if "select created_at,review_json->'rootline_execution'" in q and 'release_zone_containment' in q]
        assert ' '.join(actual.split())==' '.join(query.split())
        c.execute(db.query(index.CONTAINMENT_CREATE_SQL.replace(' CONCURRENTLY','')))
        c.execute('set local plan_cache_mode='+mode)
        prepared=query.replace('%s','$1',1).replace('%s','$2',1)
        c.execute(db.query('prepare contained(text,text) as '+prepared))
        execute="execute contained('rootline_irrigation_execution','A12345')"
        after=c.execute(execute).fetchall();assert after[:1]==before and len(after)<=2 and after[0][1]['action']=='release_zone_containment'
        plan=c.execute('explain(analyze,buffers,format json) '+execute).fetchone()[0]
        assert index.CONTAINMENT_INDEX_NAME in json.dumps(plan)
        assert c.execute(db.query(query),('rootline_irrigation_execution','missing')).fetchall()==[]
        for zone in ['A12345','B12345','missing']:
            assert c.execute(db.query(query),('rootline_irrigation_execution',zone)).fetchall()[:1]==c.execute(db.query(original),('rootline_irrigation_execution',zone)).fetchall()

@pytest.mark.parametrize('first_action',['contain_zone','release_zone_containment'])
@pytest.mark.parametrize('old_index_path',[False,True])
def test_equal_timestamp_access_path_winner_is_observed_not_redefined(db,first_action,old_index_path):
    from psycopg.types.json import Jsonb
    import os
    query="select created_at,review_json->'rootline_execution' from public.sam_live_stock_conversation_review_events where event_source=%s and review_json->'rootline_execution'->>'zone_id'=%s and review_json->'rootline_execution'->>'action' in ('contain_zone','release_zone_containment') order by created_at desc limit 1"
    other='release_zone_containment' if first_action=='contain_zone' else 'contain_zone'
    with connection() as c:
        c.execute(db.query("insert into public.sam_live_stock_conversation_review_events select 'noise-'||n,'rootline_irrigation_execution',%s::timestamptz+n*interval '1 second',jsonb_build_object('rootline_execution',jsonb_build_object('zone_id','B12345','action','record_notification_delivery')) from generate_series(1,37405)n"),(NOW,))
        for identity,action in [('z-first',first_action),('a-second',other)]:
            c.execute(db.query('insert into public.sam_live_stock_conversation_review_events values(%s,%s,%s,%s)'),(identity,'rootline_irrigation_execution',NOW,Jsonb({'rootline_execution':{'zone_id':'A12345','action':action,'execution_id':identity}})))
        c.execute(db.query('analyze public.sam_live_stock_conversation_review_events'))
        if old_index_path:c.execute('set local enable_seqscan=off') # Sensitivity only, never performance proof.
        before=c.execute(db.query(query),('rootline_irrigation_execution','A12345')).fetchone()
        before_plan=c.execute('explain(format json) '+db.query(query),('rootline_irrigation_execution','A12345')).fetchone()[0]
        c.execute(db.query(index.CONTAINMENT_CREATE_SQL.replace(' CONCURRENTLY','')))
        c.execute('set local enable_seqscan=on')
        after=c.execute(db.query(query),('rootline_irrigation_execution','A12345')).fetchone()
        after_plan=c.execute('explain(format json) '+db.query(query),('rootline_irrigation_execution','A12345')).fetchone()[0]
        assert before[0]==after[0]==NOW
        assert {before[1]['action'],after[1]['action']} <= {'contain_zone','release_zone_containment'}
        assert index.CONTAINMENT_INDEX_NAME in json.dumps(after_plan)
        report={'case':first_action,'old_index_path_forced_for_sensitivity':old_index_path,'before':before[1]['action'],'after':after[1]['action'],'winner_changed':before!=after,'unsafe_release_change':before[1]['action']=='contain_zone' and after[1]['action']=='release_zone_containment','before_plan':before_plan,'after_plan':after_plan,'classification':'ambiguous existing LIMIT1; not accepted parity'}
        destination=os.environ.get('ROOTLINE_INDEX69_REPORT')
        if destination:
            p=Path(destination);prior=json.loads(p.read_text()) if p.exists() else [];prior.append(report);p.write_text(json.dumps(prior,indent=2))

def test_malformed_payloads_keep_existing_extraction_exclusions(db):
    from psycopg.types.json import Jsonb
    from datetime import timedelta
    query="select created_at,review_json->'rootline_execution' from public.sam_live_stock_conversation_review_events where event_source=%s and review_json->'rootline_execution'->>'zone_id'=%s and review_json->'rootline_execution'->>'action' in ('contain_zone','release_zone_containment') order by created_at desc limit 1"
    malformed=[None,[],3,'bad',{}, {'zone_id':'A12345'}, {'zone_id':'A12345','action':None},{'zone_id':'A12345','action':[]},{'zone_id':4,'action':'release_zone_containment'}]
    with connection() as c:
        for n,value in enumerate(malformed):c.execute(db.query('insert into public.sam_live_stock_conversation_review_events values(%s,%s,%s,%s)'),('malformed-'+str(n),'rootline_irrigation_execution',NOW+timedelta(seconds=n),Jsonb({'rootline_execution':value})))
        valid={'zone_id':'A12345','action':'contain_zone','execution_id':'original-hold','opaque':{'proof':[None,1,'x']}}
        c.execute(db.query('insert into public.sam_live_stock_conversation_review_events values(%s,%s,%s,%s)'),('valid','rootline_irrigation_execution',NOW,Jsonb({'rootline_execution':valid})))
        before=c.execute(db.query(query),('rootline_irrigation_execution','A12345')).fetchall()
        c.execute(db.query(index.CONTAINMENT_CREATE_SQL.replace(' CONCURRENTLY','')))
        after=c.execute(db.query(query),('rootline_irrigation_execution','A12345')).fetchall()
        assert before==after==[(NOW,valid)]

@pytest.mark.parametrize('actions',[
 [],['contain_zone'],['release_zone_containment'],
 ['contain_zone','release_zone_containment'],['release_zone_containment','contain_zone'],
 ['contain_zone','contain_zone','release_zone_containment']])
@pytest.mark.parametrize('tied',[False,True])
def test_actual_store_contains_ambiguous_latest_and_preserves_unique(db,actions,tied):
    from datetime import timedelta
    from psycopg.types.json import Jsonb
    from modules.telemetry import rootline_irrigation_execution_store as original_store
    namespace=vars(original_store)
    with connection() as c:
        for n,action in enumerate(actions):
            body={'action':action,'zone_id':'A12345','execution_id':'synthetic-'+str(n)}
            c.execute(db.query('insert into public.sam_live_stock_conversation_review_events values(%s,%s,%s,%s)'),('event-'+str(n),'rootline_irrigation_execution',NOW if tied else NOW+timedelta(seconds=n),Jsonb({'rootline_execution':body})))
        for n,value in enumerate([None,[],{}, {'zone_id':'A12345','action':None},{'zone_id':'A12345','action':3}]):
            c.execute(db.query('insert into public.sam_live_stock_conversation_review_events values(%s,%s,%s,%s)'),('bad-'+str(n),'rootline_irrigation_execution',NOW+timedelta(days=1),Jsonb({'rootline_execution':value})))
        c.execute(db.query(index.CONTAINMENT_CREATE_SQL.replace(' CONCURRENTLY','')))
        class Cursor:
            def __init__(self):self.inner=c.cursor();self.calls=[]
            def __enter__(self):return self
            def __exit__(self,*args):self.inner.close()
            def execute(self,q,args=None):self.calls.append(q);return self.inner.execute(db.query(q),args)
            def fetchall(self):return self.inner.fetchall()
            def fetchone(self):return self.inner.fetchone()
        cursor=Cursor()
        class Connection:
            def cursor(self):return cursor
        if tied and len(actions)>1:
            with pytest.raises(namespace["RootlineExecutionStoreUnavailable"]):namespace['_load']('load_zone_containment','A12345',connection=Connection())
            assert len([q for q in cursor.calls if q.lstrip().lower().startswith('select')])==1
        else:
            result=namespace['_load']('load_zone_containment','A12345',connection=Connection())
            assert result['contained']==bool(actions and actions[-1]=='contain_zone')

@pytest.mark.parametrize('valid,wrong_identity',[(True,False),(False,False),(True,True)])
def test_unique_containment_uses_unchanged_later_terminal_proof(db,valid,wrong_identity):
    from datetime import timedelta
    from psycopg.types.json import Jsonb
    from modules.telemetry import rootline_irrigation_execution_store as original_store
    namespace=vars(original_store)
    contained={'action':'contain_zone','zone_id':'A12345','execution_id':'held'}
    terminal={'action':'record_completed','zone_id':'A12345','execution_id':'other' if wrong_identity else 'held','shutdown_verified':valid,'shutdown_evidence':{'authoritative':True,'state':'OFF'}}
    with connection() as c:
        for key,at,body in [('hold',NOW,contained),('terminal',NOW+timedelta(seconds=1),terminal)]:c.execute(db.query('insert into public.sam_live_stock_conversation_review_events values(%s,%s,%s,%s)'),(key,'rootline_irrigation_execution',at,Jsonb({'rootline_execution':body})))
        c.execute(db.query(index.CONTAINMENT_CREATE_SQL.replace(' CONCURRENTLY','')))
        class Cursor:
            def __init__(self):self.inner=c.cursor()
            def __enter__(self):return self
            def __exit__(self,*args):self.inner.close()
            def execute(self,q,args=None):return self.inner.execute(db.query(q),args)
            def fetchall(self):return self.inner.fetchall()
            def fetchone(self):return self.inner.fetchone()
        class Connection:
            def cursor(self):return Cursor()
        result=namespace['_load']('load_zone_containment','A12345',connection=Connection())
        assert result['contained']==(not valid or wrong_identity)
