"""The owned switch controls AC backup, never the independent solar pump."""
from copy import deepcopy
from decimal import Decimal
from datetime import datetime, timedelta
import pytest
from tests.test_rootline_continuous_borehole import NOW, provider, eligibility, Transport
from tests.test_rootline_borehole_commissioning import BoreholeStore
from modules.telemetry.rootline_energy_policy import managed_energy_decision
from modules.telemetry.rootline_borehole_commissioning import build_borehole_runtime_eligibility, advance_borehole_execution
from modules.telemetry.rootline_managed_devices_runtime import run_rootline_managed_device_cycle
from modules.telemetry.rootline_water_energy_plan import build_water_energy_plan, _normalize_power
from modules.telemetry import rootline_energy_policy as energy_policy
from modules.oom_sakkie.rootline_transition_notifications import transition, compose_transition_notice
from modules.oom_sakkie.owner_response_composer import compose_rootline


def power(**changes):
    return {'observed_at': NOW.isoformat(), 'solar_power_w': 4800, 'battery_soc_pct': 73,
        'battery_power_w': -1800, 'battery_state': 'charging', 'grid_power_w': 0,
        'load_power_w': 1500, **changes}


class Store(BoreholeStore):
    def __init__(self):
        super().__init__(); self.edges = []
    def __call__(self, action, body):
        if action == 'load_active_auxiliaries': return []
        if action == 'adopt_borehole_observed_on':
            self.active = deepcopy(body); self.events.append((action, deepcopy(body)))
            return {'success': True, 'created': True, 'execution': self.active}
        if action in {'dispatch_borehole_on_edge', 'dispatch_borehole_off_edge'}:
            self.edges.append(action)
        return super().__call__(action, body)


def cycle(store, transport, packet, *, safe=True, conditions=None, **kwargs):
    return run_rootline_managed_device_cycle(evidence={}, transport=transport, store=store,
        environ={}, now=NOW, clock=lambda: NOW, allow_new_starts=False,
        energy_reader=lambda: managed_energy_decision(packet, now=NOW),
        borehole_safety_reader=lambda: safe,
        borehole_conditions_reader=lambda: {'success': True, 'stop_required': False,
            'reason': 'conditions_allow_start', 'event_id': 'ROOTLINE-EXEC-'+'9'*32,
            'assessed_at': NOW.isoformat(), **(conditions or {})}, **kwargs)


def active(store, transport, *, legacy=False):
    art = eligibility()
    if legacy:
        art.update(contract_version='rootline_borehole_runtime_eligibility.v2', stop_mode='timed',
            requested_seconds=3600, native_fail_stop_seconds=14400)
    store.active = {**art, 'state': 'Active', 'on_attempts': 1,
        'claimed_at': (NOW-timedelta(minutes=10)).isoformat(),
        'primary_stop_deadline': (NOW+timedelta(minutes=50)).isoformat() if legacy else None,
        'native_fail_stop_deadline': (NOW+timedelta(hours=3)).isoformat() if legacy else None,
        'provider_start_evidence': provider('ON', NOW-timedelta(minutes=10))}
    transport.state = 'ON'
    return deepcopy(store.active)


@pytest.mark.parametrize('legacy', [False, True])
@pytest.mark.parametrize('solar_only', [False, True])
def test_household_sunshine_preserves_owned_ac_and_never_repeats_on(legacy, solar_only):
    store=Store(); transport=Transport(); original=active(store, transport, legacy=legacy)
    packet={'observed_at': NOW.isoformat(), 'solar_power_w':4800} if solar_only else power()
    cycle(store, transport, packet);cycle(store, transport, packet)
    assert transport.commands==[] and store.edges==[]
    assert store.active['execution_id']==original['execution_id']
    assert store.active['primary_stop_deadline']==original['primary_stop_deadline']
    assert not any(action=='record_borehole_completed' for action,_ in store.events)


@pytest.mark.parametrize('solar', [1500,4800])
def test_household_solar_reference_allows_eligible_start_or_owned_on_adoption(solar):
    decision=managed_energy_decision(power(solar_power_w=solar),now=NOW)
    assert decision['continuous_borehole_eligible']
    for observed in ['OFF','ON']:
        art=build_borehole_runtime_eligibility(need={'eligible':True},baseline={
            'current':True,'stop_mode':'conditions','registry_generation':3,'baseline_sha256':'b'*64,
            'maximum_routine_runtime_seconds':0,'native_fail_stop_seconds':0},
            authority={'inside_standing_authority':True},provider=provider(observed),interlocks={},
            energy={**decision['borehole_energy_context'],'eligible':decision['continuous_borehole_eligible']},
            requested_seconds=None,now=NOW,conditions={'start_eligible':True,'stop_required':False,
                'event_id':'ROOTLINE-EXEC-'+'C'*32})
        store=Store();transport=Transport();transport.state=observed
        assert art['eligible']
        if observed=='ON':assert art['operation']=='adopt_observed_on'
        advance_borehole_execution(eligibility=art,store=store,transport=transport,now=NOW,clock=lambda:NOW)
        cycle(store,transport,power(solar_power_w=solar))
        assert [row['state'] for row in transport.commands]==(['ON'] if observed=='OFF' else [])
        assert store.active['execution_id']==art['execution_id']


@pytest.mark.parametrize('change',['solar_only','battery_floor'])
def test_post_callback_supervision_retains_fresh_battery_gate_without_pv_cycling(change):
    store=Store();transport=Transport();original=active(store,transport);packet=power(solar_power_w=1499)
    def after_safety(_):
        assert transport.commands==[]
        packet['solar_power_w']=4800
        if change=='battery_floor':packet.update(battery_soc_pct=30,grid_power_w=0)
    cycle(store,transport,packet,after_safety=after_safety)
    assert [row['state'] for row in transport.commands]==(['OFF'] if change=='battery_floor' else [])
    if change=='solar_only':assert store.active['execution_id']==original['execution_id']
    else:
        terminal=next(body for action,body in store.events if action=='record_borehole_completed')
        assert terminal['execution_id']==original['execution_id']
        assert terminal['stop_reason']=='battery_low_without_verified_grid_supply'


@pytest.mark.parametrize('changes', [{'observed_at':(NOW-timedelta(minutes=16)).isoformat()},
    {'conflicting':True}, {'observed_at':(NOW+timedelta(seconds=1)).isoformat()}])
def test_unproven_sunshine_neither_starts_nor_manufactures_owned_shutdown(changes):
    packet=power(**changes); decision=managed_energy_decision(packet,now=NOW)
    assert not decision['continuous_borehole_fresh'] and not decision['continuous_borehole_eligible']
    store=Store();transport=Transport();active(store,transport)
    cycle(store,transport,packet)
    assert transport.commands==[] and store.active is not None


@pytest.mark.parametrize('soc,grid,battery,eligible',[(30,0,-300,False),(30,20,300,True),
    (31,0,-300,True),(31,0,300,True),(29,0,300,False)])
def test_below_sunshine_threshold_retains_existing_backup_floor(soc,grid,battery,eligible):
    result=managed_energy_decision(power(solar_power_w=1499,battery_soc_pct=soc,
        grid_power_w=grid,battery_power_w=battery),now=NOW)
    assert result['continuous_borehole_eligible'] is eligible
    assert result['borehole_eligible'] is eligible
    assert not result['borehole_energy_context']['ac_backup_off_for_sunshine']


def test_sunshine_only_does_not_make_other_device_energy_evidence_fresh():
    result=managed_energy_decision({'observed_at':NOW.isoformat(),'solar_power_w':4800},now=NOW)
    assert not result['continuous_borehole_fresh'] and not result['borehole_fresh']
    assert not result['fresh'] and not result['mixing_eligible']
    assert result['eskom_requested_state']=='UNCHANGED'


@pytest.mark.parametrize('language,label', [('en','Borehole AC backup'),('af','Boorgat se AC-rugsteun')])
def test_visible_notice_and_plan_distinguish_ac_from_unknown_pumping(language,label):
    store=Store();transport=Transport();active(store,transport);cycle(store,transport,power(battery_soc_pct=30,grid_power_w=0))
    row=next(body for action,body in store.events if action=='record_borehole_completed')
    state,event=transition({**row,'event_id':'OFFLINE-AC-EDGE'})
    notice=compose_transition_notice(state,event,language=language)
    assert label in notice and ('OFF' if language=='en' else 'AF') in notice
    assert ('water delivered' if language=='en' else 'water gelewer') not in notice
    plan=build_water_energy_plan({'power':power()},NOW.date().isoformat(),now=NOW)
    task=next(x for x in plan['candidate_tasks'] if x['task_id']=='borehole')
    assert task['recommendation']=='Recommend' and 'selects solar or AC automatically' in task['reason'] and 'unverified' in task['reason']
    response=compose_rootline({'success':True,'recommendations':[task]},language=language)
    assert label in response


@pytest.mark.parametrize('urgent', [False,True])
@pytest.mark.parametrize('elapsed', [False,True])
def test_hybrid_solar_advisory_preserves_existing_bounded_forecast_and_water_priority(urgent,elapsed):
    from tests.test_rootline_specialist_result import evidence,NOW as report_now
    from modules.telemetry.rootline_specialist_result import build_rootline_specialist_result
    facts=evidence();facts['power'].update(solar_power_w=4800,observed_at=report_now.isoformat())
    facts['forecast'].update(observed_at=(report_now-timedelta(hours=2 if elapsed else 0)).isoformat(),days=[{'rain_sum_mm':20,'rain_probability_max_pct':100}])
    facts['water_demand']['status']='urgent' if urgent else 'needed'
    result=build_rootline_specialist_result(facts,report_now.date().isoformat(),now=report_now)
    borehole=next(row for row in result['recommendations'] if row['subject']=='borehole')
    assert borehole['status']==('Hold' if not urgent and not elapsed else 'Recommend')
    assert 'AC backup OFF' not in borehole['reason'] and borehole['command_authority'] is False
    if not urgent and not elapsed:assert result['next_reassessment']['trigger']=='bounded_forecast_rain_check'
    assert result['outcome_separation']['water_flow']=='Unavailable'


@pytest.mark.parametrize('urgent', [False, True])
def test_expired_forecast_hold_followup_does_not_restore_household_pv_veto(urgent):
    from tests.test_rootline_specialist_result import evidence, NOW as report_now
    from modules.telemetry.rootline_specialist_result import build_rootline_specialist_result, reconsider_rootline_forecast_hold
    facts=evidence()
    facts['power']['solar_power_w']=1499
    facts['forecast'].update(observed_at=report_now.isoformat(),
        days=[{'rain_sum_mm':20,'rain_probability_max_pct':100}])
    previous=build_rootline_specialist_result(facts,report_now.date().isoformat(),now=report_now)
    assert next(row for row in previous['recommendations'] if row['subject']=='borehole')['status']=='Hold'
    deadline=previous['next_reassessment']['at']
    later=datetime.fromisoformat(deadline)+timedelta(minutes=5)
    facts['power'].update(solar_power_w=4800,observed_at=later.isoformat())
    facts['weather'].update(observed_at=later.isoformat(),rain_rate_mm_h=0)
    facts['forecast']['observed_at']=later.isoformat()
    facts['water_demand']['status']='urgent' if urgent else 'needed'
    result=reconsider_rootline_forecast_hold(previous,facts,now=later)
    borehole=next(row for row in result['recommendations'] if row['subject']=='borehole')
    assert borehole['status']=='Recommend' and 'AC backup OFF' not in borehole['reason'] and borehole['command_authority'] is False
    assert result['follow_up']['prior_forecast_hold']
    assert result['follow_up']['forecast_hold_deadline']==deadline
    assert result['follow_up']['outcome']=='released_no_observed_rain'


# Approved hybrid source selection: raw sensor values must not become bool0/1 authority.
def raw(**changes):
    return {'success':True,'source':{'last_reading_at':NOW.isoformat(),'stale_after_minutes':15},'current':{'solar_power_w':6000,'battery_soc_pct':80,'grid_power_w':10,'load_power_w':1500,'battery_power_w':-100,'battery_state':'charging',**changes}}

def artifact(packet,*,state='OFF'):
    normalized=_normalize_power(packet);decision=managed_energy_decision(normalized,now=NOW)
    art=build_borehole_runtime_eligibility(need={'eligible':True},baseline={'current':True,'stop_mode':'conditions','registry_generation':3,'baseline_sha256':'b'*64,'maximum_routine_runtime_seconds':0,'native_fail_stop_seconds':0},authority={'inside_standing_authority':True},provider=provider(state),interlocks={},energy={**decision['borehole_energy_context'],'fresh':decision['continuous_borehole_fresh'],'eligible':decision['continuous_borehole_eligible']},requested_seconds=None,now=NOW,conditions={'start_eligible':True,'stop_required':False,'event_id':'ROOTLINE-EXEC-'+'C'*32})
    return normalized,decision,art

INVALID=[True,False,None,float('nan'),float('inf'),float('-inf'),'31',[],{}]


@pytest.mark.parametrize('field',['battery_soc_pct','grid_power_w','solar_power_w'])
@pytest.mark.parametrize('value',INVALID,ids=['true','false','missing','nan','positive_inf','negative_inf','numeric_string','array','object'])
def test_raw_bad_measurement_rejected_through_actual_normalizer_builder_and_execution(field,value):
 packet=raw(**{field:value});normalized,decision,art=artifact(packet)
 if type(value) is bool:assert type(normalized[field]) is bool # exercise, don't sanitize away the attack in the test
 assert decision['continuous_borehole_fresh'] is False and decision['borehole_fresh'] is False
 assert decision['continuous_borehole_eligible'] is False and decision['borehole_eligible'] is False
 assert decision['continuous_borehole_reason']=='fresh_power_evidence_required' and decision['borehole_reason']=='fresh_power_evidence_required'
 assert decision['borehole_energy_context'][field] is None
 assert art['eligible'] is False and art['gates']['energy'] is False
 store=Store();transport=Transport()
 advance_borehole_execution(eligibility=art,store=store,transport=transport,now=NOW,clock=lambda:NOW)
 assert transport.commands==[] and not store.edges



@pytest.mark.parametrize('changes',[{'battery_soc_pct':-1},{'battery_soc_pct':101},{'solar_power_w':-0.01}])
def test_out_of_range_raw_measurements_cannot_become_borehole_authority(changes):
 _,decision,art=artifact(raw(**changes));assert decision['continuous_borehole_fresh'] is False and art['eligible'] is False
 for key in changes:assert decision['borehole_energy_context'][key] is None



@pytest.mark.parametrize('soc,grid,eligible',[(Decimal('31'),Decimal('-100'),True),(Decimal('30'),Decimal('0'),False),(Decimal('30'),Decimal('1'),True),(31.5,-100.0,True),(30,-0.0,False)])
def test_finite_decimal_and_signed_grid_evidence_keep_existing_floor_semantics(soc,grid,eligible):
 _,decision,art=artifact(raw(battery_soc_pct=soc,grid_power_w=grid,solar_power_w=Decimal('6000')))
 assert decision['continuous_borehole_fresh'] is True
 assert decision['continuous_borehole_eligible'] is eligible and art['eligible'] is eligible



def test_valid_raw_front_door_can_start_once_and_never_replays_on():
 _,decision,art=artifact(raw());assert decision['continuous_borehole_eligible'] and art['eligible']
 store=Store();transport=Transport()
 advance_borehole_execution(eligibility=art,store=store,transport=transport,now=NOW,clock=lambda:NOW)
 advance_borehole_execution(eligibility=art,store=store,transport=transport,now=NOW,clock=lambda:NOW)
 assert [c['state'] for c in transport.commands]==['ON']



@pytest.mark.parametrize('field',['battery_soc_pct','grid_power_w','solar_power_w'])
@pytest.mark.parametrize('value',[True,float('nan'),None])
def test_invalid_raw_evidence_retains_the_existing_owned_duty_without_new_on_or_solar_off(field,value):
 store=Store();transport=Transport();original=active(store,transport)
 normalized=_normalize_power(raw(**{field:value}));cycle(store,transport,normalized)
 assert transport.commands==[] and store.active['execution_id']==original['execution_id']
 assert store.active['primary_stop_deadline']==original['primary_stop_deadline']



@pytest.mark.parametrize('cause',['rain','isolation'])
def test_unknown_power_never_suppresses_still_required_safety_off(cause):
 store=Store();transport=Transport();original=active(store,transport)
 packet=_normalize_power(raw(battery_soc_pct=False,grid_power_w=True))
 cycle(store,transport,packet,safe=cause!='isolation',conditions={'stop_required':True,'reason':'observed_rain'} if cause=='rain' else None)
 assert [c['state'] for c in transport.commands]==['OFF']
 terminal=next(b for action,b in store.events if action=='record_borehole_completed');assert terminal['execution_id']==original['execution_id']



def test_bad_power_may_adopt_observed_on_only_for_ownership_without_sending_on():
 normalized,decision,art=artifact(raw(battery_soc_pct=False,grid_power_w=True),state='ON')
 assert not decision['continuous_borehole_fresh'] and not decision['continuous_borehole_eligible']
 assert art['operation']=='adopt_observed_on' and art['start_gates']['energy'] is False
 store=Store();transport=Transport();transport.state='ON'
 advance_borehole_execution(eligibility=art,store=store,transport=transport,now=NOW,clock=lambda:NOW)
 assert transport.commands==[] and store.active['execution_id']==art['execution_id']
 cycle(store,transport,normalized);assert transport.commands==[] and store.active['execution_id']==art['execution_id']



def test_bad_power_does_not_reset_or_abandon_legacy_timed_off_deadline():
 from modules.telemetry.rootline_managed_devices_runtime import run_rootline_managed_device_cycle
 store=Store();transport=Transport();original=active(store,transport,legacy=True)
 packet=_normalize_power(raw(battery_soc_pct=False,grid_power_w=True))
 cycle(store,transport,packet);assert transport.commands==[] and store.active['primary_stop_deadline']==original['primary_stop_deadline']
 later=NOW+timedelta(minutes=51);transport.now=later
 run_rootline_managed_device_cycle(evidence={},transport=transport,store=store,environ={},now=later,clock=lambda:later,allow_new_starts=False,energy_reader=lambda:managed_energy_decision(packet,now=later),borehole_safety_reader=lambda:True)
 assert [c['state'] for c in transport.commands]==['OFF']
 terminal=next(body for action,body in store.events if action=='record_borehole_completed');assert terminal['execution_id']==original['execution_id'] and terminal['primary_stop_deadline']==original['primary_stop_deadline']



def test_saved1500_field_and_other_values_remain_but_solar_reference_is_advisory():
 assert energy_policy.ENERGY_CONTROL_FIELDS['borehole']['solar_proxy_w']['default']==1500
 assert 'advisory' in energy_policy.ENERGY_CONTROL_FIELDS['borehole']['solar_proxy_w']['label']
 for saved in (500,1500,5000):
  controls={'devices':{'borehole':{'fields':{'solar_proxy_w':saved,'battery_floor_pct':30}}}}
  before=deepcopy(controls);result=energy_policy.managed_energy_decision(power(solar_power_w=2000),now=NOW,owner_controls=controls)
  assert controls==before and result['borehole_solar_proxy_w']==saved and result['continuous_borehole_eligible'] is True
  assert result['borehole_solar_reference_role']=='advisory_only_hybrid_source_selection'
  assert result['borehole_energy_context']['household_solar_reference_role']=='advisory_only_hybrid_source_selection'



@pytest.mark.parametrize('cause',['battery_floor','local_rain','isolation','manual_stop'])
def test_existing_stop_priorities_close_same_owned_duty_and_never_on(cause):
 store=Store();transport=Transport();original=active(store,transport);packet=power(solar_power_w=6000)
 safe=True;conditions=None
 if cause=='battery_floor':packet.update(battery_soc_pct=30,grid_power_w=0)
 elif cause=='local_rain':conditions={'stop_required':True,'reason':'observed_rain'}
 elif cause=='isolation':safe=False
 else:
  old_call=store.__class__.__call__
  class OwnerStopStore(Store):
   def __call__(self,action,body):
    if action=='load_owner_control_stop':return {'request_id':'SYNTHETIC-OWNER-STOP','change':{'kind':'stop','changes':{'execution_id':original['execution_id']}}}
    return old_call(self,action,body)
  store.__class__=OwnerStopStore
 cycle(store,transport,packet,safe=safe,conditions=conditions)
 terminal=next(body for action,body in store.events if action=='record_borehole_completed')
 assert terminal['execution_id']==original['execution_id'] and [x['state'] for x in transport.commands]==['OFF']
 cycle(store,transport,packet,safe=safe,conditions=conditions);assert [x['state'] for x in transport.commands]==['OFF']
 assert terminal.get('water_delivery')!='Measured' and terminal.get('physical_flow_verified') is not True



def test_real_eligibility_authority_weather_and_unknown_on_protections_remain():
 result=energy_policy.managed_energy_decision(power(solar_power_w=6000),now=NOW)
 kwargs={'need':{'eligible':True},'baseline':{'current':True,'stop_mode':'conditions','registry_generation':3,'baseline_sha256':'b'*64,'maximum_routine_runtime_seconds':0,'native_fail_stop_seconds':0},'authority':{'inside_standing_authority':False},'provider':provider('OFF'),'interlocks':{},'energy':{**result['borehole_energy_context'],'eligible':result['continuous_borehole_eligible']},'requested_seconds':None,'now':NOW,'conditions':{'start_eligible':True,'stop_required':False,'event_id':'ROOTLINE-EXEC-'+'C'*32}}
 assert not build_borehole_runtime_eligibility(**kwargs)['eligible']
 kwargs['authority']={'inside_standing_authority':True};kwargs['conditions']['start_eligible']=False;assert not build_borehole_runtime_eligibility(**kwargs)['eligible']
 # Existing unknown-ON path is reused, not retried just because solar rose.
 from tests.test_rootline_borehole_commissioning import BoreholeStore
 store=BoreholeStore();transport=Transport(on_readback='Unknown');art=eligibility()
 first=advance_borehole_execution(eligibility=art,store=store,transport=transport,now=NOW,clock=lambda:NOW)
 assert first['status']=='borehole_start_observation_pending'
 again=advance_borehole_execution(eligibility={},store=store,transport=transport,now=NOW+timedelta(hours=11),clock=lambda:NOW+timedelta(hours=11))
 assert again['status']=='borehole_start_observation_pending' and [x['state'] for x in transport.commands]==['ON']
