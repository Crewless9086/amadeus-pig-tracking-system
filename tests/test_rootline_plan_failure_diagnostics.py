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


# Real module globals with monkeypatch-tracked SQL-boundary substitutions.
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

def _persistence_namespace116(monkeypatch):
    from modules.telemetry import rootline_failure_diagnostics as diagnostics
    class Globals:
        def __getitem__(self,key): return vars(plan)[key]
        def __setitem__(self,key,value): monkeypatch.setitem(vars(plan),key,value)
    return Globals(),diagnostics


def _persistence_value116():
 return {'success':True,'plan_id':'ROOTLINE-WEP-20261210','operating_date':'2026-12-10','status':'hold','evidence_sha256':'a'*64,'evidence_observed_at':'2026-12-10T13:41:50+00:00','replacement_reason':'SYNTHETIC','evidence_generation':'A','current_power':{},'forecast':{},'rain_capture':{},'tank_evidence':{},'water_demand':{},'candidate_tasks':[]}

@pytest.mark.parametrize('exc,kind,state',[(psycopg.errors.UniqueViolation('SECRET DATABASE SQL'),'UniqueViolation','23505'),(psycopg.errors.QueryCanceled('SECRET SQL'),'QueryCanceled','57014'),(TypeError('SECRET TYPE VALUE'),'TypeError',None)])
def test_actual_append_error_class_and_sqlstate_survive_entire_existing_runtimeerror_chain(monkeypatch,exc,kind,state):
 ns,d=_persistence_namespace116(monkeypatch);value=_persistence_value116();value['authority']=deepcopy(ns['AUTHORITY'])
 class Cursor:
  def __enter__(self):return self
  def __exit__(self,*a):return False
  def execute(self,sql,args):assert 'rootline_append_water_energy_plan' in sql;raise exc
 db=SimpleNamespace(cursor=lambda:Cursor());ns['get_current_water_energy_plan']=Mock(side_effect=AssertionError('appendfailure cannot readback'))
 with pytest.raises(RuntimeError,match='^daily_program_append_failed$') as caught:ns['_append_program_readback'](value,'SYNTHETIC',None,db)
 result=ns['_unavailable']('daily_program_revision_unavailable','2026-12-10',caught.value)
 diag=d.sanitize_failure(result['failure_diagnostics']);assert result['error_type']=='RuntimeError' and diag['error_type']=='RuntimeError'
 assert diag['cause_type']==kind and diag.get('sqlstate')==state and diag['store_action']=='append_water_energy_plan' and diag['plan_status']=='water_energy_plan_append_failed'
 assert 'SECRET' not in json.dumps(result);ns['get_current_water_energy_plan'].assert_not_called()

@pytest.mark.parametrize('returned',[{'status':'unsafe_or_invalid_plan'},{'status':'database_not_configured'},{'status':'owner_identity_required'}])
def test_exact_refusal_status_preserved_without_invented_sql_cause(monkeypatch,returned):
 ns,d=_persistence_namespace116(monkeypatch);ns['append_water_energy_plan']=lambda *a,**kw:({'success':False,**returned},400)
 with pytest.raises(RuntimeError,match='daily_program_append_failed') as caught:ns['_append_program_readback'](_persistence_value116(),'SYNTHETIC',None,object())
 detail=d.exception_failure(caught.value);assert detail['plan_status']==returned['status'] and detail['store_action']=='append_water_energy_plan' and 'cause_type' not in detail

@pytest.mark.parametrize('bad',[{'success':False,'status':'water_energy_schema_unavailable','error_type':'QueryCanceled','failure_diagnostics':{'sqlstate':'57014'}},{'success':True,'plan_id':'wrong','generation':1,'evidence_sha256':'a'*64}])
def test_readback_refusal_vs_identity_mismatch_distinguished_and_unchanged_runtime_fence(monkeypatch,bad):
 ns,d=_persistence_namespace116(monkeypatch);written={'success':True,'plan_id':'ROOTLINE-WEP-20261210','generation':1,'evidence_sha256':'a'*64}
 ns['append_water_energy_plan']=lambda *a,**kw:(written,201);ns['get_current_water_energy_plan']=lambda *a,**kw:(bad,200)
 with pytest.raises(RuntimeError,match='^daily_program_readback_mismatch$') as caught:ns['_append_program_readback'](_persistence_value116(),'SYNTHETIC',None,object())
 detail=d.exception_failure(caught.value);assert detail['store_action']=='get_current_water_energy_plan'
 assert detail['plan_status']==('water_energy_schema_unavailable' if not bad['success'] else 'daily_program_readback_mismatch')
 assert detail.get('cause_type')==('QueryCanceled' if not bad['success'] else None)

def test_malicious_unregistered_payloads_and_raw_messages_never_escape(monkeypatch):
 ns,d=_persistence_namespace116(monkeypatch);failure=ns['_program_persistence_error']('daily_program_append_failed','append_water_energy_plan',{'status':'SECRET','error_type':'SECRET','message':'SECRET','failure_diagnostics':{'sqlstate':'SECRET','reason':'SECRET','password':'SECRET','error_type':'SECRET','cause_type':'SECRET','connection_string':'SECRET'}})
 clean=d.exception_failure(failure);assert clean=={'error_type':'RuntimeError','cause_type':'UnknownError','store_action':'append_water_energy_plan','plan_status':'daily_program_append_failed'} and 'SECRET' not in json.dumps(clean)

def test_success_result_and_all_preexisting_sql_strings_unchanged(monkeypatch):
 ns,d=_persistence_namespace116(monkeypatch);written={'success':True,'plan_id':'ROOTLINE-WEP-20261210','generation':1,'evidence_sha256':'a'*64,'created':True,'superseded_generation':None};ns['append_water_energy_plan']=lambda *a,**kw:(written,201);ns['get_current_water_energy_plan']=lambda *a,**kw:(deepcopy(written),200)
 assert ns['_append_program_readback'](_persistence_value116(),'SYNTHETIC',None,object())==(written,201)


@pytest.mark.parametrize("error,kind,state",[(psycopg.errors.UniqueViolation,"UniqueViolation","23505"),(psycopg.errors.QueryCanceled,"QueryCanceled","57014"),(TypeError,"TypeError",None)])
def test116_real_append_cause_reaches_actual_scheduler_outcome(monkeypatch,reports,error,kind,state):
    class Cursor:
        def __enter__(self):return self
        def __exit__(self,*a):return False
        def execute(self,sql,args):
            assert "rootline_append_water_energy_plan" in sql
            raise error("private SQL and password")
    db=SimpleNamespace(cursor=lambda:Cursor());value=_persistence_value116();value["authority"]=deepcopy(plan.AUTHORITY)
    with pytest.raises(RuntimeError,match="^daily_program_append_failed$") as caught:
        plan._append_program_readback(value,"SYNTHETIC",None,db)
    unavailable=plan._unavailable("daily_program_revision_unavailable",NOW.date().isoformat(),caught.value)
    facts=daily_program_facts(NOW);saved=plan.build_daily_program(facts,NOW.date().isoformat(),now=NOW)
    monkeypatch.setattr(specialist,"read_current_water_energy_evidence",lambda **k:(facts,NOW.date().isoformat(),NOW))
    monkeypatch.setattr(specialist,"_with_provider_availability",lambda value,**k:value)
    monkeypatch.setattr(plan,"ensure_saved_daily_program",lambda *a,**k:(saved,200))
    monkeypatch.setattr(plan,"revise_program_remainder",lambda *a,**k:(unavailable,503))
    loaded=specialist.refresh_current_rootline_specialist_result(now=NOW);schedules=ScheduleStore()
    result,http,_,messages=gateway(ExecutionStore(None),Transport(),schedules=schedules,specialist_loader=lambda:loaded,
        daily_plan_generator=lambda value:pytest.fail("failed revision must not persist"),
        managed_device_cycle=lambda **k:{"success":True,"status":"no_active_managed_device","blocks_bc":False})
    outcome=next(v for k,v in schedules.rows.items() if k.endswith(":outcome"))
    for observed in (result,outcome):
        failure=observed["daily_plan_failure"]
        assert observed["daily_plan_status"]=="daily_program_revision_unavailable"
        assert failure["error_type"]=="RuntimeError" and failure["cause_type"]==kind
        assert failure.get("sqlstate")==state
        assert failure["plan_status"]=="water_energy_plan_append_failed"
        assert failure["store_action"]=="append_water_energy_plan"
        assert observed["hardware_commands"]==observed["telegram_sends"]==0
        assert "private" not in json.dumps(observed,default=str)
    assert http==202 and messages==[]
