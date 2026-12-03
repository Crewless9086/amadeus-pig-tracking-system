"""Full-body first-candidate inventory parity on an isolated real PostgreSQL schema."""
import json
from datetime import timedelta
import pytest
from modules.telemetry import rootline_irrigation_execution_store as es
from tests.test_rootline_camp_inventory_index import db, connection, NOW


def event(identity, action='mark_borehole_active', **fields):
    return {'execution_id': identity, 'action': action, 'state': 'Active', **fields}


def add(db, events):
    db.add([(f'{n:05}', NOW+timedelta(seconds=n), {'rootline_execution':body})
            for n,body in enumerate(events)])


def run(db, fast):
    calls=[]
    class Cursor:
        def __init__(self,c): self.c=c
        def __enter__(self): return self
        def __exit__(self,*a): self.c.close()
        def execute(self,q,params=None):
            calls.append(q); self.c.execute(db.query(q),params)
        def fetchall(self): return self.c.fetchall()
    class Conn:
        def __init__(self,c): self.c=c
        def cursor(self): return Cursor(self.c.cursor())
    with connection() as c:
        c.execute('set transaction read only')
        try:
            if fast: result=es._load('load_active_borehole',None,connection=Conn(c))
            else:
                with Conn(c).cursor() as cur:
                    result=es._active_borehole(es._borehole_state_rows(cur))
            return ('value',result),calls
        except Exception as exc: return ('error',type(exc).__name__),calls


def test_newest_unresolved_complete_body_and_no_cross_execution_transfer(db):
    add(db,[event('old'),event('new',details={'full':'x'*8192}),
            event('new','claim_borehole_off_attempt',attempt=1)])
    expected,_=run(db,False); actual,calls=run(db,True)
    assert actual==expected and actual[1]['execution_id']=='new'
    assert len(calls)==1 and actual[1]['details']['full']=='x'*8192
    with connection() as c:
        selected=c.execute(db.query(es._BOREHOLE_CANDIDATE_SQL),
            (es.EVENT_SOURCE,sorted(es._BOREHOLE_STATE_ACTIONS))).fetchall()
    assert len(selected)==2 and all(row[1]['execution_id']=='new' for row in selected)


def completion(identity):
    value=event(identity,'record_borehole_completed',shutdown_verified=True,
        operational_proof='provider_app_on_to_off',
        canonical_completion_evidence={'execution_id':identity,'evidence_id':'canonical','final_state':'OFF'},
        provider_final_off_evidence={'execution_id':identity,'evidence_id':'provider','state':'OFF','authoritative':True},
        provider_start_evidence={'state':'ON','authoritative':True})
    assert es._verified_borehole_completion(value)
    return value


def test_closed_newest_falls_back_to_older_unresolved(db):
    add(db,[event('old'),event('new'),completion('new')])
    original,_=run(db,False); candidate,calls=run(db,True)
    assert candidate==original and candidate[1]['execution_id']=='old'
    assert len(calls)==3


@pytest.mark.parametrize('body',[None,[],False,2,'bad',
    json.dumps(event('legacy')),{'action':[]},{'action':None},
    event(None),event(3),{'action':'mark_borehole_active','state':'Active'}])
def test_malformed_and_legacy_preserve_original_result_or_error(db,body):
    add(db,[event('old'),body])
    assert run(db,True)[0]==run(db,False)[0]
    assert len(run(db,True)[1])==2


def test_empty_and_all_closed_use_complete_fallback(db):
    assert run(db,True)[0]==('value',None)
    add(db,[event('closed'),completion('closed')])
    value,calls=run(db,True)
    assert value==run(db,False)[0]==('value',None) and len(calls)==2


def test_tie_order_and_fresh_insert_are_preserved(db):
    db.add([('a',NOW,{'rootline_execution':event('first')}),
            ('z',NOW,{'rootline_execution':event('second')})])
    assert run(db,True)[0]==run(db,False)[0]
    assert run(db,True)[0][1]['execution_id']=='first'
    db.add([('fresh',NOW+timedelta(seconds=1),{'rootline_execution':event('fresh')})])
    assert run(db,True)[0]==run(db,False)[0]
    assert run(db,True)[0][1]['execution_id']=='fresh'
@pytest.mark.parametrize('identity',['', 'continuous'])
def test_continuous_stop_barrier_is_preserved(db,identity):
    from tests.test_rootline_continuous_borehole import eligibility
    active={**eligibility(), **event(identity)}
    add(db,[event('older'),active,
        event(identity,'claim_borehole_off_attempt',attempt=1,stop_reason='owner_stop')])
    expected,_=run(db,False); result,calls=run(db,True)
    assert result==expected and len(calls)==1
    assert result[1]['stop_requested'] is True and result[1]['stop_reason']=='owner_stop'


def test_older_unrelated_malformed_action_still_fails(db):
    add(db,[{'execution_id':'bad','action':[]},event('new')])
    assert run(db,True)[0]==run(db,False)[0]==('error','RootlineExecutionStoreUnavailable')
    assert len(run(db,True)[1])==2


def test_valid_no_send_terminal_falls_back_to_older_duty(db):
    identity='not-sent'
    claim=event(identity,'claim_borehole_before_on',provider_capacity_permit={'permit':'test'},
        device_id='1002851416',channel=1)
    claim['event_id']=es._event_id(claim['action'],claim)
    outcome=event(identity,'record_borehole_on_outcome',on_outcome={
        'provider_command_attempted':False,'accepted_unambiguous':False})
    outcome['event_id']=es._event_id(outcome['action'],outcome)
    terminal=event(identity,'record_execution_not_dispatched',
        terminal_contract='rootline_proven_no_send.v1',not_dispatched_verified=True,
        claim_event_id=claim['event_id'],claim_sha256=es._event_digest(claim),
        outcome_event_id=outcome['event_id'],outcome_sha256=es._event_digest(outcome),
        read_started_at=NOW.isoformat(),retired_at=NOW.isoformat(),
        shutdown_evidence={'authoritative':True,'state':'OFF','device_id':'1002851416',
            'channel':1,'evidence_id':'a'*64,'retrieved_at':NOW.isoformat()})
    terminal['event_id']=es._event_id(terminal['action'],terminal)
    assert es._verified_not_dispatched(terminal,[claim,outcome,terminal])
    add(db,[event('old'),claim,outcome,terminal])
    assert run(db,True)[0]==run(db,False)[0]
    assert run(db,True)[0][1]['execution_id']=='old'


def test_wide_history_transfer_and_plan_measurement(db,tmp_path):
    import hashlib,time
    ballast=''.join(hashlib.sha256(str(n).encode()).hexdigest() for n in range(128))
    add(db,[event('old-'+str(n),details=ballast+str(n)) for n in range(1012)]
        +[event('current',details=ballast)])
    with connection() as c:
        c.execute('set transaction read only')
        start=time.perf_counter()
        with c.cursor() as cur:
            class Wrapper:
                def execute(self,q,p):cur.execute(db.query(q),p)
                def fetchall(self):return cur.fetchall()
            full=es._borehole_state_rows(Wrapper())
        old_seconds=time.perf_counter()-start
        start=time.perf_counter()
        narrow=c.execute(db.query(es._BOREHOLE_CANDIDATE_SQL),
            (es.EVENT_SOURCE,sorted(es._BOREHOLE_STATE_ACTIONS))).fetchall()
        new_seconds=time.perf_counter()-start
        c.execute("set local work_mem='1MB'")
        plan=c.execute('explain (analyze true,buffers true,timing false,format json) '+
            db.query(es._BOREHOLE_CANDIDATE_SQL),
            (es.EVENT_SOURCE,sorted(es._BOREHOLE_STATE_ACTIONS))).fetchone()[0]
    # Full receipt materialization used to spill this wide history. Metadata
    # selection must stay bounded while returning the exact full current duty.
    assert plan[0]["Plan"]["Temp Written Blocks"] == 0
    selected=[row[1] for row in narrow]
    assert es._active_borehole(full)==es._active_borehole(selected)
    full_bytes=len(json.dumps(full).encode()); narrow_bytes=len(json.dumps(selected).encode())
    assert len(full)==1013 and len(selected)==1 and narrow_bytes < full_bytes/100
    (tmp_path/'transfer-measurement.json').write_text(json.dumps({
        'classification':'synthetic loopback, not live performance',
        'full_rows':len(full),'selected_rows':len(selected),'full_json_bytes':full_bytes,
        'selected_json_bytes':narrow_bytes,'full_client_seconds':old_seconds,
        'selected_client_seconds':new_seconds,'candidate_explain':plan},indent=2))

@pytest.mark.parametrize('special', [
    {'action':'record_borehole_aborted'},
    {'action':'record_execution_not_dispatched'},
    {'terminal_contract':'unknown'},
])
def test_compact_keeps_entire_complex_group(db,special):
    add(db,[event('complex',details={'preserve':'whole'}),
            event('complex',**special),event('closed'),completion('closed')])
    with connection() as c:
        compact=c.execute(db.query(es._BOREHOLE_IDLE_SQL),
            (es.EVENT_SOURCE,sorted(es._BOREHOLE_STATE_ACTIONS))).fetchall()
    assert any(row[1].get('details')=={'preserve':'whole'} for row in compact)
    assert run(db,True)[0]==run(db,False)[0]


@pytest.mark.parametrize('bad', [[], 'invalid', 7, True])
def test_malformed_completion_before_valid_keeps_exception(db,bad):
    invalid=completion('older'); invalid['canonical_completion_evidence']=bad
    add(db,[event('older'),completion('older'),invalid,event('closed'),completion('closed')])
    assert run(db,True)[0]==run(db,False)[0]


def test_all_closed_wide_history_compact_idle_equivalence(db):
    ballast='x'*18000
    rows=[]
    for n in range(581):
        identity='closed-'+str(n)
        rows.extend([event(identity,details=ballast),{**completion(identity),'details':ballast}])
    add(db,rows)
    assert run(db,True)[0]==run(db,False)[0]==('value',None)
    with connection() as c:
        compact=c.execute(db.query(es._BOREHOLE_IDLE_SQL),
            (es.EVENT_SOURCE,sorted(es._BOREHOLE_STATE_ACTIONS))).fetchall()
    assert len(compact)==1162
    assert len(json.dumps(compact).encode()) < len(json.dumps(rows).encode())/20
    assert all('details' not in row[1] for row in compact)


def test_concurrent_new_open_before_compact_is_not_lost(db):
    add(db,[event('closed'),completion('closed')])
    class Cursor:
        def __init__(self,c): self.c=c; self.count=0
        def execute(self,q,p):
            self.count+=1
            if self.count==2:
                db.add([('new-open',NOW+timedelta(days=1),{'rootline_execution':event('new-open',details='full')})])
            self.c.execute(db.query(q),p)
        def fetchall(self): return self.c.fetchall()
    with connection() as c:
        result=es._load_active_borehole(Cursor(c.cursor()))
    assert result['execution_id']=='new-open' and result['details']=='full'


def command_completion(identity):
    from tests.test_rootline_ha_reported_confirmation import borehole_receipt
    value=event(identity,'record_borehole_completed',acceptance_mode='command_accepted',
        device_id='1002851416',channel=1,claimed_at=NOW.isoformat(),
        command_duty_closed=True,shutdown_verified=False)
    value['command_off_receipt']=borehole_receipt(value,'OFF',at=NOW+timedelta(seconds=600))
    assert es._verified_borehole_completion(value)
    return value


def test_wide_command_history_compact_idle_equivalence(db):
    rows=[]
    for n in range(600):
        identity='command-'+str(n)
        rows.extend([event(identity,acceptance_mode='command_accepted',details='x'*18000),
            {**command_completion(identity),'details':'x'*18000}])
    add(db,rows)
    assert run(db,True)[0]==run(db,False)[0]==('value',None)
    with connection() as c:
        compact=c.execute(db.query(es._BOREHOLE_IDLE_SQL),
            (es.EVENT_SOURCE,sorted(es._BOREHOLE_STATE_ACTIONS))).fetchall()
    assert len(compact)==1200
    assert len(json.dumps(compact).encode()) < len(json.dumps(rows).encode())/10
    completions=[r[1] for r in compact if r[1]['action']=='record_borehole_completed']
    assert all(es._verified_borehole_completion(r) for r in completions)
    assert completions[0]['command_off_receipt']==rows[-1]['command_off_receipt']


@pytest.mark.parametrize('field,value',[
    ('channel',True),('device_id','wrong'),('claimed_at','invalid'),
    ('command_duty_closed',1),('shutdown_verified',True),
    ('acceptance_mode','invalid'),('command_off_receipt',[]),
])
def test_command_completion_mutation_preserves_full_reducer(db,field,value):
    broken=command_completion('older');broken[field]=value
    add(db,[event('older'),broken,event('newest'),command_completion('newest')])
    assert run(db,True)[0]==run(db,False)[0]



@pytest.mark.parametrize('mutation',['digest','retained','attempt','unknown_receipt_key'])
def test_corrupt_full_off_receipt_cannot_be_hidden_by_compaction(db,mutation):
    from tests.test_rootline_ha_reported_confirmation import seal
    broken=command_completion('older');receipt=broken['command_off_receipt']
    if mutation=='digest': receipt['receipt_sha256']='0'*64
    elif mutation=='retained':
        receipt['reported_confirmation']['mqtt_retained']=True;seal(receipt)
    elif mutation=='attempt':
        receipt['reported_confirmation']['attempt_id']='other:OFF:1';seal(receipt)
    else: receipt['extra_field']='changes canonical hash'
    add(db,[event('older'),broken,event('newest'),command_completion('newest')])
    actual,_=run(db,True);expected,_=run(db,False)
    assert actual==expected and actual[1]['execution_id']=='older'


# Retained pre-repair SQL is an independent byte-for-byte result baseline.
_ORIGINAL_IDLE_SQL = """with ledger as materialized (
    select review_json->'rootline_execution' as body, created_at, review_event_id
    from public.sam_live_stock_conversation_review_events
    where event_source=%s
      and (jsonb_typeof(review_json->'rootline_execution') is distinct from 'object'
        or jsonb_typeof(review_json->'rootline_execution'->'action') is distinct from 'string'
        or review_json->'rootline_execution'->>'action'=any(%s))
), guarded as (
    select *, bool_and(jsonb_typeof(body) is not distinct from 'object'
        and jsonb_typeof(body->'action') is not distinct from 'string'
        and jsonb_typeof(body->'execution_id') is not distinct from 'string') over () as supported,
        bool_or(body->>'action' in ('record_borehole_aborted','record_execution_not_dispatched')
            or body->'terminal_contract' is not null and body->'terminal_contract'<>'null'::jsonb)
            over (partition by body->>'execution_id') as whole_group
    from ledger
)
select supported, case when supported is not true or whole_group is true then body
    else (select coalesce(jsonb_object_agg(key,value),'{}'::jsonb)
        from jsonb_each(body) where key=any(case when body->>'action'='record_borehole_completed'
            then array['action','execution_id','acceptance_mode','device_id','channel',
                'claimed_at','command_duty_closed','command_off_receipt','shutdown_verified','operational_proof',
                'canonical_completion_evidence','provider_final_off_evidence',
                'physical_completion_evidence','provider_start_evidence']
            else array['action','execution_id','state'] end)) end
from guarded order by created_at desc,review_event_id"""


@pytest.mark.parametrize("extra",[None,[],True,3,"raw",{"action":[]},event(None),event(3),event(""),
    event("special","record_borehole_aborted"),event("special","record_execution_not_dispatched"),
    event("special",terminal_contract="unknown"),event("special",terminal_contract=None),
    {**command_completion("cmd"),"command_off_receipt":[]},
    {**completion("legacy"),"provider_final_off_evidence":"malformed"}])
def test_idle_projection_before_sort_preserves_exact_original_sql_rows(db,extra):
    add(db,[event("legacy",details="x"*18000),completion("legacy"),
        event("cmd",acceptance_mode="command_accepted",details="x"*18000),command_completion("cmd"),
        event("special",details={"keep":"full"}),extra])
    with connection() as c:
        c.execute("set transaction isolation level repeatable read read only")
        params=(es.EVENT_SOURCE,sorted(es._BOREHOLE_STATE_ACTIONS))
        original=c.execute(db.query(_ORIGINAL_IDLE_SQL),params).fetchall()
        candidate=c.execute(db.query(es._BOREHOLE_IDLE_SQL),params).fetchall()
    assert original==candidate
    def result(rows):
        try:return ("value",es._active_borehole([row[1] for row in rows]))
        except Exception as exc:return ("error",type(exc).__name__)
    assert result(original)==result(candidate)


def test_idle_projection_reduces_materialization_without_dropping_proof(db):
    import hashlib
    ballast=''.join(hashlib.sha256(str(n).encode()).hexdigest() for n in range(300))
    rows=[]
    for n in range(600):
        identity='wide-idle-'+str(n)
        rows.extend([event(identity,acceptance_mode='command_accepted',details=ballast),
            {**command_completion(identity),'details':ballast}])
    add(db,rows)
    with connection() as c:
        c.execute("set transaction isolation level repeatable read read only")
        c.execute("set local work_mem='4MB'")
        params=(es.EVENT_SOURCE,sorted(es._BOREHOLE_STATE_ACTIONS))
        original=c.execute(db.query(_ORIGINAL_IDLE_SQL),params).fetchall()
        candidate=c.execute(db.query(es._BOREHOLE_IDLE_SQL),params).fetchall()
        old_plan=c.execute('explain (analyze true,buffers true,timing false,format json) '+
            db.query(_ORIGINAL_IDLE_SQL),params).fetchone()[0]
        new_plan=c.execute('explain (analyze true,buffers true,timing false,format json) '+
            db.query(es._BOREHOLE_IDLE_SQL),params).fetchone()[0]
    assert original==candidate and len(candidate)==1200
    assert es._active_borehole([r[1] for r in candidate]) is None
    assert old_plan[0]['Plan']['Temp Written Blocks']>0
    assert new_plan[0]['Plan']['Temp Written Blocks']==0
