"""Exact SQL equivalence using session-local tables on an explicit disposable database."""
ORIGINAL = "select e.review_json->'rootline_execution',\n                        n.review_json->'rootline_execution', e.review_event_id\n                    from public.sam_live_stock_conversation_review_events e\n                    left join lateral (\n                        select r.review_json from public.sam_live_stock_conversation_review_events r\n                        where r.event_source=%s\n                          and r.review_json->'rootline_execution'->>'action'='record_notification_delivery'\n                          and r.review_json->'rootline_execution'->>'transition_event_id'=e.review_event_id\n                        order by (coalesce(r.review_json->'rootline_execution'->>'delivery_confirmed','false')='true') desc,\n                            r.created_at desc,r.review_event_id desc limit 1\n                    ) n on true\n                    where e.event_source=%s and e.created_at >= %s and e.created_at <= clock_timestamp()\n                      and e.review_json->'rootline_execution'->>'action' in\n                        ('mark_active','record_completed','mark_auxiliary_active',\n                         'record_auxiliary_completed','record_auxiliary_control_pulse_stopped',\n                         'mark_borehole_active','record_borehole_completed','record_eskom_completed')\n                      and coalesce(n.review_json->'rootline_execution'->>'delivery_confirmed','false') != 'true'\n                      and coalesce(n.review_json->'rootline_execution'->>'delivery_ambiguous','false') != 'true'\n                      and coalesce(n.review_json->'rootline_execution'->>'notification_projection_rejected','false') != 'true'\n                    order by e.created_at,e.review_event_id limit 8"
MATERIALIZED_BASELINE = "with notices as materialized (\n                        select distinct on (r.review_json->'rootline_execution'->>'transition_event_id')\n                            r.review_json->'rootline_execution'->>'transition_event_id' as transition_event_id,\n                            r.review_json->'rootline_execution' as notice\n                        from public.sam_live_stock_conversation_review_events r\n                        where r.event_source=%s\n                          and r.review_json->'rootline_execution'->>'action'='record_notification_delivery'\n                        order by r.review_json->'rootline_execution'->>'transition_event_id',\n                            (coalesce(r.review_json->'rootline_execution'->>'delivery_confirmed','false')='true') desc,\n                            r.created_at desc,r.review_event_id desc\n                    )\n                    select e.review_json->'rootline_execution', n.notice, e.review_event_id\n                    from public.sam_live_stock_conversation_review_events e\n                    left join notices n on n.transition_event_id=e.review_event_id\n                    where e.event_source=%s and e.created_at >= %s and e.created_at <= clock_timestamp()\n                      and e.review_json->'rootline_execution'->>'action' in\n                        ('mark_active','record_completed','mark_auxiliary_active',\n                         'record_auxiliary_completed','record_auxiliary_control_pulse_stopped',\n                         'mark_borehole_active','record_borehole_completed','record_eskom_completed')\n                      and coalesce(n.notice->>'delivery_confirmed','false') != 'true'\n                      and coalesce(n.notice->>'delivery_ambiguous','false') != 'true'\n                      and coalesce(n.notice->>'notification_projection_rejected','false') != 'true'\n                    order by e.created_at,e.review_event_id limit 8"
from datetime import datetime,timedelta,timezone
import os
from ipaddress import ip_address, ip_network
from urllib.parse import urlparse
import psycopg
from psycopg.types.json import Jsonb
import pytest
from modules.telemetry import rootline_irrigation_execution_store as store
URL=os.getenv('ROOTLINE_NOTIFICATION_QUERY_TEST_URL','')
pytestmark=pytest.mark.skipif(not URL or os.getenv('ROOTLINE_NOTIFICATION_QUERY_TEST_LEASE')!='notice46',reason='Explicit isolated notice46 database lease required')
TABLE='public.sam_live_stock_conversation_review_events'
TEMP='pg_temp.notice46_events'
SINCE=datetime(2020,1,1,tzinfo=timezone.utc)

def _server_identity_allowed(parsed_url, identity, *, github_actions):
    database, address, port = identity
    if database != parsed_url.path[1:] or port != parsed_url.port:
        return False
    if address == '127.0.0.1':
        return True
    if (github_actions != 'true' or parsed_url.hostname != '127.0.0.1'
            or parsed_url.username != 'postgres'
            or (parsed_url.port, parsed_url.path) != (5432, '/rootline_notification_query_test')):
        return False
    try:
        return ip_address(address) in ip_network('172.16.0.0/12')
    except ValueError:
        return False

@pytest.fixture
def db():
    p=urlparse(URL)
    assert p.scheme in {'postgres','postgresql'} and p.hostname=='127.0.0.1' and p.username=='postgres'
    assert (p.port,p.path) in {(55485,'/rootline_ha_command_mode_test'),(5432,'/rootline_notification_query_test')}
    assert not p.query and not p.fragment
    with psycopg.connect(URL,connect_timeout=5,options='-c statement_timeout=3000 -c lock_timeout=1000') as c:
        c.execute('set transaction isolation level repeatable read')
        assert _server_identity_allowed(p, c.execute('select current_database(),host(inet_server_addr()),inet_server_port()').fetchone(), github_actions=os.getenv('GITHUB_ACTIONS', ''))
        c.execute('create temporary table notice46_events(review_event_id text primary key,event_source text not null,created_at timestamptz not null,review_json jsonb not null) on commit drop')
        calls=[]
        class Cursor:
            def __enter__(self):self.inner=c.cursor();self.inner.__enter__();return self
            def __exit__(self,*a):return self.inner.__exit__(*a)
            def execute(self,q,args):
                assert TABLE in q and q.lstrip().lower().startswith(('select','with'))
                calls.append((q,args));return self.inner.execute(q.replace(TABLE,TEMP),args)
            def fetchone(self):return self.inner.fetchone()
            def fetchall(self):return self.inner.fetchall()
        class Read:
            def cursor(self):return Cursor()
        yield c,Read(),calls

def add(db,key,seconds=0,body=None,source=None):
    db[0].execute('insert into '+TEMP+' values(%s,%s,%s,%s)',(key,source or store.EVENT_SOURCE,SINCE+timedelta(seconds=seconds),Jsonb({'rootline_execution':body if body is not None else {'action':'mark_active'}})))

def epoch(db):
    key=store._event_id('claim_notification_recovery_epoch',{'execution_id':store._NOTIFICATION_EPOCH_ID})
    add(db,key,-100,{'since':SINCE.isoformat()})

def notice(db,key,target,seconds=100,**flags):
    add(db,key,seconds,{'action':'record_notification_delivery','transition_event_id':target,**flags})

def equal(db):
    old=db[0].execute(ORIGINAL.replace(TABLE,TEMP),(store.EVENT_SOURCE,store.EVENT_SOURCE,SINCE)).fetchall()
    before=len(db[2]);actual=store._load('load_notification_transitions',{'owner_user_id':'42','chat_id':'42'},connection=db[1])
    candidate_queries=[q for q,args in db[2][before:] if 'left join lateral' in q]
    assert len(candidate_queries)==1 and actual['scan_complete'] is True
    assert 'chatwoot_conversation_id' not in candidate_queries[0]
    expected=[{'transition':r[0],'notification':r[1] or {},'review_event_id':r[2]} for r in old]
    assert actual['transitions']==expected
    return expected

def test_missing_epoch_and_empty(db):
    assert store._load('load_notification_transitions',{'owner_user_id':'42','chat_id':'42'},connection=db[1])=={'epoch':None,'transitions':[]}
    epoch(db);assert equal(db)==[]

@pytest.mark.parametrize('flag',['delivery_confirmed','delivery_ambiguous','notification_projection_rejected'])
@pytest.mark.parametrize('value,suppressed',[(True,True),('true',True),(False,False),(None,False),('True',False)])
def test_flags(db,flag,value,suppressed):
    epoch(db);add(db,'edge');notice(db,'notice','edge',**{flag:value})
    assert bool(equal(db)) is not suppressed

def test_confirmed_precedence_and_nonconfirmed_ties(db):
    epoch(db);add(db,'confirmed-edge');add(db,'pending-edge',1)
    notice(db,'old-confirmed','confirmed-edge',2,delivery_confirmed=True)
    notice(db,'new-unsent','confirmed-edge',3,delivery_definitely_not_sent=True)
    notice(db,'A','pending-edge',4,delivery_ambiguous=True)
    notice(db,'B','pending-edge',4,delivery_definitely_not_sent=True)
    rows=equal(db);assert [r['review_event_id'] for r in rows]==['pending-edge']
    assert rows[0]['notification']['delivery_definitely_not_sent'] is True
    notice(db,'C','pending-edge',4,notification_projection_rejected=True);assert equal(db)==[]
    notice(db,'D','pending-edge',5,delivery_ambiguous=True);assert equal(db)==[]

def test_source_epoch_future_null_action_and_chronological_limit(db):
    epoch(db);add(db,'pre',-.000001);add(db,'future',10**10);add(db,'wrong-source',source='other');add(db,'wrong-action',body={'action':'claim_before_on'})
    actions=['mark_active','record_completed','mark_auxiliary_active','record_auxiliary_completed','record_auxiliary_control_pulse_stopped','mark_borehole_active','record_borehole_completed','record_eskom_completed']
    for i in reversed(range(16)):add(db,f'edge-{i:02}',i//2,{'action':actions[i%8]})
    notice(db,'null-target',None,delivery_confirmed=True)
    add(db,'wrong-notice-source',body={'action':'record_notification_delivery','transition_event_id':'edge-02','delivery_confirmed':True},source='other')
    add(db,'wrong-notice-action',body={'action':'other','transition_event_id':'edge-02','delivery_confirmed':True})
    notice(db,'closed0','edge-00',delivery_confirmed=True);notice(db,'closed1','edge-01',delivery_ambiguous=True)
    assert [r['review_event_id'] for r in equal(db)]==[f'edge-{i:02}' for i in range(2,10)]


@pytest.mark.parametrize('url,identity,github,expected', [
    ('postgresql://postgres@127.0.0.1:5432/rootline_notification_query_test', ('rootline_notification_query_test','172.18.0.2',5432),'true',True),
    ('postgresql://postgres@127.0.0.1:5432/rootline_notification_query_test', ('wrong_database','172.18.0.2',5432),'true',False),
    ('postgresql://postgres@127.0.0.1:5432/rootline_notification_query_test', ('rootline_notification_query_test','172.18.0.2',55485),'true',False),
    ('postgresql://postgres@127.0.0.1:5432/rootline_notification_query_test', ('rootline_notification_query_test','8.8.8.8',5432),'true',False),
    ('postgresql://postgres@127.0.0.1:5432/rootline_notification_query_test', ('rootline_notification_query_test','10.0.0.2',5432),'true',False),
    ('postgresql://postgres@127.0.0.1:5432/rootline_notification_query_test', ('rootline_notification_query_test','172.18.0.2',5432),'',False),
    ('postgresql://postgres@127.0.0.1:55485/rootline_ha_command_mode_test', ('rootline_ha_command_mode_test','172.18.0.2',55485),'true',False),
    ('postgresql://postgres@127.0.0.1:55485/rootline_ha_command_mode_test', ('rootline_ha_command_mode_test','127.0.0.1',55485),'',True),
    ('postgresql://postgres@172.18.0.2:5432/rootline_notification_query_test', ('rootline_notification_query_test','172.18.0.2',5432),'true',False),
    ('postgresql://other@127.0.0.1:5432/rootline_notification_query_test', ('rootline_notification_query_test','172.18.0.2',5432),'true',False),
])
def test_server_identity_guard(url, identity, github, expected):
    assert _server_identity_allowed(urlparse(url), identity, github_actions=github) is expected


def test_suppressed_prefix_and_synthetic_rejection_identity(db):
    epoch(db)
    db[0].execute("alter table "+TEMP+" add column chatwoot_conversation_id text default 'unrelated-envelope'")
    for i in range(24):
        add(db, f'closed-{i:02}', i)
        notice(db, f'receipt-{i:02}', f'closed-{i:02}', 100+i,
               notification_projection_rejected=True, execution_id='synthetic-rejection')
    for i in range(10):
        add(db, f'pending-{i:02}', 30+i)
    assert [r['review_event_id'] for r in equal(db)] == [f'pending-{i:02}' for i in range(8)]


@pytest.mark.parametrize('body', [None, [], True, 7, 'broken', {'action':None},
    {'action':'record_notification_delivery'}, {'action':'record_notification_delivery','transition_event_id':None}])
def test_malformed_and_unbound_notices_do_not_hide_real_transition(db, body):
    epoch(db);add(db,'pending')
    db[0].execute('insert into '+TEMP+' values(%s,%s,%s,%s)',
        ('malformed',store.EVENT_SOURCE,SINCE,Jsonb({'rootline_execution':body})))
    assert [r['review_event_id'] for r in equal(db)] == ['pending']


def test_confirmed_history_wins_newer_ambiguous_and_nested_payload_survives(db):
    epoch(db);add(db,'closed',body={'action':'mark_active','proof':{'full':[1,None,False]}})
    notice(db,'confirmed','closed',1,delivery_confirmed=True)
    notice(db,'ambiguous','closed',2,delivery_ambiguous=True)
    assert equal(db)==[]
    add(db,'open',body={'action':'record_completed','proof':{'full':[1,None,False]}})
    assert equal(db)[0]['transition']['proof']=={'full':[1,None,False]}


def test_indexed_custom_and_generic_plan_with_full_history(db):
    from scripts import rootline_accounting_index as index
    import json
    epoch(db)
    db[0].execute("insert into "+TEMP+" select 'history-'||i,%s,%s::timestamptz,jsonb_build_object('rootline_execution',jsonb_build_object('action','record_notification_delivery','transition_event_id','old-'||i,'delivery_confirmed',true,'payload',repeat('x',500))) from generate_series(1,30000) i", (store.EVENT_SOURCE,SINCE))
    for i in range(40):
        add(db,f'edge-{i:02}',i)
        if i<32:notice(db,f'done-{i:02}',f'edge-{i:02}',100+i,delivery_confirmed=True)
    expected=equal(db)
    baseline=db[0].execute('explain (analyze,buffers,format json) '+MATERIALIZED_BASELINE.replace(TABLE,TEMP),(store.EVENT_SOURCE,store.EVENT_SOURCE,SINCE)).fetchone()[0]
    db[0].execute(index.NOTIFICATION_CREATE_SQL.replace(' CONCURRENTLY','').replace(TABLE,TEMP))
    db[0].execute('analyze '+TEMP)
    # Fast query remains an offline component while production recovery is held.
    candidate=ORIGINAL.replace(TABLE,TEMP)
    for number in range(1,4):candidate=candidate.replace('%s','$'+str(number),1)
    plans={}
    for mode in ('force_custom_plan','force_generic_plan'):
        db[0].execute('set local plan_cache_mode='+mode)
        db[0].execute('prepare notification78(text,text,timestamptz) as '+candidate)
        call="execute notification78('rootline_irrigation_execution','rootline_irrigation_execution','2020-01-01T00:00:00Z')"
        plan=db[0].execute('explain (analyze,buffers,format json) '+call).fetchone()[0]
        plans[mode]=plan
        assert index.NOTIFICATION_INDEX_NAME in json.dumps(plan)
        rows=db[0].execute(call).fetchall()
        assert [{'transition':r[0],'notification':r[1] or {},'review_event_id':r[2]} for r in rows]==expected
        db[0].execute('deallocate notification78')
    assert equal(db)==expected
    output=os.environ.get('ROOTLINE_INDEX69_REPORT')
    if output:
        from pathlib import Path
        Path(output).write_text(json.dumps({'materialized_baseline':baseline,'plans':plans,'rows':len(expected),'limitation':'Local synthetic warmed fixture only; no live timing claim.'},indent=2),encoding='utf-8')


# Exact current four-column/128-row notification candidate query index regression.
"""Owned disposable PG fixture only; supplied connection, TEMP rows, unconditional rollback.
No connection factory, environment reads, production observer or application import.
"""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import re
ROOT24_SOURCE_REVISION = '1c92365e91e8acb155d1c2b4ee7ac1025b4f03d4'
ROOT24_SOURCE = 'rootline_irrigation_execution'
ROOT24_TABLE = 'public.sam_live_stock_conversation_review_events'
ROOT24_TEMP = 'pg_temp.root24_notification_candidates'
ROOT24_CANDIDATE_SQL = "select e.review_json->'rootline_execution',\n    n.review_json->'rootline_execution',e.review_event_id,e.created_at\nfrom public.sam_live_stock_conversation_review_events e\nleft join lateral (\n select r.review_json from public.sam_live_stock_conversation_review_events r\n where r.event_source=%s\n and r.review_json->'rootline_execution'->>'action'='record_notification_delivery'\n and r.review_json->'rootline_execution'->>'transition_event_id'=e.review_event_id\n and (r.review_json->'rootline_execution'->>'notification_disposition' is null\n      or coalesce(r.review_json->'rootline_execution'->>'delivery_confirmed','false')='true'\n      or coalesce(r.review_json->'rootline_execution'->>'delivery_ambiguous','false')='true'\n      or coalesce(r.review_json->'rootline_execution'->>'notification_projection_rejected','false')='true')\n order by (coalesce(r.review_json->'rootline_execution'->>'delivery_confirmed','false')='true') desc,\n r.created_at desc,r.review_event_id desc limit 1\n) n on true\nwhere e.event_source=%s and e.created_at >= %s and e.created_at <= clock_timestamp()\n and (%s::timestamptz is null or (e.created_at,e.review_event_id)>(%s::timestamptz,%s::text))\n and e.review_json->'rootline_execution'->>'action' in\n ('mark_active','record_completed','mark_auxiliary_active','record_auxiliary_completed',\n  'record_auxiliary_control_pulse_stopped','mark_borehole_active','record_borehole_completed','record_eskom_completed')\n and coalesce(n.review_json->'rootline_execution'->>'delivery_confirmed','false')!='true'\n and coalesce(n.review_json->'rootline_execution'->>'delivery_ambiguous','false')!='true'\n and coalesce(n.review_json->'rootline_execution'->>'notification_projection_rejected','false')!='true'\norder by e.created_at,e.review_event_id limit %s"
ROOT24_CANDIDATE_SQL_SHA256 = '5eee219defebd6d101a58fc1dd1db3eadd41880f4cfe0f5166fe73397ed63f60'
ROOT24_EXISTING_INNER_CREATE_SQL = "CREATE INDEX CONCURRENTLY idx_rootline_notification_transition_delivery ON public.sam_live_stock_conversation_review_events (event_source, ((review_json->'rootline_execution'->>'transition_event_id')), ((coalesce(review_json->'rootline_execution'->>'delivery_confirmed','false')='true')) DESC, created_at DESC, review_event_id DESC) WHERE review_json->'rootline_execution'->>'action'='record_notification_delivery'"
ROOT24_ACTIONS = ('mark_active', 'record_completed', 'mark_auxiliary_active', 'record_auxiliary_completed', 'record_auxiliary_control_pulse_stopped', 'mark_borehole_active', 'record_borehole_completed', 'record_eskom_completed')
ROOT24_SINCE = datetime(2000, 1, 1, tzinfo=timezone.utc)

def root24_canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, default=str).encode('utf-8')

def root24_fixture_sql(sql):
    if not isinstance(sql, str) or sql.count(ROOT24_TABLE) != 1 or ';' in sql or (not sql.startswith('CREATE INDEX CONCURRENTLY ')):
        raise ValueError('exact_owned_index_create_sql_required')
    return sql.replace('CREATE INDEX CONCURRENTLY ', 'CREATE INDEX ', 1).replace(ROOT24_TABLE, ROOT24_TEMP)

def root24_parameters():
    return (ROOT24_SOURCE, ROOT24_SOURCE, ROOT24_SINCE, None, None, '', 128)

def root24_plan_nodes(value):
    result = []
    if isinstance(value, dict):
        if 'Node Type' in value:
            result.append({key: value[key] for key in ('Node Type', 'Index Name', 'Plan Rows', 'Actual Rows', 'Total Cost') if key in value})
        for child in value.values():
            result.extend(root24_plan_nodes(child))
    elif isinstance(value, list):
        for child in value:
            result.extend(root24_plan_nodes(child))
    return result

class _Root24RollbackFixture(Exception):
    pass

def run_candidate_index_query_fixture(connection, index_create_sql):
    'Use only a connection guarded by the existing leased db fixture or the independently verified owned local caller. TEMP rows are rolled back; this helper never commits or closes the supplied connection. EXPLAIN ANALYZE is local test evidence only.'
    if connection is None or not isinstance(index_create_sql, str):
        raise ValueError('supplied_owned_connection_and_exact_index_required')
    if sha256(ROOT24_CANDIDATE_SQL.encode()).hexdigest() != ROOT24_CANDIDATE_SQL_SHA256:
        raise AssertionError('exact_M_query_source_changed')
    create = root24_fixture_sql(index_create_sql)
    output = None
    try:
        with connection.transaction():
            connection.execute('create temporary table root24_notification_candidates(review_event_id text primary key,event_source text not null,created_at timestamptz not null,review_json jsonb not null) on commit drop')
            from psycopg.types.json import Jsonb

            def add(key, at, body, source=ROOT24_SOURCE):
                connection.execute('insert into ' + ROOT24_TEMP + ' values(%s,%s,%s,%s)', (key, source, at, Jsonb({'rootline_execution': body})))

            def notice(key, target, seconds, **fields):
                add(key, ROOT24_SINCE + timedelta(seconds=seconds), {'action': 'record_notification_delivery', 'transition_event_id': target, **fields})
            connection.execute('insert into ' + ROOT24_TEMP + " select 'noise-'||i,%s,%s::timestamptz+interval '5 seconds',jsonb_build_object('rootline_execution',jsonb_build_object('action','claim_before_on','full_history',repeat('x',64))) from generate_series(1,20000) i", (ROOT24_SOURCE, ROOT24_SINCE))
            for i in range(220):
                add(f'edge-{i:03}', ROOT24_SINCE + timedelta(seconds=i // 2), {'action': ROOT24_ACTIONS[i % 8], 'execution_id': f'fixture-{i}', 'event_id': f'edge-{i:03}', 'full': {'unicode': 'ÃŽÂ©Ã°Å¸Å’Â±', 'nested': [None, False, {'i': i}]}})
            notice('confirmed-old', 'edge-000', 300, delivery_confirmed=True)
            notice('confirmed-new-unsent', 'edge-000', 301, delivery_definitely_not_sent=True)
            notice('ambiguous', 'edge-001', 302, delivery_ambiguous=True)
            notice('rejected', 'edge-002', 303, notification_projection_rejected=True)
            notice('string-true', 'edge-003', 304, delivery_confirmed='true')
            notice('string-True-retained', 'edge-004', 305, delivery_confirmed='True')
            notice('null-flag-retained', 'edge-005', 306, delivery_confirmed=None)
            notice('historical-suppressed', 'edge-006', 307, notification_disposition='historical_suppressed', delivery_confirmed=False, delivery_ambiguous=False, notification_projection_rejected=False)
            notice('tie-A', 'edge-007', 308, delivery_ambiguous=True)
            notice('tie-B', 'edge-007', 308, delivery_definitely_not_sent=True)
            add('before-epoch', ROOT24_SINCE - timedelta(microseconds=1), {'action': ROOT24_ACTIONS[0]})
            add('future', ROOT24_SINCE + timedelta(days=1000000), {'action': ROOT24_ACTIONS[0]})
            add('wrong-source', ROOT24_SINCE, {'action': ROOT24_ACTIONS[0]}, 'other')
            for i, body in enumerate((None, [], True, 7, 'broken', {'action': None}, {'action': 'record_notification_delivery'})):
                add('malformed-' + str(i), ROOT24_SINCE, body)
            connection.execute(root24_fixture_sql(ROOT24_EXISTING_INNER_CREATE_SQL))
            connection.execute('analyze ' + ROOT24_TEMP)
            query = ROOT24_CANDIDATE_SQL.replace(ROOT24_TABLE, ROOT24_TEMP)
            params = root24_parameters()
            before = connection.execute(query, params).fetchall()
            if len(before) != 128 or any((len(row) != 4 for row in before)):
                raise AssertionError('complete_four_column_first128_required')
            ids = [row[2] for row in before]
            if ids[:4] != ['edge-004', 'edge-005', 'edge-006', 'edge-007']:
                raise AssertionError('notification_precedence_or_history_changed')
            if not all((before[i][3:] + (before[i][2],) <= before[i + 1][3:] + (before[i + 1][2],) for i in range(len(before) - 1))):
                raise AssertionError('created_at_id_order_changed')
            baseline_plan = connection.execute('explain (analyze,buffers,format json) ' + query, params).fetchone()[0]
            connection.execute(create)
            connection.execute('analyze ' + ROOT24_TEMP)
            after = connection.execute(query, params).fetchall()
            if before != after:
                raise AssertionError('full_raw_result_changed_by_index')
            expected_hash = sha256(root24_canonical(before)).hexdigest()
            prepared = query
            for number in range(1, 8):
                prepared = prepared.replace('%s', '$' + str(number), 1)
            plans = {}
            call = "execute root24_candidate_fixture('rootline_irrigation_execution','rootline_irrigation_execution','2000-01-01T00:00:00Z',NULL,NULL,'',128)"
            for mode in ('force_custom_plan', 'force_generic_plan'):
                connection.execute('set local plan_cache_mode=' + mode)
                connection.execute('prepare root24_candidate_fixture(text,text,timestamptz,timestamptz,timestamptz,text,integer) as ' + prepared)
                try:
                    plan = connection.execute('explain (analyze,buffers,format json) ' + call).fetchone()[0]
                    rows = connection.execute(call).fetchall()
                    if rows != before:
                        raise AssertionError('prepared_full_result_changed')
                    plans[mode] = {'plan': plan, 'nodes': root24_plan_nodes(plan), 'rows': len(rows), 'full_row_sha256': sha256(root24_canonical(rows)).hexdigest()}
                finally:
                    connection.execute('deallocate root24_candidate_fixture')
            output = {'status': 'PASS_OWNED_LOCAL_EXACT_QUERY_INDEX_EQUIVALENCE', 'source_revision': ROOT24_SOURCE_REVISION, 'query_sha256': ROOT24_CANDIDATE_SQL_SHA256, 'rows': len(before), 'full_row_sha256': expected_hash, 'full_utf8_bytes': len(root24_canonical(before)), 'baseline_plan': baseline_plan, 'plans': plans, 'all_four_columns_equal': True, 'unchanged_exact_query': True, 'notification_policy_or_epoch_change': False, 'limitation': 'Owned synthetic warmed fixture only; no production latency, capacity or planner-selection inference.', 'fixture_rollback_requested': True}
            raise _Root24RollbackFixture()
    except _Root24RollbackFixture:
        return output


def test_outer_candidate_index_custom_generic_and_complete_output(db):
    from scripts import rootline_accounting_index as index
    result=run_candidate_index_query_fixture(db[0],index.NOTIFICATION_CANDIDATE_CREATE_SQL)
    assert result['all_four_columns_equal'] is True
    for mode in ('force_custom_plan','force_generic_plan'):
        assert any(n.get('Index Name')==index.NOTIFICATION_CANDIDATE_INDEX_NAME for n in result['plans'][mode]['nodes'])
