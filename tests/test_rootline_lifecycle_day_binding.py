"""Current-day presentation cannot borrow a closed prior-day programme."""
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone

import pytest

from modules.telemetry.rootline_irrigation_lifecycle import project_zone_lifecycle
from modules.telemetry.rootline_specialist_result import _project_existing_plan
from modules.oom_sakkie.rootline_daily_presentation import compose_daily_rootline_plan

NOW = datetime(2026, 12, 9, 11, tzinfo=timezone.utc)


def terminal(zone="A12345", day="2026-12-08"):
    return {"action": "record_completed", "state": "Completed", "zone_id": zone,
        "execution_id": "PRIOR-CLOSED", "operating_date": day,
        "shutdown_verified": True, "objective_satisfied": True,
        "completed_at": (date.fromisoformat(day) + timedelta(days=1)).isoformat() + "T00:10:00+02:00"}


def recommendation(zone, state="due"):
    obligation = {"status": "available", "ledger_complete_through": NOW.isoformat(),
        "week_start": "2026-12-07", "completed_days": 2, "expected_days_by_now": 3,
        "delivery_debt_days": 1, "remaining_weekly_obligation_days": 2}
    value = {"subject": zone, "status": "Recommend", "zone_decision": "Run now",
        "reason": "Current need supports the scheduled run.", "weekly_obligation": obligation,
        "planned_duration_minutes": 60}
    if state == "not_due":
        obligation.update(expected_days_by_now=2, delivery_debt_days=0)
        value.update(status="Do Not Run", zone_decision="Hold")
    elif state == "later":
        value.update(status="Hold", zone_decision="Run later",
            planned_start_at="2026-12-09T15:00:00+02:00",
            planned_end_at="2026-12-09T16:00:00+02:00",
            live_adjustment_reason="saved_serial_slot_not_yet_due")
    elif state == "blocked":
        value.update(status="Hold", zone_decision="Hold", eligibility_blocker="observed_rain")
    return value


@pytest.mark.parametrize("zone", ["A12345", "B12345", "C12345", "E12345"])
@pytest.mark.parametrize("state", ["due", "not_due", "later", "blocked"])
def test_previous_terminal_never_completes_current_day(zone, state):
    old = terminal(zone); original = deepcopy(old)
    result = project_zone_lifecycle(zone_id=zone, recommendation=recommendation(zone, state),
        execution=old, evidence_cutoff=NOW, operating_date="2026-12-09")
    assert result["state"] == ("Recommended" if state == "due" else "Held")
    assert "completion_evidence" not in result
    assert old == original


@pytest.mark.parametrize("action,state,expected", [
    ("claim_before_on", "claimed", "Authorized"),
    ("mark_active", "Active", "Started"),
    ("record_claim_recovery", "claimed", "Authorized"),
    ("contain_zone", "ambiguous", "Failed"),
])
def test_prior_day_open_ownership_and_shutdown_exceptions_stay_visible(action, state, expected):
    old = {**terminal(), "action": action, "state": state, "shutdown_verified": False}
    result = project_zone_lifecycle(zone_id="A12345", recommendation=recommendation("A12345", "not_due"),
        execution=old, evidence_cutoff=NOW, operating_date="2026-12-09")
    assert result["state"] == expected and result["next_action_owner"] == "ROOTLINE"


def test_cross_midnight_closed_programme_belongs_to_original_operating_date():
    old = terminal()
    original = project_zone_lifecycle(zone_id="A12345", recommendation=recommendation("A12345"),
        execution=old, operating_date="2026-12-08")
    next_day = project_zone_lifecycle(zone_id="A12345", recommendation=recommendation("A12345"),
        execution=old, operating_date="2026-12-09")
    assert original["state"] == "Completed" and next_day["state"] != "Completed"


@pytest.mark.parametrize("day", [None, "", "invalid", "2026-12-08", 20261209])
def test_bound_current_completion_requires_exact_original_day(day):
    old = terminal()
    if day is None:
        old.pop("operating_date")
    else:
        old["operating_date"] = day
    result = project_zone_lifecycle(zone_id="A12345", recommendation=recommendation("A12345"),
        execution=old, operating_date="2026-12-09")
    assert result["state"] != "Completed"


@pytest.mark.parametrize("nested_day", ["2026-12-08", "2026-12-09"])
def test_historical_physical_completion_must_match_selected_day(nested_day):
    row = {"operating_date": nested_day, "qualifies_as_completed_watering": True,
        "shutdown_verified": True, "verified_runtime_minutes": 60}
    result = project_zone_lifecycle(zone_id="A12345", recommendation=recommendation("A12345"),
        history={"events": [row]}, operating_date="2026-12-09")
    assert (result["state"] == "Completed") is (nested_day == "2026-12-09")


def test_conflicting_outer_and_nested_command_days_do_not_complete_today(monkeypatch):
    from modules.telemetry import rootline_command_acceptance
    monkeypatch.setattr(rootline_command_acceptance, "job_completed", lambda row: True)
    event = {"operating_date": "2026-12-09", "command_job_completed": True,
        "command_execution": {"operating_date": "2026-12-08"}}
    result = project_zone_lifecycle(zone_id="A12345", recommendation=recommendation("A12345"),
        history={"events": [event]}, operating_date="2026-12-09")
    assert result["state"] == "Recommended" and "completion_evidence" not in result


@pytest.mark.parametrize("state", ["due", "not_due", "later", "blocked"])
def test_saved_daily_plan_producer_and_telegram_share_current_day_binding(state):
    tasks = []
    for zone in ("A12345", "B12345", "C12345", "E12345"):
        rec = recommendation(zone, state)
        tasks.append({**rec, "task_id": "irrigation_" + zone, "recommendation": rec["status"]})
    plan = {"success": True, "operating_date": "2026-12-09", "daily_program": {"version": "fixture"},
        "candidate_tasks": tasks, "recent_irrigation_history": {"snapshot_cutoff": NOW.isoformat(),
            "zones": {zone: {"latest_execution": terminal(zone), "events": []}
                for zone in ("A12345", "B12345", "C12345", "E12345")}}}
    original = deepcopy(plan)
    result = _project_existing_plan(plan, NOW)
    assert all(value["state"] != "Completed" for value in result["irrigation_lifecycle"].values())
    for language in ("en", "af"):
        answer = compose_daily_rootline_plan(result, language=language)
        assert "Programme completed" not in answer and "Program voltooi" not in answer
    assert plan == original


def test_raw_evidence_producer_passes_selected_day_to_shared_projection(monkeypatch):
    from modules.telemetry import rootline_specialist_result as specialist
    from tests.test_rootline_specialist_result import evidence, NOW as old_now
    # A supported current recommendation with a previous terminal reproduces
    # the observed date leak. Planning inputs are fixtures, projection is real.
    monkeypatch.setattr(specialist, "_recommendations", lambda *args, **kwargs:
        [{"subject": "B12345", "status": "Recommend", "reason": "Current water need."}])
    history = {"zones": {"B12345": {"latest_execution": terminal("B12345", "2026-07-28")}}}
    result = specialist.build_rootline_specialist_result(evidence(irrigation_history=history),
        "2026-07-29", now=old_now)
    assert result["irrigation_lifecycle"]["B12345"]["state"] == "Recommended"


def test_owner_page_does_not_promote_previous_terminal_to_today(monkeypatch):
    from modules.telemetry import rootline_owner_status as owner
    zones = ("A12345", "B12345", "C12345", "E12345")
    monkeypatch.setattr(owner, "_canonical_evidence", lambda *args: {})
    monkeypatch.setattr(owner, "read_latest_zone_water_balances", lambda *args, **kwargs: {})
    monkeypatch.setattr(owner, "read_canonical_irrigation_history", lambda *args, **kwargs:
        {"snapshot_cutoff": NOW.isoformat(), "zones": {z: {"events": []} for z in zones}})
    monkeypatch.setattr(owner, "_specialist_projection", lambda *args:
        {"operating_date": "2026-12-09", "recommendations": [recommendation(z) for z in zones]})
    monkeypatch.setattr(owner, "_runtime_and_notification", lambda *args:
        ({}, terminal("A12345"), {}))
    result, code = owner.get_rootline_owner_status("2026-12-09", "postgresql://fixture", now=NOW)
    assert code == 200
    assert next(z for z in result["zones"] if z["zone_id"] == "A12345")["lifecycle"]["state"] == "Recommended"
