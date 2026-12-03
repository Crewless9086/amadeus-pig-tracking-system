"""Closed receipt chains produce accounting only, never another control action."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import pytest
from modules.telemetry import rootline_command_acceptance as ca
from modules.telemetry.rootline_auxiliary_management import closed_fertilizer_history, closed_fertilizer_control_progress
from modules.telemetry.rootline_timed_control import timed_control_scope
from modules.telemetry.rootline_owner_auxiliary_policy import owner_injection_policy
from tests.test_rootline_command_mode import receipt, confirm_fixture

NOW = datetime(2026, 12, 2, 10, tzinfo=timezone.utc)
ENV = {"ROOTLINE_TIMED_CONTROL_ENABLED": "true"}

def history(*, first_minute=10, second_minute=35, minutes=60):
    parent = {"execution_id": "SYNTHETIC-PARENT", "zone_id": "E12345", "device_id": "100204e9bc", "channel": 3,
        "acceptance_mode": ca.MODE, "stop_mode": "scheduled", "claimed_at": NOW.isoformat(),
        "primary_stop_deadline": (NOW+timedelta(minutes=minutes)).isoformat(), "planned_runtime_seconds": minutes*60,
        "job_id": "SYNTHETIC-JOB", "job_sha256": "a"*64, "segment_identity": "SYNTHETIC-SEGMENT", "operating_date": "2026-12-02"}
    rows = [{**parent, "action": "claim_before_on"}]
    on = receipt(parent, "ON", at=NOW)
    parent.update(state="Active", on_attempts=1, command_on_receipt=on)
    confirm_fixture(parent, at=NOW)
    rows += [{**parent, "action": "record_on_outcome", "on_outcome": on}, {**parent, "action": "mark_active"}]
    policy = owner_injection_policy({"devices": {"injection": {"fields": {"pulse_minutes": 10, "pulses_per_60_minutes": 2,
        "inject_camp_a": True, "inject_camp_b": True, "inject_camp_c": True, "inject_camp_e": True}}}}, now=NOW)
    for pulse, minute in ([(1, first_minute), (2, second_minute)] + ([(3,70),(4,95)] if minutes == 120 else [])):
        start = NOW+timedelta(minutes=minute)
        claim = {"execution_id": "SYNTHETIC-PULSE-"+str(pulse), "zone_execution_id": parent["execution_id"],
            "device_id": "100204d497", "channel": 1, "auxiliary_device_id": "FERTILIZER-INJECTION-CH1",
            "device_type": "fertilizer_injection_valve", "acceptance_mode": ca.MODE, "stop_mode": "scheduled",
            "claimed_at": start.isoformat(), "primary_stop_deadline": (start+timedelta(seconds=600)).isoformat(),
            "maximum_duration_seconds": 600, "injector_timing_contract": ca.INJECTOR_TARGET_V2,
            "injection_policy": policy, "pulse_number": pulse, "phase_number": (pulse-1)//2+1,
            "batch_generation": "SYNTHETIC-BATCH", "consumption_key": "SYNTHETIC-CONSUMPTION-"+str(pulse),
            **{k: parent[k] for k in ("zone_id", "job_id", "job_sha256", "segment_identity")}}
        on = receipt(claim, "ON", at=start)
        active = ca.build_injector_target_active(claim, on, parent, now=start)
        off = receipt(active, "OFF", at=start+timedelta(seconds=600))
        terminal = ca.terminal(active, off, now=start+timedelta(seconds=601), reason="primary_deadline_reached")
        terminal["command_program_completed"] = True
        rows += [{**claim, "action": "claim_auxiliary_before_on"}, {**claim, "action": "claim_auxiliary_dispatch"},
            {**claim, "action": "record_auxiliary_on_outcome", "on_outcome": on}, {**active, "action": "mark_auxiliary_active"},
            {"execution_id": claim["execution_id"], "action": "claim_auxiliary_off_attempt", "attempt": 1},
            {"execution_id": claim["execution_id"], "action": "record_auxiliary_off_outcome", "outcome": off},
            {**terminal, "action": "record_auxiliary_completed"}]
    off = receipt(parent, "OFF", at=NOW+timedelta(minutes=minutes))
    terminal = ca.terminal(parent, off, now=NOW+timedelta(minutes=minutes, seconds=1), reason="primary_deadline_reached")
    terminal["command_program_completed"] = True
    rows += [{"execution_id": parent["execution_id"], "action": "claim_off_attempt", "attempt": 1},
        {"execution_id": parent["execution_id"], "action": "record_off_outcome", "outcome": off},
        {**terminal, "action": "record_completed"}]
    return rows

def project(rows, **kwargs):
    with timed_control_scope(ENV):
        return closed_fertilizer_control_progress(rows, operating_date="2026-12-02", zone_ids=["E12345"], now=NOW+timedelta(hours=2), **kwargs)

def test_real_validators_two_targets_and_idempotent_identity():
    rows = history(); before = deepcopy(rows)
    result = project(rows)
    assert len(result) == 1
    summary = result[0]
    assert summary["pulse_count"] == 2 and summary["physical_flow_verified"] is False
    assert summary["delivered_volume"] == "Unavailable" and summary["nutrient_dose"] == "Unknown"
    assert rows == before and project(rows) == result
    assert project(rows+[{**summary, "action": "record_fertilizer_sequence_completed"}]) == []
    assert closed_fertilizer_history(rows, operating_date="2026-12-03") == []

@pytest.mark.parametrize("damage", ["missing_pulse", "wrong_parent", "wrong_job", "wrong_batch", "missing_receipt", "bad_hash", "later_hold", "later_off", "duplicate", "wrong_policy", "short_postflow"])
def test_incomplete_or_contradictory_programme_does_not_complete(damage):
    rows = history()
    child = next(r for r in rows if r.get("action") == "record_auxiliary_completed")
    if damage == "missing_pulse": rows = [r for r in rows if r["execution_id"] != "SYNTHETIC-PULSE-2"]
    elif damage == "wrong_parent": child["zone_execution_id"] = "OTHER"
    elif damage == "wrong_job": child["job_sha256"] = "b"*64
    elif damage == "wrong_batch": child["batch_generation"] = "OTHER"
    elif damage == "missing_receipt": child.pop("command_off_receipt")
    elif damage == "bad_hash": child["command_off_receipt"]["receipt_sha256"] = "b"*64
    elif damage in {"later_hold", "later_off"}: rows.append({"execution_id": child["execution_id"], "action": "contain_auxiliary_device" if damage == "later_hold" else "claim_auxiliary_off_attempt"})
    elif damage == "duplicate": rows.append(deepcopy(child))
    elif damage == "wrong_policy": child["injection_policy"] = {**child["injection_policy"], "pulse_seconds": 120}
    elif damage == "short_postflow":
        # A longer, internally valid second pulse leaves only599seconds postflow.
        second = next(r for r in rows if r["execution_id"] == "SYNTHETIC-PULSE-2" and r["action"] == "record_auxiliary_completed")
        for row in rows:
            if row["execution_id"] == "SYNTHETIC-PULSE-2":
                for key in ("command_off_receipt", "outcome"):
                    if isinstance(row.get(key), dict): row[key] = receipt(second, "OFF", at=NOW+timedelta(seconds=3001))
    assert project(rows) == []


def test_unknown_child_and_conflicting_existing_summary_are_not_treated_as_complete():
    rows = history()
    assert project(rows+[{"execution_id": "UNKNOWN-CHILD", "zone_execution_id": "SYNTHETIC-PARENT", "action": "record_auxiliary_on_outcome"}]) == []
    summary = project(rows)[0]
    conflict = {**summary, "action": "record_fertilizer_sequence_completed", "pulse_count": 3}
    # Keep the candidate for exact canonical conflict/readback, never count this as completed.
    assert project(rows+[conflict]) == [summary]


def test_actual_reassessment_saved_plan_mapping_and_existing_read_retry(monkeypatch):
    from modules.telemetry import rootline_execution_runtime as runtime
    from modules.telemetry import rootline_water_energy_plan as planner
    from tests.test_rootline_water_energy_plan import daily_program_facts
    at = NOW+timedelta(hours=2)
    facts = daily_program_facts(at)
    with timed_control_scope(ENV):
        saved = planner.build_daily_program(facts, "2026-12-02", now=at)
    evidence = {**facts, "evidence_purpose": "managed", "saved_daily_plan": saved,
        "fertilizer_sequence_history": closed_fertilizer_history(history(), operating_date="2026-12-02"),
        "fertilizer_executions": [], "fertilizer_batch_observations": []}
    reads, writes = [], []
    def loader(**kwargs):
        reads.append(kwargs)
        return evidence, "2026-12-02", at
    def store(action, body):
        if action == "load_active_auxiliaries": return []
        if action in {"load_active_borehole", "load_owner_control_stop"}: return None
        assert action == "record_fertilizer_sequence_completed"
        writes.append(body)
        return {"success": True, "created": len(writes) == 1}
    class NoTransport:
        pass
    with timed_control_scope(ENV):
        result = runtime.run_rootline_managed_device_reassessment(environ=ENV, now=at, clock=lambda: at,
            store=store, transport=NoTransport(), token_store=object(), evidence_loader=loader,
            defer_controller_connectivity=lambda callback: None)
    assert len(reads) == len(writes) == 1
    assert writes[0]["pulse_count"] == 2 and writes[0]["zone_execution_id"] == "SYNTHETIC-PARENT"
    assert result["hardware_commands"] == 0 and not result.get("blocks_bc")


def test_existing_complete_managed_read_supplies_history_without_extra_query(monkeypatch):
    from modules.telemetry import rootline_water_energy_plan as planner
    from modules.oom_sakkie import bounded_postgres_read as bounded
    calls = []
    class Cursor:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def execute(self, sql, args=None):
            assert "rootline_operational_intake" in sql
            calls.append("existing_intake_read")
        def fetchall(self): return []
    class Connection:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def cursor(self): return Cursor()
    monkeypatch.setattr(bounded, "connect_bounded_rootline_postgres", lambda **kwargs: Connection())
    def execution_rows(scope, cutoff, cursor):
        calls.append(scope)
        return history()
    with timed_control_scope(ENV):
        packet = planner._read_managed_device_evidence("synthetic", NOW+timedelta(hours=2), _execution_rows=execution_rows)
    assert calls == ["managed", "existing_intake_read"]
    assert project(packet["fertilizer_sequence_history"])[0]["pulse_count"] == 2


@pytest.mark.parametrize("first,second", [(9,35), (10,25)])
def test_internally_valid_target_chains_still_require_preflow_and_spacing(first, second):
    rows = history(first_minute=first, second_minute=second)
    for row in rows:
        if row["action"] == "record_auxiliary_completed":
            assert ca.program_completed(row) and ca.terminal_matches_rows(row, rows)
    assert project(rows) == []


def test_legacy_no_target_is_deferred_even_with_valid_completed_receipts():
    rows = history()
    for row in rows:
        if row["execution_id"].startswith("SYNTHETIC-PULSE-"):
            row.pop("injector_timing_contract", None)
            row.pop("injector_target", None)
    for row in rows:
        if row["action"] == "record_auxiliary_completed":
            assert ca.program_completed(row) and ca.terminal_matches_rows(row, rows)
    assert project(rows) == []


def test_two_hour_parent_requires_all_four_pinned_pulses():
    rows = history(minutes=120)
    summary = project(rows)
    assert len(summary) == 1 and summary[0]["pulse_count"] == 4
    assert project([r for r in rows if r["execution_id"] != "SYNTHETIC-PULSE-4"]) == []


def legacy_completion(rows):
    from modules.telemetry.rootline_irrigation_execution_store import _event_id
    packet = project(rows)[0]
    packet.pop("completion_contract"); packet.pop("completed_injection_executions")
    packet["command_parent_execution"] = deepcopy(next(r for r in rows if r["action"] == "mark_active"))
    return {**packet, "action": "record_fertilizer_sequence_completed",
        "event_id": _event_id("record_fertilizer_sequence_completed", packet)}


def test_existing_live_postflow_completion_is_preserved_without_duplicate():
    rows = history(); old = legacy_completion(rows); original = deepcopy(rows+[old])
    assert project(original) == []
    assert original == rows+[old]
    # Exactly equivalent prior receipts are idempotent, not rewritten/upgraded.
    assert project(rows+[old, deepcopy(old)]) == []


@pytest.mark.parametrize("damage", ["count", "parent", "parent_on", "final_off", "physical", "id", "extra", "contract"])
def test_legacy_completion_mismatch_remains_a_canonical_conflict(damage):
    rows = history(); expected = project(rows); old = legacy_completion(rows)
    if damage == "count": old["pulse_count"] = 3
    elif damage == "parent": old["command_parent_execution"]["job_sha256"] = "b"*64
    elif damage == "parent_on": old["command_parent_execution"]["command_on_receipt"]["receipt_sha256"] = "b"*64
    elif damage == "final_off": old["final_injector_off_evidence"]["observed_at"] = NOW.isoformat()
    elif damage == "physical": old["physical_flow_verified"] = True
    elif damage == "id": old["event_id"] = "WRONG"
    elif damage == "extra": old["unexpected"] = True
    elif damage == "contract": old["completion_contract"] = "unknown"
    assert project(rows+[old]) == expected
    assert project(rows+[legacy_completion(rows), old]) == expected


def test_legacy_completion_cannot_hide_later_child_duty():
    rows = history(); old = legacy_completion(rows)
    rows.append({"action": "claim_auxiliary_off_attempt", "execution_id": "SYNTHETIC-PULSE-2", "attempt": 2})
    assert project(rows+[old]) == []
