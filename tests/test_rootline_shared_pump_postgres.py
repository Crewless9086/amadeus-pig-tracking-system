from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import pytest
from tests.test_rootline_mixer_reservations_postgres import db, schema, connect, URL, seed, proposed, store
from tests.test_rootline_mixer_reservations import chain, event
from tests.test_rootline_command_mode import start
pytestmark=pytest.mark.skipif(not URL,reason='explicit disposable PostgreSQL required')


def injector():
    now=datetime.now(timezone.utc)
    _,_,memory,_,_=start(at=now-timedelta(seconds=600))
    parent=memory.active
    seed([event(row['action'],{k:v for k,v in row.items() if k not in {'action','event_id'}}) for row in memory.rows])
    return {'execution_id':'INJECTION-SHARED-PUMP','auxiliary_device_id':'FERTILIZER-INJECTION-CH1',
        'device_type':'fertilizer_injection_valve','device_id':'100204d497','channel':1,
        'acceptance_mode':'command_accepted','state':'claimed','on_attempts':0,'off_attempts':0,
        'maximum_duration_seconds':120,'consumption_key':'INJECTION-SHARED-CONSUME','pulse_number':1,
        'claimed_at':now.isoformat(),'primary_stop_deadline':(now+timedelta(seconds=120)).isoformat(),
        'zone_execution_id':parent['execution_id'],
        **{key:parent[key] for key in ('zone_id','job_id','job_sha256','segment_identity')}}


def test_concurrent_mixer_injector_claims_share_one_atomic_slot(db):
    _,_,mixer=proposed([])
    injection=injector()
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(store._claim_single_auxiliary,(mixer,injection)))
    assert sum(result.get('created') is True for result in results)==1,results
    assert any(result.get('status')=='shared_fertilizer_pump_busy' for result in results),results


@pytest.mark.parametrize('injected_between',[False,True])
def test_locked_dispatch_rechecks_counterpart_before_provider_send(db,monkeypatch,injected_between):
    _,_,body=proposed([])
    assert store._claim_single_auxiliary(body)['created']
    other=injector()
    row=event('claim_auxiliary_before_on',other)
    calls=[]
    if not injected_between: seed([row])
    else:
        original=store._insert_managed_event
        def insert(cursor,action,value):
            result=original(cursor,action,value)
            if action=='claim_auxiliary_dispatch':
                original(cursor,'claim_auxiliary_before_on',other)
            return result
        monkeypatch.setattr(store,'_insert_managed_event',insert)
    result=store._dispatch_auxiliary_on_edge({**body,'dispatch':lambda:calls.append('ON') or {}})
    assert result['status']=='shared_fertilizer_pump_busy'
    assert result.get('provider_command_attempted') is False and not calls


def test_real_counterpart_completed_receipt_releases_shared_slot(db):
    seed(chain(at=datetime.now(timezone.utc)-timedelta(minutes=15)))
    body=injector()
    result=store._claim_single_auxiliary(body)
    assert result['created'],result


def test_real_shutdown_snapshot_includes_pending_claim(db):
    seed([event('claim_borehole_off_attempt',{'execution_id':'BORE','attempt':21})])
    rows=db('load_borehole_shutdown_history','BORE')
    assert len(rows)==1 and rows[0]['attempt']==21
