"""Canonical, command-inert ROOTLINE Water & Energy Plan.

The service combines existing read models into owner advice and can append an
immutable advisory generation. It contains no network client, scheduler,
device transport, retry, SmartLife, SONOFF, IFTTT, n8n, or hardware consumer.
"""

from __future__ import annotations

from copy import deepcopy
from contextlib import nullcontext
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from zoneinfo import ZoneInfo

from services.database_service import DATABASE_URL_ENV
from modules.telemetry.rootline_adaptive_irrigation import (
    build_adaptive_irrigation_decisions,
)
from modules.telemetry.rootline_auxiliary_management import (
    build_auxiliary_tasks, build_fertilizer_batch_lifecycle,
)
from modules.telemetry.rootline_water_balance import read_latest_zone_water_balances
from modules.telemetry.rootline_device_registry import commissioned_irrigation_contract
from modules.telemetry.rootline_timed_control import timed_control_enabled


ZA_TZ = ZoneInfo("Africa/Johannesburg")
UNKNOWN = "Unknown"
UNAVAILABLE = "Unavailable"
PLAN_PREFIX = "ROOTLINE-WEP"

AUTHORITY = {
    "writes_performed": False,
    "creates_irrigation_plan": False,
    "creates_command": False,
    "mutates_schedule": False,
    "activates_workflow": False,
    "calls_smartlife": False,
    "calls_sonoff": False,
    "calls_ifttt": False,
    "calls_n8n": False,
    "controls_hardware": False,
    "automatic_retry": False,
}

OPERATING_KNOWLEDGE = {
    "energy": {
        "absolute_discretionary_floor_soc_pct": 40,
        "approximate_inverter_grid_support_soc_pct": 30,
        "provisional_working_reserve_soc_pct": 50,
        "learned_reserve_candidates_pct": {
            "sunny": 63,
            "mixed": 67,
            "poor": 70,
            "uncertain": 70,
        },
        "grid_policy": "minimum_avoidable_cost_not_absolute_prohibition",
        "provisional_tariff": {
            "zar_per_kwh": 9.0,
            "purchase_zar": 2000,
            "estimated_kwh_range": [211, 222],
            "status": "owner_supplied_provisional",
        },
    },
    "water_topology": {
        "storage": {
            "tank_count": 5,
            "litres_each": 5500,
            "sources": ["borehole", "roof_rainwater"],
            "full_sensor_controller": True,
            "borehole_stop_when_full": True,
        },
        "reservoir": {
            "tank_count": 12,
            "litres_each": 5500,
            "source": "solar_transfer_pump_from_storage",
            "overflow_destination": "storage",
        },
        "borehole": {
            "overnight_allowed": True,
            "noise_restriction": False,
            "internal_controller_owns": ["dry_run", "pressure", "protective_shutdown"],
            "rootline_future_boundary": "upstream_smart_plug_only",
            "integration": "SmartLife",
            "protected_device_identity": UNKNOWN,
        },
        "solar_transfer_pump": {"control_identity": UNKNOWN},
    },
    "irrigation": {
        "standing_water_requirement": True,
        "zones": ["B12345", "C12345"],
        "target_days_per_week_each": 4,
        "nominal_runtime_minutes": 120,
        "historical_window": "22:00-00:00 SAST alternating camps",
        "historical_window_is_policy": False,
        "today_owner_candidate": "B12345",
    },
    "fertilizer": {
        "manufacturer": "SONOFF",
        "model": "4CHPRO R3",
        "device_id": "100204d497",
        "controller_name": "Controller (1) Right",
        "channels": {
            "1": "Kunsmis In",
            "2": "Kunsmis Meng",
            "3": "unused",
            "4": "unused",
        },
        "product": "owner-produced natural liquid fertilizer",
        "ingredients": ["LAB", "earthworm tea", "leaf mulch", "weeds"],
        "minimum_irrigation_preflow_minutes": 10,
        "maximum_injection_pulse_seconds": 120,
        "injection_pulses_per_eligible_segment": 2,
        "minimum_pulse_spacing_minutes": 10,
        "clean_water_flush_required": True,
        "mixing_segment_maximum_minutes": 5,
        "mixing_daily_verified_maximum_minutes": 30,
        "relay_api_mapping": {
            "injection_on": "controller_1_ch1_on",
            "injection_off": "controller_1_ch1_off",
            "mixer_on": "controller_1_ch2_on",
            "mixer_off": "controller_1_ch2_off",
        },
        "deterministic_off_proven": False,
        "supervised_identity_proven": False,
    },
}


def plan_identity(operating_date):
    compact = str(operating_date).replace("-", "")
    return f"{PLAN_PREFIX}-{compact}"


def build_water_energy_plan(evidence, operating_date=None, now=None):
    now = _as_za(now or datetime.now(timezone.utc))
    selected_date = str(operating_date or now.date().isoformat())[:10]
    evidence = deepcopy(evidence if isinstance(evidence, dict) else {})
    power = _dict(evidence.get("power"))
    forecast = _dict(evidence.get("forecast"))
    weather = _dict(evidence.get("weather"))
    tanks = _dict(evidence.get("tanks"))
    irrigation = _dict(evidence.get("irrigation"))
    history = _dict(evidence.get("history"))
    irrigation_history = _dict(evidence.get("irrigation_history"))
    water_demand = _dict(evidence.get("water_demand"))
    water_balance = _dict(evidence.get("water_balance"))
    fertilizer_batch = build_fertilizer_batch_lifecycle(
        observations=evidence.get("fertilizer_batch_observations"),
        executions=evidence.get("fertilizer_executions"), now=now)

    power_state = _freshness(power, now)
    weather_state = _freshness(weather, now)
    forecast_state = _freshness(forecast, now)
    tank_state = _tank_freshness(tanks, now)
    solar_profile, forecast_confidence = _forecast_profile(forecast, forecast_state)
    reserve = _reserve(power, power_state, solar_profile, forecast_confidence)
    rain = _rain_effect(weather, weather_state, forecast, forecast_state)

    tasks = [
        _borehole_task(tanks, tank_state, water_demand, rain, reserve, power=power, now=now,
            owner_controls=evidence.get("owner_controls")),
        _transfer_task(tanks, tank_state, water_demand, reserve),
        *_irrigation_tasks(irrigation, irrigation_history, reserve, rain,
                           weather, forecast, tanks,
                           tank_state, power, power_state, weather_state, now,
                           selected_date),
    ]
    auxiliary = build_auxiliary_tasks(batch=fertilizer_batch, power=power,
        verified_mixing=evidence.get("fertilizer_executions"),
        mixing_history_complete_through=evidence.get(
            "fertilizer_history_complete_through"),
        active_irrigation_context=evidence.get("active_irrigation_context"), now=now,
        owner_controls=evidence.get("owner_controls"))
    from modules.telemetry.rootline_energy_policy import managed_energy_decision
    energy = managed_energy_decision(power, now=now,
        reserve_pct=reserve["governing_reserve_soc_pct"], owner_controls=evidence.get("owner_controls"))
    for task in auxiliary["irrigation_auxiliary_tasks"]:
        if task.get("device_type") != "fertilizer_mixer" or task.get("decision") != "Run now":
            continue
        if not energy["mixing_eligible"]:
            task.update(decision="Run later", reason="fresh_power_or_discretionary_reserve_required")
    status = _overall_status(tasks)
    evidence_observed_at = _latest_observed_at(power, weather, forecast, tanks, now)
    canonical_evidence = {
        "power": power,
        "weather": weather,
        "forecast": forecast,
        "tanks": tanks,
        "irrigation": irrigation,
        "history": history,
        "irrigation_history": irrigation_history,
        "water_demand": water_demand,
        "water_balance":water_balance,
        "fertilizer_batch_observations": evidence.get("fertilizer_batch_observations") or [],
        "fertilizer_executions": evidence.get("fertilizer_executions") or [],
    }
    evidence_hash = _canonical_sha(_material_evidence(canonical_evidence, now))
    plan = {
        "success": True,
        "status": status,
        "mode": "owner_only_advisory_command_inert",
        "calculation_version": "rootline_water_energy_plan_v1",
        "plan_id": plan_identity(selected_date),
        "operating_date": selected_date,
        "operating_timezone": "Africa/Johannesburg",
        "generation": None,
        "evidence_generation": evidence_hash[:16].upper(),
        "evidence_sha256": evidence_hash,
        "evidence_observed_at": evidence_observed_at,
        "replacement_reason": "material_evidence_changed",
        "executive_summary": _summary(tasks, reserve, rain),
        "oom_sakkie_summary": _summary(tasks, reserve, rain),
        "current_power": {
            "status": power_state,
            "observed_at": power.get("observed_at"),
            "age_minutes": _age_minutes(power, now),
            "battery_soc_pct": power.get("battery_soc_pct"),
            "solar_power_w": power.get("solar_power_w"),
            "load_power_w": power.get("load_power_w"),
            "grid_power_w": power.get("grid_power_w"),
        },
        "historical_context": history or {
            "status": UNAVAILABLE,
            "limitations": ["Historical context reader unavailable."],
        },
        "recent_irrigation_history": irrigation_history or {
            "status": UNAVAILABLE, "zones": {}
        },
        "forecast": {
            "status": forecast_state,
            "source": deepcopy(_dict(forecast.get("source"))),
            "confidence": forecast_confidence,
            "solar_profile": solar_profile,
            "forecast_dependent_optimization": (
                "Available" if forecast_state == "fresh" else UNAVAILABLE
            ),
        },
        "rain_capture": rain,
        "battery_reserve": reserve,
        "managed_energy_decision": energy,
        "tank_evidence": {
            "status": tank_state["overall"],
            "storage_reported_count": (tanks.get("storage_fraction") or [tanks.get("storage_reported_count")])[0],
            "storage_state": tanks.get("storage_state", UNKNOWN),
            "storage_total_count": (tanks.get("storage_fraction") or [None,5])[1],
            "storage_fraction": tanks.get("storage_fraction"),
            "reservoir_reported_count": (tanks.get("reservoir_fraction") or [tanks.get("reservoir_reported_count")])[0],
            "reservoir_state": tanks.get("reservoir_state", UNKNOWN),
            "reservoir_total_count": (tanks.get("reservoir_fraction") or [None,12])[1],
            "reservoir_fraction": tanks.get("reservoir_fraction"),
            "storage_observed_at": tanks.get("storage_observed_at"),
            "storage_age_minutes": _age_minutes(
                {"observed_at": tanks.get("storage_observed_at")}, now
            ),
            "storage_freshness": tank_state["storage"],
            "reservoir_observed_at": tanks.get("reservoir_observed_at"),
            "reservoir_age_minutes": _age_minutes(
                {"observed_at": tanks.get("reservoir_observed_at")}, now
            ),
            "reservoir_freshness": tank_state["reservoir"],
            "observed_at": tanks.get("observed_at"),
            "reporter": tanks.get("reporter"),
            "source": tanks.get("source"),
            "storage_reporter": tanks.get("storage_reporter"),
            "storage_source": tanks.get("storage_source"),
            "reservoir_reporter": tanks.get("reservoir_reporter"),
            "reservoir_source": tanks.get("reservoir_source"),
            "age_minutes": _age_minutes(tanks, now),
            "litres_inferred": False,
        },
        "water_demand": water_demand or {"status": "standing_essential"},
        "zone_water_balance":water_balance or {"status":UNAVAILABLE,"zones":{}},
        "candidate_tasks": tasks,
        "irrigation_auxiliary_devices": auxiliary["irrigation_auxiliary_devices"],
        "irrigation_auxiliary_tasks": auxiliary["irrigation_auxiliary_tasks"],
        "fertilizer_batch_lifecycle": fertilizer_batch,
        "outcome_separation": {
            "plan": "advice_only",
            "command_acceptance": "separate_future_evidence",
            "electrical_operation": "separate_observation",
            "physical_water_flow": "separate_observation",
            "delivered_volume": UNAVAILABLE,
        },
        "estimated_grid_exposure": _grid_exposure(tasks, reserve),
        "operating_knowledge": deepcopy(OPERATING_KNOWLEDGE),
        "evidence_gaps": _evidence_gaps(forecast_state, tank_state, tasks),
        "reassessment": {
            "next_time_or_trigger": _next_reassessment(tasks),
            "triggers": [
                "fresh_or_materially_changed_local_weather",
                "observed_rain",
                "fresh_forecast_generation",
                "new_independent_storage_or_reservoir_observation",
                "completed_or_missed_B_or_C_irrigation_evidence",
                "SOC_crosses_governing_reserve_or_absolute_floor",
            ],
            "automatic_command": False,
        },
        "recovery_handling": (
            "If the B window is missed or interrupted, reconsider the remaining "
            "weekly B target at the next suitable evidence-backed energy and water "
            "window; do not create or replay a command automatically."
        ),
        "authority": deepcopy(AUTHORITY),
    }
    from modules.telemetry.rootline_owner_controls import apply_controls_to_plan
    return apply_controls_to_plan(plan, evidence.get("owner_controls"), now=now)



DAILY_PROGRAM_VERSION = "rootline_saved_daily_program.v1"


def _saved_program(plan):
    return (_dict(plan).get("success") is True and
        _dict(plan.get("daily_program")).get("version") == DAILY_PROGRAM_VERSION)


def build_daily_program(evidence, operating_date, *, now=None, history=None):
    """Bind intended work once; observations at creation never authorize tomorrow's ON."""
    now = _as_za(now or datetime.now(timezone.utc))
    selected = date.fromisoformat(str(operating_date))
    forecast = _dict(evidence.get("forecast"))
    target_rows = [row for row in forecast.get("days", [])
        if str(row.get("forecast_date") or row.get("date")) == selected.isoformat()]
    if not target_rows or not forecast.get("observed_at"):
        raise ValueError("dated_nightly_forecast_required")
    plan = build_water_energy_plan(evidence, selected.isoformat(), now=now)
    history = deepcopy(history or {"status": UNAVAILABLE, "plans": [], "unresolved_origins": []})
    origins = _reconcile_carry_origins(history, evidence, selected.isoformat())
    tasks = plan["candidate_tasks"]
    for task in tasks:
        task["program_task_id"] = plan["plan_id"] + ":" + task["task_id"]
        if task["task_id"].startswith("irrigation_"):
            # A hold at the previous night's cutoff does not erase the normal
            # objective. No catch-up is added to this allowance.
            normal = task.get("requested_total_duration_minutes") or task.get("max_execution_minutes")
            if type(normal) is int and normal > 0:
                task["requested_total_duration_minutes"] = normal
                task["planned_duration_minutes"] = min(normal, task.get("max_execution_minutes") or normal)
                task["expected_segment_count"] = task.get("expected_segment_count") or 1
        if task["task_id"].startswith("irrigation_"):
            zone = task["task_id"].removeprefix("irrigation_")
            allowance = task.get("requested_total_duration_minutes") or 0
            task["carry_allocations"] = []
            for origin in sorted(origins, key=lambda o: (o["operating_date"], o["origin_id"])):
                if origin["zone_id"] != zone or allowance <= 0:
                    continue
                allocated = min(allowance, origin["remaining_minutes"])
                if allocated > 0:
                    task["carry_allocations"].append({"origin_id": origin["origin_id"], "minutes": allocated})
                    allowance -= allocated
            parent = _dict(_dict(task.get("incomplete_parent_job")).get("job"))
            if parent and parent.get("operating_date") != selected.isoformat():
                task["incomplete_parent_job"] = None
            task["intended_work"] = "supported_daily_objective_subject_to_live_need_and_safety"
        task["due_window"] = {"start": selected.isoformat() + "T00:00:00+02:00",
            "end": (selected + timedelta(days=1)).isoformat() + "T00:00:00+02:00"}
    _assign_intended_slots(tasks, evidence, selected)
    program = {"version": DAILY_PROGRAM_VERSION, "operating_date": selected.isoformat(),
        "start_at": selected.isoformat() + "T00:00:00+02:00",
        "end_at": (selected + timedelta(days=1)).isoformat() + "T00:00:00+02:00",
        "creation_cutoff": now.isoformat(), "canonical_outcome_cutoff": now.isoformat(),
        "forecast": {"source": deepcopy(forecast.get("source")),
            "run_at": forecast["observed_at"], "target_date": selected.isoformat(),
            "sha256": _canonical_sha(forecast)},
        "policy_sha256": _canonical_sha({"zones": {
            str(z.get("zone_id")): z.get("operating_policy") for z in
            _dict(evidence.get("irrigation")).get("zones", [])},
            "operating_knowledge": OPERATING_KNOWLEDGE}),
        "base_tasks": deepcopy(tasks), "previous_plans": [{k: v for k, v in p.items() if k != "tasks"}
            for p in history.get("plans", [])],
        "history_coverage": history.get("status", UNAVAILABLE),
        "history_missing_plan_dates": history.get("missing_plan_dates"),
        "carry_origins": origins,
        "adjustments": []}
    plan["daily_program"] = program
    plan["replacement_reason"] = "nightly_program_bound"
    _hash_program(plan)
    return plan



def _assign_intended_slots(tasks, evidence, selected):
    """Rank serial slots within the owner's window using the pinned estimates.

    Hourly probabilities are ordering evidence, never a new rain threshold or
    local water credit. Daily-only packets cannot claim intraday weather skill.
    """
    policies = {str(z.get("zone_id")): _dict(z.get("operating_policy")) for z in
        _dict(evidence.get("irrigation")).get("zones", [])}
    intended = sorted((t for t in tasks if t["task_id"].startswith("irrigation_")
        and t.get("requested_total_duration_minutes") and t.get("zone_decision") != "Completed"),
        key=lambda t: (t.get("rank") or 999, t["task_id"]))
    allowed = []
    for task in intended:
        policy = policies.get(task["task_id"].removeprefix("irrigation_"), {})
        if policy.get("daylight_window") != "any_time":
            task["slot_status"] = "allowed_operating_window_unavailable"
            continue
        allowed.append(task)
    if not allowed:
        return
    start = datetime.combine(selected, datetime.min.time(), tzinfo=ZA_TZ)
    end = start + timedelta(days=1)
    duration = sum(t["requested_total_duration_minutes"] for t in allowed)
    rows = [r for d in _dict(evidence.get("forecast")).get("days", [])
        if str(d.get("forecast_date") or d.get("date")) == selected.isoformat()
        for r in d.get("planning_hours", [])]
    hours = {datetime.fromisoformat(r["start_at"]).astimezone(ZA_TZ): r for r in rows}
    candidates = []
    for hour in range(24):
        proposed = start + timedelta(hours=hour)
        if proposed + timedelta(minutes=duration) > end:
            continue
        interval = [proposed + timedelta(hours=i) for i in range((duration+59)//60)]
        available = [hours.get(t, {}) for t in interval]
        unknown = sum(r.get("rain_probability_pct") is None or r.get("rain_sum_mm") is None for r in available)
        rain = sum(_number(r.get("rain_sum_mm")) or 0 for r in available)
        probability = sum(_number(r.get("rain_probability_pct")) or 0 for r in available)
        candidates.append(((unknown, rain, probability, proposed), proposed))
    if not candidates:
        for task in allowed:
            task["slot_status"] = "normal_objectives_do_not_fit_operating_date"
        return
    _, cursor = min(candidates)
    basis = ("lowest_pinned_hourly_rain_risk_within_owner_any_time_window"
        if hours else "earliest_serial_owner_any_time_window_daily_forecast_has_no_intraday_resolution")
    for order, task in enumerate(allowed, 1):
        finish = cursor + timedelta(minutes=task["requested_total_duration_minutes"])
        task.update(scheduled_order=order, planned_start_at=cursor.isoformat(),
            planned_end_at=finish.isoformat(), preferred_window=cursor.isoformat(),
            slot_status="intended_subject_to_fresh_execution_checks", slot_basis=basis)
        task["due_window"] = {"start": cursor.isoformat(), "end": finish.isoformat()}
        cursor = finish


def _adjust_live_slots(plan, evidence, now):
    """Move remaining slots only; preserve accepted jobs and original deadlines."""
    if plan["daily_program"].get("provenance") == "legacy_current_day_adoption":
        return
    end = datetime.fromisoformat(plan["daily_program"]["end_at"])
    active = _dict(evidence.get("active_irrigation_context"))
    occupancy = _dict(evidence.get("irrigation_schedule_context"))
    if occupancy.get("status") == "Unknown":
        for task in plan["candidate_tasks"]:
            if (str(task.get("task_id") or "").startswith("irrigation_")
                    and task.get("zone_decision") in {"Run now", "Run later"}):
                task.update(zone_decision="Hold", recommendation="Hold",
                    live_adjustment_reason="active_command_duty_unresolved")
        return
    active_zones = ([occupancy["zone_id"]] if occupancy.get("status") == "Active"
        else active.get("active_zone_ids", []))
    deadline = _managed_time(occupancy.get("primary_stop_deadline")
        or active.get("irrigation_stop_deadline"))
    if deadline is not None and occupancy.get("status") == "Active":
        deadline = _as_za(deadline)
    cursor = max(now, deadline) if deadline else now
    for task in plan["candidate_tasks"]:
        if (str(task.get("task_id") or "").startswith("irrigation_")
                and not task.get("scheduled_order")
                and task.get("zone_decision") in {"Run now", "Run later"}):
            task.update(zone_decision="Hold", recommendation="Hold",
                live_adjustment_reason="saved_permitted_operating_slot_unavailable")
    for task in sorted((t for t in plan["candidate_tasks"] if t.get("scheduled_order")),
            key=lambda t: t["scheduled_order"]):
        if task["task_id"].removeprefix("irrigation_") in active_zones:
            if occupancy.get("status") == "Active":
                start = occupancy["accepted_start_at"]
                finish = occupancy["primary_stop_deadline"]
                task.update(planned_start_at=start, planned_end_at=finish,
                    due_window={"start": start, "end": finish}, preferred_window=start)
            continue
        if task.get("zone_decision") not in {"Run now", "Run later"}:
            continue
        # A delayed projection is not a new not-before authority. Rebuild the
        # remainder from the immutable intended slot, so completed predecessors
        # cannot strand the next camp behind their previously projected runtime.
        base = next((item for item in plan["daily_program"].get("base_tasks", [])
            if item.get("task_id") == task["task_id"]
            and item.get("scheduled_order") == task.get("scheduled_order")), task)
        original = datetime.fromisoformat(base["planned_start_at"])
        proposed = max(original, cursor)
        finish = proposed + timedelta(minutes=task["requested_total_duration_minutes"])
        if finish > end:
            task.update(zone_decision="Hold", recommendation="Hold",
                live_adjustment_reason="remaining_objective_moves_to_next_normal_operating_date",
                slot_status="carry_next_operating_date")
            continue
        task.update(planned_start_at=proposed.isoformat(), planned_end_at=finish.isoformat(),
            due_window={"start": proposed.isoformat(), "end": finish.isoformat()},
            preferred_window=proposed.isoformat())
        if proposed > now:
            task.update(zone_decision="Run later", recommendation="Hold",
                live_adjustment_reason="saved_serial_slot_not_yet_due")
        elif proposed != original:
            task["live_adjustment_reason"] = "remaining_slot_moved_from_saved_time_using_live_availability"
        cursor = finish


def _hash_program(plan):
    digest = _canonical_sha({"daily_program": plan["daily_program"],
        "candidate_tasks": plan["candidate_tasks"]})
    plan.update(evidence_sha256=digest, evidence_generation=digest[:16].upper())



def _reconcile_carry_origins(history, evidence, selected, *, include_unstarted=True):
    """Allocate verified repayment once; recovery never becomes a second debt."""
    origins = {o["origin_id"]: deepcopy(o) for o in history.get("carry_origins", history.get("unresolved_origins", []))
        if o.get("origin_id")}
    plans = {(str(p.get("operating_date")), t.get("task_id")): t
        for p in history.get("allocation_plans", []) + history.get("origin_candidate_plans", []) + history.get("plans", [])
        for t in p.get("tasks", [])}
    for zone, ledger in _dict(_dict(evidence.get("irrigation_history")).get("zones")).items():
        parents = list(ledger.get("deferred_parent_jobs", [])) + list(ledger.get("stale_incomplete_parent_jobs", []))
        if isinstance(ledger.get("incomplete_parent_job"), dict):
            parents.append(ledger["incomplete_parent_job"])
        for deferred in parents:
            job = _dict(deferred.get("job"))
            origin_id = job.get("job_id")
            day = str(job.get("operating_date") or "")
            if (not origin_id or not day or day >= selected or origin_id in origins
                    or deferred.get("remaining_seconds") is None):
                continue
            remaining = max(0, float(deferred["remaining_seconds"]) / 60)
            # A deferred recovery day still owes the original debt; do not
            # create that allocated portion a second time under the new job.
            allocated = sum(float(a.get("minutes") or 0) for a in
                plans.get((day, "irrigation_" + zone), {}).get("carry_allocations", []))
            remaining = max(0, remaining - allocated)
            prior_program = next((o for o in origins.values()
                if o.get("zone_id") == zone and o.get("operating_date") == day
                and o.get("basis") == "saved_supported_unfulfilled_objective"), None)
            if prior_program is not None:
                # A forecast snapshot can precede this same day's canonical
                # job becoming deferred. Bind that job to the existing task
                # obligation instead of creating a second debt identity.
                aliases = prior_program.setdefault("canonical_job_ids", [])
                if origin_id not in aliases:
                    aliases.append(origin_id)
                repaid = sum(float(r.get("minutes") or 0) for r in prior_program.get("repayments", []))
                prior_program["remaining_minutes"] = min(prior_program["remaining_minutes"],
                    max(0, remaining - repaid))
                continue
            if remaining:
                origins[origin_id] = {"origin_id": origin_id, "zone_id": zone,
                    "operating_date": day, "original_minutes": remaining,
                    "remaining_minutes": remaining, "repayments": []}
        # Explicitly saved, supported but never-started work also remains an
        # obligation. Prior recovery allocations are subtracted rather than
        # reissued as another full normal objective on each advancing date.
        accounted_days = {str(_dict(d.get("job")).get("operating_date") or "")
            for d in parents + list(ledger.get("contained_parent_jobs", []))}
        completed_days = {str(e.get("operating_date") or e.get("event_at_sast") or "")[:10]
            for e in ledger.get("events", []) if e.get("qualifies_as_completed_watering") is True or e.get("command_job_completed") is True}
        for prior in (history.get("origin_candidate_plans", []) + history.get("plans", [])) if include_unstarted else []:
            day = str(prior.get("operating_date") or "")
            if not day or day >= selected or day in accounted_days or day in completed_days:
                continue
            task = plans.get((day, "irrigation_" + zone), {})
            obligation = _dict(task.get("weekly_obligation"))
            if (task.get("zone_decision") == "Completed" or obligation.get("status") != "available"
                    or not (obligation.get("delivery_debt_days") or 0) > 0):
                continue
            identity = task.get("program_task_id") or str(prior.get("plan_id")) + ":irrigation_" + zone
            if identity in origins:
                continue
            remaining = max(0, float(task.get("requested_total_duration_minutes") or 0)
                - sum(float(a.get("minutes") or 0) for a in task.get("carry_allocations", [])))
            if remaining:
                origins[identity] = {"origin_id": identity, "zone_id": zone, "operating_date": day,
                    "original_minutes": remaining, "remaining_minutes": remaining,
                    "repayments": [], "basis": "saved_supported_unfulfilled_objective"}
        for event in ledger.get("events", []):
            identity = event.get("execution_id")
            day = str(event.get("operating_date") or event.get("event_at_sast") or "")[:10]
            if not identity or not (event.get("qualifies_as_completed_watering") is True or event.get("command_job_completed") is True):
                continue
            amount = max(0, float(event.get("commanded_runtime_seconds") or 0)/60 if event.get("command_job_completed") is True else float(event.get("verified_runtime_minutes") or 0))
            # A parent may finish after the next programme was pinned at
            # 23:30. Its canonical operating day settles its own obligation;
            # the completion timestamp must not turn it into recovery work.
            # Reserve only the measured amount, once per canonical outcome,
            # before applying this same event to older recovery allocations.
            for origin in origins.values():
                if origin.get("zone_id") != zone or origin.get("operating_date") != day:
                    continue
                fulfillments = origin.setdefault("fulfillments", [])
                prior = next((p for p in fulfillments if p.get("execution_id") == identity), None)
                if prior:
                    amount = max(0, amount - float(prior["minutes"]))
                    continue
                fulfilled = min(amount, float(origin.get("remaining_minutes") or 0))
                if fulfilled > 0:
                    fulfillments.append({"execution_id": identity, "minutes": fulfilled})
                    origin["remaining_minutes"] -= fulfilled
                    amount -= fulfilled
            allocations = plans.get((day, "irrigation_" + zone), {}).get("carry_allocations", [])
            for allocation in allocations:
                origin = origins.get(allocation.get("origin_id"))
                if not origin or day <= origin["operating_date"]:
                    continue
                repayments = origin.setdefault("repayments", [])
                prior = next((p for p in repayments if p.get("execution_id") == identity), None)
                if prior:
                    amount = max(0, amount - float(prior["minutes"]))
                    continue
                repaid = min(amount, float(allocation["minutes"]), origin["remaining_minutes"])
                if repaid > 0:
                    repayments.append({"execution_id": identity, "minutes": repaid})
                    origin["remaining_minutes"] -= repaid
                    amount -= repaid
    return list(origins.values())


def read_program_history(operating_date, database_url=None, *, connection=None):
    """Bound full plan context; retain canonical carry and compact allocation facts."""
    selected = date.fromisoformat(str(operating_date))
    start = selected - timedelta(days=selected.weekday() + 28)
    database_url = str(database_url or os.getenv(DATABASE_URL_ENV, "")).strip()
    if not database_url and connection is None:
        return {"status": UNAVAILABLE, "plans": [], "unresolved_origins": []}
    try:
        import psycopg
        with (nullcontext(connection) if connection is not None else
              psycopg.connect(database_url, connect_timeout=10)) as owned:
            with owned.cursor() as cursor:
                cursor.execute("""with current_plans as (
                    select i.operating_date, g.plan_json, g.generation from
                    public.rootline_water_energy_plan_identities i join
                    public.rootline_water_energy_plan_generations g on
                    g.plan_id=i.plan_id and g.generation=i.current_generation
                    where i.operating_date < %s
                    and g.plan_json->'daily_program'->>'version'=%s
                ), latest as (select max(operating_date) as day from current_plans)
                select case when i.operating_date >= %s then i.plan_json
                    else jsonb_build_object('plan_id',i.plan_json->'plan_id',
                        'operating_date',i.plan_json->'operating_date',
                        'daily_program',jsonb_build_object(
                            'version',i.plan_json->'daily_program'->'version',
                            'carry_origins',case when i.operating_date=latest.day then
                                i.plan_json->'daily_program'->'carry_origins' else '[]'::jsonb end,
                            'base_tasks',coalesce((select jsonb_agg(jsonb_build_object(
                                'task_id',t->'task_id','carry_allocations',t->'carry_allocations',
                                'program_task_id',t->'program_task_id','zone_decision',t->'zone_decision',
                                'weekly_obligation',t->'weekly_obligation',
                                'requested_total_duration_minutes',t->'requested_total_duration_minutes'))
                                from jsonb_array_elements(i.plan_json->'daily_program'->'base_tasks') t
                                where i.operating_date=latest.day or
                                jsonb_array_length(coalesce(t->'carry_allocations','[]'::jsonb))>0),
                                '[]'::jsonb))) end, i.generation
                from current_plans i cross join latest
                where i.operating_date >= %s or i.operating_date=latest.day or exists (
                    select 1 from jsonb_array_elements(i.plan_json->'daily_program'->'base_tasks') t
                    where jsonb_array_length(coalesce(t->'carry_allocations','[]'::jsonb))>0)
                order by i.operating_date""", (selected, DAILY_PROGRAM_VERSION, start, start))
                rows = cursor.fetchall()
        plans, allocation_plans, origin_candidate_plans, origins = [], [], [], {}
        for index, (stored, generation) in enumerate(rows):
            program = _dict(stored.get("daily_program"))
            # Each saved generation carries the full origin/repayment ledger.
            # Only the latest ledger is authoritative; do not concatenate its
            # historical copies or include old full task lists as context.
            origins = {o["origin_id"]: deepcopy(o) for o in program.get("carry_origins", [])
                if o.get("origin_id")}
            reference = {"plan_id": stored.get("plan_id"), "generation": generation,
                "operating_date": stored.get("operating_date")}
            if str(stored.get("operating_date") or "") >= start.isoformat():
                plans.append(dict(reference, tasks=deepcopy(program.get("base_tasks", []))))
            else:
                if index == len(rows) - 1:
                    # After an extended outage the last programme's own work
                    # may not have become carry yet. Preserve only the fields
                    # needed to materialize that origin, not its full context.
                    candidates = [{key: deepcopy(t.get(key)) for key in (
                        "task_id", "program_task_id", "zone_decision", "weekly_obligation",
                        "requested_total_duration_minutes", "carry_allocations")}
                        for t in program.get("base_tasks", [])]
                    for candidate in candidates:
                        candidate["carry_allocations"] = candidate.get("carry_allocations") or []
                    origin_candidate_plans.append(dict(reference, tasks=candidates))
                allocations = [{"task_id": t.get("task_id"),
                    "carry_allocations": deepcopy(t["carry_allocations"])}
                    for t in program.get("base_tasks", []) if t.get("carry_allocations")]
                if allocations:
                    allocation_plans.append(dict(reference, tasks=allocations))
        completed_weeks_end = selected - timedelta(days=selected.weekday())
        present = {p["operating_date"] for p in plans}
        missing = [(start+timedelta(days=i)).isoformat() for i in range(28)
            if (start+timedelta(days=i)).isoformat() not in present]
        return {"status": "partial" if missing else "Available", "from_date": start.isoformat(),
            "completed_weeks_through_date": (completed_weeks_end-timedelta(days=1)).isoformat(),
            "missing_plan_dates": missing,
            "through_date": (selected-timedelta(days=1)).isoformat(), "plans": plans,
            "allocation_plans": allocation_plans,
            "origin_candidate_plans": origin_candidate_plans,
            "carry_origins": list(origins.values()),
            "unresolved_origins": [o for o in origins.values() if o.get("remaining_minutes", 0) > 0]}
    except Exception as exc:
        return {"status": UNAVAILABLE, "plans": [], "unresolved_origins": [],
            "error_type": type(exc).__name__}


def ensure_saved_daily_program(operating_date, *, database_url=None, now=None,
        actor_identity="OOM_SAKKIE_ROOTLINE_SCHEDULER", connection=None,
        evidence_loader=None, forecast_reader=None, _replace_history=False):
    """Serialize initial binding under the exact existing append date lock."""
    selected = date.fromisoformat(str(operating_date)).isoformat()
    now = _as_za(now or datetime.now(timezone.utc))
    database_url = str(database_url or os.getenv(DATABASE_URL_ENV, "")).strip()
    if not database_url and connection is None:
        return _unavailable("database_not_configured", selected), 503
    if connection is None:
        current, status = get_current_water_energy_plan(selected, database_url,
            **({"_omit_replaced_history": True} if _replace_history else {}))
        if _saved_program(current):
            return current, status
    try:
        from modules.oom_sakkie.bounded_postgres_read import connect_bounded_rootline_postgres
        from modules.telemetry.weather_service import get_weather_forecast
        with (nullcontext(connection) if connection is not None else
              connect_bounded_rootline_postgres(database_url=database_url, read_only=False)) as owned:
            with owned.cursor() as cursor:
                # Only initial programmes use this namespace-wide fence. It
                # serializes the one-time transition across a midnight race.
                cursor.execute("select pg_advisory_xact_lock(hashtextextended(%s,0))",
                    ("rootline-water-energy:daily-program-transition",))
                cursor.execute("select pg_advisory_xact_lock(hashtextextended(%s,0))",
                    ("rootline-water-energy:" + selected,))
            current, status = get_current_water_energy_plan(selected, database_url, connection=owned)
            if _saved_program(current):
                return current, status
            if current.get("status") not in {"no_current_water_energy_plan"} and current.get("success") is not True:
                return current, status
            if selected == now.date().isoformat() and _safe_plan(current):
                with owned.cursor() as cursor:
                    cursor.execute("""select exists(select 1 from
                        public.rootline_water_energy_plan_generations
                        where plan_json->'daily_program'->>'version'=%s)""",
                        (DAILY_PROGRAM_VERSION,))
                    transitioned = cursor.fetchone()[0]
                if not transitioned:
                    adopted = _adopt_current_day_program(current, now)
                    return _append_program_readback(adopted, actor_identity, database_url, owned)
            packet, forecast_status = (forecast_reader or get_weather_forecast)(days=1,
                database_url=database_url, as_of=now, operating_date=selected, nightly=True)
            if forecast_status >= 400 or packet.get("success") is not True:
                return _unavailable("nightly_forecast_missing_new_starts_held", selected), 200
            evidence, _, _ = (evidence_loader or read_current_water_energy_evidence)(
                operating_date=selected, database_url=database_url, now=now,
                forecast_mode="nightly_pinned", forecast_packet=packet)
            history = read_program_history(selected, database_url, connection=owned)
            if history.get("status") == UNAVAILABLE:
                return _unavailable("canonical_program_history_unavailable_new_starts_held", selected), 503
            plan = build_daily_program(evidence, selected, now=now, history=history)
            result, status = _append_program_readback(plan, actor_identity, database_url, owned)
            if status >= 400:
                raise RuntimeError("daily_program_append_failed")
            return result, status
    except Exception as exc:
        return _unavailable("saved_daily_program_unavailable", selected, exc), 503




def _program_persistence_error(code, action, observed):
    """Keep only finite diagnostic fields; preserve the existing RuntimeError fence."""
    from modules.telemetry.rootline_failure_diagnostics import sanitize_failure
    value = observed if isinstance(observed, dict) else {}
    details = sanitize_failure(value.get("failure_diagnostics"))
    details.update(sanitize_failure({"store_action": action, "plan_status": value.get("status"),
        **({"cause_type": value["error_type"]} if "error_type" in value else {})}))
    if "plan_status" not in details:
        details.update(sanitize_failure({"plan_status": code}))
    failure = RuntimeError(code)
    failure.failure_diagnostics = details
    return failure


def _append_program_readback(plan, actor_identity, database_url, connection):
    written, status = append_water_energy_plan(plan, actor_identity, database_url, connection=connection)
    if status >= 400 or written.get("success") is not True:
        raise _program_persistence_error("daily_program_append_failed", "append_water_energy_plan", written)
    current, read_status = get_current_water_energy_plan(plan["operating_date"], database_url, connection=connection)
    if (read_status >= 400 or current.get("success") is not True or
            any(current.get(k) != written.get(k) for k in ("plan_id", "generation", "evidence_sha256"))):
        raise _program_persistence_error("daily_program_readback_mismatch", "get_current_water_energy_plan", current)
    current.update(created=written.get("created"), superseded_generation=written.get("superseded_generation"))
    return current, status


def _adopt_current_day_program(current, now):
    """One-time deployment transition; preserve the exact existing inert work."""
    if current.get("operating_date") != now.date().isoformat() or not _safe_plan(current):
        raise ValueError("current_day_adoption_invalid")
    plan = deepcopy(current)
    selected = now.date()
    reference = {key: deepcopy(current.get(key)) for key in (
        "plan_id", "generation", "evidence_sha256", "evidence_observed_at")}
    plan["daily_program"] = {"version": DAILY_PROGRAM_VERSION,
        "operating_date": selected.isoformat(),
        "start_at": selected.isoformat() + "T00:00:00+02:00",
        "end_at": (selected+timedelta(days=1)).isoformat() + "T00:00:00+02:00",
        "creation_cutoff": now.isoformat(),
        "canonical_outcome_cutoff": current.get("evidence_observed_at"),
        "provenance": "legacy_current_day_adoption", "legacy_plan": reference,
        "forecast": {"mode": "legacy_provenance_only", "nightly_cycle": None},
        "policy_sha256": _canonical_sha(current.get("operating_knowledge") or {}),
        "base_tasks": deepcopy(current.get("candidate_tasks", [])),
        "base_auxiliary_tasks": deepcopy(current.get("irrigation_auxiliary_tasks", [])),
        "previous_plans": [reference], "history_coverage": "legacy_current_day_only",
        "carry_origins": _reconcile_carry_origins({"plans": []},
            {"irrigation_history": current.get("recent_irrigation_history") or {}},
            (selected+timedelta(days=1)).isoformat()), "adjustments": []}
    plan["replacement_reason"] = "one_time_current_day_program_adopted"
    _hash_program(plan)
    return plan


def ensure_due_daily_program(*, database_url=None, now=None):
    now = _as_za(now or datetime.now(timezone.utc))
    selected = now.date() + (timedelta(days=1) if (now.hour, now.minute) >= (23, 30) else timedelta())
    return ensure_saved_daily_program(selected.isoformat(), database_url=database_url, now=now)


def project_saved_program_for_execution(saved, evidence, *, now=None):
    """Apply live safety to fixed work; do not read or re-evaluate a forecast."""
    now = _as_za(now or datetime.now(timezone.utc))
    if not _saved_program(saved) or saved.get("operating_date") != now.date().isoformat():
        return _unavailable("saved_daily_program_missing_new_starts_held", now.date().isoformat())
    plan = deepcopy(saved)
    if evidence.get("evidence_purpose") == "managed":
        return _project_managed_live_fields(plan, evidence, now)
    power, weather, tanks = (_dict(evidence.get(k)) for k in ("power", "weather", "tanks"))
    history = _dict(evidence.get("irrigation_history"))
    # The saved reserve is provenance only. Current managed energy uses the
    # standing policy and real observations, never forecast-derived reserves.
    from modules.telemetry.rootline_energy_policy import managed_energy_decision
    energy = managed_energy_decision(power, now=now, owner_controls=evidence.get("owner_controls"))
    reserve = {"governing_reserve_soc_pct": OPERATING_KNOWLEDGE["energy"]["learned_reserve_candidates_pct"]["uncertain"],
        "absolute_floor_soc_pct": OPERATING_KNOWLEDGE["energy"]["absolute_discretionary_floor_soc_pct"],
        "governing_reason": "standing_discretionary_policy_current_observations",
        "discretionary_battery_energy_available": energy["mixing_eligible"]}
    rain = _rain_effect(weather, _freshness(weather, now), {}, UNAVAILABLE)
    current = _irrigation_tasks(_dict(evidence.get("irrigation")), history,
        reserve, rain, weather, {}, tanks, _tank_freshness(tanks, now), power,
        _freshness(power, now), _freshness(weather, now), now, plan["operating_date"])
    live_tasks = {t["task_id"]: t for t in current}
    advisor_zones = {str(z.get("zone_id")): z for z in
        _dict(evidence.get("irrigation")).get("zones", [])}
    plan["candidate_tasks"] = deepcopy(plan["daily_program"]["base_tasks"])
    for task in plan["candidate_tasks"]:
        live = live_tasks.get(task["task_id"])
        if live is None:
            if task["task_id"] == "borehole":
                live = _borehole_task(tanks, _tank_freshness(tanks, now),
                    _dict(evidence.get("water_demand")), rain, reserve, power=power, now=now,
                    owner_controls=evidence.get("owner_controls"))
            elif task["task_id"] == "solar_transfer":
                live = _transfer_task(tanks, _tank_freshness(tanks, now),
                    _dict(evidence.get("water_demand")), reserve)
            else:
                continue
        task["current_weekly_obligation"] = deepcopy(live.get("weekly_obligation"))
        task["live_adjustment_reason"] = live.get("reason")
        for key in ("zone_decision", "recommendation", "preferred_window", "dependencies",
                    "incomplete_parent_job", "stale_incomplete_parent_jobs", "contained_parent_jobs"):
            if key in live:
                task[key] = deepcopy(live[key])
        # Keep the original rationale, rank, duration and weekly obligation in
        # the execution digest. Fresh history/containment is evaluated separately.
        if task["task_id"].startswith("irrigation_"):
            zone = task["task_id"].removeprefix("irrigation_")
            parent = _dict(task.get("incomplete_parent_job"))
            if _dict(parent.get("projection")).get("status") == "job_deferred":
                task.update(zone_decision="Hold", recommendation="Hold",
                    live_adjustment_reason="consumed_original_job_deferred_to_next_normal_program")
            elif task.get("zone_decision") in {"Run now", "Run later"} and (
                    _freshness(weather, now) != "fresh" or
                    advisor_zones.get(zone, {}).get("live_rain_release_proven") is not True):
                task.update(zone_decision="Hold", recommendation="Hold",
                    live_adjustment_reason="current_local_weather_release_unproven")
        if isinstance(task.get("weekly_obligation"), dict):
            task["weekly_obligation"]["ledger_complete_through"] = _dict(live.get("weekly_obligation")).get("ledger_complete_through")
        if task["task_id"].startswith("irrigation_") and not task.get("planned_duration_minutes"):
            task.update(zone_decision="Hold", recommendation="Hold")
    batch = build_fertilizer_batch_lifecycle(observations=evidence.get("fertilizer_batch_observations"),
        executions=evidence.get("fertilizer_executions"), now=now)
    auxiliary = build_auxiliary_tasks(batch=batch, power=power,
        verified_mixing=evidence.get("fertilizer_executions"),
        mixing_history_complete_through=evidence.get("fertilizer_history_complete_through"),
        active_irrigation_context=evidence.get("active_irrigation_context"), now=now,
        owner_controls=evidence.get("owner_controls"))
    plan["current_power"] = {"status": _freshness(power, now),
        "age_minutes": _age_minutes(power, now), **deepcopy(power)}
    plan.update(recent_irrigation_history=deepcopy(history), managed_energy_decision=energy,
        irrigation_auxiliary_devices=auxiliary["irrigation_auxiliary_devices"],
        irrigation_auxiliary_tasks=auxiliary["irrigation_auxiliary_tasks"],
        fertilizer_batch_lifecycle=batch, live_evidence_cutoff=now.isoformat(),
        current_local_weather=deepcopy(weather))
    plan["daily_program"]["carry_origins"] = _reconcile_carry_origins({
        "carry_origins": plan["daily_program"].get("carry_origins", []),
        "plans": [{"plan_id": plan["plan_id"], "operating_date": plan["operating_date"],
            "tasks": plan["daily_program"]["base_tasks"]}]}, evidence,
        (now.date()+timedelta(days=1)).isoformat(), include_unstarted=False)
    from modules.telemetry.rootline_owner_controls import apply_controls_to_plan
    apply_controls_to_plan(plan, evidence.get("owner_controls"), now=now)
    _adjust_live_slots(plan, evidence, now)
    plan["status"] = _overall_status(plan["candidate_tasks"])
    plan["authority"] = deepcopy(AUTHORITY)
    return plan


def revise_program_remainder(saved, evidence, *, now=None, database_url=None,
        actor_identity="OOM_SAKKIE_ROOTLINE_SCHEDULER", connection=None):
    """CAS live remainder adjustments without replacing immutable work or claims."""
    candidate = project_saved_program_for_execution(saved, evidence, now=now)
    if candidate.get("success") is not True:
        return candidate, 200
    adjustments = [{"task_id": t["task_id"], "decision": t.get("zone_decision"),
        "reason": t.get("live_adjustment_reason"), "window": t.get("preferred_window"),
        "start_at": t.get("planned_start_at"), "end_at": t.get("planned_end_at")}
        for t in candidate["candidate_tasks"] if t.get("live_adjustment_reason")]
    if (adjustments == saved["daily_program"].get("adjustments") and
            candidate["daily_program"].get("carry_origins") == saved["daily_program"].get("carry_origins")):
        return candidate, 200
    candidate["daily_program"]["adjustments"] = adjustments
    candidate["replacement_reason"] = "live_remaining_work_adjusted"
    _hash_program(candidate)
    try:
        from modules.oom_sakkie.bounded_postgres_read import connect_bounded_rootline_postgres
        with (nullcontext(connection) if connection is not None else
              connect_bounded_rootline_postgres(database_url=database_url, read_only=False)) as owned:
            with owned.cursor() as cursor:
                cursor.execute("select pg_advisory_xact_lock(hashtextextended(%s,0))",
                    ("rootline-water-energy:" + saved["operating_date"],))
                # The normal CAS path needs identity only, not the full history.
                # Keep the same join so a missing generation never authorizes append.
                cursor.execute("""select g.generation
                    from public.rootline_water_energy_plan_identities i
                    join public.rootline_water_energy_plan_generations g
                      on g.plan_id=i.plan_id and g.generation=i.current_generation
                    where i.operating_date=%s""", (saved["operating_date"],))
                generation_row = cursor.fetchone()
            expected = saved.get("generation")
            current_generation = generation_row[0] if generation_row else None
            if not (type(expected) is int and expected > 0
                    and type(current_generation) is int and current_generation == expected):
                current, status = get_current_water_energy_plan(saved["operating_date"], database_url, connection=owned)
                if current.get("generation") != expected:
                    return current, status
            return _append_program_readback(candidate, actor_identity, database_url, owned)
    except Exception as exc:
        return _unavailable("daily_program_revision_unavailable", saved["operating_date"], exc), 503


def get_current_water_energy_plan(operating_date=None, database_url=None, *, connection=None,
        _omit_replaced_history=False):
    selected = str(operating_date or datetime.now(ZA_TZ).date().isoformat())[:10]
    database_url = str(database_url or os.getenv(DATABASE_URL_ENV, "")).strip()
    if not database_url and connection is None:
        return _unavailable("database_not_configured", selected), 503
    try:
        from modules.oom_sakkie.bounded_postgres_read import connect_bounded_rootline_postgres
        with (nullcontext(connection) if connection is not None else
              connect_bounded_rootline_postgres(database_url=database_url, read_only=True)) as connection:
            with connection.cursor() as cursor:
                # Internal consumers immediately replace this history, or only
                # project managed fields. Legacy adoption and canonical APIs stay full.
                projection = ("case when g.plan_json->'success'='true'::jsonb "
                    "and g.plan_json->'daily_program'->'version'=to_jsonb(%s::text) "
                    "then g.plan_json-'recent_irrigation_history' else g.plan_json end"
                    if _omit_replaced_history else "g.plan_json")
                cursor.execute(
                    """
                    select """ + projection + """, g.generation, g.evidence_sha256,
                           g.evidence_observed_at, g.replacement_reason
                      from public.rootline_water_energy_plan_identities i
                      join public.rootline_water_energy_plan_generations g
                        on g.plan_id=i.plan_id and g.generation=i.current_generation
                     where i.operating_date=%s
                    """,
                    (DAILY_PROGRAM_VERSION, selected) if _omit_replaced_history else (selected,),
                )
                row = cursor.fetchone()
    except Exception as exc:
        return _unavailable("water_energy_schema_unavailable", selected, exc), 200
    if not row:
        return _unavailable("no_current_water_energy_plan", selected), 200
    plan = dict(row[0])
    plan.update(
        generation=row[1],
        evidence_sha256=row[2],
        evidence_observed_at=row[3].isoformat(),
        replacement_reason=row[4],
    )
    plan["authority"] = deepcopy(AUTHORITY)
    return plan, 200


def get_oom_sakkie_water_energy_summary(operating_date=None, database_url=None):
    """Return the same protected plan as a small read-only practical summary."""
    plan, status = get_current_water_energy_plan(operating_date, database_url)
    if plan.get("success") is not True:
        return plan, status
    return {
        "success": True,
        "plan_id": plan.get("plan_id"),
        "generation": plan.get("generation"),
        "operating_date": plan.get("operating_date"),
        "summary": plan.get("oom_sakkie_summary"),
        "reserve": plan.get("battery_reserve"),
        "rain": plan.get("rain_capture"),
        "tasks": plan.get("candidate_tasks", []),
        "evidence_gaps": plan.get("evidence_gaps", []),
        "authority": deepcopy(AUTHORITY),
    }, 200


def build_current_water_energy_plan(operating_date=None, database_url=None, now=None):
    """Read supported evidence and build an in-memory advisory candidate."""
    evidence, selected, now = read_current_water_energy_evidence(
        operating_date=operating_date,
        database_url=database_url,
        now=now,
    )
    return build_water_energy_plan(evidence, selected, now=now)



def _read_managed_live_evidence(operating_date, database_url, now, *, pending_devices, evidence_cutoff=None):
    """Fresh admission facts for the actual pending managed devices only."""
    from modules.telemetry.power_service import get_current_power_state
    from modules.telemetry.rootline_bounded_read_group import run_bounded_read_group
    now = _as_za(now or datetime.now(timezone.utc))
    selected = str(operating_date or now.date().isoformat())[:10]
    if not isinstance(pending_devices, (list, tuple, set, frozenset)):
        raise ValueError("managed_pending_device_scope_required")
    pending = set(pending_devices)
    if evidence_cutoff is not None and (not isinstance(evidence_cutoff, datetime)
            or evidence_cutoff.tzinfo is None or _as_za(evidence_cutoff) != now):
        raise ValueError("reporting_cutoff_epoch_mismatch")
    as_of = {"as_of": evidence_cutoff} if evidence_cutoff is not None else {}
    bounded = {"evidence_cutoff": evidence_cutoff} if evidence_cutoff is not None else {}
    from modules.telemetry.rootline_owner_controls import load_runtime_owner_controls
    readers = {"power": lambda: get_current_power_state(database_url=database_url, **as_of),
        "owner_controls": lambda: load_runtime_owner_controls(database_url, now=now)}
    needs_program = bool(pending & {"FERTILIZER-MIXER-CH2", "FERTILIZER-INJECTION-CH1", "BOREHOLE-1-MINI-R4-CH1"})
    if needs_program:
        readers["saved_daily_plan"] = lambda: get_current_water_energy_plan(
            selected, database_url, _omit_replaced_history=True)
        readers["managed_devices"] = lambda: _read_managed_device_evidence(database_url, now, **bounded)
    loaded = run_bounded_read_group(readers, max_workers=3, deadline_seconds=25)
    managed = loaded.get("managed_devices") or {}
    power, power_status = loaded["power"]
    evidence = {"power": _normalize_power(power) if power_status < 400 else {},
        "owner_controls": loaded["owner_controls"],
        "forecast": {}, "forecast_mode": "live_only", "evidence_purpose": "managed",
        "pending_devices": sorted(pending),
        "saved_daily_plan": loaded.get("saved_daily_plan", ({}, 200))[0],
        "fertilizer_batch_observations": managed.get("fertilizer_batch_observations") or [],
        "fertilizer_executions": managed.get("fertilizer_executions") or [],
        "fertilizer_sequence_history": managed.get("fertilizer_sequence_history") or [],
        "fertilizer_history_complete_through": managed.get("fertilizer_history_complete_through"),
        "active_irrigation_context": managed.get("active_irrigation_context"),
        "irrigation_schedule_context": managed.get("irrigation_schedule_context"),
        "borehole_interlocks": managed.get("borehole_interlocks")}
    return evidence, selected, now


def _project_managed_live_fields(plan, evidence, now):
    from modules.telemetry.rootline_energy_policy import managed_energy_decision
    power = _dict(evidence.get("power"))
    batch = build_fertilizer_batch_lifecycle(observations=evidence.get("fertilizer_batch_observations"),
        executions=evidence.get("fertilizer_executions"), now=now)
    auxiliary = build_auxiliary_tasks(batch=batch, power=power,
        verified_mixing=evidence.get("fertilizer_executions"),
        mixing_history_complete_through=evidence.get("fertilizer_history_complete_through"),
        active_irrigation_context=evidence.get("active_irrigation_context"), now=now,
        owner_controls=evidence.get("owner_controls"))
    plan.update(managed_energy_decision=managed_energy_decision(power, now=now, owner_controls=evidence.get("owner_controls")),
        irrigation_auxiliary_devices=auxiliary["irrigation_auxiliary_devices"],
        irrigation_auxiliary_tasks=auxiliary["irrigation_auxiliary_tasks"],
        fertilizer_batch_lifecycle=batch, live_evidence_cutoff=now.isoformat())
    plan["current_power"] = {"status": _freshness(power, now),
        "age_minutes": _age_minutes(power, now), **deepcopy(power)}
    from modules.telemetry.rootline_owner_controls import apply_controls_to_plan
    return apply_controls_to_plan(plan, evidence.get("owner_controls"), now=now)


def read_current_water_energy_evidence(
    operating_date=None, database_url=None, now=None, *, evidence_cutoff=None,
    forecast_mode="current", forecast_packet=None, purpose="irrigation", pending_devices=None,
    _reporting_readers=None, _reporting_results=None
):
    """Read canonical ROOTLINE evidence without persisting a plan or observation."""
    presentation_names = {"presentation_provider_availability", "presentation_input_health"}
    if _reporting_readers is not None or _reporting_results is not None:
        if (purpose != "irrigation" or forecast_mode != "live_only" or evidence_cutoff is None
                or not isinstance(_reporting_readers, dict) or set(_reporting_readers) != presentation_names
                or not all(callable(reader) for reader in _reporting_readers.values())
                or type(_reporting_results) is not dict or _reporting_results):
            raise ValueError("reporting_presentation_scope_invalid")
    if purpose == "managed":
        if forecast_mode != "live_only":
            raise ValueError("managed_evidence_requires_live_only")
        return _read_managed_live_evidence(operating_date, database_url, now,
            pending_devices=pending_devices, evidence_cutoff=evidence_cutoff)
    if purpose != "irrigation":
        raise ValueError("rootline_evidence_purpose_invalid")
    from modules.telemetry.power_service import get_current_power_state
    from modules.telemetry.weather_service import (
        get_current_weather_state,
        get_weather_forecast,
    )
    from modules.telemetry.rootline_daily_advisor import get_rootline_daily_advisor
    from modules.telemetry.rootline_device_registry import IRRIGATION_ZONE_IDS

    now = _as_za(now or datetime.now(timezone.utc))
    selected = str(operating_date or now.date().isoformat())[:10]
    if forecast_mode not in {"current", "nightly_pinned", "live_only"}:
        raise ValueError("forecast_evidence_mode_invalid")
    if forecast_mode == "nightly_pinned" and not isinstance(forecast_packet, dict):
        raise ValueError("pinned_forecast_required")
    reporting = evidence_cutoff is not None
    if reporting:
        if not isinstance(evidence_cutoff, datetime) or evidence_cutoff.tzinfo is None:
            raise ValueError("reporting_cutoff_requires_aware_datetime")
        if now != _as_za(evidence_cutoff):
            raise ValueError("reporting_cutoff_epoch_mismatch")
    as_of = {"as_of": evidence_cutoff} if reporting else {}
    bounded = {"evidence_cutoff": evidence_cutoff} if reporting else {}

    from threading import Lock
    execution_scope = {}
    if reporting:
        from modules.telemetry.rootline_irrigation_history import _reporting_execution_rows
        execution_scope["_execution_rows"] = _reporting_execution_rows(
            database_url, evidence_cutoff=evidence_cutoff)
    power_lock, power_cache = Lock(), {}
    def read_power_once():
        with power_lock:
            if "packet" not in power_cache:
                power_cache["packet"] = get_current_power_state(database_url=database_url, **as_of)
            return power_cache["packet"]

    def read_advisor():
        if forecast_mode != "current":
            from modules.telemetry.rootline_daily_brief import get_rootline_daily_brief
            from modules.telemetry.weather_service import get_weather_control_snapshot
            brief_readers = {"weather_snapshot": lambda: get_weather_control_snapshot(
                database_url=database_url, now=now),
                "power": read_power_once}
            if forecast_mode == "nightly_pinned":
                brief_readers["forecast"] = lambda: (deepcopy(forecast_packet), 200)
            return get_rootline_daily_advisor(selected, now=now, database_url=database_url,
                brief_reader=lambda: get_rootline_daily_brief(selected, now=now,
                    database_url=database_url, readers=brief_readers))
        if not reporting:
            return get_rootline_daily_advisor(selected, now=now, database_url=database_url)
        from modules.telemetry.rootline_daily_brief import get_rootline_daily_brief
        from modules.telemetry.weather_service import get_weather_control_snapshot
        # Preserve the canonical local-weather/dry-interval proof and standing
        # policy. Legacy mutable daily aggregates have no historical contract;
        # the brief represents their absence as Unavailable instead of admitting
        # diagnostics computed after the scheduled reporting epoch.
        return get_rootline_daily_advisor(selected, now=now, database_url=database_url,
            brief_reader=lambda: get_rootline_daily_brief(selected, now=now,
                database_url=database_url, readers={
                    "weather_snapshot": lambda: get_weather_control_snapshot(
                        database_url=database_url, now=now),
                    "forecast": lambda: get_weather_forecast(3,
                        database_url=database_url, **as_of),
                    "power": lambda: get_current_power_state(
                        database_url=database_url, **as_of),
                }))
    # These sources are independent read models. Loading them serially can add
    # several individually bounded database waits and exceed the enclosing web
    # worker deadline before protected execution reaches its claim boundary.
    # Keep each source's own timeout/fail-closed contract while bounding the
    # aggregate latency to the slowest source instead of their sum.
    from modules.telemetry.rootline_bounded_read_group import run_bounded_read_group
    from modules.telemetry.rootline_owner_controls import load_runtime_owner_controls
    readers = {
        "owner_controls": lambda: load_runtime_owner_controls(database_url, now=now),
        "power": read_power_once,
        "forecast": lambda: get_weather_forecast(days=3, database_url=database_url, **as_of),
        "advisor": read_advisor,
        "balances": lambda: read_latest_zone_water_balances(database_url, now=now),
        "history": lambda: _read_historical_context(database_url, **bounded),
        "irrigation_history": lambda: _read_recent_irrigation_history(
            database_url, now, **bounded, **execution_scope),
        "tanks": lambda: _read_latest_tank_observation(database_url, **bounded),
        "owner_zone_need": lambda: _read_latest_owner_zone_need(database_url, now, **bounded),
        "managed_devices": lambda: _read_managed_device_evidence(
            database_url, now, **bounded, **execution_scope),
    }
    if forecast_mode == "live_only":
        readers.pop("forecast")
        readers.pop("history")
        readers["saved_daily_plan"] = lambda: get_current_water_energy_plan(
            selected, database_url, _omit_replaced_history=True)
    elif forecast_mode == "nightly_pinned":
        readers["forecast"] = lambda: (deepcopy(forecast_packet), 200)
    # The advisor is itself a bounded aggregate of canonical reads and can
    # legitimately consume most of its 18-second inner deadline. Give that
    # reader a worker immediately and keep the outer bound above the nested
    # contract so normal queueing jitter cannot turn a safe read into a false
    # database outage.
    # Decorations share the existing worker cap and cutoff, but never enter
    # canonical evidence, hashes, persistence or admission/cutoff traversal.
    if _reporting_readers is not None:
        readers.update(_reporting_readers)
    loaded = run_bounded_read_group(readers,max_workers=4,deadline_seconds=25)
    if _reporting_readers is not None:
        _reporting_results.update({name: loaded.pop(name) for name in presentation_names})
    power_packet, _ = loaded["power"]
    forecast_packet, _ = loaded.get("forecast", ({}, 200))
    advisor, _ = loaded["advisor"]
    # Use the same current row that proved the advisor's dry interval.
    weather_packet = advisor.get("current_weather_packet") or {}
    balances = loaded["balances"]
    irrigation_history = loaded["irrigation_history"]
    water_credits = irrigation_history.get("water_credits") or {
        "status": "Unavailable", "credits": [], "by_execution": {}}
    advisor_zones=deepcopy(advisor.get("zones", []))
    for zone in advisor_zones:
        if isinstance(zone,dict):
            zone["water_balance"]=_dict(balances.get("zones")).get(
                str(zone.get("zone_id")),{"status":UNAVAILABLE})
            zone_id = str(zone.get("zone_id"))
            zone_credits = [row for row in water_credits.get("credits", [])
                            if row.get("zone_id") == zone_id]
            zone["water_credit"] = {"status": "Available" if zone_credits else "Unknown",
                "delivered_volume_litres": round(sum(float(row["delivered_volume_litres"])
                    for row in zone_credits), 3) if zone_credits else "Unknown",
                "credits": zone_credits,
                "dependency": None if zone_credits else "measured_volume_or_supported_calibration_required"}
    history = loaded.get("history") or _dict(loaded.get("saved_daily_plan", ({},))[0]).get("historical_context") or {"status": UNAVAILABLE}
    tanks = loaded["tanks"]
    owner_zone_need = loaded["owner_zone_need"]
    managed = loaded["managed_devices"] if isinstance(
        loaded.get("managed_devices"), dict) else {}
    if isinstance(owner_zone_need, dict) and owner_zone_need.get("status") == "Available":
        matching = next((zone for zone in advisor_zones
                         if zone.get("zone_id") == owner_zone_need.get("zone_id")), None)
        if matching is not None:
            matching.update({"visible_need": "visible_need",
                "visible_need_observed_at": owner_zone_need["observed_at"],
                "visible_need_source": owner_zone_need["source"]})
    failure_packets = (("power", power_packet), ("weather", weather_packet),
        ("forecast", forecast_packet), ("history", history), ("tanks", tanks), ("balances", balances))
    database_failures = [str(packet.get("error_type")) for _, packet in failure_packets
        if isinstance(packet, dict) and packet.get("error_type")]
    from modules.telemetry.rootline_failure_diagnostics import sanitize_input_failures
    failure_sources = sanitize_input_failures([{"source": source, "cause_type": packet.get("error_type")}
        for source, packet in failure_packets if isinstance(packet, dict) and packet.get("error_type")])
    evidence = {
        "owner_controls": loaded["owner_controls"],
        "power": _normalize_power(power_packet),
        "weather": _normalize_weather(weather_packet),
        "forecast": _normalize_forecast(forecast_packet),
        "irrigation": {
            "zones": advisor_zones,
            "active_zone": None,
            "source": "rootline_daily_advisor",
            "advisor_generated_at": str(advisor.get("generated_at") or ""),
            "advisor_operating_date": str(advisor.get("operating_date") or ""),
            "adaptive_management": {
                "enabled": True,
                "contract_version": "rootline_adaptive_irrigation_v1",
                "zones": [{"zone_id": identity} for identity in
                    IRRIGATION_ZONE_IDS],
                "target_days_per_week": 4,
                "max_execution_minutes": 120 if timed_control_enabled() else 60,
                "simultaneous_zones_allowed": False,
                "segment_two_requires_fresh_decision": not timed_control_enabled(),
            },
            "owner_candidate": {
                "zone_id": "B12345",
                "operating_date": "2026-08-01",
                "source": "owner_confirmed_ROOTLINE_policy_20260801",
            },
        },
        "history": history,
        "irrigation_history": irrigation_history,
        "tanks": tanks,
        "database_read_failures": database_failures,
        "water_demand": {
            "status": "standing_essential",
            "owner_reclassification_required": False,
        },
        "water_balance":balances,
        "water_credits":water_credits,
        "fertilizer_batch_observations": managed.get(
            "fertilizer_batch_observations") or [],
        "fertilizer_executions": managed.get("fertilizer_executions") or [],
        "fertilizer_history_complete_through": managed.get(
            "fertilizer_history_complete_through"),
        "active_irrigation_context": managed.get("active_irrigation_context"),
        "irrigation_schedule_context": managed.get("irrigation_schedule_context"),
        "borehole_interlocks": managed.get("borehole_interlocks"),
    }
    if failure_sources:
        evidence["database_read_failure_sources"] = failure_sources
    if forecast_mode == "live_only":
        evidence["saved_daily_plan"] = loaded["saved_daily_plan"][0]
        evidence["forecast_mode"] = "live_only"
    elif forecast_mode == "nightly_pinned":
        evidence["forecast_mode"] = "nightly_pinned"
    return evidence, selected, now


def append_water_energy_plan(plan, actor_identity, database_url=None, *, connection=None):
    if not actor_identity:
        return {"success": False, "status": "owner_identity_required"}, 403
    if not _safe_plan(plan):
        return {"success": False, "status": "unsafe_or_invalid_plan"}, 400
    database_url = str(database_url or os.getenv(DATABASE_URL_ENV, "")).strip()
    if not database_url and connection is None:
        return {"success": False, "status": "database_not_configured"}, 503
    try:
        import psycopg
        with (nullcontext(connection) if connection is not None else
              psycopg.connect(database_url, connect_timeout=10)) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    select created, superseded_generation, generation
                      from public.rootline_append_water_energy_plan(
                        %s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s
                      )
                    """,
                    (
                        plan["plan_id"], plan["operating_date"],
                        plan["evidence_sha256"], plan["evidence_observed_at"],
                        plan["replacement_reason"], plan["status"],
                        json.dumps(_plan_evidence(plan), sort_keys=True),
                        json.dumps(plan, sort_keys=True), actor_identity,
                    ),
                )
                created, superseded, generation = cursor.fetchone()
        result = deepcopy(plan)
        result.update(
            generation=generation,
            created=created,
            superseded_generation=superseded,
            writes_performed=bool(created),
        )
        result["authority"] = deepcopy(AUTHORITY)
        return result, 201 if created else 200
    except Exception as exc:
        from modules.telemetry.rootline_failure_diagnostics import exception_failure, sanitize_failure
        failure = exception_failure(exc)
        failure.update(sanitize_failure({"sqlstate": getattr(exc, "sqlstate", None)}))
        return {
            "success": False,
            "status": "water_energy_plan_append_failed",
            "error_type": exc.__class__.__name__,
            "failure_diagnostics": failure,
            "authority": deepcopy(AUTHORITY),
        }, 503


def record_tank_observation(payload, actor_identity, database_url=None):
    payload = payload if isinstance(payload, dict) else {}
    if not actor_identity:
        return {"success": False, "status": "owner_identity_required"}, 403
    try:
        storage_fraction = _fraction(payload.get("storage_fraction"), "storage_fraction")
        reservoir_fraction = _fraction(payload.get("reservoir_fraction"), "reservoir_fraction")
        storage = None if storage_fraction else _optional_count(payload.get("storage_reported_count"), 5)
        reservoir = None if reservoir_fraction else _optional_count(payload.get("reservoir_reported_count"), 12)
        storage_state = _tank_state(payload.get("storage_state"))
        reservoir_state = _tank_state(payload.get("reservoir_state"))
        if storage is None and reservoir is None and not storage_fraction and not reservoir_fraction:
            raise ValueError("one_count_required")
        observed = datetime.fromisoformat(str(payload["observed_at"]).replace("Z", "+00:00"))
        if observed.tzinfo is None:
            raise ValueError("observed_at_timezone_required")
        if observed.astimezone(timezone.utc) > datetime.now(timezone.utc):
            raise ValueError("future_observation_prohibited")
        source = str(payload.get("source") or "owner_dashboard")
        if source not in {"owner_dashboard", "oom_sakkie_owner"}:
            raise ValueError("invalid_source")
        key = str(payload.get("idempotency_key") or "").strip()
        if not key:
            raise ValueError("idempotency_key_required")
        provider_message_id = str(payload.get("provider_message_id") or "").strip()
        if (storage_fraction or reservoir_fraction) and not provider_message_id:
            raise ValueError("provider_message_id_required_for_fraction")
    except (KeyError, TypeError, ValueError) as exc:
        return {"success": False, "status": str(exc)}, 400
    identity = "ROOTLINE-TANK-" + sha256(key.encode()).hexdigest()[:24].upper()
    database_url = str(database_url or os.getenv(DATABASE_URL_ENV, "")).strip()
    try:
        import psycopg
        with psycopg.connect(database_url, connect_timeout=10) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    insert into public.rootline_tank_observations (
                      observation_id,idempotency_key,storage_reported_count,
                      reservoir_reported_count,storage_state,reservoir_state,
                      observed_at,reporter_identity,source,
                      storage_fraction_numerator,storage_fraction_denominator,
                      reservoir_fraction_numerator,reservoir_fraction_denominator,
                      provider_message_id
                    ) values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    on conflict (idempotency_key) do nothing
                    returning observation_id
                    """,
                    (identity, key, storage, reservoir, storage_state,
                     reservoir_state, observed, actor_identity, source,
                     *(storage_fraction or (None,None)),*(reservoir_fraction or (None,None)),
                     provider_message_id or None),
                )
                created = cursor.fetchone() is not None
                cursor.execute(
                    """select observation_id,storage_reported_count,reservoir_reported_count,
                              storage_state,reservoir_state,observed_at,
                              reporter_identity,source,
                              storage_fraction_numerator,storage_fraction_denominator,
                              reservoir_fraction_numerator,reservoir_fraction_denominator,
                              provider_message_id
                         from public.rootline_tank_observations
                        where idempotency_key=%s""",
                    (key,),
                )
                row = cursor.fetchone()
        expected_observed = observed.astimezone(timezone.utc)
        actual_observed = row[5].astimezone(timezone.utc)
        if (
            row[1] != storage or row[2] != reservoir
            or row[3] != storage_state or row[4] != reservoir_state
            or actual_observed != expected_observed
            or row[6] != actor_identity or row[7] != source
            or (row[8],row[9]) != (storage_fraction or (None,None))
            or (row[10],row[11]) != (reservoir_fraction or (None,None))
            or row[12] != (provider_message_id or None)
        ):
            return {
                "success": False,
                "status": "tank_observation_idempotency_conflict",
                "observation_id": row[0],
                "hardware_control_performed": False,
            }, 409
        return {
            "success": True, "status": "recorded" if created else "exact_replay",
            "created": created, "observation_id": row[0],
            "storage_reported_count": row[1], "reservoir_reported_count": row[2],
            "storage_state": row[3], "reservoir_state": row[4],
            "observed_at": row[5].isoformat(), "reporter": row[6], "source": row[7],
            "provider_message_id": row[12],
            "storage_fraction": list(row[8:10]) if row[8] is not None else None,
            "reservoir_fraction": list(row[10:12]) if row[10] is not None else None,
            "litres_inferred": False, "hardware_control_performed": False,
        }, 201 if created else 200
    except Exception as exc:
        return {"success": False, "status": "tank_observation_write_failed",
                "error_type": exc.__class__.__name__, "write_outcome": "indeterminate"}, 503


def record_tank_observations_transactional(payloads, actor_identity, database_url=None):
    """Append independent tank observations atomically and prove exact readback."""
    if not actor_identity or not isinstance(payloads, list) or not 1 <= len(payloads) <= 2:
        return {"success": False, "status": "tank_observation_batch_invalid"}, 400
    normalized = []
    try:
        for payload in payloads:
            if not isinstance(payload, dict):
                raise ValueError("tank_observation_batch_invalid")
            storage_fraction = _fraction(payload.get("storage_fraction"), "storage_fraction")
            reservoir_fraction = _fraction(payload.get("reservoir_fraction"), "reservoir_fraction")
            if bool(storage_fraction) == bool(reservoir_fraction):
                raise ValueError("one_independent_tank_required")
            observed = datetime.fromisoformat(str(payload["observed_at"]).replace("Z", "+00:00"))
            if observed.tzinfo is None or observed.astimezone(timezone.utc) > datetime.now(timezone.utc):
                raise ValueError("observed_at_invalid")
            provider_id = str(payload.get("provider_message_id") or "").strip()
            key = str(payload.get("idempotency_key") or "").strip()
            source = str(payload.get("source") or "")
            if not provider_id or not key or source != "oom_sakkie_owner":
                raise ValueError("provider_bound_observation_required")
            kind = "storage" if storage_fraction else "reservoir"
            fraction = storage_fraction or reservoir_fraction
            state = _tank_state(payload.get(f"{kind}_state"))
            normalized.append({"kind": kind, "fraction": fraction, "state": state,
                "observed": observed, "provider_message_id": provider_id, "key": key, "source": source,
                "identity": "ROOTLINE-TANK-" + sha256(key.encode()).hexdigest()[:24].upper()})
        if len({row["kind"] for row in normalized}) != len(normalized):
            raise ValueError("duplicate_independent_tank")
        if len({row["provider_message_id"] for row in normalized}) != 1:
            raise ValueError("shared_provider_message_required")
    except (KeyError, TypeError, ValueError) as exc:
        return {"success": False, "status": str(exc)}, 400
    database_url = str(database_url or os.getenv(DATABASE_URL_ENV, "")).strip()
    try:
        import psycopg
        created_count = 0
        readback = []
        with psycopg.connect(database_url, connect_timeout=10) as connection:
            with connection.cursor() as cursor:
                for row in normalized:
                    storage = row["kind"] == "storage"
                    cursor.execute("""insert into public.rootline_tank_observations (
                        observation_id,idempotency_key,storage_state,reservoir_state,observed_at,
                        reporter_identity,source,storage_fraction_numerator,storage_fraction_denominator,
                        reservoir_fraction_numerator,reservoir_fraction_denominator,provider_message_id)
                        values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                        on conflict (idempotency_key) do nothing returning observation_id""",
                        (row["identity"], row["key"], row["state"] if storage else UNKNOWN,
                         row["state"] if not storage else UNKNOWN, row["observed"], actor_identity,
                         row["source"], row["fraction"][0] if storage else None,
                         row["fraction"][1] if storage else None, row["fraction"][0] if not storage else None,
                         row["fraction"][1] if not storage else None, row["provider_message_id"]))
                    created_count += int(cursor.fetchone() is not None)
                    cursor.execute("""select observation_id,storage_state,reservoir_state,observed_at,
                        reporter_identity,source,storage_fraction_numerator,storage_fraction_denominator,
                        reservoir_fraction_numerator,reservoir_fraction_denominator,provider_message_id
                        from public.rootline_tank_observations where idempotency_key=%s""", (row["key"],))
                    actual = cursor.fetchone()
                    storage_actual = row["kind"] == "storage"
                    fraction = list(actual[6:8] if storage_actual else actual[8:10])
                    state = actual[1] if storage_actual else actual[2]
                    if (actual[0] != row["identity"] or state != row["state"]
                            or actual[3].astimezone(timezone.utc) != row["observed"].astimezone(timezone.utc)
                            or actual[4] != actor_identity or actual[5] != row["source"]
                            or fraction != list(row["fraction"]) or actual[10] != row["provider_message_id"]):
                        raise ValueError("tank_observation_idempotency_conflict")
                    readback.append({"observation_id": actual[0], "kind": row["kind"],
                        "fraction": fraction, "state": state, "observed_at": actual[3].isoformat(),
                        "provider_message_id": actual[10]})
        generation = sha256(json.dumps(readback, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        return {"success": True, "status": "recorded" if created_count else "exact_replay",
            "created_count": created_count, "observation_ids": [row["observation_id"] for row in readback],
            "observation_generation": generation, "readback": readback,
            "hardware_control_performed": False}, 201 if created_count else 200
    except ValueError as exc:
        return {"success": False, "status": str(exc), "write_outcome": "rolled_back"}, 409
    except Exception as exc:
        return {"success": False, "status": "tank_observation_batch_write_failed",
            "error_type": exc.__class__.__name__, "write_outcome": "indeterminate"}, 503


def _reserve(power, power_state, profile, confidence):
    learned = OPERATING_KNOWLEDGE["energy"]["learned_reserve_candidates_pct"]
    candidate = learned.get(profile, 70) if confidence != UNAVAILABLE else 70
    governing = max(50, candidate)
    soc = _number(power.get("battery_soc_pct"))
    return {
        "absolute_floor_soc_pct": 40,
        "provisional_working_reserve_soc_pct": 50,
        "learned_candidate_soc_pct": candidate,
        "governing_reserve_soc_pct": governing,
        "governing_reason": (
            f"{profile or 'uncertain'} forecast profile; protect historical overnight depletion"
        ),
        "current_soc_pct": soc,
        "discretionary_battery_energy_available": (
            soc is not None and power_state == "fresh" and soc > governing
        ),
        "power_evidence_status": power_state,
        "below_absolute_floor": soc is not None and soc < 40,
    }


def _normalize_power(packet):
    if not isinstance(packet, dict) or packet.get("success") is not True:
        return {}
    current = _dict(packet.get("current"))
    source = _dict(packet.get("source"))
    return {
        "observed_at": source.get("last_reading_at"),
        "stale_after_minutes": source.get("stale_after_minutes", 15),
        "battery_soc_pct": current.get("battery_soc_pct"),
        "battery_power_w": current.get("battery_power_w"),
        "battery_state": current.get("battery_state"),
        "solar_power_w": current.get("solar_power_w"),
        "load_power_w": current.get("load_power_w"),
        "grid_power_w": current.get("grid_power_w"),
        "grid_state": current.get("grid_state"),
        "status": packet.get("status"),
        "conflicting": packet.get("conflicting") is True or current.get("conflicting") is True,
    }


def _normalize_weather(packet):
    if not isinstance(packet, dict) or packet.get("success") is not True:
        return {}
    current = _dict(packet.get("current"))
    source = _dict(packet.get("source"))
    return {
        "observed_at": source.get("last_reading_at"),
        "stale_after_minutes": source.get("stale_after_minutes", 30),
        "rain_rate_mm_h": current.get("rain_rate_mm_h"),
        "rain_today_mm": current.get("rain_today_mm"),
        "temperature_c": current.get("temperature_c"),
        "wind_speed_kmh": current.get("wind_speed_kmh"),
        "status": packet.get("status"),
    }


def _normalize_forecast(packet):
    if not isinstance(packet, dict) or packet.get("success") is not True:
        return {}
    source = _dict(packet.get("source"))
    return {
        "observed_at": source.get("last_forecast_run_at")
            or source.get("forecast_run_at") or source.get("last_reading_at"),
        "stale_after_minutes": source.get("stale_after_minutes", 360),
        "days": deepcopy(packet.get("days", [])),
        "status": packet.get("status"),
        "source": {key: deepcopy(source[key]) for key in (
            "source_id", "provider", "display_name", "attribution") if key in source},
    }


def _read_historical_context(database_url, *, evidence_cutoff=None):
    from modules.oom_sakkie.bounded_postgres_read import connect_bounded_read
    database_url = str(database_url or os.getenv(DATABASE_URL_ENV, "")).strip()
    if not database_url:
        return {"status": UNAVAILABLE}
    try:
        import psycopg
        with connect_bounded_read(database_url=database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    select count(*)::int, round(avg(coverage_pct),1),
                           round(sum(estimated_grid_import_kwh),2),
                           round(sum(estimated_grid_import_kwh*tariff_zar_per_kwh),2)
                      from public.power_daily_rollups
                     where source_id='sunsynk-main-inverter'
                    """ + (" and rollup_date < %s and source_window_end <= %s"
                        " and generated_at <= %s and updated_at <= %s"
                        if evidence_cutoff is not None else ""),
                    ((_as_za(evidence_cutoff).date(), evidence_cutoff,
                        evidence_cutoff, evidence_cutoff)
                        if evidence_cutoff is not None else None),
                )
                days, coverage, grid_kwh, schema_cost = cursor.fetchone()
        return {
            "status": "Available" if days else UNAVAILABLE,
            "daily_rollup_count": days,
            **({"historical_scope": "completed_days_available_at_reporting_cutoff",
                "current_day": UNAVAILABLE} if evidence_cutoff is not None else {}),
            "average_coverage_pct": _number(coverage),
            "estimated_grid_import_kwh": _number(grid_kwh),
            "estimated_grid_cost_at_schema_tariff_zar": _number(schema_cost),
            "owner_provisional_tariff_zar_per_kwh": 9.0,
            "overnight_soc_depletion_median_points": 27,
            "overnight_soc_depletion_p25_p75_points": [22.8, 30.0],
            "solar_surplus_candidate_window": "10:00-15:00 SAST",
            "energy_method": "five_minute_sample_integration_estimated",
            "confidence": "medium",
        }
    except Exception as exc:
        return {"status": UNAVAILABLE, "error_type": exc.__class__.__name__}


def _read_recent_irrigation_history(database_url, now, *, evidence_cutoff=None, _execution_rows=None):
    from modules.telemetry.rootline_irrigation_history import read_canonical_irrigation_history
    return read_canonical_irrigation_history(database_url, now=now,
        **({"_execution_rows": _execution_rows} if _execution_rows is not None else {}),
        **({"evidence_cutoff": evidence_cutoff} if evidence_cutoff is not None else {}))


def _read_managed_device_evidence(database_url, now, *, evidence_cutoff=None, _execution_rows=None):
    """Compose managed-device facts from existing append-only ROOTLINE rails."""
    database_url = str(database_url or os.getenv(DATABASE_URL_ENV, "")).strip()
    if not database_url:
        return {"status": UNAVAILABLE, "irrigation_schedule_context": {"status": "Unknown"}}
    try:
        from modules.oom_sakkie.bounded_postgres_read import (
            connect_bounded_read, connect_bounded_rootline_postgres)
        factory = connect_bounded_rootline_postgres if _execution_rows is not None else connect_bounded_read
        with factory(database_url=database_url) as connection:
            with connection.cursor() as cursor:
                if _execution_rows is None:
                    cursor.execute("""select review_json->'rootline_execution'
                        from public.sam_live_stock_conversation_review_events
                        where event_source='rootline_irrigation_execution'
                          and (jsonb_typeof(review_json->'rootline_execution')
                                   is distinct from 'object'
                               or jsonb_typeof(review_json->'rootline_execution'->'action')
                                   is distinct from 'string'
                               or review_json->'rootline_execution'->>'action' in (
                                   'record_auxiliary_completed', 'claim_auxiliary_before_on',
                                   'claim_auxiliary_dispatch', 'claim_auxiliary_off_attempt',
                                   'record_auxiliary_startup_aborted', 'reconcile_unstarted_auxiliary',
                                   'record_auxiliary_control_pulse_stopped', 'contain_auxiliary_device',
                                   'mark_auxiliary_active', 'mark_active',
                                   'record_completed', 'record_ambiguous_shutdown',
                                   'record_claim_recovery', 'contain_zone',
                                   'record_fertilizer_sequence_completed',
                                   'record_execution_not_dispatched','record_auxiliary_on_outcome','record_auxiliary_off_outcome',
                                   'record_on_outcome', 'claim_before_on', 'claim_irrigation_dispatch',
                                   'mark_stopping', 'claim_off_attempt', 'record_off_outcome'))
                        """ + (" and created_at <= %s" if evidence_cutoff is not None else "") +
                        " order by created_at,review_event_id",
                        (evidence_cutoff,) if evidence_cutoff is not None else None)
                    executions = [_json_object(row[0]) for row in cursor.fetchall()]
                else:
                    executions = [_json_object(row) for row in
                        _execution_rows("managed", evidence_cutoff, cursor)]
                cursor.execute("""select review_json->'rootline_operational_intake'->'outcome'
                    from public.sam_live_stock_conversation_review_events
                    where event_source='oom_sakkie_rootline_operational_intake'
                      and review_json->'rootline_operational_intake'->>'state'
                          in ('completed','contextual_followup_completed')
                    """ + (" and created_at <= %s" if evidence_cutoff is not None else "") +
                    " order by created_at,review_event_id",
                    (evidence_cutoff,) if evidence_cutoff is not None else None)
                outcomes = [_json_object(row[0]) for row in cursor.fetchall()]

    except Exception as exc:
        return {"status": UNAVAILABLE, "error_type": exc.__class__.__name__,
            "irrigation_schedule_context": {"status": "Unknown"}}
    # Summary discovery reuses this complete ordered read before no-send filtering.
    # Failure defers accounting only; it must not affect the active-control projection.
    from modules.telemetry.rootline_auxiliary_management import closed_fertilizer_history
    try:
        sequence_history = closed_fertilizer_history(executions, operating_date=_as_za(now).date().isoformat())
    except Exception:
        sequence_history = []
    executions = [row for row in executions if isinstance(row, dict)]
    from modules.telemetry.rootline_irrigation_execution_store import _verified_not_dispatched
    not_dispatched = {row.get("execution_id") for row in executions
        if _verified_not_dispatched(row, executions)}
    executions = [row for row in executions if row.get("execution_id") not in not_dispatched]
    outcomes = [row for row in outcomes if isinstance(row, dict)]
    auxiliary_ids = {row.get("execution_id") for row in executions if row.get("auxiliary_device_id") in {
        "FERTILIZER-MIXER-CH2", "FERTILIZER-INJECTION-CH1"}}
    auxiliary = [row for row in executions if row.get("execution_id") in auxiliary_ids]
    active = _latest_open_irrigation_execution(executions)
    batch_observations = []
    # The standing programme applies to eligible B/C runs. A fresh explicit
    # exclusion still wins; the programme does not establish a physical batch.
    fertilizer_needed = True
    interlock_observations = []
    for outcome in outcomes:
        observation = outcome.get("fertilizer_batch_observation")
        if _valid_fertilizer_batch_observation(observation):
            batch_observations.append(dict(observation))
        need_at = _managed_time(outcome.get("fertilizer_need_observed_at"))
        if (type(outcome.get("fertilizer_needed")) is bool and need_at is not None
                and timedelta(0) <= _as_za(now).astimezone(timezone.utc)-need_at
                    <= timedelta(hours=24)):
            fertilizer_needed = outcome["fertilizer_needed"]
        candidate = outcome.get("borehole_interlocks")
        if isinstance(candidate, dict):
            interlock_observations.append({**candidate,"provider_message_id":
                candidate.get("provider_message_id") or outcome.get("provider_message_id")})
    batch = build_fertilizer_batch_lifecycle(observations=batch_observations,
        executions=auxiliary, now=_as_za(now))
    context = _active_irrigation_context(active, auxiliary, fertilizer_needed,
        batch.get("batch_generation"), now=_as_za(now))
    history_complete_through = _as_za(now).isoformat()
    if context:
        context["controller_sequence_completed"] = any(
            row.get("action") == "record_fertilizer_sequence_completed"
            and row.get("completed") is True
            and all(row.get(key) == context.get(key) for key in (
                "zone_execution_id", "job_id", "job_sha256", "segment_identity"))
            for row in executions)
        # Retain the canonical read epoch; later device reads cannot renew it.
        context["fertilizer_history_complete_through"] = history_complete_through
        from modules.telemetry.rootline_auxiliary_management import mixing_daily_accounting
        mix = mixing_daily_accounting(auxiliary, now=_as_za(now), batch=batch)
        from modules.telemetry.rootline_timed_control import timed_control_enabled
        batch_allowed=(batch.get("state")=="batch_reported_prepared" or
            (timed_control_enabled() and batch.get("state")=="monday_batch_due"))
        context["explicit_owner_time_programme"]=timed_control_enabled()
        context["premix_command_accepted"] = batch_allowed and mix.get("premix_command_accepted") is True
        context["premix_verified"] = (batch_allowed
            and mix["premix_verified"])
        context["fertilizer_needed"] = (fertilizer_needed
            and batch_allowed)
    return {"status": "Available", "fertilizer_batch_observations": batch_observations,
        "fertilizer_executions": auxiliary,
        "fertilizer_sequence_history": sequence_history,
        "fertilizer_history_complete_through": history_complete_through,
        "active_irrigation_context": context,
        "irrigation_schedule_context": _irrigation_schedule_context(executions, now=_as_za(now)),
        "borehole_interlocks": _project_borehole_interlocks(interlock_observations, now)}


def _irrigation_schedule_context(events, *, now):
    """Project scheduling occupancy separately from B/C fertilizer eligibility."""
    from modules.telemetry.rootline_command_acceptance import (
        MODE, active_irrigation_duty, duty_closed, terminal_matches_rows, moment)
    from modules.telemetry.rootline_device_registry import IRRIGATION_ZONE_IDS
    groups = {}
    for row in events:
        if not isinstance(row, dict) or not isinstance(row.get("execution_id"), str):
            return {"status": "Unknown"}
        if row.get("execution_id"):
            groups.setdefault(row["execution_id"], []).append(row)
    pending = []
    for rows in groups.values():
        if not any(row.get("acceptance_mode") == MODE and row.get("zone_id") in IRRIGATION_ZONE_IDS
                and row.get("action") in {"claim_before_on", "mark_active"} for row in rows):
            continue
        closed = [row for row in rows if row.get("action") == "record_completed"
            and duty_closed(row) and terminal_matches_rows(row, rows)
            and moment(row["command_off_receipt"]["accepted_at"]) <= now]
        if closed:
            terminal = closed[-1]
            off_at = moment(terminal["command_off_receipt"]["accepted_at"])
            on_at = moment((terminal.get("command_on_receipt") or {}).get("accepted_at"))
            immutable = ("zone_id", "device_id", "channel", "claimed_at", "primary_stop_deadline",
                "acceptance_mode", "job_id", "job_sha256", "segment_identity", "stop_mode",
                "planned_runtime_seconds")
            conflicting = any(any(row.get(key) is not None and row[key] != terminal.get(key)
                for key in immutable) for row in rows)
            terminal_order = max(i for i, row in enumerate(rows) if row == terminal)
            later_unresolved = any(row.get("action") in {"claim_before_on", "mark_active",
                "mark_stopping", "contain_zone", "record_ambiguous_shutdown", "record_claim_recovery",
                "claim_off_attempt", "record_off_outcome"} for row in rows[terminal_order+1:])
            malformed_terminal = any(row.get("action") == "record_completed" and row not in closed
                for row in rows)
            if (not conflicting and not later_unresolved and not malformed_terminal
                    and (on_at is None or on_at <= off_at)):
                continue
        pending.append(rows)
    if not pending:
        return None
    if len(pending) != 1:
        return {"status": "Unknown"}
    active = active_irrigation_duty(pending[0], now=now)
    if active is None:
        return {"status": "Unknown"}
    return {"status": "Active", "zone_id": active["zone_id"],
        "execution_id": active["execution_id"],
        "accepted_start_at": _as_za(moment(active["command_on_receipt"]["accepted_at"])).isoformat(),
        "primary_stop_deadline": _as_za(moment(active["primary_stop_deadline"])).isoformat()}


def _latest_open_irrigation_execution(events):
    terminal = set()
    candidates = {}
    for row in events:
        identity = str(row.get("execution_id") or "")
        if not identity:
            continue
        if row.get("action") in {"record_completed", "record_ambiguous_shutdown",
                "record_claim_recovery"} or (row.get("action") == "contain_zone"
                and row.get("shutdown_verified") is True):
            terminal.add(identity)
        elif row.get("action") == "mark_active" and row.get("state") == "Active":
            candidates[identity] = row
    return next((row for identity, row in reversed(list(candidates.items()))
        if identity not in terminal), None)


def _active_irrigation_context(active, auxiliary, fertilizer_needed, batch_generation, now=None):
    from modules.telemetry.rootline_command_acceptance import command_execution, irrigation_context
    if command_execution(active):
        return irrigation_context(active, auxiliary, fertilizer_needed=fertilizer_needed,
            batch_generation=batch_generation, now=now or datetime.now(timezone.utc))
    if not isinstance(active, dict):
        return None
    start = active.get("start_evidence") if isinstance(active.get("start_evidence"), dict) else {}
    zone = str(active.get("zone_id") or "")
    execution_id = str(active.get("execution_id") or "")
    if (zone not in {"B12345", "C12345"} or start.get("authoritative") is not True
            or start.get("state") != "ON" or not start.get("evidence_id")):
        return None
    try:
        zone_binding = commissioned_irrigation_contract(zone)
    except ValueError:
        return None
    # Execution events are evidence about a run, not authority for which physical
    # output represents a zone.  Require the event to agree with the immutable
    # commissioned zone binding before its ON readback can unlock dependent work.
    if (active.get("device_id") != zone_binding.get("device_id")
            or active.get("channel") != zone_binding.get("channel")):
        return None
    pulses = {row.get("execution_id"): row for row in auxiliary
        if row.get("auxiliary_device_id") == "FERTILIZER-INJECTION-CH1"
        and row.get("device_type") == "fertilizer_injection_valve"
        and row.get("zone_execution_id") == execution_id
        and row.get("action") == "record_auxiliary_completed"
        and row.get("control_completed") is True and row.get("shutdown_verified") is True}
    pulses = sorted(pulses.values(), key=lambda row: int(row.get("pulse_number") or 0))
    from modules.telemetry.rootline_irrigation_lifecycle import controller_readback_time, auxiliary_shutdown_unverified
    start_at = controller_readback_time(active, "start_evidence", "ON")
    if start_at is None:
        return None
    start = {**start, "observed_at": start_at.isoformat(), "zone_execution_id": execution_id}
    prior = None
    if pulses:
        pulse = pulses[-1]
        stopped = controller_readback_time(pulse, "shutdown_evidence", "OFF")
        if stopped:
            prior = {**pulse["shutdown_evidence"], "observed_at": stopped.isoformat(),
                "zone_execution_id": execution_id, "shutdown_verified": True}
    return {"plan_generation": str(active.get("evidence_generation") or ""),
        "stop_mode":active.get("stop_mode"),
        "planned_runtime_seconds":active.get("planned_runtime_seconds"),
        "batch_generation": str(batch_generation or ""),
        "fertilizer_needed": fertilizer_needed is True,
        "job_id": active.get("job_id"), "job_sha256": active.get("job_sha256"),
        "segment_identity": active.get("segment_identity"),
        "active_zone_ids": [zone], "zone_execution_id": execution_id,
        "zone_device_id": zone_binding["device_id"],
        "zone_channel": zone_binding["channel"],
        "zone_start_evidence": {**start, "zone_execution_id": execution_id},
        "zone_output_evidence": {**start, "zone_execution_id": execution_id},
        "irrigation_stop_deadline": active.get("primary_stop_deadline"),
        "completed_pulses": len(pulses),
        "completed_pulse_numbers":[int(row.get("pulse_number") or 0) for row in pulses],
        "prior_pulse_shutdown_evidence": prior,
        "mixer_active": False, "prior_shutdown_unverified": auxiliary_shutdown_unverified(
            auxiliary, evidence_cutoff=now or datetime.now(timezone.utc))}


def _valid_fertilizer_batch_observation(value):
    return (isinstance(value, dict) and value.get("event_type") in {
        "fertilizer_batch_prepared", "water_only_refill", "fertilizer_batch_empty",
        "fertilizer_batch_unsafe", "fertilizer_batch_not_ready"}
        and _managed_time(value.get("observed_at")) is not None)


def _project_borehole_interlocks(rows, now):
    """Keep each latest attributable safety fact; omissions cannot clear faults."""
    current = _as_za(now).astimezone(timezone.utc)
    ordered = sorted(((_managed_time(row.get("observed_at")), row) for row in rows
        if isinstance(row, dict) and _managed_time(row.get("observed_at")) is not None),
        key=lambda pair:pair[0])
    facts={}
    positive=("dry_run_safe","low_water_clear","supply_pressure_safe","full_tank_not_blocking")
    negative=("manual_isolation_active","manual_off_active","full_tank_cutoff_fault")
    for at,row in ordered:
        if at>current: continue
        attributable=bool(row.get("evidence_id") or row.get("provider_message_id"))
        for key in positive+negative:
            if key == "manual_off_active" and not attributable: continue
            if type(row.get(key)) is not bool: continue
            unsafe = row[key] is (key in negative)
            if key in facts and facts[key][0] == at and facts[key][1] != row[key]:
                facts[key]=(at,key in negative)
                continue
            if unsafe:
                facts[key]=(at,row[key])
            elif attributable and (key in negative or current-at<=timedelta(minutes=15)):
                facts[key]=(at,row[key])
    if not facts:
        return None
    return {**{key:value for key,(at,value) in facts.items()},
        "observed_at":max(at for at,_ in facts.values()).isoformat()}


def read_current_borehole_faults(database_url, *, now, clock=None, include_evidence=False, _connection=None):
    """One bounded safety read, independent of reports and planning history."""
    from modules.oom_sakkie.bounded_postgres_read import connect_bounded_rootline_postgres
    from contextlib import nullcontext
    with (nullcontext(_connection) if _connection is not None else
            connect_bounded_rootline_postgres(database_url=database_url)) as connection:
        rows=connection.execute("""select review_json->'rootline_operational_intake'->'outcome'
            from public.sam_live_stock_conversation_review_events
            where event_source='oom_sakkie_rootline_operational_intake'
              and review_json->'rootline_operational_intake'->>'state'
                in ('completed','contextual_followup_completed')
              and jsonb_typeof(review_json->'rootline_operational_intake'->'outcome'->'borehole_interlocks')='object'
            order by created_at,review_event_id""").fetchall()
    observations=[]
    for row in rows:
        outcome=_json_object(row[0]) or {}; fact=outcome.get("borehole_interlocks") or {}
        observations.append({**fact,"provider_message_id":fact.get("provider_message_id") or outcome.get("provider_message_id")})
    # Preserve each fact's observation time while assessing it after the read.
    # A newly recorded negative fault must not be discarded against a start clock.
    checked_at = clock() if clock is not None else now
    facts=_project_borehole_interlocks(observations,checked_at) or {}
    safe = not (any(facts.get(key) is False for key in ("dry_run_safe","low_water_clear","supply_pressure_safe"))
        or facts.get("manual_isolation_active") is True or facts.get("manual_off_active") is True
        or facts.get("full_tank_cutoff_fault") is True)
    if include_evidence:
        return {"safe": safe, "facts": facts, "source_observations": observations,
            "source": "canonical_rootline_operational_intake", "assessed_at": checked_at.isoformat(),
            "evidence_sha256": sha256(json.dumps(observations, sort_keys=True,
                separators=(",", ":"), default=str).encode()).hexdigest()}
    return safe


def _valid_borehole_interlocks(value, now):
    observed = _managed_time(value.get("observed_at")) if isinstance(value, dict) else None
    current = _as_za(now).astimezone(timezone.utc)
    fields = ("dry_run_safe", "low_water_clear", "supply_pressure_safe", "full_tank_not_blocking")
    if not isinstance(value, dict) or observed is None or observed > current:
        return False
    # Unsafe reports do not become safe merely by aging out. A later fresh
    # complete observation may supersede them; missing facts never clear them.
    unsafe = any(value.get(key) is False for key in fields) or value.get("manual_isolation_active") is True
    return unsafe or (current-observed <= timedelta(minutes=15)
        and all(type(value.get(key)) is bool for key in fields))


def _json_object(value):
    if isinstance(value, dict):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return None


def _managed_time(value):
    try:
        parsed = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc) if parsed.tzinfo else None
    except (TypeError, ValueError):
        return None


def _read_latest_tank_observation(database_url, *, evidence_cutoff=None):
    """Compose the newest independent storage and reservoir observations."""
    database_url = str(database_url or os.getenv(DATABASE_URL_ENV, "")).strip()
    if not database_url:
        return {}
    try:
        from modules.oom_sakkie.bounded_postgres_read import connect_bounded_read
        with connect_bounded_read(database_url=database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    select storage_reported_count,reservoir_reported_count,
                           storage_state,reservoir_state,observed_at,
                           reporter_identity,source,
                           storage_fraction_numerator,storage_fraction_denominator,
                           reservoir_fraction_numerator,reservoir_fraction_denominator,
                           provider_message_id
                      from public.rootline_tank_observations
                     where (storage_reported_count is not null or storage_fraction_numerator is not null)
                    """ + (" and observed_at <= %s and recorded_at <= %s"
                        if evidence_cutoff is not None else "") +
                    " order by observed_at desc,recorded_at desc limit 1",
                    (evidence_cutoff, evidence_cutoff) if evidence_cutoff is not None else None,
                )
                storage = cursor.fetchone()
                cursor.execute(
                    """
                    select storage_reported_count,reservoir_reported_count,
                           storage_state,reservoir_state,observed_at,
                           reporter_identity,source,
                           storage_fraction_numerator,storage_fraction_denominator,
                           reservoir_fraction_numerator,reservoir_fraction_denominator,
                           provider_message_id
                      from public.rootline_tank_observations
                     where (reservoir_reported_count is not null or reservoir_fraction_numerator is not null)
                    """ + (" and observed_at <= %s and recorded_at <= %s"
                        if evidence_cutoff is not None else "") +
                    " order by observed_at desc,recorded_at desc limit 1",
                    (evidence_cutoff, evidence_cutoff) if evidence_cutoff is not None else None,
                )
                reservoir = cursor.fetchone()
        if not storage and not reservoir:
            return {}
        newest = max(
            (row for row in (storage, reservoir) if row), key=lambda row: row[4]
        )
        return {
            "storage_reported_count": storage[0] if storage else None,
            "reservoir_reported_count": reservoir[1] if reservoir else None,
            "storage_state": storage[2] if storage else UNKNOWN,
            "reservoir_state": reservoir[3] if reservoir else UNKNOWN,
            "storage_observed_at": storage[4].isoformat() if storage else None,
            "reservoir_observed_at": reservoir[4].isoformat() if reservoir else None,
            "storage_reporter": storage[5] if storage else None,
            "storage_source": storage[6] if storage else None,
            "reservoir_reporter": reservoir[5] if reservoir else None,
            "reservoir_source": reservoir[6] if reservoir else None,
            "storage_fraction": list(storage[7:9]) if storage and len(storage)>8 and storage[7] is not None else None,
            "storage_provider_message_id": storage[11] if storage and len(storage)>11 else None,
            "reservoir_fraction": list(reservoir[9:11]) if reservoir and len(reservoir)>10 and reservoir[9] is not None else None,
            "reservoir_provider_message_id": reservoir[11] if reservoir and len(reservoir)>11 else None,
            "observed_at": newest[4].isoformat(),
            "reporter": newest[5],
            "source": newest[6],
        }
    except Exception as exc:
        return {"status": UNAVAILABLE, "error_type": exc.__class__.__name__}


def _read_latest_owner_zone_need(database_url, now, *, evidence_cutoff=None):
    """Load one fresh provider-bound need without turning free text into authority."""
    database_url = str(database_url or os.getenv(DATABASE_URL_ENV, "")).strip()
    if not database_url:
        return {"status": UNAVAILABLE}
    try:
        from modules.oom_sakkie.bounded_postgres_read import connect_bounded_read
        with connect_bounded_read(database_url=database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    select review_json->'rootline_operational_intake'->'outcome'
                      from public.sam_live_stock_conversation_review_events
                     where event_source='oom_sakkie_rootline_operational_intake'
                       and review_json->'rootline_operational_intake'->>'state'='completed'
                       and review_json->'rootline_operational_intake'->'outcome'->>'visible_irrigation_need_zone'
                           in ('A12345','B12345','C12345','E12345')
                       and (review_json->'rootline_operational_intake'->'outcome'->>'writes_farm_data')::boolean is true
                """ + (" and created_at <= %s" if evidence_cutoff is not None else "") +
                " order by created_at desc,review_event_id desc" +
                ("" if evidence_cutoff is not None else " limit 1"),
                (evidence_cutoff,) if evidence_cutoff is not None else None)
                rows = cursor.fetchall() if evidence_cutoff is not None else [cursor.fetchone()]
        outcome = {}
        for row in rows:
            candidate = row[0] if row and isinstance(row[0], dict) else {}
            if evidence_cutoff is not None:
                observed = _managed_time(candidate.get("provider_timestamp"))
                if observed is None or not timedelta(0) <= evidence_cutoff-observed <= timedelta(hours=24):
                    continue
            outcome = candidate
            break
        try:
            observed = datetime.fromisoformat(
                str(outcome.get("provider_timestamp") or "").replace("Z", "+00:00"))
            if observed.tzinfo is None:
                observed = None
        except (TypeError, ValueError):
            observed = None
        provider_id = str(outcome.get("provider_message_id") or "").strip()
        zone = str(outcome.get("visible_irrigation_need_zone") or "")
        current = _as_za(now or datetime.now(timezone.utc))
        if (zone not in {"A12345", "B12345", "C12345", "E12345"} or not provider_id or observed is None
                or observed > current or current - observed > timedelta(hours=24)):
            return {"status": UNAVAILABLE}
        return {"status": "Available", "zone_id": zone,
                "observed_at": observed.isoformat(),
                "source": "oom_sakkie_authenticated_operational_intake",
                "provider_message_id": provider_id}
    except Exception as exc:
        return {"status": UNAVAILABLE, "error_type": exc.__class__.__name__}


def read_tank_observation(observation_id, database_url=None):
    database_url = str(database_url or os.getenv(DATABASE_URL_ENV, "")).strip()
    try:
        import psycopg
        with psycopg.connect(database_url, connect_timeout=10) as connection:
            connection.read_only = True
            with connection.cursor() as cursor:
                cursor.execute("""select observation_id,storage_reported_count,reservoir_reported_count,
                    storage_state,reservoir_state,observed_at,reporter_identity,source,
                    storage_fraction_numerator,storage_fraction_denominator,
                    reservoir_fraction_numerator,reservoir_fraction_denominator,provider_message_id
                    from public.rootline_tank_observations where observation_id=%s""",(str(observation_id),))
                row=cursor.fetchone()
        if not row: return {}
        return {"observation_id":row[0],"storage_reported_count":row[1],"reservoir_reported_count":row[2],
            "storage_state":row[3],"reservoir_state":row[4],"observed_at":row[5].isoformat(),
            "reporter":row[6],"source":row[7],
            "storage_fraction":list(row[8:10]) if row[8] is not None else None,
            "reservoir_fraction":list(row[10:12]) if row[10] is not None else None,
            "provider_message_id":row[12]}
    except Exception:
        return {}


def _fraction(value, field):
    if value in (None, ""):
        return None
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise ValueError(field + "_invalid")
    numerator, denominator = value
    if (type(numerator) is not int or type(denominator) is not int
            or denominator < 1 or numerator < 0 or numerator > denominator):
        raise ValueError(field + "_invalid")
    return numerator, denominator




def _forecast_profile(forecast, state):
    if state != "fresh":
        return "uncertain", UNAVAILABLE
    days = forecast.get("days") if isinstance(forecast.get("days"), list) else []
    if not days:
        return "uncertain", UNAVAILABLE
    first = _dict(days[0])
    rain = _number(first.get("rain_sum_mm"))
    probability = _number(first.get("rain_probability_max_pct"))
    if rain is None or probability is None:
        return "uncertain", "low"
    if rain >= 5 or probability >= 70:
        return "poor", "medium"
    if rain == 0 and probability <= 20:
        return "sunny", "medium"
    return "mixed", "medium"


def _rain_effect(weather, weather_state, forecast, forecast_state):
    current = _number(weather.get("rain_rate_mm_h"))
    live = weather_state == "fresh" and current is not None and current > 0.2
    days = forecast.get("days") if isinstance(forecast.get("days"), list) else []
    first = _dict(days[0]) if days else {}
    forecast_rain = _number(first.get("rain_sum_mm"))
    probability = _number(first.get("rain_probability_max_pct"))
    credible_forecast_rain = (
        forecast_state == "fresh"
        and forecast_rain is not None and probability is not None
        and (forecast_rain >= 5 or probability >= 70)
    )
    dry_release_proven = (
        weather_state == "fresh" and current == 0
        and weather.get("dry_interval_minutes", 0) >= 30
        and weather.get("fresh_readings_during_dry_interval", 0) >= 2
        and weather.get("source_healthy") is True
        and weather.get("conflicting") is False
    )
    rain_hold_state = (
        "active" if live else "released" if dry_release_proven else UNKNOWN
    )
    return {
        "current_rain_status": "Hold" if live else (
            "no_live_rain_threshold" if weather_state == "fresh" else "Needs Data"
        ),
        "fresh_rain_rate_mm_h": current if weather_state == "fresh" else None,
        "rain_hold_state": rain_hold_state,
        "dry_release_proven": dry_release_proven,
        "forecast_status": forecast_state,
        "forecast_replenishment_effect": (
            "meaningful_rain_candidate" if credible_forecast_rain
            else "no_meaningful_rain_signal" if forecast_state == "fresh"
            else UNAVAILABLE
        ),
        "forecast_rain_sum_mm": forecast_rain if forecast_state == "fresh" else None,
        "forecast_rain_probability_pct": probability if forecast_state == "fresh" else None,
        "borehole_avoidance_signal": live or credible_forecast_rain,
        "roof_capture_volume_litres": UNAVAILABLE,
    }


def _borehole_task(tanks, tank_state, demand, rain, reserve, *, power, now, owner_controls=None):
    # Owner10 December: household PV no longer switches hybrid AC backup.
    # This remains intended work, never authority to bypass runtime gates.
    return _task("borehole", "Recommend",
        "Protect water continuity. The hybrid pump selects solar or AC automatically. Assess AC backup subject to current battery/grid, rain, manual-isolation and protection checks; rain and safety stops take priority. This is advisory assessment; current operating eligibility and actual pumping remain unverified.",
        "standing_supply_with_owned_stop_supervision", ["fresh_energy_and_canonical_device_authority"], reserve)


def _transfer_task(tanks, tank_state, demand, reserve):
    storage = _tank_amount(tanks, "storage")
    reservoir = _tank_amount(tanks, "reservoir")
    if (tank_state["storage"] in {"stale", UNAVAILABLE}
            or tank_state["reservoir"] in {"stale", UNAVAILABLE}
            or storage is None or reservoir is None):
        rec, reason = "Needs Data", "Fresh storage and reservoir counts are required."
    elif tanks.get("reservoir_state") == "FULL":
        rec, reason = "Do Not Run", "Reservoir storage was explicitly observed FULL."
    elif storage <= 0:
        rec, reason = "Hold", "No active storage supply is reported."
    elif demand.get("status") in {"standing_essential", "needed", "urgent"}:
        rec, reason = "Hold", "Adequate reservoir is reported; passive solar transfer remains monitor-only."
    else:
        rec, reason = "Hold", "Transfer demand is not proven."
    return _task("solar_transfer_pump", rec, reason, "10:00-15:00 SAST candidate", [
        "fresh_storage_observation", "fresh_reservoir_observation",
        "control_identity_unresolved",
    ], reserve)


def _irrigation_tasks(irrigation, irrigation_history, reserve, rain,
                      weather, forecast, tanks,
                      tank_state, power, power_state, weather_state, now,
                      operating_date):
    adaptive = _dict(irrigation.get("adaptive_management"))
    if adaptive.get("enabled") is True:
        reservoir_amount = _tank_amount(tanks, "reservoir")
        allowed_zone_fields = {
            "zone_id", "visible_need", "visible_need_observed_at",
            "visible_need_source", "completion_events",
            "completed_days_last_7_days", "latest_segment", "owner_correction",
            "water_balance", "stale_incomplete_parent_jobs", "contained_parent_jobs",
            "operating_policy",
        }
        history_zones = _dict(irrigation_history.get("zones"))
        evidence_zones = {
            str(item.get("zone_id")): item
            for item in irrigation.get("zones", [])
            if isinstance(item, dict) and item.get("zone_id")
        }
        canonical_zones = []
        for item in adaptive.get("zones", []):
            if not isinstance(item, dict):
                continue
            zone = {key: deepcopy(value) for key, value in item.items()
                    if key in allowed_zone_fields}
            # The canonical evidence reader attaches the independently current
            # balance to irrigation.zones.  Adaptive-management metadata stays
            # policy-only, so compose that read projection here rather than
            # silently dropping the balance before the governed planner.
            evidence_zone = _dict(evidence_zones.get(str(item.get("zone_id") or "")))
            for key in allowed_zone_fields - {"zone_id", "completion_events"}:
                if key in evidence_zone:
                    zone[key] = deepcopy(evidence_zone[key])
            canonical = _dict(history_zones.get(str(item.get("zone_id") or "")))
            if canonical.get("incomplete_parent_job"):
                zone["incomplete_parent_job"] = deepcopy(canonical["incomplete_parent_job"])
            if canonical.get("stale_incomplete_parent_jobs"):
                zone["stale_incomplete_parent_jobs"] = deepcopy(
                    canonical["stale_incomplete_parent_jobs"])
            if canonical.get("contained_parent_jobs"):
                zone["contained_parent_jobs"] = deepcopy(canonical["contained_parent_jobs"])
            zone["completion_events"] = [{
                "completed_at": event.get("event_at_sast"), "operating_date": event.get("operating_date"),
                "state": "Completed",
                "command_execution": event.get("command_execution"),
                "command_job_completed": event.get("command_job_completed") is True,
                "shutdown_verified": event.get("shutdown_verified") is True,
                "objective_satisfied": event.get("objective_satisfied") is True,
                "verified_runtime_minutes": event.get("verified_runtime_minutes"),
                "outcome_id": event.get("execution_id"),
                "source": event.get("provenance"),
            } for event in canonical.get("events", [])
                if event.get("qualifies_as_completed_watering") is True or event.get("command_job_completed") is True]
            zone["completion_ledger_conflicting"] = bool(canonical.get("conflicts"))
            zone["completion_ledger_complete_through"] = canonical.get("complete_through")
            from modules.telemetry.rootline_timed_control import timed_control_enabled
            if (zone.get("zone_id") in {"A12345","E12345"} and (
                    _dict(zone.get("operating_policy")).get("target_days_per_week") == "need_based"
                    or timed_control_enabled())):
                # A's first need-based run needs complete current commissioning
                # history, not invented absence or weekly debt before that epoch.
                zone["completion_ledger_complete_through"] = canonical.get("epoch_complete_through")
                zone["planning_epoch_start"] = canonical.get("planning_epoch_start")
            canonical_zones.append(zone)
        payload = {
            "zones": canonical_zones,
            "power": deepcopy(power),
            "local_weather": deepcopy(weather),
            "forecast": deepcopy(forecast),
            "water": {
                "observed_at": (
                    tanks.get("reservoir_observed_at")
                    or tanks.get("observed_at")
                ),
                "reservoir_available": ((
                    tank_state.get("reservoir") in {"fresh", "aging"}
                    and (_number(reservoir_amount) or 0) > 0
                ) if reservoir_amount is not None else None),
                "insufficient_water": tanks.get("insufficient_water") is True,
                "dry_supply": tanks.get("dry_supply") is True,
                "supply_fault": tanks.get("supply_fault") is True,
                "evidence_conflict": tanks.get("evidence_conflict") is True,
                "storage_replenishment_assumed_required": True,
            },
            "policy": {
                "season": _irrigation_season(datetime.fromisoformat(str(operating_date)).replace(tzinfo=ZA_TZ)),
                "target_days_per_week": 4,
                "governing_reserve_soc_pct": reserve["governing_reserve_soc_pct"],
                "absolute_floor_soc_pct": reserve["absolute_floor_soc_pct"],
            },
        }
        decisions = build_adaptive_irrigation_decisions(payload, now=now,
            operating_date=operating_date)
        tasks = []
        recommendation_map = {
            "Run now": "Recommend", "Run later": "Recommend", "Hold": "Hold",
            "Needs Data": "Needs Data", "Completed": "Do Not Run",
            "Reassess after segment one": "Hold",
            "recovery required": "Do Not Run",
        }
        for decision in decisions["zones"]:
            task = _task(
                f"irrigation_{decision['zone_id']}",
                recommendation_map[decision["decision"]], decision["reason"],
                decision["preferred_window"], decision["evidence_gaps"], reserve,
            )
            task.update({
                "zone_decision": decision["decision"],
                "need_score": decision["need_score"],
                "confidence": decision["confidence"],
                "rank": decision["rank"],
                "weekly_obligation": deepcopy(decision["weekly_obligation"]),
                "planned_duration_minutes": decision["proposed_segment_minutes"],
                "requested_total_duration_minutes": decision[
                    "requested_total_duration_minutes"],
                "expected_segment_count": decision["expected_segment_count"],
                "incomplete_parent_job": deepcopy(decision.get("incomplete_parent_job")),
                "stale_incomplete_parent_jobs": deepcopy(
                    decision.get("stale_incomplete_parent_jobs")),
                "contained_parent_jobs": deepcopy(decision.get("contained_parent_jobs")),
                "standing_water_policy": deepcopy(decision.get("standing_water_policy")),
                "max_execution_minutes": decision["max_segment_minutes"],
                "fresh_decision_before_second_segment": True,
                "simultaneous_with_other_zone": False,
                "advisory_plan_supported": decision["decision"] in {"Run now", "Run later"},
                "actuation_blocked": True,
                "command_created": False,
            })
            if tank_state.get("reservoir") not in {"fresh", "aging"}:
                task["dependencies"] = list(dict.fromkeys([
                    *task.get("dependencies", []), "water_observation_unavailable"]))
            tasks.append(task)
        return tasks
    zones = irrigation.get("zones") if isinstance(irrigation.get("zones"), list) else []
    result = []
    for zone in zones:
        zone = _dict(zone)
        zone_id = zone.get("zone_id") or "unknown"
        owner_candidate = _dict(irrigation.get("owner_candidate"))
        is_candidate = (
            zone_id == owner_candidate.get("zone_id")
            and operating_date == owner_candidate.get("operating_date")
            and bool(owner_candidate.get("source"))
        )
        zone_history = _dict(_dict(irrigation_history.get("zones")).get(zone_id))
        completed_days = zone_history.get("completed_last_7_days")
        adequate_reservoir = (
            tank_state["reservoir"] in {"fresh", "aging"}
            and (tanks.get("reservoir_state") == "FULL"
                 or _fraction_full(tanks.get("reservoir_fraction"))
                 or (tanks.get("reservoir_reported_count") is not None
                     and tanks.get("reservoir_reported_count") >= 9))
        )
        observed_rain = rain["current_rain_status"] == "Hold"
        rec = "Recommend" if (
            is_candidate and adequate_reservoir and weather_state == "fresh"
            and not observed_rain
        ) else "Hold"
        reason = (
            "B Camp is today's owner-identified candidate; the nominal two-hour "
            "drip target is supported proportionally by adequate reservoir evidence "
            "and fresh dry local weather. Crop/soil evidence is unavailable."
            if rec == "Recommend" else
            "Not selected for today's proportional B-Camp plan; retain the four-day "
            "weekly target and reassess from completed-irrigation evidence."
        )
        start = ("now_after_fresh_execution_revalidation" if rec == "Recommend"
                 else "on_material_evidence_change")
        result.append(_task(
            f"irrigation_{zone_id}", rec, reason, start,
            ["recent_completed_irrigation_unavailable", "crop_soil_need_unavailable",
             "exact_device_binding_required_for_actuation"], reserve,
        ))
        result[-1]["planned_start_at"] = start if rec == "Recommend" else None
        result[-1]["planned_duration_minutes"] = 120 if rec == "Recommend" else None
        result[-1]["advisory_plan_supported"] = rec == "Recommend"
        result[-1]["actuation_blocked"] = True
        result[-1]["recommendation_source"] = (
            owner_candidate.get("source") if is_candidate
            else "adaptive_daily_plan_not_selected"
        )
        result[-1]["weekly_cadence"] = {
            "target_days_per_week": 4,
            "completed_days_last_7_days": completed_days,
            "completion_evidence_status": (
                "Available" if completed_days is not None else UNAVAILABLE
            ),
            "today_eligibility_basis": (
                "bounded_dated_owner_candidate_with_nominal_target"
                if is_candidate else "not_selected_today"
            ),
            "may_not_be_reused_as_tomorrow_eligibility": True,
        }
    if not result:
        result.append(_task("irrigation", "Needs Data", "Zone advice unavailable.",
                            "Unavailable", ["daily_advisor"], reserve))
    return result


def _tank_amount(tanks, name):
    fraction=tanks.get(name+"_fraction")
    return fraction[0] if isinstance(fraction,(list,tuple)) and len(fraction)==2 else tanks.get(name+"_reported_count")


def _fraction_full(value):
    return isinstance(value,(list,tuple)) and len(value)==2 and value[1]>0 and value[0]==value[1]


def _irrigation_season(now):
    if now.month in {12, 1, 2}:
        return "summer"
    if now.month in {6, 7, 8}:
        return "winter"
    return "shoulder"


def _task(identity, recommendation, reason, window, dependencies, reserve):
    return {
        "task_id": identity,
        "recommendation": recommendation,
        "reason": reason,
        "preferred_window": window,
        "dependencies": dependencies,
        "command_created": False,
        "dispatchable": False,
        "electrical_operation_confirmed": False,
        "physical_water_flow_confirmed": False,
        "delivered_volume": UNAVAILABLE,
        "could_use_grid": recommendation == "Recommend"
            and reserve.get("discretionary_battery_energy_available") is not True,
    }


def _grid_exposure(tasks, reserve):
    candidates = [t["task_id"] for t in tasks if t.get("could_use_grid")]
    return {
        "status": "possible_unquantified" if candidates else "not_estimated",
        "candidate_tasks": candidates,
        "estimated_kwh": UNAVAILABLE,
        "estimated_cost_zar": UNAVAILABLE,
        "tariff_zar_per_kwh": 9.0,
        "tariff_status": "owner_supplied_provisional",
        "reason": "Device wattage and duration are not authoritatively bound."
            if candidates else "No supported grid-required task.",
    }


def _freshness(packet, now):
    if packet and packet.get("conflicting") is True:
        return "conflicting"
    if not packet or not packet.get("observed_at"):
        return UNAVAILABLE
    age = _age_minutes(packet, now)
    threshold = _number(packet.get("stale_after_minutes"))
    if age is None or threshold is None:
        return UNAVAILABLE
    return "fresh" if age <= threshold else "stale"


def _tank_freshness(packet, now):
    def one(field, kind):
        observed_at = packet.get(field)
        if not observed_at and _tank_amount(packet, kind) is not None:
            observed_at = packet.get("observed_at")
        age = _age_minutes({
            "observed_at": observed_at
        }, now)
        if age is None:
            return UNAVAILABLE
        return "fresh" if age <= 360 else "aging" if age <= 1440 else "stale"
    storage = one("storage_observed_at", "storage")
    reservoir = one("reservoir_observed_at", "reservoir")
    states = {storage, reservoir}
    overall = "stale" if "stale" in states else (
        UNAVAILABLE if UNAVAILABLE in states else "aging" if "aging" in states else "fresh"
    )
    return {"overall": overall, "storage": storage, "reservoir": reservoir}


def _age_minutes(packet, now):
    try:
        observed = datetime.fromisoformat(str(packet["observed_at"]).replace("Z", "+00:00"))
        if observed.tzinfo is None:
            return None
        delta = (now.astimezone(timezone.utc)-observed.astimezone(timezone.utc)).total_seconds()/60
        if delta < -1:
            return None
        return round(max(0, delta), 1)
    except (KeyError, TypeError, ValueError):
        return None


def _latest_observed_at(*items):
    now = items[-1]
    values = []
    for item in items[:-1]:
        if isinstance(item, dict) and item.get("observed_at"):
            try:
                values.append(datetime.fromisoformat(str(item["observed_at"]).replace("Z", "+00:00")))
            except ValueError:
                pass
    return max(values).isoformat() if values else now.isoformat()


def _safe_plan(plan):
    expected_id = plan_identity(plan.get("operating_date", ""))
    return (
        isinstance(plan, dict)
        and plan.get("success") is True
        and plan.get("plan_id") == expected_id
        and plan.get("authority") == AUTHORITY
        and plan.get("status") in {"recommend", "hold", "needs_data"}
        and all(
            task.get("command_created") is False
            and task.get("dispatchable") is False
            and task.get("electrical_operation_confirmed") is False
            and task.get("physical_water_flow_confirmed") is False
            for task in plan.get("candidate_tasks", [])
        )
    )


def _tank_state(value):
    normalized = str(value or UNKNOWN).strip().upper()
    if normalized not in {"LOW", "OK", "FULL", "UNKNOWN"}:
        raise ValueError("invalid_tank_state")
    return UNKNOWN if normalized == "UNKNOWN" else normalized


def _plan_evidence(plan):
    return {
        "evidence_generation": plan["evidence_generation"],
        "current_power": plan["current_power"],
        "forecast": plan["forecast"],
        "rain_capture": plan["rain_capture"],
        "tank_evidence": plan["tank_evidence"],
        "water_demand": plan["water_demand"],
    }


def _material_evidence(evidence, now):
    """Remove sampling noise while retaining safety-meaningful changes."""
    power = _dict(evidence.get("power"))
    weather = _dict(evidence.get("weather"))
    forecast = _dict(evidence.get("forecast"))
    tanks = _dict(evidence.get("tanks"))
    irrigation = _dict(evidence.get("irrigation"))
    return {
        "power": {
            "freshness": _freshness(power, now),
            "battery_soc_pct": _rounded(power.get("battery_soc_pct"), 1),
            "solar_power_band_w": _rounded(power.get("solar_power_w"), 250),
            "load_power_band_w": _rounded(power.get("load_power_w"), 250),
            "grid_power_band_w": _rounded(power.get("grid_power_w"), 250),
            "grid_state": power.get("grid_state"),
        },
        "weather": {
            "freshness": _freshness(weather, now),
            "rain_rate_mm_h": _rounded(weather.get("rain_rate_mm_h"), 0.01),
            "rain_today_mm": _rounded(weather.get("rain_today_mm"), 0.1),
            "temperature_c": _rounded(weather.get("temperature_c"), 1),
            "wind_speed_kmh": _rounded(weather.get("wind_speed_kmh"), 1),
        },
        "forecast": {
            "freshness": _freshness(forecast, now),
            "forecast_run_at": forecast.get("observed_at"),
            "days": forecast.get("days"),
        },
        "tanks": {
            "freshness": _tank_freshness(tanks, now),
            "storage_reported_count": tanks.get("storage_reported_count"),
            "reservoir_reported_count": tanks.get("reservoir_reported_count"),
            "storage_state": tanks.get("storage_state"),
            "reservoir_state": tanks.get("reservoir_state"),
            "observed_at": tanks.get("observed_at"),
            "storage_observed_at": tanks.get("storage_observed_at"),
            "reservoir_observed_at": tanks.get("reservoir_observed_at"),
            "storage_reporter": tanks.get("storage_reporter"),
            "storage_source": tanks.get("storage_source"),
            "reservoir_reporter": tanks.get("reservoir_reporter"),
            "reservoir_source": tanks.get("reservoir_source"),
        },
        "irrigation": {
            "zones": [
                {
                    "zone_id": zone.get("zone_id"),
                    "recommendation": zone.get("recommendation"),
                    "eligibility_today": zone.get("eligibility_today"),
                    "proposed_runtime_status": zone.get("proposed_runtime_status"),
                }
                for zone in irrigation.get("zones", [])
                if isinstance(zone, dict)
            ],
            "active_zone": irrigation.get("active_zone"),
            "active_zone_observed_minutes": irrigation.get("active_zone_observed_minutes"),
            "minutes_since_last_injection": irrigation.get("minutes_since_last_injection"),
            "clean_water_flush_supported": irrigation.get("clean_water_flush_supported"),
            "owner_candidate": irrigation.get("owner_candidate"),
        },
        "water_demand": evidence.get("water_demand"),
        "history": evidence.get("history"),
        "irrigation_history": evidence.get("irrigation_history"),
        "calculation_version": "rootline_water_energy_plan_v1",
    }


def _canonical_sha(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def _rounded(value, quantum):
    number = _number(value)
    if number is None:
        return None
    return round(number / quantum) * quantum


def _as_za(value):
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(ZA_TZ)


def _dict(value):
    return value if isinstance(value, dict) else {}


def _number(value):
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _optional_count(value, maximum):
    if value in (None, ""):
        return None
    number = int(value)
    if number < 0 or number > maximum:
        raise ValueError("count_out_of_range")
    return number


def _overall_status(tasks):
    recommendations = {task["recommendation"] for task in tasks}
    if "Hold" in recommendations:
        return "hold"
    if "Needs Data" in recommendations:
        return "needs_data"
    return "recommend"


def _summary(tasks, reserve, rain):
    recommended = [t["task_id"] for t in tasks if t["recommendation"] == "Recommend"]
    return (
        f"Reserve {reserve['governing_reserve_soc_pct']:.0f}% governs. "
        f"Rain: {rain['current_rain_status']}. "
        + (f"Recommended candidates: {', '.join(recommended)}."
           if recommended else "No task is presently supported for execution.")
    )


def _next_reassessment(tasks):
    for task in tasks:
        if task.get("task_id") == "irrigation_B12345" and task.get("planned_start_at"):
            return task["planned_start_at"]
    return "on_material_evidence_change"


def _evidence_gaps(forecast_state, tank_state, tasks):
    gaps = []
    if forecast_state != "fresh":
        gaps.append("fresh_forecast")
    if tank_state["storage"] not in {"fresh", "aging"}:
        gaps.append("fresh_storage_observation")
    if tank_state["reservoir"] not in {"fresh", "aging"}:
        gaps.append("fresh_reservoir_observation")
    for task in tasks:
        gaps.extend(d for d in task.get("dependencies", []) if "unresolved" in d)
    return sorted(set(gaps))


def _unavailable(status, selected, exc=None):
    result = {
        "success": False,
        "status": status,
        "operating_date": selected,
        "owner_message": "Current Water & Energy Plan is Unavailable.",
        "authority": deepcopy(AUTHORITY),
    }
    if exc:
        from modules.telemetry.rootline_failure_diagnostics import exception_failure, sanitize_failure
        result["error_type"] = exc.__class__.__name__
        try:
            diagnostics = exception_failure(exc)
            diagnostics.update(sanitize_failure({"sqlstate": getattr(exc, "sqlstate", None)}))
            result["failure_diagnostics"] = diagnostics
        except Exception:
            pass  # Optional diagnostics never replace the original unavailable result.
    return result
