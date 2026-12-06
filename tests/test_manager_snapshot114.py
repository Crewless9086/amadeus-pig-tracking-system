"""Network-free snapshot reuse and nested deadline regression contracts."""
from concurrent.futures import Future, ThreadPoolExecutor
from copy import deepcopy
from threading import Barrier
import socket
import time

import pytest

from modules.oom_sakkie import farm_manager_runtime as manager
from modules.pig_weights import mating_routes as mating
from modules.telemetry import rootline_cycle_budget as budget
from tests.test_rootline_active_supervision import (
    reports, gateway, ExecutionStore, Transport, NOW, payload,
)

REAL_HERDMASTER = manager._load_herdmaster


def complete_source():
    return {"success": True, "read_progress": {"status": "complete"},
        "allocation_inputs": {"overview_rows": [], "pig_master_rows": [],
            "weight_rows": [], "sales_rows": [], "litter_rows": [{"Litter_ID": "WATCH"}],
            "pen_lookup": {}, "source": "supabase_canonical",
            "allocation_query_status": "known", "medical_query_status": "known",
            "read_progress": {"status": "complete"}},
        "mating_rows": [], "observation_rows": []}


@pytest.fixture(autouse=True)
def deny_network(monkeypatch):
    def denied(*args, **kwargs):
        raise AssertionError("network forbidden in manager regression")
    monkeypatch.setattr(socket.socket, "connect", denied)
    monkeypatch.setattr(socket, "create_connection", denied)


def nested_readers(monkeypatch):
    monkeypatch.setattr(manager, "load_daily_manager_evidence", lambda **kw: {})
    monkeypatch.setattr(manager, "_load_observations", lambda *a: [])
    monkeypatch.setattr(manager, "_load_manager_lifecycles", lambda *a: [])


def test_actual_gateway_uses_one_snapshot_per_invocation_for_both_consumers(reports, monkeypatch):
    calls, canonical, daily = [], [], []
    nested_readers(monkeypatch)
    monkeypatch.setattr(manager, "_load_herdmaster", REAL_HERDMASTER)
    def source(**kwargs):
        calls.append(kwargs)
        assert 0 < kwargs["deadline_seconds"] <= 9
        assert budget.work_deadline() is not None
        return complete_source()
    def project(*, source_snapshot):
        canonical.append(deepcopy(source_snapshot))
        return {"success": True}
    monkeypatch.setattr("modules.pig_weights.farm_supabase_read_service.get_breeding_attention_source_snapshot", source)
    monkeypatch.setattr(manager, "load_current_breeding_operating_loop", project)
    monkeypatch.setattr(manager, "_project_herdmaster_snapshot", lambda snapshot, *args: snapshot)
    def present(**kwargs):
        daily.append(kwargs)
        return {"success": True, "status": "daily_farm_manager_unchanged"}
    monkeypatch.setattr("modules.oom_sakkie.daily_farm_manager.run_daily_farm_manager", present)
    for index in range(2):
        result, status, starts, _ = gateway(ExecutionStore(), Transport(),
            request_payload=payload(trigger_id="SYNTHETIC-"+str(index)))
        assert status == 200, result
        assert result["hardware_commands"] == 0
        assert len(starts) == 1
    assert len(calls) == len(canonical) == len(daily) == 2
    assert all(item["litter_rows"] == canonical[i]["allocation_inputs"]["litter_rows"]
        for i, item in enumerate(daily))
    assert all(item["specialist_results"][0]["canonical"] == {"success": True} for item in daily)


@pytest.mark.parametrize("failure", ["missing", "failed", "partial", "exception", "missing_litters"])
def test_actual_gateway_incomplete_snapshot_never_reports_empty_success(reports, monkeypatch, failure):
    source = complete_source()
    if failure == "missing": source = None
    elif failure == "failed": source["success"] = False
    elif failure == "partial": source["read_progress"]["status"] = "partial"
    elif failure == "missing_litters": del source["allocation_inputs"]["litter_rows"]
    def read(**kw):
        if failure == "exception": raise RuntimeError("synthetic unavailable")
        return source
    monkeypatch.setattr("modules.pig_weights.farm_supabase_read_service.get_breeding_attention_source_snapshot", read)
    def present(**kw):
        pytest.fail("incomplete evidence must not erase litter watch")
    monkeypatch.setattr("modules.oom_sakkie.daily_farm_manager.run_daily_farm_manager", present)
    result, status, starts, _ = gateway(ExecutionStore(), Transport())
    assert status == 202 and result["status"] == "scheduled_reassessment_evidence_unavailable"
    assert result["hardware_commands"] == 0 and len(starts) == 1


def test_supplied_snapshot_projection_cannot_mutate_litter_consumer(monkeypatch):
    source = complete_source(); original = deepcopy(source)
    def readiness(**kwargs):
        kwargs["canonical_inputs"]["litter_rows"].clear()
        return {"success": False}
    monkeypatch.setattr(mating, "get_pig_allocation_readiness", readiness)
    monkeypatch.setattr(mating, "get_breeding_attention_source_snapshot",
        lambda **kw: pytest.fail("supplied evidence must never reread"))
    with pytest.raises(RuntimeError, match="readiness"):
        mating._build_breeding_attention_packets(source_snapshot=source)
    assert source == original
    with pytest.raises(RuntimeError, match="incomplete"):
        mating._build_breeding_attention_packets(source_snapshot=None)


def test_every_nested_future_inherits_smaller_parent_in_separate_context(monkeypatch):
    boundary = time.monotonic()+2
    barrier = Barrier(4); contexts = []
    def read(value):
        contexts.append((budget.work_deadline(), budget.on_deadline()))
        barrier.wait(timeout=1)
        return value
    monkeypatch.setattr(manager, "load_current_breeding_operating_loop", lambda: read({}))
    monkeypatch.setattr(manager, "load_daily_manager_evidence", lambda **kw: read({}))
    monkeypatch.setattr(manager, "_load_observations", lambda *a: read([]))
    monkeypatch.setattr(manager, "_load_manager_lifecycles", lambda *a: read([]))
    with ThreadPoolExecutor(max_workers=4) as pool:
        monkeypatch.setattr(manager, "_HERD_EVIDENCE_EXECUTOR", pool)
        with budget.cycle_budget(boundary):
            snapshot = manager._load_herdmaster_snapshot("42", NOW)
            assert budget.work_deadline() == boundary
    assert not snapshot.get("failed")
    assert contexts == [(boundary, boundary)]*4
    assert budget.work_deadline() is None


def test_queued_reads_cancel_without_starting_after_owner_timeout(monkeypatch):
    futures = []
    class QueuedExecutor:
        def submit(self, *args, **kwargs):
            future = Future(); futures.append(future); return future
    monkeypatch.setattr(manager, "_HERD_EVIDENCE_EXECUTOR", QueuedExecutor())
    with budget.cycle_budget(time.monotonic()+.02):
        result = manager._load_herdmaster_snapshot("42", NOW)
    assert result["failed"] is True
    assert len(futures) == 4 and all(f.cancelled() for f in futures)
    assert budget.work_deadline() is None


def test_expired_nested_request_submits_no_reads(monkeypatch):
    class NoExecutor:
        def submit(self, *args, **kwargs):
            pytest.fail("expired request started new work")
    monkeypatch.setattr(manager, "_HERD_EVIDENCE_EXECUTOR", NoExecutor())
    with budget.cycle_budget(time.monotonic()-1):
        assert manager._load_herdmaster_snapshot("42", NOW)["failed"] is True


def test_breeding_connection_receives_existing_deadline(monkeypatch):
    seen = []
    def connect(**kwargs):
        seen.append((kwargs, budget.work_deadline()))
        return "bounded"
    monkeypatch.setattr("modules.oom_sakkie.bounded_postgres_read.connect_bounded_read", connect)
    deadline = time.monotonic()+1
    with budget.cycle_budget(deadline):
        assert mating._bounded_read_connection("synthetic-db") == "bounded"
    assert seen == [({"database_url": "synthetic-db"}, deadline)]


def test_expiry_during_projection_prevents_following_projection(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(budget.time, "monotonic", lambda: now[0])
    def readiness(**kwargs):
        now[0] = 102.0
        return {"success": True, "pigs": []}
    monkeypatch.setattr(mating, "get_pig_allocation_readiness", readiness)
    monkeypatch.setattr(mating, "project_mating_overview", lambda *a: pytest.fail("projection continued"))
    with budget.cycle_budget(101):
        with pytest.raises(TimeoutError):
            mating._build_breeding_attention_packets(source_snapshot=complete_source())
