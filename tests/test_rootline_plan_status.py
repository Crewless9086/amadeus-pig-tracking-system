"""Offline read-only due presentation across shared owner surfaces."""
from copy import deepcopy
from datetime import datetime, timedelta
import pytest
from modules.telemetry.rootline_irrigation_lifecycle import project_zone_plan_status, zone_plan_status_text
from modules.telemetry.rootline_specialist_result import project_water_energy_plan
from modules.oom_sakkie.rootline_daily_presentation import compose_daily_rootline_plan
NOW = datetime.fromisoformat("2026-12-05T09:00:00+02:00")

def task(debt=1, remaining=1, **changes):
    value = {"task_id":"irrigation_B12345", "zone_decision":"Run now", "recommendation":"Recommend",
        "planned_start_at":"2026-12-05T12:00:00+02:00", "planned_end_at":"2026-12-05T13:00:00+02:00",
        "planned_duration_minutes":60, "reason":"current_water_need",
        "weekly_obligation":{"status":"available", "ledger_complete_through":NOW.isoformat(),
            "delivery_debt_days":debt, "remaining_weekly_obligation_days":remaining,
            "completed_days":3, "expected_days_by_now":3+debt, "week_start":"2026-11-30"}}
    value.update(changes)
    return value

def result(row):
    return project_water_energy_plan({"success":True,"operating_date":"2026-12-05",
        "candidate_tasks":[row], "daily_program":{"base_tasks":[deepcopy(row)]},
        "recent_irrigation_history":{"snapshot_cutoff":NOW.isoformat(),"zones":{}}},now=NOW)

@pytest.mark.parametrize("debt,remaining,state",[(0,1,"not_due_today"),(1,1,"due_now_pending_final_checks"),(0,0,"target_met")])
def test_weekly_due_state(debt,remaining,state):
    row=task(debt,remaining);original=deepcopy(row)
    status=project_zone_plan_status(row,now=NOW)
    assert status["state"]==state and status["execution_authority"] is False
    assert row==original

@pytest.mark.parametrize("damage",["missing","stale","future","conflicting","nan","inconsistent"])
def test_unknown_ledger_never_means_target_met(damage):
    row=task(0,0);ledger=row['weekly_obligation']
    if damage=='missing':row.pop('weekly_obligation')
    if damage=='stale':ledger['ledger_complete_through']=(NOW-timedelta(minutes=16)).isoformat()
    if damage=='future':ledger['ledger_complete_through']=(NOW+timedelta(seconds=1)).isoformat()
    if damage=='conflicting':ledger['status']='conflicting'
    if damage=='nan':ledger['delivery_debt_days']=float('nan')
    if damage=='inconsistent':ledger['expected_days_by_now']=5
    assert project_zone_plan_status(row,now=NOW)['state']=='unknown'


def test_saved_execution_obligation_is_not_replaced_with_fresh_due_promise():
    row=task(0,1);row['current_weekly_obligation']=deepcopy(task(1,1)['weekly_obligation'])
    original=deepcopy(row)
    status=project_zone_plan_status(row,now=NOW)
    assert status['state']=='unknown' and status['reason']=='execution_obligation_differs_from_current_evidence'
    assert row==original


def test_partial_parent_and_unresolved_shutdown_override_whole_day_zero():
    row=task(0,0,incomplete_parent_job={'job_id':'remaining'})
    assert project_zone_plan_status(row,now=NOW)['state']=='due_blocked'
    status=project_zone_plan_status(task(0,0),now=NOW,lifecycle={'state':'Failed'})
    assert status['reason']=='unresolved_parent_or_execution'

@pytest.mark.parametrize('status',['running','completed','stopped','unknown','unavailable'])
def test_bound_run_projection_precedes_weekly_need(status):
    outcome=project_zone_plan_status(task(0,0),now=NOW,activity={'run_status':status,'run_status_label':'Stop pending'})
    assert outcome['state']==(status if status in {'running','completed','stopped'} else 'unknown')


def test_future_slot_is_scheduled_only_with_current_supported_reason():
    row=task(zone_decision='Run later',recommendation='Hold',live_adjustment_reason='saved_serial_slot_not_yet_due')
    assert project_zone_plan_status(row,now=NOW)['state']=='scheduled_later'
    row['live_adjustment_reason']='current_local_weather_release_unproven'
    assert project_zone_plan_status(row,now=NOW)['state']=='due_blocked'
    row['live_adjustment_reason']='saved_serial_slot_not_yet_due'
    row['eligibility_blocker']='controller_unavailable'
    assert project_zone_plan_status(row,now=NOW)['state']=='due_blocked'

@pytest.mark.parametrize('language',['en','af'])
def test_specialist_and_daily_share_due_state_and_omit_non_due_clock(language):
    value=result(task(0,1));status=value['irrigation_lifecycle']['B12345']['plan_status']
    assert status['state']=='not_due_today'
    text=compose_daily_rootline_plan(value,language=language)
    assert zone_plan_status_text(status,language=language) in text
    assert '12h00' not in text and '60 min' not in text
    value=result(task(zone_decision='Run later',recommendation='Hold',live_adjustment_reason='saved_serial_slot_not_yet_due'))
    text=compose_daily_rootline_plan(value,language=language)
    assert '12h00' in text and '13h00' in text
    assert 'Plan on hold' not in text and 'Plan wag' not in text


def test_next_action_uses_current_need_not_saved_clock():
    from modules.telemetry.rootline_owner_control_projection import project_next_action
    text=project_next_action('camp_b','B12345',{}, {'candidate_tasks':[task(0,1)]},NOW)
    assert 'Not due today' in text and '12:00' not in text


def test_configured_injector_programme_does_not_mutate_execution_defaults():
    from modules.telemetry.rootline_auxiliary_management import build_auxiliary_tasks
    controls={'devices':{'injection':{'fields':{'pulse_minutes':10,'pulses_per_60_minutes':2,
        **{'inject_camp_'+camp:True for camp in 'abce'}}}}}
    output=build_auxiliary_tasks(batch={},now=NOW,owner_controls=controls)
    injection=next(t for t in output['irrigation_auxiliary_tasks'] if t['device_type']=='fertilizer_injection_valve')
    assert injection['configured_program']['pulse_seconds']==600
    assert injection['configured_program']['pulses_per_60_minutes']==2
    assert injection['configured_program']['zone_ids']==['A12345','B12345','C12345','E12345']
    assert injection['pulse_seconds']==120 and injection['active_program'] is None
    value=result(task(0,1));value['irrigation_auxiliary_tasks']=output['irrigation_auxiliary_tasks']
    text=compose_daily_rootline_plan(value)
    assert 'Configured injection: 10 min, 2 per hour, camps A/B/C/E' in text
    assert value['irrigation_lifecycle']['B12345']['plan_status']['state']=='not_due_today'


def test_live_projection_preserves_saved_base_and_exposes_fresh_ledger():
    from modules.telemetry.rootline_water_energy_plan import build_daily_program,project_saved_program_for_execution
    from tests.test_rootline_water_energy_plan import daily_program_facts
    facts=daily_program_facts(NOW)
    saved=build_daily_program(facts,NOW.date().isoformat(),now=NOW)
    original=deepcopy(saved)
    live=project_saved_program_for_execution(saved,facts,now=NOW)
    assert saved==original and live['daily_program']['base_tasks']==saved['daily_program']['base_tasks']
    irrigation=[r for r in live['candidate_tasks'] if r['task_id'].startswith('irrigation_')]
    assert irrigation and all('current_weekly_obligation' in r for r in irrigation)
    for row in irrigation:
        old=next(t for t in saved['daily_program']['base_tasks'] if t['task_id']==row['task_id'])
        assert {k:v for k,v in row['weekly_obligation'].items() if k!='ledger_complete_through'}=={k:v for k,v in old['weekly_obligation'].items() if k!='ledger_complete_through'}


def test_presentation_fields_leave_exact_execution_eligibility_unchanged():
    from tests.test_rootline_execution_authority import inputs,NOW as execution_now
    from modules.telemetry.rootline_execution_authority import build_execution_eligibility
    plan,evidence,controller=inputs()
    before=build_execution_eligibility(plan=plan,evidence=evidence,controller=controller,now=execution_now)
    plan['candidate_tasks'][0]['current_weekly_obligation']={'status':'conflicting'}
    after=build_execution_eligibility(plan=plan,evidence=evidence,controller=controller,now=execution_now)
    assert before==after and before['eligible'] is True


def test_owner_api_retains_editable_intent_while_showing_not_due(monkeypatch):
    from modules.telemetry import rootline_water_energy_plan as planner,rootline_owner_controls as controls
    from modules.telemetry import rootline_owner_control_projection as projection
    row=task(0,1);saved={'operating_date':NOW.date().isoformat(),'candidate_tasks':[row],
        'daily_program':{'base_tasks':[deepcopy(row)]},'generation':1,'evidence_sha256':'saved'}
    original=deepcopy(saved)
    monkeypatch.setattr(planner,'get_current_water_energy_plan',lambda *a,**k:(saved,200))
    monkeypatch.setattr(controls,'_started_tasks',lambda *a,**k:set())
    monkeypatch.setattr(projection,'read_plan_run_projection',lambda *a,**k:{row['task_id']:{'run_status':'pending','run_status_label':'Not started'}})
    value=controls.get_owner_plan(None,NOW,include_activity=True)
    display=value['rows'][0]
    assert display['plan_status']['state']=='not_due_today' and display['editable'] is True
    assert display['start_at']==row['planned_start_at'] and display['duration_minutes']==60
    assert saved==original


def test_wrong_week_and_unbound_running_label_do_not_become_current_evidence():
    row=task();row['weekly_obligation']['week_start']='2026-11-23'
    assert project_zone_plan_status(row,now=NOW)['state']=='unknown'
    assert project_zone_plan_status({},now=NOW,lifecycle={'state':'Started'})['state']=='unknown'


def need_based_task(need="needed", zone="A12345", **changes):
    from modules.telemetry.rootline_adaptive_irrigation import _need_based_obligation
    row=task(task_id="irrigation_"+zone)
    row['weekly_obligation']=_need_based_obligation({'completion_ledger_complete_through':NOW.isoformat()},'need_based',need,NOW)
    row.update(changes)
    return row

@pytest.mark.parametrize('zone',['A12345','E12345'])
def test_real_need_based_contract_is_due_without_inventing_weekly_target(zone):
    row=need_based_task(zone=zone)
    assert 'week_start' not in row['weekly_obligation'] and 'completed_days' not in row['weekly_obligation']
    status=project_zone_plan_status(row,now=NOW)
    assert status['state']=='due_now_pending_final_checks' and status['obligation_mode']=='need_based'
    assert 'remaining_weekly_days' not in status
    projected=result(row)
    assert projected['irrigation_lifecycle'][zone]['plan_status']==status
    text=compose_daily_rootline_plan(projected)
    assert f'<b>{zone[0]} Camp:</b> Due; awaiting final checks' in text
    assert 'Weekly target met' not in text

@pytest.mark.parametrize('damage',['stale','future','unavailable','conflicting','mode','scope','target','debt','remaining','zone'])
def test_need_based_bad_or_unknown_evidence_never_promises_start(damage):
    row=need_based_task();ledger=row['weekly_obligation']
    if damage=='stale':ledger['ledger_complete_through']=(NOW-timedelta(minutes=16)).isoformat()
    if damage=='future':ledger['ledger_complete_through']=(NOW+timedelta(seconds=1)).isoformat()
    if damage in {'unavailable','conflicting'}:ledger['status']=damage
    if damage=='mode':ledger['mode']='Unknown'
    if damage=='scope':ledger['coverage_scope']='invented_week'
    if damage=='target':ledger['target_days_per_week']=4
    if damage=='debt':ledger['delivery_debt_days']=True
    if damage=='remaining':ledger['remaining_weekly_obligation_days']=1
    if damage=='zone':row['task_id']='irrigation_B12345'
    assert project_zone_plan_status(row,now=NOW)['state']=='unknown'


def test_need_based_future_blocked_and_partial_states_keep_their_current_gates():
    row=need_based_task(zone_decision='Run later',recommendation='Hold',live_adjustment_reason='saved_serial_slot_not_yet_due')
    assert project_zone_plan_status(row,now=NOW)['state']=='scheduled_later'
    row['live_adjustment_reason']='current_local_weather_release_unproven'
    assert project_zone_plan_status(row,now=NOW)['state']=='due_blocked'
    row['owner_skip']=True
    assert project_zone_plan_status(row,now=NOW)['reason']=='owner_skipped_today'
    partial=need_based_task('none',zone_decision='Hold',incomplete_parent_job={'job_id':'remaining'})
    assert project_zone_plan_status(partial,now=NOW)['reason']=='remaining_parent_requires_fresh_checks'

@pytest.mark.parametrize('decision,expected',[('Hold','due_blocked'),('Needs Data','unknown'),('Run now','unknown'),('Run later','unknown')])
def test_zero_need_based_debt_is_never_weekly_target_or_no_need_proof(decision,expected):
    row=need_based_task('Unknown',zone_decision=decision)
    status=project_zone_plan_status(row,now=NOW)
    assert status['state']==expected and 'remaining_weekly_days' not in status
    assert 'target met' not in zone_plan_status_text(status).lower()


def test_frozen_and_current_need_based_obligations_cannot_disagree_silently():
    row=need_based_task();row['current_weekly_obligation']=deepcopy(need_based_task('none')['weekly_obligation'])
    assert project_zone_plan_status(row,now=NOW)['reason']=='execution_obligation_differs_from_current_evidence'


def test_real_bound_stop_pending_survives_plan_status_and_owner_api(monkeypatch):
    from tests.test_rootline_owner_control_projection import _command_plan_fixture,NOW as at
    from modules.telemetry import rootline_owner_control_projection as projection,rootline_owner_controls as controls
    from modules.telemetry import rootline_water_energy_plan as planner
    row,active,completed=_command_plan_fixture()
    stop={**active,'action':'record_ambiguous_shutdown'}
    activity=projection.project_plan_run(row,active['operating_date'],[('stop',at,stop),('active',at,active)])
    assert activity['run_status']=='unknown' and activity['run_status_kind']=='stop_pending'
    status=project_zone_plan_status(row,now=at,activity=activity)
    assert status['state']=='stop_pending'
    assert zone_plan_status_text(status)=='Stop pending; shutdown unconfirmed'
    assert zone_plan_status_text(status,language='af')=='Stop hangende; afskakeling onbevestig'
    saved={'operating_date':active['operating_date'],'candidate_tasks':[row],
        'daily_program':{'base_tasks':[deepcopy(row)]},'generation':1,'evidence_sha256':'saved'}
    monkeypatch.setattr(planner,'get_current_water_energy_plan',lambda *a,**k:(saved,200))
    monkeypatch.setattr(controls,'_started_tasks',lambda *a,**k:{row['task_id']})
    monkeypatch.setattr(projection,'read_plan_run_projection',lambda *a,**k:{row['task_id']:activity})
    display=controls.get_owner_plan(None,at,include_activity=True)['rows'][0]
    assert display['plan_status']['state']=='stop_pending'
    assert display['plan_status_label']=='Stop pending; shutdown unconfirmed'
    assert display['editable'] is False


def test_arbitrary_stop_label_cannot_manufacture_typed_stop_duty():
    status=project_zone_plan_status({},now=NOW,activity={'run_status':'unknown','run_status_label':'Stop pending'})
    assert status['state']=='unknown'
