from tests.test_rootline_active_supervision import reports
from tests.test_oom_sakkie_rootline_reassessment_delivery import complete_plan_fixture
import pytest

@pytest.fixture(autouse=True)
def no_active_irrigation_for_reporting_tests(monkeypatch):
    monkeypatch.setattr("modules.telemetry.rootline_execution_runtime.supervise_rootline_active_execution",
        lambda **kwargs: {"success": True, "status": "no_active_irrigation",
            "active_execution_found": False, "hardware_commands": 0,
            "telegram_sends": 0, "writes_farm_data": False})

from datetime import datetime, timezone

from modules.oom_sakkie.automatic_reassessment_scheduler import (
    SCHEDULER_IDENTITY, run_due_reassessment,
)
from modules.oom_sakkie.telegram_gateway import handle_rootline_reassessment_trigger
from modules.oom_sakkie.telegram_gateway import (
    _canonical_rootline_plan_receipt, _rootline_irrigation_completion_summary,
    _rootline_irrigation_start_summary,
)

NOW = datetime(2026, 8, 5, 8, 15, tzinfo=timezone.utc)


def test_existing_canonical_water_energy_plan_is_exact_bound_receipt():
    receipt = _canonical_rootline_plan_receipt({"success": True,
        "operating_date": "2026-08-26", "canonical_plan": {
            "plan_id": "ROOTLINE-WATER-PLAN-1", "generation": 19,
            "evidence_sha256": "a" * 64}})
    assert receipt["success"] is receipt["readback_bound"] is True
    assert receipt["status"] == "canonical_rootline_plan_bound"
    assert receipt["daily_plan"] == {"daily_plan_id": "ROOTLINE-WATER-PLAN-1",
        "operating_date": "2026-08-26", "generation": 19,
        "evidence_sha256": "a" * 64}


def test_existing_plan_receipt_rejects_missing_canonical_binding():
    receipt = _canonical_rootline_plan_receipt({"success": True,
        "operating_date": "2026-08-26", "canonical_plan": {"plan_id": "P"}})
    assert receipt["success"] is receipt["readback_bound"] is False


def test_completion_summary_does_not_treat_planned_credit_as_measured_watering():
    text = _rootline_irrigation_completion_summary("B12345", {
        "current_segment": 2, "expected_segment_count": 2,
        "verified_runtime_seconds": 3599,
        "cumulative_verified_runtime_seconds": 7198,
        "fertilizer_delivery_verified": False,
        "job_completed": False,
        "start_evidence": {"authoritative": True, "state": "ON", "observed_at": "2026-09-13T22:03:15.073429+00:00"},
        "shutdown_evidence": {"authoritative": True, "state": "OFF", "observed_at": "2026-09-13T23:32:17.253550+00:00"},
    })
    assert "controller OFF verified at 2026-09-14 01:32:17 SAST" in text
    assert "ON was observed at 2026-09-14 00:03:15 SAST" in text
    assert "Actual watering duration and delivered volume are unverified" in text
    assert "full watering job remains incomplete" in text
    assert "ran for" not in text and "Total verified watering" not in text
    assert "fertilizer" not in text.casefold()


def test_notification_requires_authoritative_timestamped_readback():
    for evidence in ({}, {"authoritative": False, "state": "OFF", "observed_at": "2026-09-13T23:32:17Z"},
                     {"authoritative": True, "state": "OFF", "observed_at": "2026-09-13T23:32:17"}):
        text = _rootline_irrigation_completion_summary("B12345", {"shutdown_verified": True, "shutdown_evidence": evidence})
        assert "OFF verified at" not in text
        assert "reading is unavailable" in text


def test_start_labels_configured_limit_separately_from_controller_reading():
    text = _rootline_irrigation_start_summary("B12345", {"planned_runtime_seconds": 3599,
        "start_evidence": {"authoritative": True, "state": "ON", "observed_at": "2026-09-13T22:03:15Z"}})
    assert "Configured segment limit: 59m 59s" in text
    assert "controller ON observed at 2026-09-14 00:03:15 SAST" in text
    assert "not measured" in text and "no more than" not in text


def test_completion_summary_includes_only_commissioned_verified_fertilizer_counts():
    text = _rootline_irrigation_completion_summary("B12345", {
        "verified_runtime_seconds": 3599,
        "fertilizer_delivery_verified": True,
        "verified_fertilizer_injection_count": 3,
        "verified_fertilizer_mixing_count": 1,
    })
    assert "Verified fertilizer injections: 3" in text
    assert "Verified mixing cycles: 1" in text


def memory_store():
    rows = {}
    def store(action, identity, payload):
        if action == "load_latest_outcome":
            matches = [v for k, v in rows.items() if k.endswith("-OUTCOME") and v.get("specialist") == identity]
            return matches[-1] if matches else None
        if action == "load_schedule":
            matches = [v for k, v in rows.items() if k.startswith(identity)]
            return matches[-1] if matches else None
        key = identity if action == "claim_schedule" else identity + "-OUTCOME"
        if key in rows:
            return {"success": True, "created": False}
        rows[key] = dict(payload)
        return {"success": True, "created": True}
    return rows, store


def scheduled_payload(**changes):
    value = {"scheduler_identity": SCHEDULER_IDENTITY, "specialist": "ROOTLINE",
             "due_at": "2026-08-05T10:15:00+02:00",
             "evidence_cutoff": "2026-08-05T10:14:59+02:00"}
    value.update(changes)
    return value


def test_due_claim_is_deterministic_and_replay_never_invokes_twice():
    rows, store = memory_store(); calls = []
    def invoke():
        calls.append(1)
        return {"success": True, "status": "rootline_reassessment_unchanged",
                "execution_status": "execution_eligibility_changed",
                "plan_delivery_status": "delivered_current_irrigation_plan",
                "fertilizer_commissioning_status": "no_active_fertilizer_commissioning",
                "notify_owner": False, "telegram_sends": 0, "telegram_edits": 0,
                "hardware_commands": 0, "writes_farm_data": False}
    first = run_due_reassessment(payload=scheduled_payload(), invoke=invoke, store=store, now=NOW)
    replay = run_due_reassessment(payload=scheduled_payload(), invoke=invoke, store=store, now=NOW)
    assert first["terminal_outcome"] == "completed"
    assert replay["status"] == "scheduled_reassessment_replayed_noop"
    assert len(calls) == 1 and len(rows) == 2
    assert first["next_due_at"] == "2026-08-05T10:16:00+02:00"
    outcome = rows[next(key for key in rows if key.endswith("-OUTCOME"))]
    assert outcome["execution_status"] == "execution_eligibility_changed"
    assert outcome["plan_delivery_status"] == "delivered_current_irrigation_plan"
    assert outcome["fertilizer_commissioning_status"] == "no_active_fertilizer_commissioning"


def test_clock_drift_future_due_and_unsupported_specialist_fail_closed():
    _, store = memory_store()
    future = run_due_reassessment(payload=scheduled_payload(due_at="2026-08-05T11:00:00+02:00"),
                                  invoke=lambda: {}, store=store, now=NOW)
    unsupported = run_due_reassessment(payload=scheduled_payload(specialist="HERDMASTER"),
                                       invoke=lambda: {}, store=store, now=NOW)
    assert future["status"] == "scheduled_reassessment_not_due"
    assert unsupported["status"] == "scheduled_reassessment_binding_invalid"
    assert future["telegram_sends"] == unsupported["hardware_commands"] == 0


def test_only_bounded_latest_missed_run_can_execute_after_restart():
    _, store = memory_store(); calls = []
    old = run_due_reassessment(
        payload=scheduled_payload(due_at="2026-08-05T09:30:00+02:00"),
        invoke=lambda: calls.append(1), store=store, now=NOW)
    recent = run_due_reassessment(
        payload=scheduled_payload(due_at="2026-08-05T10:12:00+02:00"),
        invoke=lambda: {"success": True, "status": "rootline_reassessment_unchanged"},
        store=store, now=NOW)
    assert old["status"] == "scheduled_reassessment_not_due" and calls == []
    assert recent["success"] is True


def test_restart_after_claim_reenters_specialist_recovery():
    rows, store = memory_store()
    identity = "OOM-SCHEDULE-ROOTLINE-20260805T101500+0200"
    receipt = __import__("hashlib").sha256(
        "oom_sakkie_reassessment_schedule.v1|ALERT-POWER-BACKEND-DELIVERY:OOM-SAKKIE-REASSESSMENT|ROOTLINE|2026-08-05T10:15:00+02:00".encode()
    ).hexdigest()
    rows[identity] = {"invocation_receipt": receipt, "terminal_outcome": "claimed"}
    calls = []
    result = run_due_reassessment(payload=scheduled_payload(), invoke=lambda: calls.append("specialist"),
        recover_delivery=lambda: (calls.append("delivery") or
            {"success":True,"status":"protected_delivery_replayed_noop"}),
        store=store, now=NOW)
    assert result["status"] == "protected_delivery_replayed_noop"
    assert calls == ["delivery"] and result["terminal_outcome"] == "claimed"
    assert result.get("next_due_at") is None


def test_restart_recovery_does_not_claim_completion_when_outcome_write_fails():
    rows, backing = memory_store()
    identity = "OOM-SCHEDULE-ROOTLINE-20260805T101500+0200"
    receipt = __import__("hashlib").sha256(
        "oom_sakkie_reassessment_schedule.v1|ALERT-POWER-BACKEND-DELIVERY:OOM-SAKKIE-REASSESSMENT|ROOTLINE|2026-08-05T10:15:00+02:00".encode()
    ).hexdigest()
    rows[identity] = {"invocation_receipt": receipt, "status": "claimed", "terminal_outcome": ""}
    def failing(action, item, payload):
        return {"success": False} if action == "record_outcome" else backing(action, item, payload)
    result = run_due_reassessment(payload=scheduled_payload(), invoke=lambda: {}, store=failing, now=NOW)
    assert result["status"] == "scheduled_reassessment_claim_interrupted"
    assert result["terminal_outcome"] == "claimed"
    assert result.get("next_due_at") is None and rows[identity]["status"] == "claimed"


def test_durable_next_due_suppresses_early_scheduler_tick():
    rows, store = memory_store()
    rows["prior-OUTCOME"] = {"specialist": "ROOTLINE", "status": "completed",
                             "next_due_at": "2026-08-05T11:00:00+02:00"}
    calls = []
    result = run_due_reassessment(payload=scheduled_payload(), invoke=lambda: calls.append(1),
                                  store=store, now=NOW)
    assert result["status"] == "scheduled_reassessment_not_yet_due"
    assert result["next_due_at"] == "2026-08-05T11:00:00+02:00" and calls == []


def test_non_bucket_next_due_never_runs_early():
    rows, store = memory_store()
    rows["prior-OUTCOME"] = {"specialist": "ROOTLINE", "status": "completed",
                             "next_due_at": "2026-08-05T10:40:00+02:00"}
    early = run_due_reassessment(payload=scheduled_payload(due_at="2026-08-05T10:30:00+02:00"),
                                 invoke=lambda: {"success": True}, store=store,
                                 now=datetime(2026, 8, 5, 8, 30, tzinfo=timezone.utc))
    allowed = run_due_reassessment(payload=scheduled_payload(due_at="2026-08-05T10:45:00+02:00",
                                      evidence_cutoff="2026-08-05T10:44:59+02:00"),
                                   invoke=lambda: {"success": True, "status": "unchanged"}, store=store,
                                   now=datetime(2026, 8, 5, 8, 45, tzinfo=timezone.utc))
    assert early["status"] == "scheduled_reassessment_not_yet_due"
    assert allowed["terminal_outcome"] == "completed"


def test_due_bucket_runs_after_owned_second_offset_has_elapsed():
    rows, store = memory_store()
    rows["prior-OUTCOME"] = {"specialist": "ROOTLINE", "status": "completed",
                             "next_due_at": "2026-08-05T10:15:26+02:00"}
    calls = []
    result = run_due_reassessment(payload=scheduled_payload(),
        invoke=lambda: calls.append(1) or {"success": True, "status": "unchanged"},
        store=store, now=datetime(2026, 8, 5, 8, 15, 43, tzinfo=timezone.utc))
    assert result["terminal_outcome"] == "completed"
    assert calls == [1]


def test_current_bucket_second_offset_runs_once_and_replay_is_silent():
    rows, store = memory_store()
    rows["prior-OUTCOME"] = {"specialist": "ROOTLINE", "status": "completed",
                             "next_due_at": "2026-08-05T10:15:32+02:00"}
    calls = []
    payload = scheduled_payload(due_at="2026-08-05T10:15:00+02:00",
                                evidence_cutoff="2026-08-05T10:15:28+02:00")
    first = run_due_reassessment(payload=payload,
        invoke=lambda: calls.append(1) or {"success": True, "status": "advanced"},
        store=store, now=datetime(2026, 8, 5, 8, 15, 28, tzinfo=timezone.utc))
    replay = run_due_reassessment(payload=payload,
        invoke=lambda: calls.append(2) or {"success": True, "status": "duplicate"},
        store=store, now=datetime(2026, 8, 5, 8, 15, 29, tzinfo=timezone.utc))
    assert first["terminal_outcome"] == "completed"
    assert replay["status"] == "scheduled_reassessment_replayed_noop"
    assert calls == [1]


def test_future_minute_in_current_bucket_remains_strictly_suppressed():
    rows, store = memory_store()
    rows["prior-OUTCOME"] = {"specialist": "ROOTLINE", "status": "completed",
                             "next_due_at": "2026-08-05T10:16:00+02:00"}
    calls = []
    result = run_due_reassessment(payload=scheduled_payload(),
        invoke=lambda: calls.append(1), store=store,
        now=datetime(2026, 8, 5, 8, 15, 28, tzinfo=timezone.utc))
    assert result["status"] == "scheduled_reassessment_not_yet_due"
    assert calls == []


def test_gateway_scheduled_unchanged_records_receipt_and_zero_io(reports):
    rows, schedules = memory_store(); state_rows = {}
    material = complete_plan_fixture({"success": True, "overall_status": "Hold", "result_id": "R1", "generation": "G1",
                "recommendations": [{"subject": "C Camp", "status": "Hold", "reason": "No change."}],
                "evidence_cutoff": "2026-08-05T10:14:00+02:00",
                "owner_brief": {"family_fact_needed": ""}})
    from modules.oom_sakkie.rootline_reassessment_lifecycle import _material_digest
    digest = _material_digest(material)
    def state(action, identity, payload):
        if action == "load_unresolved":
            return {"contract_version":"rootline_operating_day_delivery_inventory.v1", "scope":{"kind":"operating_day","operating_date":payload["operating_date"],"complete":True}, "global_history":{"complete":True}, "historical_unresolved_identities":[], "historical_identity_proofs":{}, "complete": True, "packets": [v for v in state_rows.values()
                if v.get("delivery_state") in {"pending", "ambiguous"}
                and f'{v["owner_user_id"]}|{v["chat_id"]}' == identity]}
        if action == "record_observation":
            created = identity not in state_rows
            state_rows.setdefault(identity, payload)
            return {"success": True, "created": created}
        if action == "load_delivered":
            return {"owner_user_id": "42", "chat_id": "42", "material_digest": digest,
                    "operating_date": "", "result_id": "R1",
                    "evidence_generation": "G1", "delivery_state": "delivered",
                    "provider_message_id": "3240", "identity": "PRIOR", "owner_plan_reassessment": {},
                    "answer": __import__("modules.oom_sakkie.rootline_daily_presentation", fromlist=["compose_daily_rootline_plan"]).compose_daily_rootline_plan(material)}
        return state_rows.get(identity)
    env = {"OOM_SAKKIE_TELEGRAM_GATEWAY_ENABLED": "true",
           "OOM_SAKKIE_TELEGRAM_GATEWAY_TOKEN": "x" * 40,
           "OOM_SAKKIE_TELEGRAM_ALLOWED_USER_IDS": "42"}
    payload = {**scheduled_payload(), "owner_user_id": "42", "chat_id": "42",
               "trigger": "declared_time", "trigger_id": "ROOTLINE-20260805-1015",
               "trigger_timestamp": "2026-08-05T10:15:00+02:00"}
    result, status = handle_rootline_reassessment_trigger(
        payload, {"X-Oom-Sakkie-Telegram-Token": "x" * 40}, env,
        specialist_loader=lambda: material, state_store=state, schedule_store=schedules,
        scheduler_now=NOW, family_delivery=lambda *a, **k: (_ for _ in ()).throw(AssertionError("send")))
    assert status == 200 and result["status"] == "rootline_reassessment_unchanged", str(result)
    assert result["telegram_sends"] == result["hardware_commands"] == 0
    assert result["writes_farm_data"] is False and len(rows) == 2


def test_independent_control_precedes_plan_projection_and_delivery_with_zero_hardware_commands(reports):
    rows,schedules=memory_store(); cycles=[]; deliveries=[]; order=[]
    lifecycle = {}
    env={"OOM_SAKKIE_TELEGRAM_GATEWAY_ENABLED":"true",
         "OOM_SAKKIE_TELEGRAM_GATEWAY_TOKEN":"x"*40,
         "OOM_SAKKIE_TELEGRAM_ALLOWED_USER_IDS":"42",
         "ROOTLINE_AUTONOMOUS_BC_ENABLED":"true"}
    bound={**scheduled_payload(),"owner_user_id":"42","chat_id":"42","trigger":"declared_time",
           "trigger_id":"AUTO-1","trigger_timestamp":"2026-08-05T10:15:00+02:00"}
    def cycle(**kwargs):
        cycles.append(kwargs); order.append("control")
        return {"success":True,"status":"zone_contained","hardware_commands":0,
                "telegram_messages":0,"writes_farm_data":False}
    def deliver(*args,**kwargs):
        deliveries.append((args,kwargs)); order.append("delivery"); return {"success":True,"status":"family_message_delivered",
            "telegram_message_id":"9100","telegram_sends":1}
    current = complete_plan_fixture({"success":True,"overall_status":"Hold","operating_date":"2026-08-05",
        "result_id":"RESULT-1","generation":"GEN-1",
        "evidence_cutoff":"2026-08-05T10:14:00+02:00",
        "recommendations":[{"subject":"B12345","status":"Hold","reason":"Contained."}],
        "owner_brief":{"family_fact_needed":""}})
    def state(action, identity, payload):
        if action == "load_unresolved":
            return {"contract_version":"rootline_operating_day_delivery_inventory.v1", "scope":{"kind":"operating_day","operating_date":payload["operating_date"],"complete":True}, "global_history":{"complete":True}, "historical_unresolved_identities":[], "historical_identity_proofs":{}, "complete": True, "packets": [v for v in lifecycle.values()
                if v.get("delivery_state") in {"pending", "ambiguous"}
                and f'{v["owner_user_id"]}|{v["chat_id"]}' == identity]}
        if action == "load_delivered":
            delivered = [row for row in lifecycle.values() if row.get("delivery_state") == "delivered"]
            return delivered[-1] if delivered else None
        if action == "load_identity": return lifecycle.get(identity)
        if action in {"record_observation", "claim_pending"}:
            created = identity not in lifecycle; lifecycle.setdefault(identity, payload)
            return {"success":True,"created":created}
        if action == "mark_delivered":
            lifecycle[identity] = {**lifecycle[identity], **payload}; return {"success":True}
    projected=[]
    def generate(result):
        projected.append(result); order.append("projection")
        return {"success":True,"status":"daily_plan_created","created":True,
            "readback_bound":True,"daily_plan":{
                "daily_plan_id":"ROOTLINE-DAILY-PLAN-20260805",
                "operating_date":"2026-08-05","generation":1,"evidence_sha256":"a"*64}}
    value,status=handle_rootline_reassessment_trigger(bound,
        {"X-Oom-Sakkie-Telegram-Token":"x"*40},env,schedule_store=schedules,
        state_store=state,
        scheduler_now=NOW,family_delivery=deliver,execution_cycle=cycle,
        specialist_loader=lambda:current,daily_plan_generator=generate)
    assert status==200 and value["status"]=="rootline_reassessment_changed"
    assert order == ["control", "projection", "delivery"]
    assert value["plan_delivery_status"]=="delivered_current_irrigation_plan"
    assert value["plan_reassessment_status"]=="rootline_reassessment_changed"
    assert value["execution_status"]=="zone_contained"
    assert len(cycles)==len(deliveries)==1 and value["hardware_commands"]==0
    assert value["telegram_sends"]==1
    assert cycles[0]["owner_user_id"]==cycles[0]["chat_id"]=="42"
    assert cycles[0]["observation_store"] is not None
    assert projected == [current]
    assert value["daily_plan_id"] == "ROOTLINE-DAILY-PLAN-20260805"


def test_daily_plan_persistence_failure_preserves_control_and_contains_delivery():
    _, schedules = memory_store(); calls=[]
    env={"OOM_SAKKIE_TELEGRAM_GATEWAY_ENABLED":"true",
         "OOM_SAKKIE_TELEGRAM_GATEWAY_TOKEN":"x"*40,
         "OOM_SAKKIE_TELEGRAM_ALLOWED_USER_IDS":"42",
         "ROOTLINE_AUTONOMOUS_BC_ENABLED":"true"}
    bound={**scheduled_payload(),"owner_user_id":"42","chat_id":"42",
           "trigger":"declared_time","trigger_id":"AUTO-PLAN-HOLD",
           "trigger_timestamp":"2026-08-05T10:15:00+02:00"}
    current={"success":True,"operating_date":"2026-08-05",
        "evidence_cutoff":"2026-08-05T10:14:00+02:00","recommendations":[]}
    value,status=handle_rootline_reassessment_trigger(bound,
        {"X-Oom-Sakkie-Telegram-Token":"x"*40},env,schedule_store=schedules,
        state_store=lambda *a:None,scheduler_now=NOW,specialist_loader=lambda:current,
        daily_plan_generator=lambda _result: (calls.append("projection") or
            (_ for _ in ()).throw(RuntimeError("db"))),
        family_delivery=lambda *a,**k:calls.append("send"),
        execution_cycle=lambda **k:calls.append("control") or {
            "success": True, "status": "zone_contained", "hardware_commands": 0,
            "telegram_sends": 0, "writes_farm_data": False})
    assert status==202
    assert value["status"]=="scheduled_rootline_daily_plan_persistence_ambiguous"
    assert value["hardware_commands"]==0 and value["writes_farm_data"] is None
    assert value["write_state"]=="unknown"
    assert value["execution_status"] == "zone_contained"
    assert value["telegram_sends"] == 0 and calls == ["control", "projection"]


def test_empty_plan_receipt_fails_before_delivery_after_safe_control():
    _, schedules = memory_store(); calls=[]
    env={"OOM_SAKKIE_TELEGRAM_GATEWAY_ENABLED":"true",
         "OOM_SAKKIE_TELEGRAM_GATEWAY_TOKEN":"x"*40,
         "OOM_SAKKIE_TELEGRAM_ALLOWED_USER_IDS":"42",
         "ROOTLINE_AUTONOMOUS_BC_ENABLED":"true"}
    value,status=handle_rootline_reassessment_trigger(
        {**scheduled_payload(),"owner_user_id":"42","chat_id":"42",
         "trigger":"declared_time","trigger_id":"EMPTY-PLAN",
         "trigger_timestamp":"2026-08-05T10:15:00+02:00"},
        {"X-Oom-Sakkie-Telegram-Token":"x"*40},env,schedule_store=schedules,
        state_store=lambda *a:None,scheduler_now=NOW,
        specialist_loader=lambda:{"success":True,"operating_date":"2026-08-05",
            "evidence_cutoff":"2026-08-05T10:14:00+02:00"},
        daily_plan_generator=lambda _result:calls.append("projection") or {},
        family_delivery=lambda *a,**k:calls.append("send"),
        execution_cycle=lambda **k:calls.append("control") or {
            "success": True, "status": "zone_contained", "hardware_commands": 0,
            "telegram_sends": 0, "writes_farm_data": False})
    assert status==202
    assert value["status"]=="scheduled_rootline_daily_plan_persistence_ambiguous"
    assert value["write_state"]=="unknown" and calls==["control", "projection"]
    assert value["execution_status"] == "zone_contained"
    assert value["hardware_commands"] == value["telegram_sends"] == 0
    assert value["writes_farm_data"] is None


def test_plan_delivery_failure_and_containment_return_exact_separate_statuses():
    _, schedules = memory_store(); events = {}
    env={"OOM_SAKKIE_TELEGRAM_GATEWAY_ENABLED":"true",
         "OOM_SAKKIE_TELEGRAM_GATEWAY_TOKEN":"x"*40,
         "OOM_SAKKIE_TELEGRAM_ALLOWED_USER_IDS":"42",
         "ROOTLINE_AUTONOMOUS_BC_ENABLED":"true"}
    bound={**scheduled_payload(),"owner_user_id":"42","chat_id":"42","trigger":"declared_time",
           "trigger_id":"AUTO-FAIL","trigger_timestamp":"2026-08-05T10:15:00+02:00"}
    current=complete_plan_fixture({"success":True,"overall_status":"Hold","operating_date":"2026-08-05",
        "result_id":"RESULT-FAIL","generation":"GEN-FAIL",
        "evidence_cutoff":"2026-08-05T10:14:00+02:00","recommendations":[],
        "owner_brief":{"family_fact_needed":""}})
    def state(action, identity, payload):
        if action == "load_unresolved":
            return {"contract_version":"rootline_operating_day_delivery_inventory.v1", "scope":{"kind":"operating_day","operating_date":payload["operating_date"],"complete":True}, "global_history":{"complete":True}, "historical_unresolved_identities":[], "historical_identity_proofs":{}, "complete": True, "packets": [v for v in events.values()
                if v.get("delivery_state") in {"pending", "ambiguous"}
                and f'{v["owner_user_id"]}|{v["chat_id"]}' == identity]}
        if action == "load_delivered": return None
        if action == "load_identity": return events.get(identity)
        if action in {"record_observation","claim_pending"}:
            created=identity not in events; events.setdefault(identity,payload)
            return {"success":True,"created":created}
        return {"success":False}
    result,status=handle_rootline_reassessment_trigger(bound,
        {"X-Oom-Sakkie-Telegram-Token":"x"*40},env,schedule_store=schedules,
        state_store=state,scheduler_now=NOW,specialist_loader=lambda:current,
        family_delivery=lambda *a,**k:{"success":False,"status":"family_message_delivery_failed",
            "telegram_sends":0},
        execution_cycle=lambda **k:{"success":True,"status":"zone_contained",
            "hardware_commands":0,"writes_farm_data":False})
    assert status==202 and result["status"]=="scheduled_reassessment_delivery_contained"
    assert result["terminal_outcome"] == "contained"
    assert result["plan_delivery_status"]=="current_irrigation_plan_delivery_unconfirmed"
    assert result["plan_reassessment_status"]=="rootline_reassessment_changed"
    assert result["execution_status"]=="zone_contained"
    assert result["hardware_commands"]==result["telegram_sends"]==0


def test_scheduler_denies_unknown_or_configured_family_before_load_delivery_or_execution():
    calls = []
    family_binding = __import__("json").dumps([{"telegram_user_id": "43",
        "role": "trusted_family_reporter", "family_key": "dad",
        "permissions": ["farm_observation"], "summary_domains": [],
        "authorization_id": "AUTH-1", "authorized_by_user_id": "42",
        "authorized_at": "2026-08-01T08:00:00+02:00"}])
    env = {"OOM_SAKKIE_TELEGRAM_GATEWAY_ENABLED": "true",
        "OOM_SAKKIE_TELEGRAM_GATEWAY_TOKEN": "x" * 40,
        "OOM_SAKKIE_TELEGRAM_OWNER_USER_ID": "42",
        "OOM_SAKKIE_TELEGRAM_ALLOWED_USER_IDS": "42,43",
        "OOM_SAKKIE_FAMILY_ACCESS_BINDINGS_JSON": family_binding,
        "ROOTLINE_AUTONOMOUS_BC_ENABLED": "true"}
    for target in ("43", "99"):
        value, status = handle_rootline_reassessment_trigger(
            {**scheduled_payload(), "owner_user_id": target, "chat_id": target,
             "trigger": "declared_time", "trigger_id": "DENIED-" + target,
             "trigger_timestamp": "2026-08-05T10:15:00+02:00"},
            {"X-Oom-Sakkie-Telegram-Token": "x" * 40}, env,
            specialist_loader=lambda: calls.append("load"),
            family_delivery=lambda *a, **k: calls.append("send"),
            execution_cycle=lambda **k: calls.append("execute"))
        assert status == 403 and value["status"] == "rootline_reassessment_owner_binding_denied"
    assert calls == []


def test_scheduled_ambiguous_delivery_is_contained_and_never_claimed_complete():
    rows, schedules = memory_store(); state_rows = {}
    def state(action, identity, payload):
        if action == "load_unresolved":
            return {"contract_version":"rootline_operating_day_delivery_inventory.v1", "scope":{"kind":"operating_day","operating_date":payload["operating_date"],"complete":True}, "global_history":{"complete":True}, "historical_unresolved_identities":[], "historical_identity_proofs":{}, "complete": True, "packets": [v for v in state_rows.values()
                if v.get("delivery_state") in {"pending", "ambiguous"}
                and f'{v["owner_user_id"]}|{v["chat_id"]}' == identity]}
        if action == "record_observation":
            created = identity not in state_rows
            state_rows.setdefault(identity, payload)
            return {"success": True, "created": created}
        if action == "load_delivered": return None
        if action == "load_identity": return state_rows.get(identity)
        if action == "claim_pending":
            state_rows.setdefault(identity, payload); return {"success": True, "created": True}
        if action == "mark_ambiguous":
            state_rows[identity] = {**state_rows[identity], **payload}; return {"success": True}
    current = complete_plan_fixture({"success": True, "overall_status": "Hold", "result_id": "R2", "generation": "G2",
               "evidence_cutoff": "2026-08-05T10:14:00+02:00",
               "recommendations": [{"subject": "C Camp", "status": "Hold", "reason": "Changed."}],
               "owner_brief": {"family_fact_needed": ""}})
    env = {"OOM_SAKKIE_TELEGRAM_GATEWAY_ENABLED": "true",
           "OOM_SAKKIE_TELEGRAM_GATEWAY_TOKEN": "x" * 40,
           "OOM_SAKKIE_TELEGRAM_ALLOWED_USER_IDS": "42"}
    payload = {**scheduled_payload(), "owner_user_id": "42", "chat_id": "42",
               "trigger": "declared_time", "trigger_id": "ROOTLINE-20260805-1015",
               "trigger_timestamp": "2026-08-05T10:15:00+02:00"}
    result, status = handle_rootline_reassessment_trigger(
        payload, {"X-Oom-Sakkie-Telegram-Token": "x" * 40}, env,
        specialist_loader=lambda: current, state_store=state, schedule_store=schedules,
        scheduler_now=NOW,
        family_delivery=lambda *a, **k: {"success": False,
            "status": "family_message_delivery_ambiguous", "telegram_sends": 0})
    assert status == 202 and result["terminal_outcome"] == "contained"
    assert result["status"] == "scheduled_reassessment_delivery_contained"
    assert result["scheduled_underlying_status"] == "rootline_reassessment_changed"
    assert rows[next(k for k in rows if k.endswith("-OUTCOME"))]["status"] == "contained"


def test_evidence_newer_than_bound_is_contained_before_any_delivery():
    _, schedules = memory_store(); sends = []
    current = {"success": True, "evidence_cutoff": "2026-08-05T10:15:01+02:00"}
    env = {"OOM_SAKKIE_TELEGRAM_GATEWAY_ENABLED": "true",
           "OOM_SAKKIE_TELEGRAM_GATEWAY_TOKEN": "x" * 40,
           "OOM_SAKKIE_TELEGRAM_ALLOWED_USER_IDS": "42"}
    payload = {**scheduled_payload(), "owner_user_id": "42", "chat_id": "42",
               "trigger": "declared_time", "trigger_id": "ROOTLINE-20260805-1015",
               "trigger_timestamp": "2026-08-05T10:15:00+02:00"}
    result, status = handle_rootline_reassessment_trigger(
        payload, {"X-Oom-Sakkie-Telegram-Token": "x" * 40}, env,
        specialist_loader=lambda: current, state_store=lambda *a: None,
        schedule_store=schedules, scheduler_now=NOW,
        family_delivery=lambda *a, **k: sends.append(1))
    assert status == 202 and result["terminal_outcome"] == "contained"
    assert sends == [] and result["telegram_sends"] == 0


def test_material_change_notifies_once_then_next_bucket_is_silent(reports):
    rows, schedules = memory_store(); events = {}; delivered = []; sends = []
    current = complete_plan_fixture({"success": True, "overall_status": "Needs data", "result_id": "R3", "generation": "G3",
               "evidence_cutoff": "2026-08-05T10:14:00+02:00",
               "recommendations": [{"subject": "C Camp", "status": "Hold", "reason": "Storage changed."}],
               "next_reassessment": {"trigger": "new_canonical_evidence_or_next_read",
                                     "at": "2026-08-05T10:30:00+02:00"},
               "owner_brief": {"family_fact_needed": "Current storage level?"}})
    def state(action, identity, payload):
        if action == "load_unresolved":
            return {"contract_version":"rootline_operating_day_delivery_inventory.v1", "scope":{"kind":"operating_day","operating_date":payload["operating_date"],"complete":True}, "global_history":{"complete":True}, "historical_unresolved_identities":[], "historical_identity_proofs":{}, "complete": True, "packets": [v for v in events.values()
                if v.get("delivery_state") in {"pending", "ambiguous"}
                and f'{v["owner_user_id"]}|{v["chat_id"]}' == identity]}
        if action == "record_observation":
            created = identity not in events
            events.setdefault(identity, payload)
            return {"success": True, "created": created}
        if action == "load_delivered": return delivered[-1] if delivered else None
        if action == "load_identity": return events.get(identity)
        if action == "claim_pending":
            created = identity not in events; events.setdefault(identity, payload)
            return {"success": True, "created": created}
        if action == "mark_delivered":
            events[identity] = {**events[identity], **payload}; delivered.append(events[identity])
            return {"success": True}
    def family(*args, **kwargs):
        sends.append(1); return {"success": True, "status": "family_message_delivered",
                                 "telegram_message_id": "9001", "telegram_sends": 1}
    env = {"OOM_SAKKIE_TELEGRAM_GATEWAY_ENABLED": "true",
           "OOM_SAKKIE_TELEGRAM_GATEWAY_TOKEN": "x" * 40,
           "OOM_SAKKIE_TELEGRAM_ALLOWED_USER_IDS": "42"}
    headers = {"X-Oom-Sakkie-Telegram-Token": "x" * 40}
    base = {**scheduled_payload(), "owner_user_id": "42", "chat_id": "42",
            "trigger": "declared_time", "trigger_id": "ROOTLINE-20260805-1015",
            "trigger_timestamp": "2026-08-05T10:15:00+02:00"}
    first, _ = handle_rootline_reassessment_trigger(base, headers, env, specialist_loader=lambda: current,
        state_store=state, schedule_store=schedules, scheduler_now=NOW, family_delivery=family)
    replay, _ = handle_rootline_reassessment_trigger(base, headers, env, specialist_loader=lambda: current,
        state_store=state, schedule_store=schedules, scheduler_now=NOW, family_delivery=family)
    later = {**base, "due_at": "2026-08-05T10:30:00+02:00",
             "evidence_cutoff": "2026-08-05T10:29:59+02:00",
             "trigger_id": "ROOTLINE-20260805-1030", "trigger_timestamp": "2026-08-05T10:30:00+02:00"}
    later_current = {**current, "evidence_cutoff": "2026-08-05T10:29:00+02:00"}
    unchanged, _ = handle_rootline_reassessment_trigger(later, headers, env, specialist_loader=lambda: later_current,
        state_store=state, schedule_store=schedules,
        scheduler_now=datetime(2026, 8, 5, 8, 30, tzinfo=timezone.utc), family_delivery=family)
    assert first["telegram_sends"] == 1 and replay["status"] == "scheduled_reassessment_replayed_noop"
    assert unchanged["status"] == "rootline_reassessment_unchanged" and unchanged["telegram_sends"] == 0
    assert len(sends) == 1
    observations = [row for row in events.values()
                    if row.get("delivery_state") == "observation_only"]
    assert len(observations) == 2
    assert {row["evidence_cutoff"] for row in observations} == {
        "2026-08-05T10:14:00+02:00", "2026-08-05T10:29:00+02:00"}


@pytest.mark.parametrize("report_due", [False, True])
def test_actual_gateway_callbacks_ensure_due_program_after_safety_even_without_report(monkeypatch, report_due):
    from modules.oom_sakkie import automatic_reassessment_scheduler as scheduler
    from modules.telemetry import rootline_water_energy_plan as planning
    calls=[]
    now=datetime.fromisoformat("2026-11-20T23:30:00+02:00")
    def dispatch(**kwargs):
        return (kwargs['invoke'] if report_due else kwargs['invoke_not_due'])()
    monkeypatch.setattr(scheduler,'run_due_reassessment',dispatch)
    def ensure(**kwargs):
        calls.append('programme')
        assert kwargs['now'] == now
        return {'success':True,'status':'saved_daily_program'},200
    monkeypatch.setattr(planning,'ensure_due_daily_program',ensure)
    def safety(**kwargs):
        calls.append('safety')
        return {'success':True,'status':'active_segment_owned','active_execution_found':True,
            'hardware_commands':0,'writes_farm_data':False}
    def managed(**kwargs):
        calls.append('managed_safety')
        return {'success':True,'status':'managed_safe','hardware_commands':0,'writes_farm_data':False}
    def loader():
        calls.append('report_evidence')
        return {'success':False,'status':'offline_report_evidence_unavailable'}
    env={'OOM_SAKKIE_TELEGRAM_GATEWAY_ENABLED':'true',
        'OOM_SAKKIE_TELEGRAM_GATEWAY_TOKEN':'x'*40,
        'OOM_SAKKIE_TELEGRAM_ALLOWED_USER_IDS':'42'}
    result,status=handle_rootline_reassessment_trigger(
        {**scheduled_payload(),'owner_user_id':'42','chat_id':'42'},
        {'X-Oom-Sakkie-Telegram-Token':'x'*40},env,
        schedule_store=lambda *args: {},state_store=None,scheduler_now=now,
        specialist_loader=loader,active_supervision_cycle=safety,managed_device_cycle=managed,
        equipment_notification_cycle=lambda **kwargs:{'success':True,'status':'no_notifications',
            'telegram_sends':0,'hardware_commands':0})
    assert calls[:3] == ['safety','managed_safety','programme']
    assert calls.count('programme') == 1
    assert ('report_evidence' in calls) is report_due
    assert result['daily_program_ready'] is True
    assert result['hardware_commands'] == 0


@pytest.mark.parametrize("shutdown", [{}, {"shutdown_verified": True}, {
    "shutdown_verified": True,
    "shutdown_evidence": {"authoritative": True, "state": "OFF",
        "observed_at": "2026-09-13T23:32:17Z"},
}])
def test_delayed_start_notice_keeps_historical_on_separate_from_shutdown(shutdown):
    # A recovered Started notice may be delivered after its run has ended.
    # Historical ON remains an observation; it is never a live-state claim.
    execution = {"planned_runtime_seconds": 3599,
        "start_evidence": {"authoritative": True, "state": "ON",
            "observed_at": "2026-09-13T22:03:15Z"}, **shutdown}
    text = _rootline_irrigation_start_summary("B12345", execution)
    assert "controller ON observed at 2026-09-14 00:03:15 SAST" in text
    assert "Configured segment limit: 59m 59s" in text
    assert "does not establish the current controller state" in text
    assert "Shutdown requires a separate verified OFF reading" in text
    assert "ROOTLINE will check shutdown" not in text
    assert "controller OFF verified" not in text
    assert "Water flow and elapsed watering time are not measured" in text
    if "shutdown_evidence" in shutdown:
        completion = _rootline_irrigation_completion_summary("B12345", execution)
        assert "controller OFF verified at 2026-09-14 01:32:17 SAST" in completion
        assert "ON was observed at 2026-09-14 00:03:15 SAST" in completion


@pytest.mark.parametrize("evidence", [
    {},
    {"authoritative": False, "state": "ON", "observed_at": "2026-09-13T22:03:15Z"},
    {"authoritative": True, "state": "ON", "observed_at": "2026-09-13T22:03:15"},
    {"authoritative": True, "state": "OFF", "observed_at": "2026-09-13T22:03:15Z"},
])
def test_start_notice_without_verified_readback_does_not_invent_current_state(evidence):
    text = _rootline_irrigation_start_summary("B12345", {"start_evidence": evidence})
    assert "timestamped controller ON reading is unavailable" in text
    assert "controller ON observed at" not in text
    assert "does not establish the current controller state" in text
    assert "separate verified OFF reading" in text
    assert "will check shutdown" not in text and "Configured segment limit" not in text


# Literal statuses from the canonical reassessment/family delivery lifecycles.
# Every case exercises the actual scheduler outcome write, not only its sanitizer.
_PLAN_DELIVERY_DIAGNOSTIC_STATUSES_112 = ('rootline_reassessment_plan_evidence_incomplete', 'rootline_reassessment_unavailable', 'rootline_reassessment_observation_unproven', 'rootline_reassessment_clock_invalid', 'rootline_reassessment_delivery_inventory_unavailable', 'rootline_reassessment_delivery_inventory_unbound', 'rootline_reassessment_legacy_delivery_unresolved', 'rootline_reassessment_pending_packet_requires_reconciliation', 'rootline_reassessment_prior_delivery_unresolved', 'rootline_reassessment_binding_conflict', 'rootline_reassessment_not_due', 'rootline_reassessment_changed', 'rootline_reassessment_delivery_pending', 'rootline_reassessment_pending_packet_unbound', 'family_message_immutable_card_binding_conflict', 'family_message_immutable_card_replayed_noop', 'family_message_provider_replay_binding_unavailable', 'family_message_provider_replay_binding_conflict', 'family_message_completion_replayed_noop', 'family_message_provider_replay_noop', 'family_message_replayed_noop', 'family_message_notification_ambiguous', 'family_message_update_delivery_ambiguous', 'family_message_update_contained', 'family_message_completion_card_updated', 'family_message_notification_contained', 'family_message_notification_provider_confirmed_receipt_unavailable', 'family_message_card_updated_and_notified')


@pytest.mark.parametrize("underlying", _PLAN_DELIVERY_DIAGNOSTIC_STATUSES_112)
def test_known_plan_delivery_refusal_survives_actual_scheduler_outcome(underlying):
    rows, backing = memory_store()
    actions = []
    invocations = []
    def store(action, identity, payload):
        actions.append(action)
        return backing(action, identity, payload)
    def invoke():
        invocations.append(1)
        return {"success": False, "status": "scheduled_reassessment_delivery_contained",
                "plan_delivery_status": "current_irrigation_plan_delivery_unconfirmed",
                "plan_delivery_underlying_status": underlying,
                "telegram_sends": 0, "telegram_edits": 0, "hardware_commands": 0,
                "writes_farm_data": False}
    result = run_due_reassessment(payload=scheduled_payload(), invoke=invoke,
        store=store, now=NOW)
    outcome = next(value for key, value in rows.items() if key.endswith("-OUTCOME"))
    assert outcome["plan_delivery_underlying_status"] == underlying
    assert outcome["status"] == "contained"
    assert outcome["terminal_outcome"] == "scheduled_reassessment_delivery_contained"
    assert result["success"] is False
    assert invocations == [1]
    assert actions.count("claim_schedule") == actions.count("record_outcome") == 1
    assert outcome["telegram_sends"] == outcome["telegram_edits"] == outcome["hardware_commands"] == 0
    assert outcome["writes_farm_data"] is False


@pytest.mark.parametrize("underlying", [
    "family_message_cycle_deadline_deferred", "family_message_delivered",
    "family_message_delivery_contained", "rootline_reassessment_unchanged",
    "rootline_reassessment_pending_packet_requires_reconciliation",
    "family_message_provider_replay_binding_conflict",
    "provider failed: Authorization Bearer private-value", "rootline_reassessment_unavailable extra",
    "ROOTLINE_REASSESSMENT_UNAVAILABLE", 42, True, ["family_message_delivered"],
    {"status": "family_message_delivered"},
])
def test_plan_diagnostic_does_not_change_other_scheduler_behavior(monkeypatch, underlying):
    from modules.oom_sakkie import automatic_reassessment_scheduler as scheduler
    def run():
        rows, backing = memory_store()
        calls = []
        def store(action, identity, payload):
            calls.append(("store", action))
            return backing(action, identity, payload)
        def invoke():
            calls.append(("invoke", None))
            return {"success": False, "status": "scheduled_reassessment_delivery_contained",
                    "plan_delivery_status": "current_irrigation_plan_delivery_unconfirmed",
                    "plan_delivery_underlying_status": underlying,
                    "telegram_sends": 1, "telegram_edits": 0, "hardware_commands": 0,
                    "writes_farm_data": False}
        result = scheduler.run_due_reassessment(payload=scheduled_payload(), invoke=invoke,
            store=store, now=NOW)
        return result, rows, calls
    actual, actual_rows, actual_calls = run()
    outcome = next(v for k, v in actual_rows.items() if k.endswith("-OUTCOME"))
    recognized = isinstance(underlying, str) and underlying in {
        "family_message_cycle_deadline_deferred", "family_message_delivered",
        "family_message_delivery_contained", "rootline_reassessment_unchanged",
        "rootline_reassessment_pending_packet_requires_reconciliation",
        "family_message_provider_replay_binding_conflict"}
    assert outcome["plan_delivery_underlying_status"] == (underlying if recognized else "other")
    monkeypatch.setattr(scheduler, "safe_plan_delivery_diagnostics", lambda result: {})
    reference, reference_rows, reference_calls = run()
    for value in actual_rows.values():
        value.pop("plan_delivery_underlying_status", None)
    assert (actual, actual_rows, actual_calls) == (reference, reference_rows, reference_calls)


@pytest.mark.parametrize("underlying", [None, "", False, 0, [], {}])
def test_empty_plan_diagnostic_retains_existing_omission(underlying):
    from modules.oom_sakkie.automatic_reassessment_scheduler import safe_plan_delivery_diagnostics
    assert safe_plan_delivery_diagnostics({"plan_delivery_underlying_status": underlying}) == {}
