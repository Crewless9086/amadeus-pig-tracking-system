"""Canonical local no-dispatch retirement; synthetic wire, real PostgreSQL."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import pytest
from tests.test_rootline_mixer_reservations_postgres import db, schema, URL, connect, seed, history, proposed, store, mixer, Wire, advance_auxiliary_execution
from tests.test_rootline_mixer_reservations import chain, event
from modules.telemetry import rootline_command_acceptance as ca
pytestmark=pytest.mark.skipif(not URL,reason='explicit assigned disposable database required')


def failed_history():
    at=datetime.now(timezone.utc)-timedelta(minutes=30)
    prior=chain(at=at,elapsed_us=598751475,identity='SYNTHETIC-PRIOR')
    projection=mixer.project_mixer_sessions(prior,now=at+timedelta(seconds=700))
    # Reconstruct the former one-second proposal, keeping the exact predecessor.
    session=deepcopy(projection['mixer_session'])
    claim0=prior[0]; terminal=prior[-1]
    session.update(kind='continuation',root_execution_id=claim0['execution_id'],
        root_claim_sha256=ca.digest(claim0),remaining_microseconds=1248525,maximum_duration_seconds=1)
    # Legacy roots use the existing deterministic reservation identity.
    session['reservation_id']=claim0['event_id']
    claimed=at+timedelta(seconds=900)
    claim={**{k:v for k,v in claim0.items() if k not in ('action','event_id')},
        'execution_id':'SYNTHETIC-LOCAL-NOSEND','eligibility_id':'SYNTHETIC-LOCAL-ELIGIBILITY',
        'consumption_key':mixer.session_key(session),'mixer_session':session,
        'provider_capacity_permit':{'synthetic':True},'claimed_at':claimed.isoformat(),
        'primary_stop_deadline':(claimed+timedelta(seconds=1)).isoformat(),'maximum_duration_seconds':1}
    rows=[event('claim_auxiliary_before_on',claim),event('record_auxiliary_on_outcome',{
        **claim,'on_outcome':{'status':'managed_start_ownership_retired','accepted_unambiguous':False}})]
    for attempt in range(1,39):
        rows.append(event('claim_auxiliary_off_attempt',{'execution_id':claim['execution_id'],'attempt':attempt}))
        if attempt<38:
            rows.append(event('record_auxiliary_off_outcome',{'execution_id':claim['execution_id'],'attempt':attempt,
                'outcome':{'status':'provider_outcome_ambiguous','accepted_unambiguous':False,'provider_command_attempted':True}}))
    rows.append(event('contain_auxiliary_device',{**claim,'state':'Contained','containment_reason':'off_command_failed_or_unknown'}))
    return prior,rows


def test_local_no_dispatch_retires_without_provider_then_new_budgeted_session(db,monkeypatch):
    prior,rows=failed_history();original=deepcopy(prior+rows);seed(original)
    wire=Wire(monkeypatch,reported=True)
    result=advance_auxiliary_execution(eligibility=None,store=db,transport=wire.transport,auxiliary_device_id=mixer.DEVICE)
    assert result['status']=='execution_not_dispatched',result
    assert wire.services==[]
    terminal=result['execution']
    assert terminal['not_dispatched_verified'] is True
    assert terminal['shutdown_verified'] is False
    assert terminal['accounted_mixing_seconds']==0
    assert store._verified_not_dispatched(terminal,rows+[terminal])
    assert not store._retire_controller_not_sent(rows[0])['created']
    with connect() as c,c.cursor() as cur:
        assert not store._auxiliary_containment_state(cur,mixer.DEVICE)['contained']
        assert not store._shared_fertilizer_pump_busy(cur,{'auxiliary_device_id':mixer.DEVICE,'execution_id':'NEW'})
    projection=mixer.project_mixer_sessions(history(),now=datetime.now(timezone.utc))
    assert projection['session_history_valid'],projection
    assert projection['command_accounted_microseconds']==598751475
    assert projection['known_residual_microseconds']==1248525
    assert projection['session_count']==1
    assert projection['mixer_session']['kind']=='reservation'
    assert projection['mixer_session']['maximum_duration_seconds']==600
    artifact,ctx,body=proposed(history())
    result=advance_auxiliary_execution(eligibility=artifact,store=db,transport=wire.transport,revalidate=lambda _:ctx)
    assert result['status']=='auxiliary_on_command_accepted',result
    assert result['execution']['execution_id']!=rows[0]['execution_id']
    stopped=advance_auxiliary_execution(eligibility=None,store=db,transport=wire.transport,auxiliary_device_id=mixer.DEVICE,stop_for_energy=True)
    assert stopped['status']=='auxiliary_off_command_accepted',stopped
    assert [s['service'] for s in wire.services]==['turn_on','turn_off']
    after=mixer.project_mixer_sessions(history(),now=datetime.now(timezone.utc))
    assert after['session_history_valid'],after
    assert after['command_accounted_microseconds']>=598751475
    assert after['session_reserved_microseconds']==1200000000
    # Original immutable history remains; no old ON is replayed by retirement.
    with connect() as c,c.cursor() as cur:
        loaded=store._managed_edge_rows(cur,rows[0]['execution_id'])
    assert all(row in loaded for row in rows)
    assert not any(row['action']=='claim_auxiliary_dispatch' for row in loaded)


@pytest.mark.parametrize('defect',['dispatch','active','wrong_channel','sent','zero_flag','manual_hold','unknown_action','bad_outcome'])
def test_uncertain_or_conflicting_local_history_cannot_retire(db,defect):
    prior,rows=failed_history();claim=rows[0]
    if defect=='dispatch':rows.append(event('claim_auxiliary_dispatch',claim))
    elif defect=='active':rows.append(event('mark_auxiliary_active',{**claim,'state':'Active'}))
    elif defect=='wrong_channel':rows[-1]=event('contain_auxiliary_device',{**rows[-1],'channel':1})
    elif defect in ('sent','zero_flag'):
        rows[1]=event('record_auxiliary_on_outcome',{**rows[1],'on_outcome':{**rows[1]['on_outcome'],'provider_command_attempted':True if defect=='sent' else 0}})
    elif defect=='manual_hold':rows[-1]=event('contain_auxiliary_device',{**rows[-1],'manual_off_active':True})
    elif defect=='unknown_action':rows.append(event('unknown_ownership_action',claim))
    else:rows[1]=event('record_auxiliary_on_outcome',{**rows[1],'on_outcome':[]})
    seed(prior+rows)
    result=store._retire_controller_not_sent(claim)
    assert result.get('success') is not True,result
    with connect() as c,c.cursor() as cur:
        assert not any(r['action']=='record_execution_not_dispatched' for r in store._managed_edge_rows(cur,claim['execution_id']))


def test_later_obligation_invalidates_local_retirement(db):
    prior,rows=failed_history();seed(prior+rows)
    terminal=store._retire_controller_not_sent(rows[0])['execution']
    later=event('claim_auxiliary_off_attempt',{'execution_id':rows[0]['execution_id'],'attempt':39})
    assert not store._verified_not_dispatched(terminal,rows+[terminal,later])
    seed([later])
    with connect() as c,c.cursor() as cur:
        assert store._auxiliary_containment_state(cur,mixer.DEVICE)['contained']


def test_late_existing_off_result_does_not_reopen_proven_no_on(db):
    prior,rows=failed_history();seed(prior+rows)
    terminal=store._retire_controller_not_sent(rows[0])['execution']
    late=event('record_auxiliary_off_outcome',{'execution_id':rows[0]['execution_id'],'attempt':38,
        'outcome':{'status':'provider_outcome_ambiguous','accepted_unambiguous':False}})
    assert store._verified_not_dispatched(terminal,rows+[terminal,late])
    seed([late])
    with connect() as c,c.cursor() as cur:
        assert not store._auxiliary_containment_state(cur,mixer.DEVICE)['contained']
    unclaimed=event('record_auxiliary_off_outcome',{**late,'attempt':39})
    assert not store._verified_not_dispatched(terminal,rows+[terminal,unclaimed])


def test_old_off_claim_cannot_dispatch_after_local_retirement(db,monkeypatch):
    prior,rows=failed_history()
    rows=[r for r in rows if r['action'] not in ('claim_auxiliary_off_attempt','record_auxiliary_off_outcome')]
    seed(prior+rows)
    original=store._guarded_managed_transition
    def retire_between_claim_and_sender(action,body):
        result=original(action,body)
        assert result['created']
        assert store._retire_controller_not_sent(rows[0])['success']
        return result
    monkeypatch.setattr(store,'_guarded_managed_transition',retire_between_claim_and_sender)
    sent=[]
    result=store._dispatch_auxiliary_off_edge({'execution_id':rows[0]['execution_id'],'attempt':1,
        'dispatch':lambda:sent.append('OFF')})
    assert result['provider_command_attempted'] is False
    assert sent==[]
    monkeypatch.setattr(store,'_guarded_managed_transition',original)
    stale=store._guarded_managed_transition('contain_auxiliary_device',{**rows[0],'state':'Contained','containment_reason':'off_command_failed_or_unknown'})
    assert not stale['created']
    with connect() as c,c.cursor() as cur:
        assert not store._auxiliary_containment_state(cur,mixer.DEVICE)['contained']


def test_local_rejection_closed_by_real_off_terminal_preserves_remaining_mixing(db):
    from tests.test_rootline_command_mode import receipt
    prior,rows=failed_history();claim=rows[0];now=datetime.now(timezone.utc)
    barrier=event("claim_auxiliary_off_attempt",{"execution_id":claim["execution_id"],"attempt":39})
    off=receipt(claim,"OFF",at=now,attempt=39)
    terminal=ca.terminal(claim,off,now=now,reason="interrupted_start_or_invalid_deadline")
    terminal.update(command_program_completed=False,control_completed=False,accounted_mixing_seconds=0,command_accounted_mixing_seconds=0)
    rows += [barrier,event("record_auxiliary_off_outcome",{"execution_id":claim["execution_id"],"attempt":39,"outcome":off}),event("record_auxiliary_completed",terminal)]
    assert mixer.closed_no_send_command_session(rows,now=now)
    seed(prior+rows)
    projection=mixer.project_mixer_sessions(history(),now=now)
    assert projection["session_history_valid"],projection
    assert projection["command_accounted_microseconds"]==598751475
    assert projection["known_residual_microseconds"]==1248525
    assert projection["mixer_session"]["maximum_duration_seconds"]==600
    assert not any(r.get("action")=="record_execution_not_dispatched" for r in history())
    rows.append(event("contain_auxiliary_device",{**claim,"manual_isolation_active":True}))
    assert mixer.closed_no_send_command_session(rows,now=now) is None
