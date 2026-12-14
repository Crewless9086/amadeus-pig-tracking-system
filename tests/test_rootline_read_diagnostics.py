"""Finite diagnostics survive the real inventory and scheduled gateway boundaries."""
import json
from contextlib import nullcontext
import pytest
from psycopg.errors import QueryCanceled
from modules.telemetry import rootline_irrigation_execution_store as es
from modules.telemetry.rootline_failure_diagnostics import exception_failure, sanitize_failure


def failure():
    exc = QueryCanceled("SECRET SQL and password must not escape")
    exc.failure_diagnostics = {"statement_timeout_ms": 731, "query_elapsed_ms": 742,
        "password": "SECRET", "query": "SECRET", "read_stage": "untrusted"}
    return exc


@pytest.mark.parametrize("stage", ["connection_setup", "candidate", "idle", "full_fallback"])
@pytest.mark.parametrize("at_fetch", [False, True])
def test_inventory_preserves_original_error_and_finite_timing(monkeypatch, stage, at_fetch):
    exc = failure()
    class Cursor:
        statement = None
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def execute(self, statement, params):
            self.statement = statement
            current = "candidate" if statement == es._BOREHOLE_CANDIDATE_SQL else "idle" if statement == es._BOREHOLE_IDLE_SQL else "full_fallback"
            self.fail = current == stage
            if self.fail and not at_fetch: raise exc
        def fetchall(self):
            if self.fail and at_fetch: raise exc
            return [(True, {"action": "record_borehole_completed", "execution_id": "SYNTHETIC"})] if stage == "idle" else []
    class Connection:
        def cursor(self): return Cursor()
    def connect(action):
        if stage == "connection_setup": raise exc
        return nullcontext(Connection())
    monkeypatch.setattr(es, "_load_connection", connect)
    monkeypatch.setattr(es, "_active_borehole", lambda rows: None)
    with pytest.raises(es.RootlineExecutionStoreUnavailable) as raised:
        es._load("load_active_borehole", None)
    assert raised.value.__cause__ is exc
    result = exception_failure(raised.value)
    assert result == {"statement_timeout_ms": 731, "query_elapsed_ms": 742,
        "read_stage": stage, "cause_type": "QueryCanceled", "sqlstate": "57014",
        "error_type": "RootlineExecutionStoreUnavailable", "store_action": "load_active_borehole"}
    assert "SECRET" not in json.dumps(result)


def test_non_database_failure_retains_original_class(monkeypatch):
    exc = ValueError("SECRET")
    monkeypatch.setattr(es, "_load_connection", lambda action: (_ for _ in ()).throw(exc))
    with pytest.raises(ValueError) as raised: es._load("load_active_borehole", None)
    assert raised.value is exc


def test_unbounded_or_unregistered_diagnostics_are_rejected():
    assert sanitize_failure({"read_stage": "SECRET", "statement_timeout_ms": True,
        "query_elapsed_ms": -1, "query": "SECRET"}) == {}


def test_scheduled_managed_failure_keeps_diagnostics_and_containment():
    from tests.test_rootline_active_supervision import gateway, ExecutionStore, Transport, ScheduleStore, current
    schedules = ScheduleStore()
    def managed(**kwargs):
        wrapped = es.RootlineExecutionStoreUnavailable("load_active_borehole")
        wrapped.failure_diagnostics = {"cause_type": "QueryCanceled", "sqlstate": "57014",
            "statement_timeout_ms": 731, "query_elapsed_ms": 742, "read_stage": "candidate", "query": "SECRET"}
        raise wrapped
    value, status, starts, messages = gateway(ExecutionStore(), Transport(), schedules=schedules,
        specialist_loader=current, managed_device_cycle=managed)
    assert status == 202 and not starts
    assert value["managed_device_status"] == "managed_supervision_unproven"
    outcome = schedules.rows[value["schedule_identity"] + ":outcome"]
    assert outcome["provider_effects_unknown"] is True
    failed = next(row for row in outcome["managed_device_outcomes"] if row["status"] == "managed_supervision_unproven")
    assert failed["current_failure"]["read_stage"] == "candidate"
    assert failed["current_failure"]["statement_timeout_ms"] == 731
    assert failed["current_failure"]["store_action"] == "load_active_borehole"
    assert "SECRET" not in json.dumps(failed)


@pytest.mark.parametrize("reject_read", [True, False])
def test_query_diagnostic_attachment_cannot_replace_original_error(reject_read):
    class MetadataFailure(ValueError):
        @property
        def failure_diagnostics(self):
            if reject_read: raise RuntimeError("SECRET")
            return {}
        @failure_diagnostics.setter
        def failure_diagnostics(self, value): raise RuntimeError("SECRET")
    exc = MetadataFailure("original")
    class Cursor:
        def execute(self, *args): raise exc
    with pytest.raises(MetadataFailure) as caught:
        es._borehole_inventory_query(Cursor(), "synthetic", (), stage="candidate")
    assert caught.value is exc


def test_gateway_bad_exception_metadata_still_contains():
    from tests.test_rootline_active_supervision import gateway, ExecutionStore, Transport, current
    class BrokenMetadata(RuntimeError):
        @property
        def failure_diagnostics(self): raise ValueError("SECRET")
    def managed(**kwargs): raise BrokenMetadata("SECRET")
    value, status, starts, messages = gateway(ExecutionStore(), Transport(),
        specialist_loader=current, managed_device_cycle=managed)
    assert status == 202 and not starts
    assert value["managed_device_status"] == "managed_supervision_unproven"
    assert value["provider_effects_unknown"] is True



def test_raw_safety_candidate_failure_measures_without_extra_sql(monkeypatch):
    from types import SimpleNamespace
    exc = QueryCanceled("SECRET SQL and password must not escape")
    calls = []
    class Cursor:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def execute(self, statement, params): calls.append((statement, params)); raise exc
        def fetchall(self): raise AssertionError("failed execute must not fetch or requery")
    class Connection:
        def cursor(self): return Cursor()
    readings = iter((100.0, 100.75))
    monkeypatch.setattr(es, "time", SimpleNamespace(monotonic=lambda: next(readings)))
    monkeypatch.setattr(es, "_load_connection", lambda action: nullcontext(Connection()))
    with pytest.raises(es.RootlineExecutionStoreUnavailable) as raised:
        es._load("load_active_borehole", None)
    assert raised.value.__cause__ is exc
    result = exception_failure(raised.value)
    assert result == {"query_elapsed_ms": 750, "read_stage": "candidate",
        "cause_type": "QueryCanceled", "sqlstate": "57014",
        "error_type": "RootlineExecutionStoreUnavailable", "store_action": "load_active_borehole"}
    assert calls == [(es._BOREHOLE_CANDIDATE_SQL, (es.EVENT_SOURCE, sorted(es._BOREHOLE_STATE_ACTIONS)))]
    assert "statement_timeout_ms" not in result and "SECRET" not in json.dumps(result)


def test_existing_query_measurements_survive_diagnostic_clock_failure(monkeypatch):
    from types import SimpleNamespace
    exc = failure()
    calls = []
    class Cursor:
        def execute(self, statement, params): calls.append((statement, params)); raise exc
        def fetchall(self): raise AssertionError("no fetch after execute failure")
    def unavailable_clock(): raise RuntimeError("SECRET diagnostic clock unavailable")
    monkeypatch.setattr(es, "time", SimpleNamespace(monotonic=unavailable_clock))
    with pytest.raises(QueryCanceled) as raised:
        es._borehole_inventory_query(Cursor(), es._BOREHOLE_CANDIDATE_SQL,
            (es.EVENT_SOURCE, sorted(es._BOREHOLE_STATE_ACTIONS)), stage="candidate")
    assert raised.value is exc
    assert exc.failure_diagnostics == {"statement_timeout_ms": 731, "query_elapsed_ms": 742,
        "read_stage": "candidate"}
    assert len(calls) == 1 and "SECRET" not in json.dumps(exc.failure_diagnostics)


def test_query_success_is_unchanged_when_diagnostic_clock_unavailable(monkeypatch):
    from types import SimpleNamespace
    rows = [(True, {"action": "mark_borehole_active", "execution_id": "SYNTHETIC"})]
    calls = []
    class Cursor:
        def execute(self, statement, params): calls.append((statement, params))
        def fetchall(self): return rows
    def unavailable_clock(): raise RuntimeError("diagnostic clock unavailable")
    monkeypatch.setattr(es, "time", SimpleNamespace(monotonic=unavailable_clock))
    assert es._borehole_inventory_query(Cursor(), es._BOREHOLE_CANDIDATE_SQL,
        (es.EVENT_SOURCE, sorted(es._BOREHOLE_STATE_ACTIONS)), stage="candidate") is rows
    assert len(calls) == 1
