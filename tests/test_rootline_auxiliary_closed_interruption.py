"""Closed uncertain injector duties release a hold, never a consumed pulse."""
from copy import deepcopy
from datetime import timedelta

import pytest

from modules.telemetry import rootline_command_acceptance as ca
from modules.telemetry import rootline_mixer_reservations as mixer
from modules.telemetry.rootline_owner_auxiliary_policy import owner_injection_policy
from tests.test_rootline_command_mode import receipt
from tests.test_rootline_mixer_reservations import NOW, event, rehash_unknown, unknown_chain


def injector_interruption(*, seconds=600, missing_on=False, attempts=2, at=None, identity='SYNTHETIC-UNKNOWN'):
    at=at or NOW-timedelta(seconds=900)
    policy=owner_injection_policy({'devices':{'injection':{'fields':{
        'pulse_minutes':seconds//60,'pulses_per_60_minutes':2,
        'inject_camp_a':True,'inject_camp_b':True,'inject_camp_c':True,'inject_camp_e':True}}}},now=at)
    old=unknown_chain(at=at,duration=seconds,attempts=attempts,earlier_outcomes=True,identity=identity)
    material={**mixer._body(old[0]),'auxiliary_device_id':'FERTILIZER-INJECTION-CH1',
        'device_type':'fertilizer_injection_valve','channel':1,'injection_policy':policy,
        'injector_timing_contract':ca.INJECTOR_TARGET_V2,'pulse_number':1,'phase_number':1,
        'job_id':'ROOTLINE-IRRIGATION-JOB-SYNTHETIC','job_sha256':'a'*64,
        'segment_identity':'ROOTLINE-JOB-SEGMENT-SYNTHETIC','zone_id':'C12345',
        'zone_execution_id':'ROOTLINE-EXECUTION-SYNTHETIC-PARENT'}
    claim=event('claim_auxiliary_before_on',material)
    rows=[claim,event('claim_auxiliary_dispatch',mixer._body(claim))]
    if not missing_on:
        rows.append(event('record_auxiliary_on_outcome',{
            **mixer._body(claim),'on_attempts':1,'on_outcome':deepcopy(old[2]['on_outcome'])}))
    for row in old[3:-1]:
        action=row['action'];body=mixer._body(row)
        if action=='contain_auxiliary_device':
            rows.append(event(action,{**claim,'state':'claimed_recovery_required',
                'reason':'off_command_failed_or_unknown','shutdown_verified':False,'command_duty_closed':False}))
        elif action=='record_auxiliary_off_outcome' and row['attempt']==attempts:
            off=receipt(claim,'OFF',at=at+timedelta(seconds=362),attempt=attempts)
            rows.append(event(action,{**body,'outcome':off}))
        else:
            rows.append(deepcopy(row))
    off=next(r['outcome'] for r in rows if r['action']=='record_auxiliary_off_outcome' and r['attempt']==attempts)
    terminal=ca.terminal(claim,off,now=at+timedelta(seconds=361),reason='interrupted_start_or_invalid_deadline')
    terminal.update(command_program_completed=False,control_completed=False,physical_outcome='Unknown',
        fertilizer_delivery_verified=False,accounted_mixing_seconds=0,command_accounted_mixing_seconds=0)
    rows.append(event('record_auxiliary_completed',terminal))
    return rows


@pytest.mark.parametrize('seconds',[120,300,600])
@pytest.mark.parametrize('missing_on',[False,True])
def test_closed_injector_recovery_preserves_policy_consumption_and_unknown_outcome(seconds,missing_on):
    rows=injector_interruption(seconds=seconds,missing_on=missing_on);before=deepcopy(rows)
    closed=mixer.closed_injector_interrupted_session(rows,now=NOW)
    assert closed is not None and ca.duty_closed(closed['terminal'])
    assert ca.terminal_matches_rows(closed['terminal'],rows)
    assert not ca.program_completed(closed['terminal']) and ca.command_seconds(closed['terminal'])==0
    assert closed['terminal']['maximum_duration_seconds']==seconds
    assert closed['terminal']['injection_policy']==rows[0]['injection_policy']
    assert closed['terminal']['consumption_key']==rows[0]['consumption_key']
    assert closed['terminal']['fertilizer_delivery_verified'] is False
    assert mixer.closed_unknown_interrupted_session(rows,now=NOW) is None
    assert mixer.closed_injector_interrupted_session(rows,now=NOW)==closed and rows==before


@pytest.mark.parametrize('defect',['dispatch_missing','claim_missing','final_off_missing','terminal_missing',
    'accepted_on','active','foreign_channel','foreign_device','foreign_parent','changed_policy',
    'changed_phase','changed_consumption','credit','numeric_duty_closed','wrong_reason','manual',
    'unconfirmed_off','foreign_off','duplicate_terminal','duplicate_on','future_off','missing_attempt'])
def test_closed_injector_never_releases_unclosed_malformed_or_unrelated_duty(defect):
    rows=injector_interruption();claim=rows[0];terminal=rows[-1]
    final=next(r for r in rows if r['action']=='record_auxiliary_off_outcome' and r['attempt']==2)
    if defect=='dispatch_missing':rows.pop(1)
    elif defect=='claim_missing':rows.pop(0)
    elif defect=='final_off_missing':rows.remove(final)
    elif defect=='terminal_missing':rows.remove(terminal)
    elif defect=='accepted_on':rows[2]['on_outcome']['accepted_unambiguous']=True
    elif defect=='active':rows.insert(3,event('mark_auxiliary_active',{**mixer._body(claim),'state':'Active'}))
    elif defect=='foreign_channel':claim['channel']=2
    elif defect=='foreign_device':claim['device_id']='OTHER'
    elif defect=='foreign_parent':terminal['zone_execution_id']='OTHER'
    elif defect=='changed_policy':terminal['injection_policy']=deepcopy(claim['injection_policy']);terminal['injection_policy']['pulse_seconds']=300
    elif defect=='changed_phase':terminal['phase_number']=2
    elif defect=='changed_consumption':terminal['consumption_key']='OTHER'
    elif defect=='credit':terminal['command_accounted_mixing_seconds']=1
    elif defect=='numeric_duty_closed':terminal['command_duty_closed']=1
    elif defect=='wrong_reason':terminal['reason']='primary_deadline_reached'
    elif defect=='manual':claim['manual_off_active']=True
    elif defect=='unconfirmed_off':final['outcome'].pop('controller_acceptance')
    elif defect=='foreign_off':final['outcome']['channel']=2
    elif defect=='duplicate_terminal':rows.append(deepcopy(terminal))
    elif defect=='duplicate_on':rows.insert(3,deepcopy(rows[2]))
    elif defect=='future_off':final['outcome']['accepted_at']=(NOW+timedelta(seconds=1)).isoformat()
    else:rows=[r for r in rows if not(r['action']=='claim_auxiliary_off_attempt' and r['attempt']==1)]
    rows=rehash_unknown(rows);before=deepcopy(rows)
    assert mixer.closed_injector_interrupted_session(rows,now=NOW) is None
    assert rows==before


def bound_interruption(parent, *, seconds=600, missing_on=False, at):
    rows=injector_interruption(seconds=seconds,missing_on=missing_on,at=at)
    for row in rows:
        if row.get('auxiliary_device_id'):
            row.update({key:parent[key] for key in ('job_id','job_sha256','segment_identity','zone_id')},
                zone_execution_id=parent['execution_id'])
    return rehash_unknown(rows)


def interrupted_context(parent,rows,transport,at):
    from modules.telemetry.rootline_water_energy_plan import _active_irrigation_context
    from modules.telemetry.rootline_owner_auxiliary_policy import injection_policy_context
    from tests.test_rootline_owner_injection_programme import controls
    context=_active_irrigation_context(parent,rows,True,'TEST-BATCH',now=at)
    context['fertilizer_history_complete_through']=at.isoformat()
    context['zone_output_evidence']=transport.read_output_state(device_id=parent['device_id'],channel=parent['channel'])
    return injection_policy_context(context,controls(pulse_minutes=5),now=at)


@pytest.mark.parametrize('old_seconds',[300,600])
@pytest.mark.parametrize('missing_on',[False,True])
def test_actual_parent_context_consumes_unknown_on_slot_without_completion_or_policy_resize(old_seconds,missing_on):
    from modules.telemetry.rootline_timed_control import timed_control_scope
    from modules.telemetry import rootline_auxiliary_management as am
    from tests.test_rootline_command_mode import ENV
    from tests.test_rootline_owner_injection_programme import admission
    with ca.scope(ENV),timed_control_scope(ENV):
        memory,transport,clock,*_=admission('C12345',minutes=5)
        rows=bound_interruption(memory.active,seconds=old_seconds,missing_on=missing_on,at=clock[0]);before=deepcopy(rows)
        clock[0]+=timedelta(seconds=1000)
        context=interrupted_context(memory.active,rows,transport,clock[0])
        assert context['completed_pulses']==0 and context['completed_pulse_numbers']==[]
        assert context['consumed_pulse_numbers']==[1] and context['prior_shutdown_unverified'] is False
        assert ca.prior_pulse_closed(context) and am._next_pulse_index(context,clock[0])==1
        assert context['injection_policy']['pulse_seconds']==300
        assert context['prior_pulse_shutdown_evidence']['command_execution']['maximum_duration_seconds']==old_seconds
        assert am._injection_gate(context,clock[0]) is None
        assert not ca.program_completed(rows[-1]) and ca.command_seconds(rows[-1])==0 and rows==before
        clock[0]-=timedelta(seconds=400)
        early=interrupted_context(memory.active,rows,transport,clock[0])
        assert am._injection_gate(early,clock[0])=='pulse_spacing_incomplete'
        clock[0]+=timedelta(seconds=2100)
        late=interrupted_context(memory.active,rows,transport,clock[0])
        assert am._injection_gate(late,clock[0])=='clean_water_flush_window_incomplete'


@pytest.mark.parametrize('damage',['missing_off','foreign_parent','changed_policy','duplicate_off','duplicate_terminal',
    'manual','bad_hash','future_off','missing_dispatch','later_hold'])
def test_unknown_on_slot_context_retains_unproven_or_conflicting_shutdown(damage):
    from modules.telemetry.rootline_timed_control import timed_control_scope
    from tests.test_rootline_command_mode import ENV
    from tests.test_rootline_owner_injection_programme import admission
    with ca.scope(ENV),timed_control_scope(ENV):
        memory,transport,clock,*_=admission('C12345',minutes=5)
        rows=bound_interruption(memory.active,at=clock[0]);terminal=rows[-1]
        final=next(r for r in rows if r['action']=='record_auxiliary_off_outcome' and r['attempt']==2)
        if damage=='missing_off':rows.remove(final)
        elif damage=='foreign_parent':terminal['zone_execution_id']='FOREIGN'
        elif damage=='changed_policy':terminal['injection_policy']=deepcopy(rows[0]['injection_policy']);terminal['injection_policy']['pulse_seconds']=300
        elif damage=='duplicate_off':rows.insert(-1,deepcopy(final))
        elif damage=='duplicate_terminal':rows.append(deepcopy(terminal))
        elif damage=='manual':rows[0]['manual_isolation_active']=True
        elif damage=='bad_hash':terminal['event_id']='FORGED'
        elif damage=='future_off':final['outcome']['accepted_at']=(clock[0]+timedelta(hours=1)).isoformat()
        elif damage=='missing_dispatch':rows.pop(1)
        else:rows.append(event('contain_auxiliary_device',{**mixer._body(rows[0]),'state':'Contained'}))
        if damage!='bad_hash':rows=rehash_unknown(rows)
        clock[0]+=timedelta(seconds=1000)
        context=interrupted_context(memory.active,rows,transport,clock[0])
        assert context['consumed_pulse_numbers']==[] and context['prior_shutdown_unverified'] is True
