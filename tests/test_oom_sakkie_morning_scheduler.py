from datetime import datetime, timezone
import importlib
import pytest
from urllib.error import HTTPError
from concurrent.futures import ThreadPoolExecutor
from threading import Lock

from modules.oom_sakkie.farm_manager_loop import (
    Authority, Provenance, SpecialistAvailability, SpecialistResult,
    SpecialistWorkItem, WorkState)
from modules.oom_sakkie.morning_scheduler import run_synthetic_acceptance


IDENTITY = "synthetic_acceptance:ROOTLINE-SCHEDULE-TEST:20260813-A"
ENV = {"OOM_SAKKIE_DAILY_MANAGER_OWNER_USER_ID": "42",
       "OOM_SAKKIE_TELEGRAM_ALLOWED_USER_IDS": "42,43,44"}


def test_synthetic_real_plan_claims_and_delivers_once_under_concurrent_replay():
    rows = {}; lock = Lock(); sends = []
    def store(action, identity, payload):
        with lock:
            created = identity not in rows
            rows.setdefault(identity, dict(payload or {}))
        return {"success": True, "created": created}
    now = datetime(2026, 8, 13, 12, 0, tzinfo=timezone.utc)
    provenance = Provenance("rootline", "current", ("canonical_read_models",), now, 1.0)
    rootline = SpecialistResult("rootline", "current", now,
        SpecialistAvailability.AVAILABLE, work_items=(SpecialistWorkItem(
            item_id="rootline-plan", dedupe_key="rootline:daily-plan",
            domain="water_energy", title="ROOTLINE current plan", why="Current evidence",
            next_action="Hold all controls; reassess current evidence.", assignee="charl",
            state=WorkState.PLANNED, authority=Authority.ADVISORY, provenance=provenance),))
    def deliver(*args, **kwargs):
        sends.append(kwargs["mission_id"])
        return {"success": True, "telegram_message_id": "test-1",
                "telegram_sends": 1, "telegram_edits": 0}
    args = dict(environ=ENV, now=now, store=store, rootline_loader=lambda: rootline,
                deliver=deliver)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: run_synthetic_acceptance(IDENTITY, **args), range(2)))
    assert sorted(result["status"] for result in results) == [
        "synthetic_acceptance_replay_suppressed", "synthetic_acceptance_rootline_plan"]
    assert list(rows) == [IDENTITY]
    assert sends == [IDENTITY]
    assert all(result["hardware_commands"] == result["provider_control_calls"] == 0
               and result["writes_farm_data"] is False for result in results)


def test_synthetic_identity_cannot_collide_with_daily_claim():
    result = run_synthetic_acceptance("OOM-DAILY-FARM-MANAGER-2026-08-14:DELIVERY",
                                      environ=ENV)
    assert result["status"] == "synthetic_acceptance_invalid"
    assert result["telegram_sends"] == result["telegram_edits"] == 0


def test_scheduler_route_requires_strong_bearer_and_dispatches_synthetic(monkeypatch):
    import modules.oom_sakkie.routes as routes
    from flask import Flask
    app = Flask(__name__)
    app.register_blueprint(routes.oom_sakkie_bp, url_prefix="/api")
    monkeypatch.setenv("OOM_SAKKIE_MORNING_SCHEDULER_TOKEN", "t" * 32)
    monkeypatch.setattr(routes, "run_synthetic_acceptance", lambda identity: {
        "success": True, "status": "synthetic_acceptance_rootline_plan",
        "identity_seen": identity, "telegram_sends": 1, "telegram_edits": 0})
    client = app.test_client()
    denied = client.post("/api/oom-sakkie/management/morning-schedule", json={})
    accepted = client.post("/api/oom-sakkie/management/morning-schedule",
        headers={"Authorization": "Bearer " + "t" * 32},
        json={"synthetic_acceptance_identity": IDENTITY})
    assert denied.status_code == 403
    assert denied.get_json()["telegram_sends"] == 0
    assert accepted.status_code == 200
    assert accepted.get_json()["identity_seen"] == IDENTITY


def test_payment_recovery_route_uses_same_strong_scheduler_authority(monkeypatch):
    import modules.oom_sakkie.routes as routes
    from flask import Flask
    app = Flask(__name__)
    app.register_blueprint(routes.oom_sakkie_bp, url_prefix="/api")
    monkeypatch.setenv("OOM_SAKKIE_MORNING_SCHEDULER_TOKEN", "r" * 32)
    monkeypatch.setattr(routes, "run_payment_recovery_cycle", lambda: {
        "success": True, "status": "payment_recovery_idle",
        "worker_id": "oom-sakkie-protected-payment-recovery-v1",
        "telegram_sends": 0, "telegram_edits": 0})
    client = app.test_client()
    denied = client.post("/api/oom-sakkie/management/protected-payment-recovery")
    accepted = client.post("/api/oom-sakkie/management/protected-payment-recovery",
        headers={"Authorization": "Bearer " + "r" * 32})
    assert denied.status_code == 403
    assert accepted.status_code == 200
    assert accepted.get_json()["status"] == "payment_recovery_idle"


def _script_module(monkeypatch):
    monkeypatch.setenv("OOM_SAKKIE_MORNING_SCHEDULER_URL", "https://example.test/morning-schedule")
    monkeypatch.setenv("OOM_SAKKIE_MORNING_SCHEDULER_TOKEN", "x" * 32)
    return importlib.import_module("scripts.oom_sakkie_morning_scheduler")


def _scheduler_post(morning, calls):
    def call(url, payload):
        calls.append((url, payload))
        if url.endswith("morning-schedule"): return morning
        if url.endswith("protected-payment-recovery"): return {"status":"payment_recovery_idle"}
        if url.endswith("green-print-recovery"): return {"status":"documents_green_recovery_idle"}
        if url.endswith("general-manager-cycle"): return {"status":"general_manager_cycle_completed"}
        return {"success":True}
    return call


def test_late_provider_tick_still_invokes_morning(monkeypatch):
    module=_script_module(monkeypatch); calls=[]
    result,code=module.run_scheduler(now=datetime(2026,8,26,5,12,tzinfo=timezone.utc),
        post_fn=_scheduler_post({"success":True,"status":"daily_manager_replay_suppressed"},calls))
    assert code==0 and result["success"] is True
    assert any(url.endswith("morning-schedule") for url,_ in calls)


def test_morning_failure_propagates_to_scheduler_exit(monkeypatch):
    module=_script_module(monkeypatch); calls=[]
    result,code=module.run_scheduler(now=datetime(2026,8,26,4,46,tzinfo=timezone.utc),
        post_fn=_scheduler_post({"success":False,"status":"daily_manager_claim_unproven"},calls))
    assert code==1 and result["success"] is False


def test_manager_timeout_is_contained_without_blocking_beacon_or_morning(monkeypatch):
    module=_script_module(monkeypatch); calls=[]
    def call(url,payload):
        calls.append(url)
        if url.endswith("protected-payment-recovery"):
            return {"status":"payment_recovery_idle"}
        if url.endswith("green-print-recovery"):
            return {"status":"documents_green_recovery_idle"}
        if url.endswith("general-manager-cycle"):
            raise TimeoutError("manager exceeded bounded request window")
        if url.endswith("beacon-publication-cycle"):
            return {"success":True,"status":"beacon_publication_cycle_completed"}
        return {"success":True,"status":"daily_manager_replay_suppressed"}

    result,code=module.run_scheduler(
        now=datetime(2026,8,26,14,45,tzinfo=timezone.utc),post_fn=call)

    assert code==1 and result["success"] is False
    assert result["manager_status"]=="general_manager_cycle_request_contained"
    assert result["manager_failure_kind"]=="TimeoutError"
    assert result["beacon_publication_status"]=="beacon_publication_cycle_completed"
    assert result["morning_status"]=="daily_manager_replay_suppressed"
    assert any(url.endswith("beacon-publication-cycle") for url in calls)
    assert any(url.endswith("morning-schedule") for url in calls)
    manager_position = next(index for index,url in enumerate(calls)
                            if url.endswith("general-manager-cycle"))
    assert next(index for index,url in enumerate(calls)
                if url.endswith("beacon-publication-cycle")) < manager_position
    assert next(index for index,url in enumerate(calls)
                if url.endswith("morning-schedule")) < manager_position


def test_morning_http_error_is_not_retried_and_manager_still_runs(monkeypatch):
    module = _script_module(monkeypatch); calls = []

    def call(url, payload):
        calls.append(url)
        if url.endswith("protected-payment-recovery"):
            return {"status": "payment_recovery_idle"}
        if url.endswith("green-print-recovery"):
            return {"status": "documents_green_recovery_idle"}
        if url.endswith("beacon-publication-cycle"):
            return {"success": True, "status": "beacon_publication_cycle_completed"}
        if url.endswith("morning-schedule"):
            raise HTTPError(url, 503, "Service Unavailable", {}, None)
        if url.endswith("general-manager-cycle"):
            return {"status": "general_manager_cycle_completed"}
        raise AssertionError(url)

    result, code = module.run_scheduler(
        now=datetime(2026, 8, 26, 14, 45, tzinfo=timezone.utc), post_fn=call)

    assert code == 1 and result["success"] is False
    assert result["morning_status"] == "morning_schedule_request_contained"
    assert result["morning_failure_kind"] == "HTTPError"
    assert result["manager_status"] == "general_manager_cycle_completed"
    assert sum(url.endswith("morning-schedule") for url in calls) == 1
    assert sum(url.endswith("general-manager-cycle") for url in calls) == 1
    beacon_position = next(index for index, url in enumerate(calls)
                           if url.endswith("beacon-publication-cycle"))
    morning_position = next(index for index, url in enumerate(calls)
                            if url.endswith("morning-schedule"))
    manager_position = next(index for index, url in enumerate(calls)
                            if url.endswith("general-manager-cycle"))
    assert beacon_position < morning_position < manager_position


def test_multi_recipient_runtime_success_is_scheduler_success(monkeypatch):
    module=_script_module(monkeypatch); calls=[]
    result,code=module.run_scheduler(now=datetime(2026,8,26,5,12,tzinfo=timezone.utc),
        post_fn=_scheduler_post({"success":True,
            "status":"morning_runtime_recipients_projected"},calls))
    assert code==0 and result["success"] is True


@pytest.mark.parametrize("failed_stage", [
    "protected-payment-recovery", "green-print-recovery", "beacon-publication-cycle"])
@pytest.mark.parametrize("failure", ["http", "timeout", "json", "non_object", "truncated", "http_truncated"])
def test_independent_lane_failure_does_not_starve_manager(monkeypatch, failed_stage, failure):
    import io
    module = _script_module(monkeypatch)
    calls = []
    ordinary = _scheduler_post({"success": True, "status": "daily_manager_replay_suppressed"}, [])

    def post(url, payload):
        calls.append(url.rsplit("/", 1)[-1])
        if url.endswith(failed_stage):
            if failure in {"truncated", "http_truncated"}:
                from http.client import IncompleteRead
                if failure == "truncated":
                    raise IncompleteRead(b"private partial response", 100)
                class TruncatedBody(io.BytesIO):
                    def read(self, *args):
                        raise IncompleteRead(b"private partial response", 100)
                raise HTTPError(url, 503, "private details", {}, TruncatedBody())
            if failure == "http":
                raise HTTPError(url, 503, "private details", {}, io.BytesIO(
                    b'{"status":"upstream_unavailable","private_data":"never log this"}'))
            if failure == "timeout":
                raise TimeoutError("ambiguous request")
            if failure == "json":
                raise ValueError("invalid JSON")
            return []
        return ordinary(url, payload)

    result, code = module.run_scheduler(
        now=datetime(2026, 9, 21, 10, 0, tzinfo=timezone.utc), post_fn=post)
    assert code == 1 and result["success"] is False
    assert calls.count("general-manager-cycle") == 1
    assert calls.count(failed_stage) == 1
    assert len(calls) == 5
    assert result["manager_status"] == "general_manager_cycle_completed"
    assert result["request_failures"][0]["provider_effects_unknown"] is True
    assert "private" not in str(result)
    if failure == "http":
        assert result["request_failures"][0]["http_status"] == 503
        assert result["request_failures"][0]["response_status"] == "upstream_unavailable"


@pytest.mark.parametrize("now,invoked", [
    (datetime(2026, 9, 21, 21, 59, tzinfo=timezone.utc), True),
    (datetime(2026, 9, 21, 22, 0, tzinfo=timezone.utc), False),
    (datetime(2026, 9, 22, 0, 0, tzinfo=timezone.utc), False),
    (datetime(2026, 9, 22, 4, 44, tzinfo=timezone.utc), False),
    (datetime(2026, 9, 22, 4, 45, tzinfo=timezone.utc), True),
])
def test_morning_gate_uses_sast_date_boundary(monkeypatch, now, invoked):
    module = _script_module(monkeypatch)
    monkeypatch.setattr(module, "synthetic", "")
    calls = []
    result, code = module.run_scheduler(now=now, post_fn=_scheduler_post(
        {"success": True, "status": "daily_manager_unchanged_silent"}, calls))
    assert code == 0 and result["success"] is True
    assert sum(url.endswith("morning-schedule") for url, _ in calls) == int(invoked)
    assert sum(url.endswith("general-manager-cycle") for url, _ in calls) == 1


def test_explicit_synthetic_schedule_still_runs_before_morning(monkeypatch):
    module = _script_module(monkeypatch)
    monkeypatch.setattr(module, "synthetic", "synthetic_acceptance:LOCAL-ONLY")
    calls = []
    module.run_scheduler(now=datetime(2026, 9, 21, 22, 0, tzinfo=timezone.utc),
        post_fn=_scheduler_post({"success": True, "status": "morning_runtime_not_due"}, calls))
    morning = [(url, body) for url, body in calls if url.endswith("morning-schedule")]
    assert len(morning) == 1
    assert morning[0][1] == {"synthetic_acceptance_identity": "synthetic_acceptance:LOCAL-ONLY"}


@pytest.mark.parametrize("status", ["morning_runtime_not_due", "daily_manager_not_due",
                                    "daily_manager_internal_work_silent"])
@pytest.mark.parametrize("success", [True, False])
def test_proven_silent_morning_status_requires_true_success(monkeypatch, status, success):
    module = _script_module(monkeypatch)
    result, code = module.run_scheduler(now=datetime(2026, 9, 22, 5, 0, tzinfo=timezone.utc),
        post_fn=_scheduler_post({"success": success, "status": status}, []))
    assert code == (0 if success else 1)
    assert result["success"] is success


@pytest.mark.parametrize("transport", ["http503", "body_false", "contradictory_success"])
def test_morning_recipient_failures_stay_failed_and_emit_only_safe_diagnostics(monkeypatch, transport):
    import io, json
    module = _script_module(monkeypatch)
    calls = []
    body = {"success": transport == "contradictory_success",
        "status": "morning_runtime_recipients_projected",
        "recipient_results": [
            {"success": True, "status": "daily_manager_unchanged_silent",
             "owner_user_id": "private-owner", "answer": "private message"},
            {"success": False, "status": "daily_manager_delivery_ambiguous",
             "failure_class": "ValueError", "failure_kind": "private exception text",
             "delivery_failure_reason": "brief_replacement_generation_binding_conflict",
             "owner_user_id": "private-owner", "chat_id": "private-chat", "answer": "private message"},
            {"success": False, "status": "private unstructured body", "failure_class": "private\ntrace",
             "delivery_failure_reason": "private unstructured reason"},
        ], "private_data": "private body"}
    ordinary = _scheduler_post({"success": True, "status": "daily_manager_presented"}, [])
    error_body = io.BytesIO(json.dumps(body).encode())
    def post(url, payload):
        calls.append(url)
        if url.endswith("morning-schedule"):
            if transport == "http503":
                raise HTTPError(url, 503, "private reason", {}, error_body)
            return body
        return ordinary(url, payload)
    result, code = module.run_scheduler(now=datetime(2026, 9, 22, 5, 0, tzinfo=timezone.utc), post_fn=post)
    assert code == 1 and result["success"] is False
    assert result["morning_recipient_failures"] == [
        {"recipient_index": 2, "success": False, "status": "daily_manager_delivery_ambiguous",
         "delivery_failure_reason": "brief_replacement_generation_binding_conflict",
         "failure_class": "ValueError"},
        {"recipient_index": 3, "success": False}]
    assert "private" not in json.dumps(result)
    assert sum(url.endswith("morning-schedule") for url in calls) == 1
    assert sum(url.endswith("general-manager-cycle") for url in calls) == 1
    if transport == "http503":
        assert result["request_failures"][0]["http_status"] == 503
        assert result["request_failures"][0]["recipient_failures"] == result["morning_recipient_failures"]
        assert error_body.closed


def test_morning_recipient_diagnostics_are_bounded_and_validate_field_types(monkeypatch):
    module = _script_module(monkeypatch)
    body = {"success": False, "status": "morning_runtime_recipients_projected",
        "recipient_results": [{"success": False, "status": "x" * 121,
            "failure_kind": {"private": "object"}, "failure_class": 123}] * 20}
    result, code = module.run_scheduler(now=datetime(2026, 9, 22, 5, 0, tzinfo=timezone.utc),
        post_fn=_scheduler_post(body, []))
    assert code == 1
    assert result["morning_recipient_failures"] == [
        {"recipient_index": index, "success": False} for index in range(1, 9)]


# Manager HTTPError diagnostics: real scheduler/post path, synthetic opener only.
_MANAGER_DIAGNOSTIC_CYCLE = "OOM-MANAGER-CYCLE-20261229T083001123456Z-" + "ABCDEF0123456789" * 2
_MANAGER_DIAGNOSTIC_NOW = datetime(2026, 12, 29, 8, 30, tzinfo=timezone.utc)


class _ManagerDiagnosticBody:
    def __init__(self, raw=b"", error=None):
        import io
        self.stream = io.BytesIO(raw)
        self.error = error
        self.read_sizes = []
        self.close_calls = 0

    def read(self, size=-1):
        self.read_sizes.append(size)
        if self.error is not None:
            raise self.error
        return self.stream.read(size)

    def close(self):
        self.close_calls += 1
        self.stream.close()

    @property
    def closed(self):
        return self.stream.closed


def _run_manager_diagnostic(monkeypatch, raw, *, headers=None, read_error=None,
                            failed_stage="general-manager-cycle"):
    import io, json
    module = _script_module(monkeypatch)
    monkeypatch.setattr(module, "synthetic", "")
    stream = _ManagerDiagnosticBody(raw, read_error)
    error = HTTPError(module.url.rsplit("/", 1)[0] + "/" + failed_stage,
        503, "PRIVATE_REASON_SENTINEL", {} if headers is None else headers, stream)
    error_close = error.close
    close_calls = []
    def close_once():
        close_calls.append(True)
        return error_close()
    error.close = close_once
    calls = []

    class Response(io.BytesIO):
        def __enter__(self):
            return self
        def __exit__(self, *unused):
            self.close()

    def opener(request, timeout):
        stage = request.full_url.rsplit("/", 1)[-1]
        calls.append({"url": request.full_url, "method": request.get_method(),
            "headers": dict(request.header_items()), "payload": json.loads(request.data),
            "timeout": timeout})
        if stage == failed_stage:
            raise error
        statuses = {"protected-payment-recovery": "payment_recovery_idle",
            "green-print-recovery": "documents_green_recovery_idle",
            "beacon-publication-cycle": "beacon_publication_cycle_completed",
            "morning-schedule": "daily_manager_replay_suppressed",
            "general-manager-cycle": "general_manager_cycle_completed"}
        return Response(json.dumps({"success": True, "status": statuses[stage]}).encode())

    monkeypatch.setattr(module.urllib.request, "urlopen", opener)
    result, code = module.run_scheduler(now=_MANAGER_DIAGNOSTIC_NOW)
    assert len(calls) == 5
    assert [c["url"].rsplit("/", 1)[-1] for c in calls] == [
        "protected-payment-recovery", "green-print-recovery", "beacon-publication-cycle",
        "morning-schedule", "general-manager-cycle"]
    assert all(c["method"] == "POST" and c["payload"] == {} for c in calls)
    assert all(c["url"].startswith("https://example.test/") for c in calls)
    assert all(c["headers"].get("Authorization") == "Bearer " + "x" * 32 for c in calls)
    assert [c["timeout"] for c in calls] == [120, 120, 120, 120, 90]
    assert code == 1 and result["success"] is False
    assert stream.read_sizes == [4096] and close_calls == [True] and stream.closed
    failure = next(f for f in result["request_failures"]
                   if f["stage"] == failed_stage.replace("-", "_"))
    assert failure["http_status"] == 503 and failure["failure_kind"] == "HTTPError"
    assert failure["provider_effects_unknown"] is True
    assert "PRIVATE" not in json.dumps(result)
    return result, failure


@pytest.mark.parametrize("fatal", [False, True])
def test_manager_http_error_preserves_real_cycle_diagnostics_without_success_upgrade(monkeypatch, fatal):
    import json
    body = {"success": False, "status": ("general_manager_cycle_failed" if fatal else
        "general_manager_cycle_deadline_contained"), "cycle_id": _MANAGER_DIAGNOSTIC_CYCLE,
        "failure_kind": "QueryCanceled", "brain_guard": {"PRIVATE": "PRIVATE_BRAIN"},
        "case_results": [{"answer": "PRIVATE_CASE"}], "private_data": "PRIVATE_BODY",
        "sqlstate": "PRIVATE_SQLSTATE", "token": "PRIVATE_TOKEN"}
    if not fatal:
        body["processing_timings_ms"] = {"source_collection": 123.25,
            "reconciliation_and_claim": 456, "dispatch": 789.5, "PRIVATE_EXTRA": 1}
    result, f = _run_manager_diagnostic(monkeypatch, json.dumps(body).encode(),
        headers={"Rndr-Id": "ab12cd34-5678-90ef"})
    assert result["manager_status"] == "general_manager_cycle_request_contained"
    assert result["manager_failure_kind"] == "HTTPError"
    assert result["manager_cycle_id"] is None
    assert f["response_status"] == body["status"]
    assert f["response_cycle_id"] == _MANAGER_DIAGNOSTIC_CYCLE
    assert f["response_failure_kind"] == "QueryCanceled"
    assert f["response_request_id"] == "ab12cd34-5678-90ef"
    assert f["response_body_read"] == "returned" and f["response_body_json"] == "object"
    assert f["response_body_bytes"] == len(json.dumps(body).encode())
    assert f["response_body_limit_reached"] is False
    if fatal:
        assert "response_processing_timings_ms" not in f
    else:
        assert f["response_processing_timings_ms"] == {"source_collection": 123.25,
            "reconciliation_and_claim": 456, "dispatch": 789.5}
    assert set(f) <= {"stage", "failure_kind", "provider_effects_unknown", "http_status",
        "response_status", "response_cycle_id", "response_failure_kind", "response_request_id",
        "response_body_read", "response_body_json", "response_body_bytes",
        "response_body_limit_reached", "response_processing_timings_ms"}


@pytest.mark.parametrize("raw,state", [
    (b"", "empty"), (b"not JSON PRIVATE_BODY", "invalid"),
    (b'"PRIVATE_STRING"', "non_object"), (b"[]", "non_object"),
    (b"null", "non_object"), (b"42", "non_object"), (b"\xff", "invalid")])
def test_manager_http_error_classifies_body_without_retaining_it(monkeypatch, raw, state):
    _, f = _run_manager_diagnostic(monkeypatch, raw)
    assert f["response_body_read"] == "returned"
    assert f["response_body_bytes"] == len(raw)
    assert f["response_body_json"] == state
    assert f["response_body_limit_reached"] is False
    assert "response_status" not in f and "response_cycle_id" not in f


@pytest.mark.parametrize("valid_json", [False, True])
def test_manager_body_limit_is_not_a_truncation_claim(monkeypatch, valid_json):
    payload = b'{"status":"general_manager_cycle_failed"}'
    raw = payload + b" " * (4096 - len(payload)) if valid_json else b"x" * 5000
    _, f = _run_manager_diagnostic(monkeypatch, raw)
    assert f["response_body_bytes"] == 4096 and f["response_body_limit_reached"] is True
    assert f["response_body_json"] == ("object" if valid_json else "invalid")
    assert "truncated" not in str(f).lower()


@pytest.mark.parametrize("failure", ["incomplete", "timeout"])
def test_manager_http_error_body_read_failure_is_safe_and_closed(monkeypatch, failure):
    from http.client import IncompleteRead
    error = IncompleteRead(b"PRIVATE_PARTIAL", 200) if failure == "incomplete" else TimeoutError("PRIVATE_TIMEOUT")
    _, f = _run_manager_diagnostic(monkeypatch, b"", read_error=error,
        headers={"Rndr-Id": "ab12cd34-5678-90ef"})
    assert f["response_body_read"] == "error" and f["response_body_json"] == "unavailable"
    assert "response_body_bytes" not in f and "response_body_limit_reached" not in f
    assert f["response_request_id"] == "ab12cd34-5678-90ef"


@pytest.mark.parametrize("headers", [None, {}, {"Rndr-Id": None}, {"Rndr-Id": []},
    {"Rndr-Id": ""}, {"Rndr-Id": "x" * 129}, {"Rndr-Id": "PRIVATE SPACE"},
    {"Rndr-Id": "PRIVATE\r\nHEADER"}, {"Rndr-Id": "caf\u00e9"}])
def test_manager_request_id_is_bounded_ascii_opaque_metadata(monkeypatch, headers):
    _, f = _run_manager_diagnostic(monkeypatch, b"{}", headers=headers)
    assert "response_request_id" not in f and f["response_body_json"] == "object"


def test_manager_header_accessor_failure_never_prevents_body_read(monkeypatch):
    class BrokenHeaders:
        def get(self, key):
            raise RuntimeError("PRIVATE_HEADER_EXCEPTION")
    _, f = _run_manager_diagnostic(monkeypatch, b'{"status":"general_manager_cycle_failed"}',
        headers=BrokenHeaders())
    assert f["response_status"] == "general_manager_cycle_failed"
    assert "response_request_id" not in f


@pytest.mark.parametrize("updates", [
    {}, {"status": None}, {"status": "PRIVATE status"}, {"status": "x" * 121},
    {"status": 123}, {"cycle_id": "PRIVATE_CYCLE"},
    {"cycle_id": _MANAGER_DIAGNOSTIC_CYCLE.lower()},
    {"cycle_id": "OOM-MANAGER-CYCLE-20261229T083001Z-" + "A" * 32},
    {"cycle_id": _MANAGER_DIAGNOSTIC_CYCLE + "PRIVATE"},
    {"failure_kind": "PRIVATE exception text"}, {"failure_kind": ["PRIVATE"]},
    {"failure_kind": "x" * 65}])
def test_manager_response_metadata_does_not_copy_invalid_or_missing_fields(monkeypatch, updates):
    import json
    _, f = _run_manager_diagnostic(monkeypatch, json.dumps(updates).encode())
    assert "response_status" not in f and "response_cycle_id" not in f
    assert "response_failure_kind" not in f


@pytest.mark.parametrize("value", [-1, True, False, None, "12", {}, [], float("nan"),
    float("inf"), float("-inf"), 3600001, 10 ** 100])
def test_manager_timing_fields_refuse_nonfinite_negative_boolean_and_oversized_values(monkeypatch, value):
    import json
    _, f = _run_manager_diagnostic(monkeypatch, json.dumps({"processing_timings_ms": {
        "source_collection": value, "reconciliation_and_claim": 0, "dispatch": 2.5,
        "collection": 5, "PRIVATE_TIMING": 6}}).encode())
    assert f["response_processing_timings_ms"] == {"reconciliation_and_claim": 0, "dispatch": 2.5}


@pytest.mark.parametrize("body", [{"processing_timings_ms": []},
    {"processing_timings_ms": "PRIVATE"}, {"processing_timings_ms": {}},
    {"processing_timings_ms": {"collection": 1, "PRIVATE": 2}}])
def test_manager_timings_require_actual_response_keys(monkeypatch, body):
    import json
    _, f = _run_manager_diagnostic(monkeypatch, json.dumps(body).encode())
    assert "response_processing_timings_ms" not in f


def test_manager_only_diagnostics_do_not_expand_other_http_error_stages(monkeypatch):
    import json
    body = {"status": "upstream_unavailable", "cycle_id": _MANAGER_DIAGNOSTIC_CYCLE,
        "failure_kind": "QueryCanceled", "processing_timings_ms": {"dispatch": 1}}
    result, f = _run_manager_diagnostic(monkeypatch, json.dumps(body).encode(),
        headers={"Rndr-Id": "ab12cd34-5678-90ef"}, failed_stage="beacon-publication-cycle")
    assert set(f) == {"stage", "failure_kind", "provider_effects_unknown", "http_status", "response_status"}
    assert result["manager_status"] == "general_manager_cycle_completed"
