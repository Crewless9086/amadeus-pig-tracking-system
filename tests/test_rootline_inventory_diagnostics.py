"""Inventory errors remain contained while bounded cause metadata survives."""
from contextlib import contextmanager
from datetime import datetime,timezone
import json
import pytest
import psycopg
from modules.telemetry import rootline_irrigation_execution_store as execution
from modules.telemetry import rootline_managed_devices_runtime as managed
from modules.telemetry.rootline_failure_diagnostics import exception_failure
from modules.oom_sakkie.automatic_reassessment_scheduler import _managed_outcomes
from modules.telemetry.rootline_cycle_budget import cycle_budget,work_deadline

@pytest.mark.parametrize('phase',['connect','query'])
@pytest.mark.parametrize('error,expected',[(psycopg.errors.QueryCanceled('private SQL text'),{'cause_type':'QueryCanceled','sqlstate':'57014'}),(psycopg.OperationalError('private database URL'),{'cause_type':'OperationalError'})])
def test_real_store_wrapper_retains_only_typed_database_cause(monkeypatch,phase,error,expected):
    class Cursor:
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def execute(self,*args):raise error
    class Connection:
        def cursor(self):return Cursor()
    @contextmanager
    def connect(action):
        assert action=='load_active_auxiliaries'
        if phase=='connect':raise error
        yield Connection()
    monkeypatch.setattr(execution,'_load_connection',connect)
    with pytest.raises(execution.RootlineExecutionStoreUnavailable) as caught:
        execution.rootline_irrigation_execution_store('load_active_auxiliaries',None)
    assert caught.value.__cause__ is error
    assert exception_failure(caught.value)=={'error_type':'RootlineExecutionStoreUnavailable','store_action':'load_active_auxiliaries',**expected,
        **({'read_stage':'connection_setup'} if phase=='connect' else {})}
    assert 'private' not in json.dumps(exception_failure(caught.value))

@pytest.mark.parametrize('kind',['wrapped','cycle','malformed','unknown'])
def test_inventory_failure_survives_scheduler_without_enabling_commands(kind):
    calls=[]
    def store(action,payload):
        calls.append(action)
        # Mandatory owned-device inventory is not subject to optional cycle expiry.
        assert work_deadline() is None
        if action=='load_active_auxiliaries':
            if kind=='wrapped':
                exc=execution.RootlineExecutionStoreUnavailable(action)
                exc.failure_diagnostics={'cause_type':'QueryCanceled','sqlstate':'57014','secret':'must not leak'}
                raise exc
            if kind=='cycle':
                from modules.telemetry.rootline_cycle_budget import RootlineCycleDeadlineExceeded
                raise RootlineCycleDeadlineExceeded('private arbitrary text')
            if kind=='malformed':return None
            class SensitiveCustomError(Exception):pass
            raise SensitiveCustomError('private arbitrary text')
        assert action=='load_active_borehole'
        return None
    class Transport:
        def __getattr__(self,name):pytest.fail('No hardware/provider access permitted: '+name)
    with cycle_budget(1):
        result=managed._supervise_owned_devices(store=store,transport=Transport(),energy_reader=None,
            borehole_safety_reader=None,clock=lambda:datetime(2026,11,26,tzinfo=timezone.utc))
    assert calls==['load_active_auxiliaries','load_active_borehole']
    assert result['auxiliary_inventory_proven'] is False and result['borehole_inventory_proven'] is True
    row=result['outcomes'][0]
    assert row['status']=='auxiliary_inventory_unproven' and row['success'] is False and row['blocks_bc'] is True
    projected=_managed_outcomes({'outcomes':result['outcomes']})[-1]['current_failure']
    assert projected['store_action']=='load_active_auxiliaries'
    assert projected['error_type']=={'wrapped':'RootlineExecutionStoreUnavailable','cycle':'RootlineCycleDeadlineExceeded','malformed':'RootlineExecutionStoreUnavailable','unknown':'UnknownError'}[kind]
    if kind=='wrapped':assert projected['cause_type']=='QueryCanceled' and projected['sqlstate']=='57014'
    assert 'private' not in json.dumps(result) and 'secret' not in json.dumps(result)


@pytest.mark.parametrize("hostile", [False, True])
def test_autonomous_active_load_preserves_hold_and_sanitized_diagnostics(monkeypatch, hostile):
    from modules.telemetry import rootline_execution_runtime as runtime
    calls = []
    error = execution.RootlineExecutionStoreUnavailable("load_active")
    if hostile:
        class Hostile(execution.RootlineExecutionStoreUnavailable):
            @property
            def failure_diagnostics(self): raise RuntimeError("private metadata")
        error = Hostile("load_active")
    else:
        error.failure_diagnostics = {"cause_type": "QueryCanceled", "sqlstate": "57014",
            "query_elapsed_ms": 3001, "statement_timeout_ms": 3000, "secret": "private SQL"}
    def store(action, payload):
        calls.append(action)
        assert action == "load_active"
        raise error
    monkeypatch.setattr(runtime, "_attach_controller_availability", lambda *a: None)
    result = runtime.run_rootline_execution_cycle(notify=lambda *a, **k: pytest.fail("no notice"),
        environ={}, store=store, token_store=object(), transport=object(),
        evidence_loader=lambda **k: pytest.fail("no optional read"),
        now=datetime(2026,12,3,tzinfo=timezone.utc))
    assert calls == ["load_active"]
    assert result["status"] == "execution_store_degraded_hold"
    assert result["autonomous_on_enabled"] is False and result["durable_execution_truth_loaded"] is False
    assert result["current_segment_consumed"] is False and result["degraded"] is True
    if not hostile:
        assert result["irrigation_failure"]["store_action"] == "load_active"
        assert result["irrigation_failure"]["sqlstate"] == "57014"
        assert result["irrigation_failure"]["statement_timeout_ms"] == 3000
    assert "private" not in json.dumps(result)
    from modules.oom_sakkie import automatic_reassessment_scheduler as scheduler
    records = {}
    def schedule_store(action, identity, body):
        if action == "load_latest_outcome": return {}
        if action == "load_schedule": return records.get(identity)
        assert action in {"claim_schedule", "record_outcome"}
        records[identity] = body
        return {"success": True, "created": True}
    at = datetime(2026,12,3,tzinfo=timezone.utc)
    scheduler.run_due_reassessment(payload={"scheduler_identity": scheduler.SCHEDULER_IDENTITY,
        "specialist": "ROOTLINE", "due_at": at.isoformat(), "evidence_cutoff": at.isoformat()},
        invoke=lambda: result, store=schedule_store, now=at)
    serialized = json.loads(json.dumps(next(iter(records.values()))))
    if not hostile:
        assert serialized["irrigation_failure"] == result["irrigation_failure"]
    assert serialized["hardware_commands"] == serialized["telegram_sends"] == 0
    assert "private" not in json.dumps(serialized)
