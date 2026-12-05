"""Real PostgreSQL delivery history lookup, isolated schema and actual lifecycle."""
from contextlib import contextmanager
from datetime import timedelta
import json
import pytest
from psycopg.types.json import Jsonb
from modules.oom_sakkie import rootline_reassessment_store as store
from tests.test_rootline_camp_inventory_index import db, connection, NOW


@pytest.fixture
def ledger(db,monkeypatch):
    with connection() as c:
        c.execute(db.query('alter table public.sam_live_stock_conversation_review_events add column chatwoot_conversation_id text'))
        c.execute(db.query('create index idx_packet on public.sam_live_stock_conversation_review_events(chatwoot_conversation_id,created_at desc)'))
    queries=[]
    class Cursor:
        def __init__(self,c):self.c=c
        def __enter__(self):return self
        def __exit__(self,*args):self.c.close()
        def execute(self,q,p):queries.append((q,p));self.c.execute(db.query(q),p)
        def fetchall(self):return self.c.fetchall()
    class Conn:
        def __init__(self,c):self.c=c
        def cursor(self):return Cursor(self.c.cursor())
    @contextmanager
    def reader():
        with connection() as c:
            c.execute('set transaction read only')
            yield Conn(c)
    monkeypatch.setattr(store,'connect_bounded_read',reader)
    class Ledger:
        def add(self,key,body,seconds=0,conversation=None):
            identity=body.get('identity') if isinstance(body,dict) else None
            with connection() as c:
                c.execute(db.query('insert into public.sam_live_stock_conversation_review_events values(%s,%s,%s,%s,%s)'),
                    (key,store.EVENT_SOURCE,NOW+timedelta(seconds=seconds),Jsonb({'rootline_reassessment':body}),conversation if conversation is not None else identity))
        def load(self):return store._load('load_delivered','42|42')
    value=Ledger();value.queries=queries;return value


def packet(identity='PLAN',state='delivered',owner='42',**fields):
    return dict(identity=identity,owner_user_id=owner,chat_id=owner,delivery_state=state,**fields)


def test_observations_cannot_hide_delivery_and_pending_payload(ledger):
    ledger.add('pending',packet(state='pending',answer='complete plan',zones=[{'zone_id':'A12345'}]),0)
    ledger.add('delivered',packet(provider_message_id='m1'),1)
    for n in range(60):
        ledger.add('obs'+str(n),packet('OBS'+str(n),'observation_only'),n+2)
        ledger.add('other'+str(n),packet('OTHER'+str(n),owner='99',provider_message_id='other'),n+2)
    result=ledger.load()
    assert result['provider_message_id']=='m1' and result['answer']=='complete plan'
    assert result['zones']==[{'zone_id':'A12345'}] and result['delivery_state']=='delivered'
    assert len(ledger.queries)==2
    assert 'offset 0' in ledger.queries[0][0] and ledger.queries[1][1]==(store.EVENT_SOURCE,'PLAN','PLAN','42','42')


def test_latest_confirmed_remains_strongest_and_exact_owner_packet(ledger):
    ledger.add('pending',packet(state='pending',answer='right'),0)
    ledger.add('confirmed',packet(provider_message_id='confirmed'),1)
    ledger.add('later-ambiguous',packet(state='ambiguous',provider_message_id='bad'),2)
    ledger.add('collision',packet(owner='99',answer='wrong',zones=['wrong']),3)
    ledger.add('wrong-envelope',packet(state='pending',answer='wrong envelope'),4,conversation='OTHER')
    result=ledger.load()
    assert result['delivery_state']=='delivered'
    assert result['answer']=='right' and result['provider_message_id']=='confirmed'
    assert result.get('zones') is None


@pytest.mark.parametrize('identity',[None,'',7,False,[]])
def test_missing_or_malformed_latest_identity_does_not_select_older_success(ledger,identity):
    ledger.add('older',packet(provider_message_id='old'),0)
    ledger.add('latest',packet(identity,provider_message_id='latest'),1,conversation='unbound')
    result=ledger.load()
    assert result['identity']==identity and result['provider_message_id']=='latest'
    assert len(ledger.queries)==1


def test_ties_and_pending_ambiguous_newer_do_not_revoke_confirmation(ledger):
    ledger.add('a',packet('A',provider_message_id='a'),0)
    ledger.add('z',packet('Z',provider_message_id='z'),0)
    ledger.add('later',packet('Z','ambiguous',provider_message_id='uncertain'),1)
    assert ledger.load()['provider_message_id']=='z'


@pytest.mark.parametrize('malformed',[None,[],False,3,'bad',{'delivery_state':'delivered'}])
def test_unbound_malformed_rows_do_not_forge_delivery(ledger,malformed):
    ledger.add('valid',packet(provider_message_id='valid'),0)
    ledger.add('malformed',malformed,1)
    assert ledger.load()['provider_message_id']=='valid'


def test_actual_lifecycle_replay_unchanged_after_many_observations(ledger):
    from tests.test_oom_sakkie_rootline_reassessment_delivery import current
    from modules.oom_sakkie.rootline_material import rootline_material_digest
    from modules.oom_sakkie.rootline_reassessment_lifecycle import reassess_rootline
    value=current();material=rootline_material_digest(value)
    ledger.add('confirmed',packet(provider_message_id='confirmed',material_digest=material,
        operating_date=value.get('operating_date',''), owner_plan_reassessment={},
        answer=__import__('modules.oom_sakkie.rootline_daily_presentation', fromlist=['compose_daily_rootline_plan']).compose_daily_rootline_plan(value)),0)
    for n in range(40):ledger.add('obs'+str(n),packet('OBS'+str(n),'observation_only'),n+1)
    writes=[]
    def state(action,identity,body):
        if action.startswith('load_'):return store.rootline_reassessment_state_store(action,identity,body)
        writes.append(action);return {'success':True,'created':True}
    result=reassess_rootline(owner_user_id='42',chat_id='42',trigger='test',
        specialist_loader=lambda:value,state_store=state)
    assert result['status']=='rootline_reassessment_unchanged' and result['notify_owner'] is False
    assert writes==['record_observation']


@pytest.mark.parametrize('message',[None,'',False])
def test_latest_delivered_with_unknown_provider_proof_never_falls_back(ledger,message):
    ledger.add('older',packet('OLDER',provider_message_id='old-proof'),0)
    ledger.add('latest',packet('LATEST',provider_message_id=message),1)
    result=ledger.load()
    assert result['identity']=='LATEST' and result['provider_message_id']==message


def test_legacy_numeric_owner_fields_keep_sql_text_binding(ledger):
    ledger.add('pending',packet(owner=42,state='pending',answer='legacy numeric owner'),0)
    ledger.add('delivered',packet(owner=42,provider_message_id='legacy'),1)
    result=ledger.load()
    assert result['owner_user_id']==42 and result['answer']=='legacy numeric owner'


@pytest.mark.parametrize('state',['pending','ambiguous'])
@pytest.mark.parametrize('missing',['absent',None,''])
def test_same_packet_metadata_never_supplies_unknown_delivery_proof(ledger,state,missing):
    selected=packet('SAME')
    if missing!='absent':
        selected.update(provider_message_id=missing,provider_timestamp=missing)
    ledger.add('selected',selected,1)
    ledger.add('unconfirmed',packet('SAME',state,provider_message_id='unconfirmed-id',
        provider_timestamp='unconfirmed-time',answer='safe packet metadata'),2)
    result=ledger.load()
    assert result['delivery_state']=='delivered' and result['answer']=='safe packet metadata'
    for field in ('provider_message_id','provider_timestamp'):
        assert (field in result)==(field in selected)
        assert result.get(field)==selected.get(field)


def test_complete_unresolved_inventory_survives_later_success_and_observations(ledger):
    ledger.add('old-pending',packet('OLD','pending',operating_date='2026-12-05',answer='immutable'))
    ledger.add('old-ambiguous',packet('OLD','ambiguous',operating_date='2026-12-05'),1)
    ledger.add('new-success',packet('NEW',provider_message_id='new'),2)
    for n in range(160):
        ledger.add('observation'+str(n),packet('OBS'+str(n),'observation_only'),n+3)
    result=store._load('load_unresolved','42|42')
    assert result['complete'] is True
    assert len(result['packets'])==1
    old=result['packets'][0]
    assert old['identity']=='OLD' and old['delivery_state']=='ambiguous' and old['answer']=='immutable'


@pytest.mark.parametrize('proof',[None,'',False,7])
def test_invalid_provider_proof_never_clears_pending(ledger,proof):
    ledger.add('pending',packet('OLD','pending',operating_date='2026-12-05'))
    ledger.add('bad-proof',packet('OLD',provider_message_id=proof),1)
    assert store._load('load_unresolved','42|42')['packets'][0]['identity']=='OLD'


def test_exact_confirmed_receipt_clears_only_bound_packet(ledger):
    ledger.add('pending',packet('OLD','pending',operating_date='2026-12-05'))
    ledger.add('other-owner',packet('OLD',owner='99',provider_message_id='wrong'),1)
    ledger.add('other-date',packet('OLD',operating_date='2026-12-04',provider_message_id='wrong'),2)
    assert len(store._load('load_unresolved','42|42')['packets'])==1
    ledger.add('right',packet('OLD',operating_date='2026-12-05',provider_message_id='right'),3)
    assert store._load('load_unresolved','42|42')=={'complete':True,'packets':[]}


def test_unresolved_overflow_fails_closed(ledger):
    for n in range(101):ledger.add(str(n),packet(str(n),'pending'),n)
    with pytest.raises(RuntimeError,match='inventory_exceeded'):
        store._load('load_unresolved','42|42')


def test_unresolved_conflicting_dates_and_envelope_fail_closed(ledger):
    ledger.add('pending',packet('OLD','pending',operating_date='2026-12-05'))
    ledger.add('conflict',packet('OLD','ambiguous',operating_date='2026-12-04'),1)
    with pytest.raises(RuntimeError,match='date_conflict'):
        store._load('load_unresolved','42|42')
    ledger.add('bad-envelope',packet('BAD','pending'),2,conversation='OTHER')
    with pytest.raises(RuntimeError,match='inventory_unbound'):
        store._load('load_unresolved','42|42')


def test_unresolved_lookup_existing_indexes_and_three_second_bound(ledger,db):
    import time, os
    from pathlib import Path
    ledger.add('old',packet('OLD','ambiguous',answer='unchanged historical packet'))
    with connection() as c:
        for start in range(1,60001,10000):
            c.execute(db.query("""insert into public.sam_live_stock_conversation_review_events
                select 'noise-'||i,%s,%s::timestamptz+i*interval '1 second',
                jsonb_build_object('rootline_reassessment',jsonb_build_object('identity','OBS-'||i,
                    'owner_user_id','42','chat_id','42','delivery_state','observation_only',
                    'detail',repeat(md5(i::text),16))),'OBS-'||i
                from generate_series(%s::integer,%s::integer) i"""),
                (store.EVENT_SOURCE,NOW,start,start+9999))
        c.execute(db.query('analyze public.sam_live_stock_conversation_review_events'))
    params=(store.EVENT_SOURCE,'42','42',store.EVENT_SOURCE,'42','42',101)
    measurements=[]; plans={}
    for mode in ('force_custom_plan','force_generic_plan'):
        with connection() as c:
            c.execute('set transaction read only')
            c.execute('set plan_cache_mode='+mode)
            started=time.perf_counter()
            found=c.execute(db.query(store._UNRESOLVED_SQL),params,prepare=True).fetchall()
            measurements.append(time.perf_counter()-started)
            assert len(found)==1 and found[0][0]['identity']=='OLD'
            plan=c.execute('explain (analyze,buffers,format json) '+db.query(store._UNRESOLVED_SQL),params).fetchone()[0][0]
            plans[mode]=plan
            assert plan['Execution Time']<3000
    assert max(measurements)<3
    target=Path(os.environ['ROOTLINE_INDEX69_REPORT'])
    target.write_text(json.dumps({'rows':60001,'seconds':measurements,'plans':plans,
        'indexes':'existing source/time and conversation/time only','statement_timeout_ms':3000},indent=2),encoding='utf-8')
