"""Planner failure causes reach actual scheduled outcomes without secret text."""
from datetime import datetime, timezone
import json
import psycopg
import pytest
from modules.telemetry import rootline_water_energy_plan as plan
from modules.telemetry import rootline_specialist_result as specialist
from tests.test_rootline_active_supervision import reports, gateway, ExecutionStore, Transport, ScheduleStore, NOW
from tests.test_rootline_water_energy_plan import daily_program_facts

@pytest.mark.parametrize("phase,status", [
    ("saved","saved_daily_program_unavailable"),
    ("revision","daily_program_revision_unavailable"),
    ("saved","water_energy_schema_unavailable")])
def test_real_specialist_gateway_scheduler_retains_safe_cause(monkeypatch,reports,phase,status):
    error = psycopg.errors.QueryCanceled("private password and SQL")
    error.failure_diagnostics = {"store_action": "load_active", "read_stage": "candidate",
        "statement_timeout_ms": 3000, "query_elapsed_ms": 3001, "secret": "private password"}
    unavailable = plan._unavailable(status,NOW.date().isoformat(),error)
    facts = daily_program_facts(NOW)
    saved = plan.build_daily_program(facts,NOW.date().isoformat(),now=NOW)
    monkeypatch.setattr(specialist,"read_current_water_energy_evidence",lambda **k:(facts,NOW.date().isoformat(),NOW))
    monkeypatch.setattr(specialist,"_with_provider_availability",lambda value,**k:value)
    monkeypatch.setattr(plan,"ensure_saved_daily_program",lambda *a,**k:(unavailable,503) if phase=="saved" else (saved,200))
    monkeypatch.setattr(plan,"revise_program_remainder",lambda *a,**k:(unavailable,503))
    loaded = specialist.refresh_current_rootline_specialist_result(now=NOW)
    assert loaded["reason"] == status and loaded["failure_diagnostics"]["sqlstate"] == "57014"
    schedules = ScheduleStore()
    result,http,_,messages = gateway(ExecutionStore(None),Transport(),schedules=schedules,
        specialist_loader=lambda:loaded,
        daily_plan_generator=lambda value:pytest.fail("failed evidence must not reach persistence"),
        managed_device_cycle=lambda **k:{"success":True,"status":"no_active_managed_device","blocks_bc":False})
    outcome=next(v for k,v in schedules.rows.items() if k.endswith(":outcome"))
    for value in (result,outcome):
        assert value["daily_plan_status"] == status
        assert value["daily_plan_failure"]["sqlstate"] == "57014"
        assert value["daily_plan_failure"]["read_stage"] == "candidate"
        assert value["daily_plan_failure"]["statement_timeout_ms"] == 3000
        assert value["hardware_commands"] == value["telegram_sends"] == 0
        assert "private" not in json.dumps(value,default=str)
    assert messages == [] and http == 202

def test_unknown_labels_and_payload_fields_are_not_persisted():
    from modules.oom_sakkie.automatic_reassessment_scheduler import safe_daily_plan_diagnostics
    result=safe_daily_plan_diagnostics({"daily_plan_status":"private SQL","daily_plan_failure":{
        "error_type":"private","sqlstate":"57014","secret":"private","statement_timeout_ms":"secret"}})
    assert result=={"daily_plan_status":"other","daily_plan_failure":{"error_type":"UnknownError","sqlstate":"57014"}}

def test_hostile_metadata_cannot_replace_original_unavailability(monkeypatch,reports):
    from modules.oom_sakkie.automatic_reassessment_scheduler import safe_daily_plan_diagnostics
    class Hostile(dict):
        def get(self,*args): raise RuntimeError("private metadata")
    bad=Hostile()
    unavailable=specialist._unavailable_result(NOW.date().isoformat(),NOW,"saved_daily_program_unavailable",failure=bad)
    assert unavailable["success"] is False and unavailable["reason"]=="saved_daily_program_unavailable"
    assert "failure_diagnostics" not in unavailable
    assert safe_daily_plan_diagnostics({"daily_plan_status":"saved_daily_program_unavailable","daily_plan_failure":bad})=={"daily_plan_status":"saved_daily_program_unavailable"}
    unavailable["failure_diagnostics"]=bad
    result,http,_,messages=gateway(ExecutionStore(None),Transport(),specialist_loader=lambda:unavailable,
        daily_plan_generator=lambda value:pytest.fail("unavailable"),
        managed_device_cycle=lambda **k:{"success":True,"status":"no_active_managed_device","blocks_bc":False})
    assert result["daily_plan_status"]=="saved_daily_program_unavailable" and http==202
    assert messages==[] and "private" not in json.dumps(result)


@pytest.mark.parametrize("action,attempted", [("load_active",False),("record_eligibility",False),("claim_before_on",True)])
@pytest.mark.parametrize("hostile",[False,True])
def test_admission_wrapper_failure_survives_gateway_and_durable_outcome(reports,action,attempted,hostile):
    from modules.telemetry import rootline_execution_runtime as runtime
    from modules.telemetry.rootline_irrigation_execution_store import RootlineExecutionStoreUnavailable
    class Hostile(RootlineExecutionStoreUnavailable):
        @property
        def failure_diagnostics(self): raise RuntimeError("private metadata")
    error=(Hostile if hostile else RootlineExecutionStoreUnavailable)(action)
    if not hostile:
        error.failure_diagnostics={"sqlstate":"57014","read_stage":"candidate","secret":"private SQL"}
    def failing_store(name,payload):
        assert name==action
        raise error
    captured=[]
    @runtime._bounded_irrigation_admission
    def admission(*,store,**kwargs):
        if attempted:
            class Adapter:
                def set_state(self,**kwargs): return {"accepted_unambiguous":False}
            runtime._ObservedAdmissionTransport(Adapter(),runtime._admission_effects.get()).set_state(state="ON")
        store(action,{})
    def invoke(**kwargs):
        value=admission(store=failing_store)
        captured.append(value)
        return value
    schedules=ScheduleStore()
    result,http,_,_=gateway(ExecutionStore(None),Transport(),schedules=schedules,execution_cycle=invoke,
        managed_device_cycle=lambda **k:{"success":True,"status":"no_active_managed_device","blocks_bc":False})
    original=captured[0]
    assert original["canonical_write_state"]==("none" if action.startswith("load_") else "unknown")
    assert original["current_segment_consumed"] is (None if action.startswith("claim_") else False)
    assert original["hardware_commands"]==int(attempted)
    assert original["provider_effects_unknown"] is attempted
    outcome=next(v for k,v in schedules.rows.items() if k.endswith(":outcome"))
    for value in (original,result,outcome):
        if not hostile:
            assert value["irrigation_failure"]["sqlstate"]=="57014"
            assert value["irrigation_failure"]["store_action"]==action
        assert "private" not in json.dumps(value,default=str)
    assert http==202


def test_autonomous_eligibility_write_failure_preserves_cause(monkeypatch):
    from tests import test_rootline_execution_runtime as fixture
    from modules.telemetry.rootline_irrigation_execution_store import RootlineExecutionStoreUnavailable
    original=fixture.Store()
    error=RootlineExecutionStoreUnavailable("record_eligibility")
    error.failure_diagnostics={"sqlstate":"57014","statement_timeout_ms":3000}
    calls=[]
    def store(action,payload):
        calls.append(action)
        if action=="record_eligibility": raise error
        return original(action,payload)
    transport=fixture.Transport()
    result=fixture.run(store,transport)
    assert "record_eligibility" in calls and transport.calls==[]
    assert result["status"]=="execution_store_degraded_hold"
    assert result["irrigation_failure"]["store_action"]=="record_eligibility"
    assert result["canonical_write_state"]=="unknown" and result["current_segment_consumed"] is False
