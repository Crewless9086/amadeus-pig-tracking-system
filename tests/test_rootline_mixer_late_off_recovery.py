"""Canonical late-OFF recovery resolves history, never refunds mixer allowance."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import pytest
from modules.telemetry import rootline_mixer_reservations as mixer
from modules.telemetry import rootline_command_acceptance as ca
from tests.test_rootline_mixer_reservations import chain, event
from tests.test_rootline_ha_reported_confirmation import reported_receipt, seal

AT=datetime(2026,12,3,22,3,36,915410,tzinfo=timezone.utc)
NOW=AT+timedelta(hours=14)


def recovered(*, attempts=15, elapsed=4_556_006_592):
    base=chain(at=AT,session=mixer.initial_session(AT),identity='SYNTHETIC-LATE-MIXER')
    claim=base[0]
    on=reported_receipt(claim,'ON',at=AT+timedelta(seconds=24))
    off=reported_receipt(claim,'OFF',at=AT+timedelta(seconds=24,microseconds=elapsed))
    off['idempotency_key']=off['reported_confirmation']['attempt_id']=claim['execution_id']+':OFF:'+str(attempts)
    seal(off)
    active=event('mark_auxiliary_active',{**mixer._body(claim),'state':'Active','on_attempts':1,'command_on_receipt':on})
    rows=[event('record_auxiliary_eligibility',{'execution_id':claim['execution_id'],'auxiliary_device_id':mixer.DEVICE}),
        claim,base[1],event('record_auxiliary_on_outcome',{**mixer._body(claim),'on_attempts':1,'on_outcome':on}),active,
        event('record_notification_delivery',{'execution_id':claim['execution_id'],'notice':'Started'})]
    for attempt in range(1,attempts+1):
        rows.append(event('claim_auxiliary_off_attempt',{'execution_id':claim['execution_id'],'attempt':attempt}))
        outcome=off if attempt==attempts else {'accepted_unambiguous':False,'provider_command_attempted':False,'status':'home_assistant_command_not_sent'}
        rows.append(event('record_auxiliary_off_outcome',{'execution_id':claim['execution_id'],'attempt':attempt,'outcome':outcome}))
        if attempt==1:
            rows.append(event('contain_auxiliary_device',{**active,'reason':'off_command_failed_or_unknown','shutdown_verified':False,'command_duty_closed':False}))
    terminal=ca.terminal(active,off,now=ca.moment(off['accepted_at'])-timedelta(seconds=12),reason='primary_deadline_reached' if elapsed>=600_000_000 else 'energy_stop')
    terminal.update(command_program_completed=elapsed>=600_000_000,command_accounted_mixing_seconds=min(600,elapsed/1_000_000),accounted_mixing_seconds=0,control_completed=False)
    rows.extend([event('record_auxiliary_completed',terminal),event('record_notification_delivery',{'execution_id':claim['execution_id'],'notice':'Completed'})])
    return rows


@pytest.mark.parametrize('attempts',[2,3,4,15,30])
@pytest.mark.parametrize('elapsed',[98_377_119,4_556_006_592])
def test_complete_recovery_preserves_budget_and_next_day(attempts,elapsed):
    rows=recovered(attempts=attempts,elapsed=elapsed); original=deepcopy(rows)
    assert mixer.closed_command_session(rows,now=NOW) is None
    assert mixer.closed_recovered_command_session(rows,now=NOW) is not None
    result=mixer.project_mixer_sessions(rows,now=NOW)
    assert result['session_history_valid']
    assert result['session_reserved_microseconds']==max(600_000_000,elapsed)
    assert result['command_accounted_microseconds']==result['known_residual_microseconds']==0
    if elapsed>mixer.DAY_CAP:assert result['mixer_session'] is None
    else:assert result['mixer_session']['kind']=='reservation'
    tomorrow=mixer.project_mixer_sessions(rows,now=NOW+timedelta(days=1))
    assert tomorrow['session_history_valid'] and tomorrow['session_reserved_microseconds']==0
    assert tomorrow['mixer_session']['maximum_duration_seconds']==600
    assert rows==original
    if attempts==15:assert len(rows)==39


@pytest.mark.parametrize('defect',['gap','duplicate_barrier','duplicate_outcome','out_of_order','wrong_identity',
    'wrong_hold_hash','manual_reason','manual_flag','isolation_flag','wrong_hold_channel','wrong_hold_on',
    'false_closed_hold','hold_before_failure','hold_after_final','duplicate_hold','later_on','later_dispatch',
    'unknown_obligation','unaccepted_final','missing_typed_final','wrong_final_attempt'])
def test_recovery_never_releases_unproven_or_manual_duty(defect):
    rows=recovered(); active=next(r for r in rows if r['action']=='mark_auxiliary_active')
    hold=next(r for r in rows if r['action']=='contain_auxiliary_device');hi=rows.index(hold)
    final=next(r for r in rows if r['action']=='record_auxiliary_off_outcome' and r['attempt']==15)
    if defect=='gap':rows.pop(next(i for i,r in enumerate(rows) if r['action']=='claim_auxiliary_off_attempt' and r['attempt']==8))
    elif defect in {'duplicate_barrier','duplicate_outcome'}:
        action='claim_auxiliary_off_attempt' if defect=='duplicate_barrier' else 'record_auxiliary_off_outcome'
        i=next(i for i,r in enumerate(rows) if r['action']==action and r['attempt']==8);rows.insert(i,deepcopy(rows[i]))
    elif defect=='out_of_order':rows[6],rows[7]=rows[7],rows[6]
    elif defect=='wrong_identity':
        i=next(i for i,r in enumerate(rows) if r['action']=='record_auxiliary_off_outcome' and r['attempt']==8)
        rows[i]=event(rows[i]['action'],{**mixer._body(rows[i]),'execution_id':'OTHER'})
    elif defect=='wrong_hold_hash':hold['event_id']='invalid'
    elif defect in {'manual_reason','manual_flag','isolation_flag','wrong_hold_channel','wrong_hold_on','false_closed_hold'}:
        changes={'manual_reason':{'reason':'manual_off'},'manual_flag':{'manual_off_active':True},
            'isolation_flag':{'manual_isolation_active':True},'wrong_hold_channel':{'channel':1},
            'wrong_hold_on':{'command_on_receipt':None},'false_closed_hold':{'command_duty_closed':True}}[defect]
        rows[hi]=event('contain_auxiliary_device',{**mixer._body(hold),**changes,'action':active['action'],'event_id':active['event_id']})
    elif defect=='hold_before_failure':rows.insert(6,rows.pop(hi))
    elif defect=='hold_after_final':rows.append(rows.pop(hi))
    elif defect=='duplicate_hold':rows.insert(hi,deepcopy(hold))
    elif defect in {'later_on','later_dispatch'}:
        action='record_auxiliary_on_outcome' if defect=='later_on' else 'claim_auxiliary_dispatch'
        rows.append(deepcopy(next(r for r in rows if r['action']==action)))
    elif defect=='unknown_obligation':rows.append(event('unknown_new_duty',{'execution_id':active['execution_id']}))
    else:
        off=deepcopy(final['outcome'])
        if defect=='unaccepted_final':off['accepted_unambiguous']=False
        elif defect=='missing_typed_final':off.pop('reported_confirmation')
        elif defect=='wrong_final_attempt':off['idempotency_key']=off['reported_confirmation']['attempt_id']=active['execution_id']+':OFF:14'
        seal(off)
        rows[rows.index(final)]=event(final['action'],{**mixer._body(final),'outcome':off})
        t=next(r for r in rows if r['action']=='record_auxiliary_completed')
        rows[rows.index(t)]=event(t['action'],{**mixer._body(t),'command_off_receipt':off,'action':active['action'],'event_id':active['event_id']})
    assert mixer.closed_recovered_command_session(rows,now=NOW) is None
    assert mixer.project_mixer_sessions(rows,now=NOW)['mixer_session'] is None
