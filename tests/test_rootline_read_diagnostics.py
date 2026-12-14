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

# Generic measured SQL attribution uses public module seams only. These tests
# create no connection, read no parameter object and require no runtime paths.
import hashlib
from types import SimpleNamespace
import pytest


@pytest.fixture
def measured_sql_exception():
    def make(primary="canceling statement due to statement timeout", sqlstate="57014"):
        # The exception is synthetic; no real driver or server is invoked.
        cls = type("QueryCanceled", (Exception,), {})
        exc = cls("SECRET arbitrary driver message")
        exc.sqlstate = sqlstate
        exc.diag = SimpleNamespace(message_primary=primary)
        return exc
    return make


@pytest.fixture
def measured_sql_call(monkeypatch):
    from modules.oom_sakkie import bounded_postgres_read as bounded
    def run(statement, params, *, exc=None, result=None):
        calls = []
        class Cursor:
            def execute(self, actual_statement, actual_params, **kwargs):
                calls.append((actual_statement, actual_params, kwargs))
                if exc is not None:
                    raise exc
                return result
        ticks = iter((0.0, 3.12))
        monkeypatch.setattr(bounded, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
        cursor = bounded._CycleBudgetCursor(Cursor(), deadline=10.0)
        if exc is not None:
            with pytest.raises(type(exc)) as caught:
                cursor._execute_measured(statement, params, 3000, prepare=False)
            assert caught.value is exc
        else:
            assert cursor._execute_measured(statement, params, 3000, prepare=False) is result
        assert len(calls) == 1
        assert calls[0][0] is statement and calls[0][1] is params
        assert calls[0][2] == {"prepare": False}
    return run


def test_measured_sql_failure_survives_public_gateway_sanitizer(measured_sql_exception, measured_sql_call):
    from modules.telemetry.rootline_failure_diagnostics import exception_failure
    statement = "select item from synthetic_table where identity=%s"
    exc = measured_sql_exception()
    cause = RuntimeError("SECRET cause")
    exc.__cause__ = cause
    measured_sql_call(statement, object(), exc=exc)
    value = exception_failure(exc)
    assert value == {"error_type": "QueryCanceled", "query_elapsed_ms": 3120,
        "statement_timeout_ms": 3000, "statement_sha256": hashlib.sha256(statement.encode("utf-8")).hexdigest(),
        "cancellation_mechanism": "statement_timeout"}
    assert exc.__cause__ is cause
    assert "synthetic_table" not in str(value) and "SECRET" not in str(value)


def test_measured_sql_preserves_valid_prior_attribution_but_refreshes_measurements(measured_sql_exception, measured_sql_call):
    from modules.telemetry.rootline_failure_diagnostics import exception_failure
    prior_hash = "a" * 64
    exc = measured_sql_exception("SECRET unknown primary")
    exc.failure_diagnostics = {"statement_sha256": prior_hash, "cancellation_mechanism": "user_request",
        "store_action": "load_active_borehole", "read_stage": "candidate", "sqlstate": "57014",
        "query_elapsed_ms": 1, "statement_timeout_ms": 2, "password": "SECRET"}
    measured_sql_call("select different_statement", object(), exc=exc)
    value = exception_failure(exc)
    assert value["statement_sha256"] == prior_hash
    assert value["cancellation_mechanism"] == "user_request"
    assert value["store_action"] == "load_active_borehole" and value["read_stage"] == "candidate"
    assert value["sqlstate"] == "57014"
    assert value["query_elapsed_ms"] == 3120 and value["statement_timeout_ms"] == 3000
    assert "SECRET" not in str(value)


@pytest.mark.parametrize("primary, state, expected", [
    ("canceling statement due to statement timeout", "57014", "statement_timeout"),
    ("canceling statement due to user request", "57014", "user_request"),
    ("canceling statement due to statement timeout SECRET", "57014", "unknown"),
    ("CANCELING STATEMENT DUE TO STATEMENT TIMEOUT", "57014", "unknown"),
    (None, "57014", "unknown"),
    ("canceling statement due to statement timeout", "55P03", None),
    ("canceling statement due to statement timeout", None, None),
])
def test_measured_sql_mechanism_requires_exact_primary_and_state(measured_sql_exception, primary, state, expected):
    from modules.telemetry.rootline_failure_diagnostics import sql_failure_attribution
    value = sql_failure_attribution("select %s", measured_sql_exception(primary, state))
    assert value.get("cancellation_mechanism") == expected
    assert "SECRET" not in str(value)


@pytest.mark.parametrize("kind", ["opaque", "bytes", "str_subclass", "unencodable"])
def test_measured_sql_never_renders_unsupported_sql_or_parameters(measured_sql_exception, measured_sql_call, kind):
    class Opaque:
        def __str__(self): raise AssertionError("must not render parameters or SQL")
        def __repr__(self): raise AssertionError("must not render parameters or SQL")
        def as_string(self, *args): raise AssertionError("must not render SQL")
    class Derived(str):
        def encode(self, *args, **kwargs): raise AssertionError("must reject str subclass")
    statement = {"opaque": Opaque(), "bytes": b"select %s", "str_subclass": Derived("select %s"),
        "unencodable": "select \ud800"}[kind]
    exc = measured_sql_exception()
    measured_sql_call(statement, Opaque(), exc=exc)
    assert "statement_sha256" not in exc.failure_diagnostics
    assert exc.failure_diagnostics["query_elapsed_ms"] == 3120


def test_measured_sql_invalid_prior_attribution_does_not_override_fresh_value(measured_sql_exception, measured_sql_call):
    statement = "select %s"
    exc = measured_sql_exception()
    exc.failure_diagnostics = {"statement_sha256": "SECRET", "cancellation_mechanism": "SECRET"}
    measured_sql_call(statement, object(), exc=exc)
    assert exc.failure_diagnostics["statement_sha256"] == hashlib.sha256(statement.encode()).hexdigest()
    assert exc.failure_diagnostics["cancellation_mechanism"] == "statement_timeout"


@pytest.mark.parametrize("failure_kind", ["attribution", "assignment", "driver_diag"])
def test_measured_sql_diagnostic_failure_keeps_original_exception(monkeypatch, measured_sql_exception, measured_sql_call, failure_kind):
    from modules.telemetry import rootline_failure_diagnostics as diagnostics
    exc = measured_sql_exception()
    if failure_kind == "attribution":
        monkeypatch.setattr(diagnostics, "sql_failure_attribution",
            lambda *args: (_ for _ in ()).throw(RuntimeError("SECRET attribution")))
    elif failure_kind == "assignment":
        class Frozen(Exception):
            @property
            def failure_diagnostics(self): return None
            @failure_diagnostics.setter
            def failure_diagnostics(self, value): raise RuntimeError("SECRET assignment")
        exc = Frozen("original")
    else:
        class Broken(Exception):
            sqlstate = "57014"
            @property
            def diag(self): raise RuntimeError("SECRET driver diagnostic")
        exc = Broken("original")
    cause = RuntimeError("SECRET original cause")
    exc.__cause__ = cause
    measured_sql_call("select %s", object(), exc=exc)
    assert exc.__cause__ is cause


def test_measured_sql_success_does_not_compute_attribution(monkeypatch, measured_sql_call):
    from modules.telemetry import rootline_failure_diagnostics as diagnostics
    monkeypatch.setattr(diagnostics, "sql_failure_attribution",
        lambda *args: (_ for _ in ()).throw(AssertionError("success must not compute attribution")))
    measured_sql_call("select %s", object(), result=object())


def test_measured_sql_new_fields_are_finite_at_durable_boundary():
    from modules.telemetry.rootline_failure_diagnostics import sanitize_failure
    assert sanitize_failure({"statement_sha256": "a" * 64, "cancellation_mechanism": "unknown"}) == {
        "statement_sha256": "a" * 64, "cancellation_mechanism": "unknown"}
    for value in ("A" * 64, "a" * 63, True, "SECRET", None):
        assert "statement_sha256" not in sanitize_failure({"statement_sha256": value})
    for value in ("SECRET", "statement_timeout SECRET", True, None):
        assert "cancellation_mechanism" not in sanitize_failure({"cancellation_mechanism": value})
