"""Existing gateway regression for input-header flaps and finite grid diagnostics."""
from copy import deepcopy
from datetime import datetime, timezone

import pytest

from modules.oom_sakkie.rootline_reassessment_lifecycle import _owner_plan_fingerprint
from modules.oom_sakkie.automatic_reassessment_scheduler import _managed_outcomes
from modules.telemetry.power_service import _build_power_alert_candidates
from modules.telemetry.rootline_owner_auxiliary_policy import owner_injection_policy
from tests.test_rootline_notice105 import value, gateway, proof, NOW
from tests.test_oom_sakkie_rootline_reassessment_delivery import memory_store


def five_minute_plan():
    result = value()
    programme = owner_injection_policy({"devices": {"injection": {"fields": {
        "pulse_minutes": 5, "pulses_per_60_minutes": 2,
        "inject_camp_a": True, "inject_camp_b": True,
        "inject_camp_c": True, "inject_camp_e": True}}}}, now=NOW)
    result["irrigation_auxiliary_tasks"] = [{"device_type": "fertilizer_injection_valve",
        "configured_program": programme}]
    result["control_check"] = proof(result)
    return result


@pytest.mark.parametrize("language", ["en", "af"])
def test_header_input_flaps_keep_one_full_plan_and_current_injection_settings(language):
    rows, store = memory_store(); sent = []; base = five_minute_plan()
    from modules.telemetry.rootline_input_health import CONTRACT
    first, code = gateway(store, sent, base, language)
    assert code == 200 and first["notification_kind"] == "plan"
    original = deepcopy(rows[first["notification_identity"]])
    for index, (weather, power, forecast) in enumerate([
            ("unavailable", "unavailable", "available_fallback"),
            ("available", "available", "available_fallback"),
            ("available", "available", "acquisition_unconfirmed"),
            ("unavailable", "available", "failed"),
            ("available", "available", "pending"),
            ("available", "available", "available_fallback")]):
        current = deepcopy(base)
        current.update(result_id="R" + str(index), generation="G" + str(index))
        current["control_check"] = proof(current)
        current["forecast"] = {"source": {"provider": "weatherapi"}}
        current["input_health"] = {"contract": CONTRACT, "status": "partial", "inputs": {
            "weather": {"state": weather}, "power": {"state": power},
            "forecast": {"state": forecast, "operating_date": "2026-12-06"}}}
        outcome, code = gateway(store, sent, current, language)
        assert code == 200 and outcome["telegram_sends"] == 0
    assert len(sent) == 1 and rows[first["notification_identity"]] == original
    assert "5 min" in original["answer"]


@pytest.mark.parametrize("language", ["en", "af"])
def test_health_flaps_do_not_hide_new_plan_or_control_incident(language):
    rows, store = memory_store(); sent = []; base = five_minute_plan()
    first, _ = gateway(store, sent, base, language)
    changed = deepcopy(base)
    changed["irrigation_auxiliary_tasks"][0]["configured_program"] = owner_injection_policy(
        {"devices": {"injection": {"fields": {"pulse_minutes": 4}}}}, now=NOW)
    full, code = gateway(store, sent, changed, language)
    assert code == 200 and full["notification_kind"] == "plan" and len(sent) == 2
    incident, code = gateway(store, sent, {**changed, "control_observation": "unverified"}, language)
    assert code == 200 and incident["notification_kind"] == "control_incident" and len(sent) == 3
    recovery, code = gateway(store, sent, changed, language)
    assert code == 200 and recovery["notification_kind"] == "control_recovery" and len(sent) == 4


def historical_answer(header="", zone="Not due today; 2 days remaining this week"):
    # Rendered shape captured on9Dec; no owner identity or provider receipt copied.
    return ("<b>🌿 ROOTLINE · Today's plan</b>\nWed 9ᵗʰ, Dec 2026\n\n" +
        (header + "\n\n" if header else "") +
        "\n".join(f"• <b>{camp} Camp:</b> {zone}" for camp in "ABCE") +
        "\nConfigured injection: 5 min, 2 per hour, camps A/B/C/E; subject to eligible irrigation.")


@pytest.mark.parametrize("header", [
    "Current local weather readings are unavailable. Current battery, solar and grid conditions are unavailable.",
    'The forecast for 09 Dec is available from <a href="https://www.weatherapi.com/">WeatherAPI.com</a> (backup).',
    'The nightly forecast for 10 Dec is unconfirmed. Forecast by <a href="https://www.weatherapi.com/">WeatherAPI.com</a>.',
])
def test_historical_packet_headers_compare_as_same_watering_schedule(header):
    assert _owner_plan_fingerprint(historical_answer(header)) == _owner_plan_fingerprint(historical_answer())


def test_unknown_header_and_real_zone_safety_text_stay_material():
    baseline = _owner_plan_fingerprint(historical_answer())
    assert _owner_plan_fingerprint(historical_answer("Unexpected shutdown outcome: isolate the pump.")) != baseline
    assert _owner_plan_fingerprint(historical_answer(zone="Current local weather readings are unavailable.")) != baseline
    assert _owner_plan_fingerprint(historical_answer(zone="Programme running — ON accepted")) != baseline


def test_old_ambiguous_health_header_is_not_bypassed_by_neutral_schedule():
    rows, store = memory_store(); sent = []; base = five_minute_plan()
    first, _ = gateway(store, sent, base)
    old = deepcopy(rows[first["notification_identity"]])
    old.update(identity="OLD-AMBIGUOUS", delivery_state="ambiguous")
    old["owner_schedule_answer"] = old["owner_schedule_answer"].replace(
        "\n\n", "\n\nCurrent local weather readings are unavailable.\n\n", 1)
    rows[old["identity"]] = old
    out, code = gateway(store, sent, base)
    assert code == 202 and out["status"] == "rootline_reassessment_delivery_ambiguous"
    assert len(sent) == 1 and rows[old["identity"]] == old


@pytest.mark.parametrize("watts,active,import_expected", [
    (-176, True, False), (-500, False, False), (0, True, False),
    (100, True, False), (101, False, True), (1500, True, True),
])
def test_measured_export_is_never_grid_consumption(watts, active, import_expected):
    now = datetime(2026, 12, 10, 8, tzinfo=timezone.utc)
    row = ("sunsynk-main-inverter", "Inverter", 15, now, 80, watts, 0, active, False)
    alerts = _build_power_alert_candidates(row, now)
    grid = [alert for alert in alerts if alert["alert_type"] == "POWER_GRID_ACTIVE"]
    assert bool(grid) is import_expected
    if grid:
        assert "being used" in grid[0]["message"] and grid[0]["details"]["grid_power_w"] == watts


def test_active_grid_without_measurement_does_not_claim_consumption():
    now = datetime(2026, 12, 10, 8, tzinfo=timezone.utc)
    row = ("sunsynk-main-inverter", "Inverter", 15, now, 30, None, 1000, True, True)
    alerts = _build_power_alert_candidates(row, now)
    grid = next(alert for alert in alerts if alert["alert_type"] == "POWER_GRID_ACTIVE")
    assert "unconfirmed" in grid["message"] and "being used" not in grid["message"]
    assert {alert["alert_type"] for alert in alerts} >= {"POWER_BATTERY_LOW", "POWER_GENERATOR_ACTIVE"}


def test_eskom_failure_diagnostics_survive_scheduler_without_provider_payloads():
    value = {"managed_device": "rootline", "status": "managed_devices_advanced", "eskom": {
        "status": "eskom_evidence_or_persistence_unavailable", "failure_stage": "history_load",
        "readback_status": "eskom_tuya_access_refused",
        "current_failure": {"cause_type": "QueryCanceled", "sqlstate": "57014",
            "store_action": "load_eskom_events", "message": "SECRET provider text"},
        "decision": {"eskom_requested_state": "OFF", "eskom_fresh": True,
            "eskom_on_soc_pct": 30, "eskom_off_soc_pct": 35, "secret": "SECRET"}}}
    eskom = next(row for row in _managed_outcomes(value) if row["managed_device"] == "eskom")
    assert eskom["failure_stage"] == "history_load"
    assert eskom["readback_status"] == "eskom_tuya_access_refused"
    assert eskom["current_failure"] == {"cause_type": "QueryCanceled", "sqlstate": "57014", "store_action": "load_eskom_events"}
    assert eskom["decision"] == {"eskom_requested_state": "OFF", "eskom_fresh": True,
        "eskom_on_soc_pct": 30, "eskom_off_soc_pct": 35}
    assert "SECRET" not in str(eskom)


def test_eskom_malformed_diagnostic_values_are_not_promoted():
    eskom = _managed_outcomes({"managed_device": "eskom", "status": "held", "failure_stage": {},
        "readback_status": "PRIVATE provider response", "decision": {"eskom_requested_state": {},
            "eskom_fresh": 1, "eskom_on_soc_pct": True, "eskom_off_soc_pct": float("nan")}})[0]
    assert set(eskom) == {"managed_device", "status", "error_type"}


@pytest.mark.parametrize("status", ["eskom_switch_readback_unproven", "eskom_switch_readback_verified",
    "eskom_readback_in_progress", "eskom_tuya_plan_renewal_required", "eskom_tuya_access_refused",
    "eskom_readback_configuration_required", "eskom_readback_unavailable"])
def test_existing_eskom_adapter_and_cache_statuses_survive_closed_projection(status):
    result = _managed_outcomes({"managed_device": "rootline", "eskom": {
        "status": "eskom_readback_poll_deferred", "readback_status": status}})
    assert next(row for row in result if row["managed_device"] == "eskom")["readback_status"] == status


# This is an observation-only duplicate-plan case, not pending-send recovery.
def _confirmed_pending_duplicate116():
    import hashlib
    rows, store = memory_store(); sent = []; current = five_minute_plan()
    first, http = gateway(store, sent, current)
    assert http == 200 and first["notification_kind"] == "plan"
    confirmed = rows[first["notification_identity"]]
    pending = deepcopy(confirmed)
    pending.update(delivery_state="pending", confirmed_predecessor_identity=confirmed["identity"],
        owner_plan_fingerprint_version="rootline_owner_plan_semantics.v4")
    pending.pop("provider_message_id", None)
    binding = "|".join(("notice105", pending["owner_user_id"], pending["chat_id"],
        pending["operating_date"], pending["language"], "plan", pending["owner_schedule_fingerprint"],
        "confirmed", confirmed["identity"]))
    pending["identity"] = "OOM-ROOTLINE-REASSESS-" + hashlib.sha256(binding.encode()).hexdigest()[:24].upper()
    rows[pending["identity"]] = pending
    return rows, store, sent, current, confirmed, pending


def test116_confirmed_equivalent_pending_is_zero_send_without_history_reconciliation():
    rows, store, sent, current, confirmed, pending = _confirmed_pending_duplicate116()
    before = deepcopy(rows)
    for _ in range(2):
        out, http = gateway(store, sent, current)
        assert http == 200 and out["status"] == "rootline_reassessment_unchanged"
        assert out["telegram_sends"] == out["hardware_commands"] == 0
        assert out["notify_owner"] is False
        assert pending["identity"] in out["unresolved_delivery_identities"]
        assert len(sent) == 1
        assert all(rows[key] == row for key, row in before.items())


@pytest.mark.parametrize("fault", ["missing_check", "stale_check", "future_check", "wrong_result_check",
    "unconfirmed_check", "pending_check", "pending_language", "pending_material", "pending_day",
    "pending_predecessor", "pending_kind", "pending_version", "pending_schedule_version",
    "delivered_material", "delivered_language", "delivered_kind", "delivered_version",
    "provider_missing", "provider_boolean", "provider_whitespace", "ambiguous", "multiple",
    "distinct_ambiguous", "distinct_incident", "delivered_day", "delivered_owner", "delivered_chat",
    "pending_version_list", "pending_version_dict", "delivered_version_list", "delivered_version_dict",
    "pending_check_list", "pending_check_dict"])
def test116_zero_send_equivalence_does_not_override_unproven_or_changed_binding(fault):
    from datetime import timedelta
    rows, store, sent, current, confirmed, pending = _confirmed_pending_duplicate116()
    if fault == "missing_check": current.pop("control_check")
    elif fault == "stale_check": current["control_check"]["observed_at"] = (NOW-timedelta(seconds=301)).isoformat()
    elif fault == "future_check": current["control_check"]["observed_at"] = (NOW+timedelta(seconds=1)).isoformat()
    elif fault == "wrong_result_check": current["control_check"]["result_id"] = "ANOTHER"
    elif fault == "unconfirmed_check": current["control_observation"] = "unverified"
    elif fault == "pending_check": pending["control_check_state"] = "unknown"
    elif fault == "pending_language": pending["language"] = "af"
    elif fault == "pending_material": pending["material_digest"] = "0"*64
    elif fault == "pending_day": pending["operating_date"] = ""
    elif fault == "pending_predecessor": pending["confirmed_predecessor_identity"] = "UNPROVEN"
    elif fault == "pending_kind": pending["notification_kind"] = "control_incident"
    elif fault == "pending_version": pending["owner_plan_fingerprint_version"] = "unknown"
    elif fault == "pending_schedule_version": pending["owner_schedule_version"] = "unknown"
    elif fault == "pending_version_list": pending["owner_plan_fingerprint_version"] = []
    elif fault == "pending_version_dict": pending["owner_plan_fingerprint_version"] = {}
    elif fault == "delivered_version_list": confirmed["owner_plan_fingerprint_version"] = []
    elif fault == "delivered_version_dict": confirmed["owner_plan_fingerprint_version"] = {}
    elif fault == "pending_check_list": pending["control_check_state"] = []
    elif fault == "pending_check_dict": pending["control_check_state"] = {}
    elif fault == "delivered_day": confirmed["operating_date"] = "2026-12-04"
    elif fault == "delivered_owner": confirmed["owner_user_id"] = "FOREIGN"
    elif fault == "delivered_chat": confirmed["chat_id"] = "FOREIGN"
    elif fault == "delivered_material": confirmed["material_digest"] = "0"*64
    elif fault == "delivered_language": confirmed["language"] = "af"
    elif fault == "delivered_kind": confirmed["notification_kind"] = "control_recovery"
    elif fault == "delivered_version": confirmed["owner_plan_fingerprint_version"] = "unknown"
    elif fault == "provider_missing": confirmed.pop("provider_message_id")
    elif fault == "provider_boolean": confirmed["provider_message_id"] = True
    elif fault == "provider_whitespace": confirmed["provider_message_id"] = " "
    elif fault == "ambiguous": pending["delivery_state"] = "ambiguous"
    elif fault == "multiple":
        second = deepcopy(pending); second["identity"] += "-SECOND"; rows[second["identity"]] = second
    if fault in {"distinct_ambiguous", "distinct_incident"}:
        second = deepcopy(pending); second["identity"] += "-DISTINCT"
        second["owner_schedule_answer"] += "\nA different plan remains unresolved."
        if fault == "distinct_ambiguous": second["delivery_state"] = "ambiguous"
        else: second["notification_kind"] = "control_incident"
        rows[second["identity"]] = second
    before = deepcopy(rows)
    from modules.oom_sakkie.rootline_reassessment_lifecycle import reassess_rootline
    out = reassess_rootline(owner_user_id=pending["owner_user_id"], chat_id=pending["chat_id"],
        trigger="offline_duplicate_regression", specialist_loader=lambda:deepcopy(current),
        state_store=store, language="en", now=NOW)
    assert out["status"] != "rootline_reassessment_unchanged"
    assert out["telegram_sends"] == out["hardware_commands"] == 0 and len(sent) == 1
    assert all(rows[key] == row for key, row in before.items())


"""Private full gateway/recovery/family composition; synthetic stores and measured timings."""
from copy import deepcopy
from datetime import timedelta
import time
import pytest
from modules.oom_sakkie import automatic_reassessment_scheduler as scheduler
from tests.test_rootline_report_recovery import record, Memory
from tests.test_rootline_active_supervision import reports

@pytest.mark.parametrize('changes', [
    {'daily_plan_status':'other'}, {'daily_plan_stage':'evidence_load','daily_plan_error_type':'ValueError'},
    {'daily_plan_error_type':'RootlineReadGroupDeadlineExceeded'}, {'report_effects_unknown':True},
    {'report_effects_unknown':0}, {'report_effects_unknown':None}, {'daily_plan_stage':'receipt_readback'},
    {'report_recovery':{'mode':'idle_report_recovery'}}, {'invocation_receipt':'wrong'},
    {'report_work_due':False}])
def test_no_work_recovery_rejects_unproven_variants(changes):
    from tests.test_rootline_report_recovery import NOW
    value=record(NOW-timedelta(minutes=1),daily_plan_stage='not_started',
        daily_plan_status='reporting_preparation_not_admitted',daily_plan_error_type='RootlineCycleDeadlineExceeded',
        report_effects_unknown=False,**{})
    value.update(changes)
    assert scheduler.report_recovery_source(value,now=NOW,target_due=NOW) is None

def test_no_work_keeps_atomic_one_recovery_then_normal_admission():
    from tests.test_rootline_report_recovery import NOW,invoke
    prior=record(NOW-timedelta(minutes=1),daily_plan_stage='not_started',
        daily_plan_status='reporting_preparation_not_admitted',daily_plan_error_type='RootlineCycleDeadlineExceeded',
        report_effects_unknown=False)
    memory=Memory(prior);calls=[]
    invoke(memory,NOW,lambda:calls.append('normal') or {'success':True},lambda:calls.append('recovery') or {'success':False})
    invoke(memory,NOW+timedelta(minutes=1),lambda:calls.append('normal') or {'success':True},lambda:pytest.fail('no recovery-of-recovery'))
    invoke(memory,NOW,lambda:pytest.fail('no replay'),lambda:pytest.fail('no replay'))
    assert calls==['recovery','normal'] and len(memory.consumed)==1

# Exact measured managed-control profiles; values are seconds, no production identities.
PROFILES=[(68.302,12.005,9.258,12.779,14.659,3.844),
          (66.941,12.243,9.136,13.072,14.879,3.855),
          (77.835,15.061,9.102,13.775,14.953,4.076),
          (68.616,11.995,9.338,13.178,14.681,3.907)]

@pytest.mark.parametrize('profile',PROFILES)
@pytest.mark.parametrize('mandatory_write',[False,True])
@pytest.mark.parametrize('claim_failure',[False,True])
def test_full_normal_profile_honest_carryover_real_cas_family_and_next_normal(
        monkeypatch,reports,profile,mandatory_write,claim_failure):
    from modules.oom_sakkie import telegram_gateway as gateway, automatic_reassessment_store as schedules_module
    from modules.oom_sakkie import rootline_operational_adapter as adapter, bounded_postgres_read as bounded
    from modules.telemetry import rootline_cycle_budget as budget,rootline_specialist_result as specialist
    from modules.telemetry import rootline_water_energy_plan as plans,rootline_managed_devices_runtime as managed
    from modules.telemetry import rootline_controller_availability as availability,rootline_owner_controls as controls
    from modules.oom_sakkie.family_message_lifecycle import deliver_family_result,PROVIDER_DELIVERY_RESERVE_SECONDS,ROOTLINE_CLAIM_RESERVE_SECONDS
    from tests.test_oom_sakkie_family_message_lifecycle import Memory as DeliveryMemory
    from tests.test_oom_sakkie_rootline_reassessment_delivery import memory_store
    from tests.test_rootline_water_energy_plan import MemoryProgrammeDB,daily_program_facts
    from tests.test_rootline_active_supervision import ENV,HEADERS,payload
    from tests.test_rootline_borehole_observation_bookmark import Case,NOW
    from tests.test_rootline_borehole_external_off import reported
    elapsed=[0.0];epoch=[0];events=[];loader_calls=[];admissions=[];passes=[]
    monkeypatch.setattr(time,'monotonic',lambda:elapsed[0])
    def clock():return NOW+timedelta(minutes=epoch[0],seconds=elapsed[0])
    def spend(label,seconds,check=True):
        elapsed[0]+=seconds;events.append((epoch[0],label,elapsed[0]))
        if check:budget.remaining_seconds()
    facts=daily_program_facts(NOW);owner=controls.project_owner_controls([],now=NOW)
    owner['devices']['camp_a'].update(mode='paused',reason='Synthetic owner paused A',scope='today');facts['owner_controls']=owner
    db=MemoryProgrammeDB();saved=plans.build_daily_program(facts,NOW.date().isoformat(),now=NOW-timedelta(minutes=30))
    saved['generation']=1;db.plans[saved['operating_date']]=deepcopy(saved)
    native=db.connect
    def connect(**kwargs):
        c=native();original=c.cursor
        def cursor():
            v=original();execute=v.execute
            def query(sql,params=None):
                if sql.strip()=='select 1':c.rows=[(1,)];return
                if 'where i.operating_date=%s' in sql and len(params)==2:params=(params[-1],)
                return execute(sql,params)
            v.execute=query;return v
        c.cursor=cursor;return c
    monkeypatch.setattr(bounded,'connect_bounded_rootline_postgres',connect)
    monkeypatch.setattr(bounded,'connect_bounded_read',connect)
    monkeypatch.setenv('DATABASE_URL','synthetic-report-admission')
    def evidence(**kwargs):
        loader_calls.append(epoch[0]);assert kwargs['evidence_cutoff']==NOW+timedelta(minutes=epoch[0])
        spend('canonical evidence',6.844)
        kwargs['_reporting_results'].update(presentation_provider_availability={'status':'unknown','scopes':[]},presentation_input_health={'inputs':{}})
        return deepcopy(facts),NOW.date().isoformat(),kwargs['now']
    monkeypatch.setattr(specialist,'read_current_water_energy_evidence',evidence)
    monkeypatch.setattr(adapter,'recover_pending_manager_rootline_observation',lambda **kw:spend('manager recovery',1.078) or {'success':True})
    monkeypatch.setattr(plans,'ensure_due_daily_program',lambda **kw:spend('due programme',2.4) or ({'success':True,'status':'ready'},200))
    monkeypatch.setattr(availability,'notify_controller_availability',lambda **kw:{'success':True,'status':'controller_availability_notifications_observed','telegram_sends':0})
    schedules=Memory(record(NOW-timedelta(minutes=1)));schedules.rows={}
    monkeypatch.setattr(schedules_module,'automatic_reassessment_store',schedules)
    _,state=memory_store();delivery=DeliveryMemory();case=Case()
    original_read=case.transport.read_output_state
    def provider_read(**kw):
        spend('owned borehole provider observation',5.3,False)
        case.transport.report=reported(now=clock(),state='ON');return original_read(**kw)
    case.transport.read_output_state=provider_read
    def short(**kwargs):spend('owned short supervision',2.5,False);return {'success':True,'status':'no_owned_short_injector','auxiliary_inventory_empty':True}
    def active(**kwargs):
        spend('mandatory active supervision',2.4,False)
        return {'success':True,'status':'no_active_irrigation','active_execution_found':False,'writes_farm_data':mandatory_write}
    def admission(**kwargs):
        admissions.append(epoch[0]);spend('ordinary irrigation admission',profile[4]);return {'success':True,'status':'durable_parent_job_deferred','hardware_commands':0,'writes_farm_data':False}
    def managed_cycle(**kwargs):
        start=elapsed[0];full=kwargs['allow_new_starts'];n=3 if full else 1
        target,inventory,facts_cost,conditions,_,preparation=profile if full else (25.904,4.051,3.803,4.434,0,0)
        original_store=case.store
        def store(action,body):
            if action in {'load_active_auxiliaries','load_active_borehole'}:spend('fresh '+action,inventory/(2*n),False)
            return original_store(action,body)
        def energy():
            spend('fresh borehole energy/protection bundle',facts_cost/n,False)
            return {'continuous_borehole_fresh':True,'continuous_borehole_eligible':True,'borehole_fresh':True,'borehole_eligible':True}
        def condition(**kw):spend('fresh condition assessment',conditions/n,False);passes.append((epoch[0],'condition'));return {'success':True,'stop_required':False}
        def factory(**kw):spend('optional managed preparation',preparation);return {'irrigation_auxiliary_tasks':[]}
        result=managed.run_rootline_managed_device_cycle(evidence={},store=store,transport=case.transport,
            environ=kwargs['environ'],canonical_loader=lambda key:None,now=clock(),clock=clock,
            energy_reader=energy,borehole_safety_reader=lambda:{'safe':True},borehole_conditions_reader=condition,
            after_safety=kwargs.get('after_safety'),evidence_factory=factory if full else None,
            allow_new_starts=full,allow_borehole_starts=False,refresh_after_safety=kwargs['refresh_after_safety'])
        # Residual includes existing grid/readback and unlabelled setup, preserving measured inclusive total.
        residual=target-(elapsed[0]-start);assert residual>=-0.001,(target,elapsed[0]-start,events)
        spend('grid and remaining managed overhead',max(0,residual),False)
        return {**result,'eskom':{'success':True,'status':'eskom_current_state_retained','hardware_commands':0}}
    original_store=delivery.store
    def family_store(action,identity,body):
        result=original_store(action,identity,body)
        if claim_failure and action=='record' and body.get('state')=='delivery_attempted':return None
        return result
    def sender(chat,text,*,deadline_monotonic):
        assert deadline_monotonic==140 and budget.remaining_seconds()>=PROVIDER_DELIVERY_RESERVE_SECONDS
        events.append((epoch[0],'actual synthetic provider send',elapsed[0]));spend('provider response',2);return delivery.send(chat,text)
    def deliver(parsed,result,**kwargs):return deliver_family_result(parsed,result,event_store=family_store,sender=sender,**kwargs)
    def run(minute):
        epoch[0]=minute;elapsed[0]=0;at=NOW+timedelta(minutes=minute)
        return gateway.handle_rootline_reassessment_trigger(payload(trigger_id='SYNTHETIC-NORMAL-'+str(minute),due_at=at.isoformat(),trigger_timestamp=at.isoformat(),evidence_cutoff=at.isoformat()),HEADERS,
            {**ENV,'DATABASE_URL':'synthetic-report-admission','ROOTLINE_BOREHOLE_ENABLED':'true','ROOTLINE_FERTILIZER_MIXING_ENABLED':'true','ROOTLINE_FERTILIZER_INJECTION_ENABLED':'true','ROOTLINE_INPUT_HEALTH_ENABLED':'false'},
            scheduler_now=at,supervision_clock=clock,schedule_store=None,state_store=state,active_supervision_cycle=active,
            short_auxiliary_supervision_cycle=short,managed_device_cycle=managed_cycle,execution_cycle=admission,family_delivery=deliver,
            equipment_notification_cycle=lambda **kw:{'success':True,'status':'observed','telegram_sends':0})
    first,_=run(0)
    assert first['daily_plan_stage']=='not_started' and first['daily_plan_status']=='reporting_preparation_not_admitted',first
    assert first['report_effects_unknown'] is False and first['writes_farm_data'] is mandatory_write
    assert loader_calls==[] and db.appends==0 and not delivery.sent and admissions==[0]
    assert len([x for x in passes if x[0]==0])==3
    latest=schedules('load_latest_outcome','ROOTLINE',None)
    assert scheduler.report_recovery_source(latest,now=NOW+timedelta(minutes=1),target_due=NOW+timedelta(minutes=1))
    second,status=run(1)
    assert second['idle_report_recovery_eligible'] is True and admissions==[0]
    assert loader_calls==[1] and db.appends==1,(second,events)
    assert second.get('report_effects_unknown') is not True
    assert schedules('load_latest_outcome','ROOTLINE',None)['report_effects_unknown'] is False
    assert len([x for x in passes if x[0]==1])==1
    assert elapsed[0]<140 and budget.CYCLE_WORK_SECONDS==140 and budget.REPORT_MINIMUM_SECONDS==25
    assert PROVIDER_DELIVERY_RESERVE_SECONDS==30 and ROOTLINE_CLAIM_RESERVE_SECONDS==10
    if claim_failure:
        assert not delivery.sent and second['plan_delivery_underlying_status']=='family_message_delivery_ambiguous',second
    else:
        assert status==200 and second['plan_delivery_status']=='delivered_current_irrigation_plan',second
        assert len(delivery.sent)==1
    sent=len(delivery.sent);third,_=run(2)
    assert admissions==[0,2] and not third.get('report_recovery') and len(schedules.consumed)==1
    assert len(delivery.sent)==sent and not case.transport.commands
    # Existing same-bucket delivery-only recovery may revalidate fresh reporting
    # evidence. This first replay can commit the not-yet-started current bucket's
    # distinct cutoff revision; repeating that SAME cutoff must not repeat its CAS.
    replay,_=run(2)
    assert admissions==[0,2] and loader_calls==[1,2] and db.appends==2 and len(delivery.sent)==sent
    replay_again,_=run(2)
    assert admissions==[0,2] and loader_calls==[1,2,2] and db.appends==2 and len(delivery.sent)==sent
    assert len(schedules.consumed)==1
