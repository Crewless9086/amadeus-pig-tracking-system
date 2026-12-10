"""Read-only ROOTLINE specialist result for future Oom Sakkie composition.

This module has no route, registry, persistence, scheduler, transport, or device
integration.  It projects the canonical Water & Energy Plan into one stable
family-manager result while keeping every physical outcome explicitly unknown.
"""

from __future__ import annotations

from modules.telemetry.rootline_device_registry import IRRIGATION_ZONE_IDS

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from zoneinfo import ZoneInfo

from modules.telemetry.rootline_water_energy_plan import (
    UNAVAILABLE,
    append_water_energy_plan,
    build_water_energy_plan,
    get_current_water_energy_plan,
    read_current_water_energy_evidence,
)
from modules.telemetry.rootline_irrigation_lifecycle import project_zone_lifecycle


ZA_TZ = ZoneInfo("Africa/Johannesburg")
CONTRACT_VERSION = "rootline_specialist_result_v1"
FORECAST_RAIN_MAX_DELAY_MINUTES = 120
RESULT_AUTHORITY = {
    "command_authority": False,
    "hardware_control": False,
    "writes_performed": False,
    "schedule_mutation": False,
    "workflow_activation": False,
    "telegram_send": False,
}

_RECOMMENDATION_TASKS = (
    ("borehole", "borehole"),
    *((zone, f"irrigation_{zone}") for zone in sorted(IRRIGATION_ZONE_IDS)),
    ("fertilizer_injection", "fertilizer_injection_ch1"),
    ("fertilizer_mixing", "fertilizer_mixing_ch2"),
    ("solar_transfer_dependency", "solar_transfer_pump"),
)
RECOMMENDATION_IDS = tuple(identity for identity, _ in _RECOMMENDATION_TASKS)


def build_rootline_specialist_result(
    evidence,
    operating_date=None,
    now=None,
    evidence_origin="caller_supplied",
    forecast_delay_not_after=None,
    require_fresh_dry_forecast_release=False,
):
    """Build one deterministic specialist result from canonical-shaped evidence."""
    generated_at = _as_za(now or datetime.now(timezone.utc))
    selected_date = str(operating_date or generated_at.date().isoformat())[:10]
    evidence = deepcopy(evidence if isinstance(evidence, dict) else {})
    plan = build_water_energy_plan(evidence, selected_date, now=generated_at)
    delay_cap = _parse_time(forecast_delay_not_after)
    recommendations = _recommendations(
        plan,
        evidence,
        generated_at,
        forecast_delay_not_after=delay_cap,
        require_fresh_dry_forecast_release=require_fresh_dry_forecast_release,
    )
    reassessment = _reassessment(
        plan,
        evidence,
        generated_at,
        recommendations,
        forecast_delay_not_after=delay_cap,
    )
    owner_questions = _owner_questions(plan, evidence, recommendations)
    overall = _overall_status(recommendations)
    cutoff = _evidence_cutoff(plan, generated_at)
    irrigation_lifecycle = _irrigation_lifecycle(recommendations, evidence.get("irrigation_history"), generated_at,
        operating_date=selected_date)
    identity_material = {
        "contract": CONTRACT_VERSION,
        "operating_date": selected_date,
        "evidence_generation": plan["evidence_generation"],
        "recommendations": recommendations,
        "irrigation_auxiliary_tasks": deepcopy(plan.get("irrigation_auxiliary_tasks") or []),
    }
    exceptions = _lifecycle_exceptions(irrigation_lifecycle)
    if exceptions:
        identity_material["execution_exceptions"] = exceptions
    generation = sha256(
        json.dumps(identity_material, sort_keys=True, default=str).encode()
    ).hexdigest().upper()[:16]
    result_id = f"ROOTLINE-RESULT-{selected_date.replace('-', '')}-{generation}"

    result = {
        "success": True,
        "contract_version": CONTRACT_VERSION,
        "result_id": result_id,
        "generation": generation,
        "operating_date": selected_date,
        "operating_timezone": "Africa/Johannesburg",
        "generated_at": generated_at.isoformat(),
        "evidence_cutoff": cutoff,
        "overall_status": overall,
        "evidence": _evidence_summary(
            plan, evidence, generated_at, evidence_origin
        ),
        "current_power": deepcopy(plan["current_power"]),
        "current_local_weather": _current_weather(evidence, generated_at),
        "forecast": _forecast(plan, evidence, generated_at),
        "battery_policy": deepcopy(plan["battery_reserve"]),
        "water_observations": deepcopy(plan["tank_evidence"]),
        "recommendations": recommendations,
        "irrigation_auxiliary_tasks": deepcopy(plan.get("irrigation_auxiliary_tasks") or []),
        "irrigation_lifecycle": irrigation_lifecycle,
        "next_reassessment": reassessment,
        "owner_questions": owner_questions,
        "outcome_separation": {
            "plan_or_recommendation": "available",
            "command_accepted": UNAVAILABLE,
            "electrical_load_observed": UNAVAILABLE,
            "physical_device_movement": UNAVAILABLE,
            "water_flow": UNAVAILABLE,
            "delivered_volume": UNAVAILABLE,
        },
        "authority": deepcopy(RESULT_AUTHORITY),
    }
    result["owner_brief"] = _owner_brief(result)
    return result


def _irrigation_lifecycle(recommendations, irrigation_history, now=None, *, operating_date=None):
    histories = ((irrigation_history or {}).get("zones") or {}
                 if isinstance(irrigation_history, dict) else {})
    indexed = {str(row.get("subject") or ""): row for row in recommendations
               if isinstance(row, dict)}
    return {zone: project_zone_lifecycle(zone_id=zone,
        recommendation=indexed.get(zone), history=histories.get(zone),
        execution=(histories.get(zone) or {}).get("latest_execution"),
        evidence_cutoff=(irrigation_history or {}).get("snapshot_cutoff"), presentation_at=now,
        operating_date=operating_date)
        for zone in IRRIGATION_ZONE_IDS}


def _lifecycle_exceptions(lifecycle):
    return {zone: row["execution_exceptions"] for zone, row in lifecycle.items()
            if row.get("execution_exceptions")}


def build_current_rootline_specialist_result(
    operating_date=None, database_url=None, now=None, *, evidence_cutoff=None
):
    """Read canonical evidence through Phase 1 and return an in-memory result.

    No advisory generation or observation is appended.
    """
    generated_at = _as_za(now or datetime.now(timezone.utc))
    evidence, selected_date, generated_at = read_current_water_energy_evidence(
        operating_date=operating_date,
        database_url=database_url,
        now=generated_at,
        **({"evidence_cutoff": evidence_cutoff} if evidence_cutoff is not None else {}),
    )
    if evidence_cutoff is not None:
        error = _reporting_evidence_error(evidence, evidence_cutoff, generated_at)
        if error:
            return {**_unavailable_result(selected_date, generated_at, error), "status": error}
    result = build_rootline_specialist_result(
        evidence,
        selected_date,
        now=generated_at,
        evidence_origin="canonical_read_models",
    )
    return _with_provider_availability(result, database_url=database_url, now=generated_at)


def _presentation_readers(*, database_url=None, now=None):
    """Independent read-only decorations; never planning or command authority."""
    def provider():
        from modules.telemetry.rootline_provider_availability import read_provider_availability, CONTRACT
        try:
            return read_provider_availability(database_url=database_url, now=now)
        except Exception:
            return {"contract": CONTRACT, "status": "unknown", "scopes": []}
    def inputs():
        from modules.telemetry.rootline_input_health import read_input_health, CONTRACT
        try:
            return read_input_health(database_url=database_url, now=now)
        except Exception:
            return {"contract": CONTRACT, "status": "unknown", "inputs": {}}
    return {"presentation_provider_availability": provider, "presentation_input_health": inputs}


def _with_provider_availability(result, *, database_url=None, now=None, _read_results=None):
    values = (_read_results if _read_results else
        {name: reader() for name, reader in _presentation_readers(database_url=database_url, now=now).items()})
    return {**result, "provider_availability": values["presentation_provider_availability"],
        "input_health": values["presentation_input_health"]}


class _ReportingRevisionFailure(Exception):
    """Propagate a caught canonical failure through the owning transaction."""

    def __init__(self, result, status):
        self.result, self.status = result, status


def _reporting_program_session(selected_date, *, database_url, measured):
    """Reuse one fresh reporting session only for an existing programme.

    Missing programmes leave the lookup session before the original creation
    path: its initial append must retain its independent commit boundary.
    No session or result escapes into enrichment, delivery, or safety work.
    """
    from contextlib import contextmanager
    from modules.oom_sakkie.bounded_postgres_read import connect_bounded_rootline_postgres
    from modules.telemetry.rootline_water_energy_plan import (
        _saved_program, get_current_water_energy_plan)

    @contextmanager
    def session():
        with connect_bounded_rootline_postgres(database_url=database_url,
                read_only=False, read_committed=True) as connection:
            saved, status = measured("plan_programme", get_current_water_energy_plan,
                selected_date, database_url=database_url, connection=connection,
                _omit_replaced_history=True)
            if status < 400 and _saved_program(saved):
                yield saved, status, connection
                return
            # A lookup may have caught a SQL error on this borrowed connection.
            # Dispose its transaction explicitly before the original fallback.
            connection.rollback()
        yield None

    return session()


def refresh_current_rootline_specialist_result(
    operating_date=None, database_url=None, now=None,
    actor_identity="OOM_SAKKIE_ROOTLINE_SCHEDULER", *, evidence_cutoff=None, stage_timings=None,
):
    """Publish and project one exact canonical evidence snapshot.

    The scheduled runtime is the existing plan owner.  This safe write creates
    no hardware or Telegram authority; it only prevents the durable current-plan
    endpoint from disagreeing with the scheduler's in-memory recommendation.
    """
    def measured(name, function, *args, **kwargs):
        return (stage_timings.call(name, function, *args, **kwargs) if stage_timings is not None
                else function(*args, **kwargs))
    generated_at = _as_za(now or datetime.now(timezone.utc))
    from modules.telemetry.rootline_water_energy_plan import (
        ensure_saved_daily_program, revise_program_remainder)
    selected_date = str(operating_date or generated_at.date().isoformat())[:10]
    presentation = {}
    reporting_reads = ({"_reporting_readers": _presentation_readers(database_url=database_url, now=generated_at),
        "_reporting_results": presentation} if evidence_cutoff is not None else {})
    evidence, _, _ = measured("plan_evidence", read_current_water_energy_evidence,
        operating_date=selected_date, database_url=database_url, now=generated_at,
        forecast_mode="live_only", **reporting_reads,
        **({"evidence_cutoff": evidence_cutoff} if evidence_cutoff is not None else {}))
    if evidence_cutoff is not None:
        error = _reporting_evidence_error(evidence, evidence_cutoff, generated_at)
        if error:
            return {**_unavailable_result(selected_date, generated_at, error),
                "status": error}
    # Reject inadmissible reporting evidence before initial programme persistence.
    # Current-plan lookup and its CAS revision share a fresh bounded transaction;
    # the original missing-programme path still commits creation independently.
    from contextlib import nullcontext
    from modules.telemetry.rootline_water_energy_plan import _unavailable
    session = (_reporting_program_session(selected_date, database_url=database_url,
        measured=measured) if evidence_cutoff is not None else nullcontext(None))
    failure_stage = "saved_daily_program_unavailable"
    try:
        with session as shared:
            if shared is None:
                saved, status = measured("plan_programme", ensure_saved_daily_program,
                    selected_date, database_url=database_url, now=generated_at,
                    actor_identity=actor_identity, _replace_history=True)
            else:
                saved, status, connection = shared
            if status >= 400 or saved.get("success") is not True:
                current = saved
            else:
                if evidence_cutoff is not None:
                    saved_cutoff = datetime.fromisoformat(saved["daily_program"]["creation_cutoff"])
                    if saved_cutoff > evidence_cutoff:
                        return {**_unavailable_result(selected_date, generated_at,
                            "scheduled_reassessment_evidence_after_cutoff"),
                            "status": "scheduled_reassessment_evidence_after_cutoff"}
                failure_stage = "daily_program_revision_unavailable"
                current, status = measured("plan_revision", revise_program_remainder,
                    saved, evidence, now=generated_at, database_url=database_url,
                    actor_identity=actor_identity,
                    **({"connection": connection} if shared is not None else {}))
                if shared is not None and (status >= 400 or current.get("success") is not True):
                    # The canonical helper catches SQL/readback failures. Escape
                    # the owner context so a partial append cannot be committed.
                    raise _ReportingRevisionFailure(current, status)
    except _ReportingRevisionFailure as failure:
        current, status = failure.result, failure.status
    except Exception as exc:
        current, status = _unavailable(failure_stage, selected_date, exc), 503
    if status >= 400 or current.get("success") is not True:
        return measured("plan_enrichment", _with_provider_availability,
            _unavailable_result(selected_date, generated_at, current.get("status"),
                failure=current.get("failure_diagnostics")),
            database_url=database_url, now=generated_at, _read_results=presentation)
    result = project_water_energy_plan(current, now=generated_at)
    result["canonical_plan"] = {key: current.get(key) for key in (
        "plan_id", "generation", "evidence_sha256", "evidence_observed_at")}
    return measured("plan_enrichment", _with_provider_availability,result, database_url=database_url, now=generated_at, _read_results=presentation)


def _reporting_evidence_error(evidence, cutoff, generated_at):
    """Validate admitted observation times before publishing a reporting plan.

    Forecast target dates and planned future work are deliberately not observed
    facts. Current/control callers do not enter this optional reporting boundary.
    """
    if (not isinstance(cutoff, datetime) or cutoff.tzinfo is None
            or generated_at != cutoff):
        return "scheduled_reassessment_evidence_cutoff_unproven"
    observation_keys = {
        "observed_at", "storage_observed_at", "reservoir_observed_at",
        "visible_need_observed_at", "provider_timestamp", "provider_model_updated_at",
        "reading_at", "last_reading_at", "last_forecast_run_at", "forecast_run_at",
        "event_at", "event_at_sast", "completed_at", "started_at",
        "recorded_at", "created_at", "complete_through", "snapshot_cutoff",
        "evidence_cutoff", "calibrated_at", "reported_at", "retrieved_at",
        "fertilizer_history_complete_through", "fertilizer_need_observed_at",
    }
    def visit(value):
        if isinstance(value, dict):
            for key, item in value.items():
                if key in observation_keys and item not in (None, "", "Unknown", "Unavailable"):
                    try:
                        parsed = item if isinstance(item, datetime) else datetime.fromisoformat(
                            str(item).replace("Z", "+00:00"))
                        if parsed.tzinfo is None:
                            return "scheduled_reassessment_evidence_cutoff_unproven"
                        if parsed > cutoff:
                            return "scheduled_reassessment_evidence_after_cutoff"
                    except (TypeError, ValueError):
                        return "scheduled_reassessment_evidence_cutoff_unproven"
                error = visit(item)
                if error:
                    return error
        elif isinstance(value, (list, tuple)):
            for item in value:
                error = visit(item)
                if error:
                    return error
        return None
    return visit(evidence)


def reconsider_rootline_forecast_hold(
    previous_result,
    evidence,
    operating_date=None,
    now=None,
    evidence_origin="caller_supplied_follow_up",
):
    """Recompose one prior forecast hold from a later read-only evidence snapshot.

    The previous result supplies continuity only; every recommendation is
    rebuilt from the later canonical-shaped evidence. No observation, plan,
    schedule, command, workflow, or device action is recorded.
    """
    generated_at = _as_za(now or datetime.now(timezone.utc))
    previous = previous_result if isinstance(previous_result, dict) else {}
    previous_borehole = _recommendation_for(previous, "borehole")
    previous_follow_up = (
        previous.get("follow_up")
        if isinstance(previous.get("follow_up"), dict)
        else {}
    )
    prior_forecast_hold = (
        previous_borehole.get("status") == "Hold"
        and (
            (previous.get("next_reassessment") or {}).get("trigger")
            == "bounded_forecast_rain_check"
            or previous_follow_up.get("prior_forecast_hold") is True
        )
    )
    prior_deadline = (
        previous_follow_up.get("forecast_hold_deadline")
        or (previous.get("next_reassessment") or {}).get("at")
        if prior_forecast_hold
        else None
    )
    result = build_rootline_specialist_result(
        evidence,
        operating_date=operating_date or previous.get("operating_date"),
        now=generated_at,
        evidence_origin=evidence_origin,
        forecast_delay_not_after=prior_deadline,
        require_fresh_dry_forecast_release=prior_forecast_hold,
    )
    current_borehole = _recommendation_for(result, "borehole")
    observed_rain = _observed_local_rain(evidence, generated_at)
    if prior_forecast_hold and observed_rain is False:
        outcome = (
            "released_no_observed_rain"
            if current_borehole.get("status") == "Recommend"
            else "reconsidered_no_observed_rain"
        )
    elif prior_forecast_hold and observed_rain is True:
        outcome = "continued_with_observed_rain"
    elif prior_forecast_hold:
        outcome = "reconsidered_current_weather_unavailable"
    else:
        outcome = "no_prior_forecast_hold"
    result["follow_up"] = {
        "basis_result_id": previous.get("result_id") or UNAVAILABLE,
        "prior_forecast_hold": prior_forecast_hold,
        "previous_borehole_status": previous_borehole.get("status") or UNAVAILABLE,
        "current_borehole_status": current_borehole.get("status") or UNAVAILABLE,
        "forecast_hold_deadline": prior_deadline or UNAVAILABLE,
        "current_local_weather_status": result["current_local_weather"]["status"],
        "observed_rain_materialized": (
            observed_rain if observed_rain is not None else UNAVAILABLE
        ),
        "visible_confirmation": (
            "required_from_canonical_authenticated_observation"
            if observed_rain is None
            else "not_required"
        ),
        "outcome": outcome,
    }
    if prior_forecast_hold:
        result["owner_brief"]["what_changed"] = (
            "ROOTLINE reconsidered the prior forecast-rain hold using later "
            "current local weather; forecast rain was not treated as observed "
            "rain or captured water."
        )
    return result


def project_water_energy_plan(plan, now=None):
    """Project an already composed canonical plan without any external reads."""
    generated_at = _as_za(now or datetime.now(timezone.utc))
    plan = deepcopy(plan if isinstance(plan, dict) else {})
    selected_date = str(plan.get("operating_date") or generated_at.date())[:10]
    evidence = {
        "power": _packet_from_plan_power(plan.get("current_power")),
        "weather": _packet_from_plan_weather(plan.get("current_local_weather")),
        "forecast": _packet_from_plan_forecast(plan.get("forecast")),
        "tanks": _packet_from_plan_tanks(plan.get("tank_evidence")),
        "water_demand": deepcopy(plan.get("water_demand") or {}),
        "irrigation": {"zones": _zones_from_tasks(plan.get("candidate_tasks"))},
        "irrigation_history": deepcopy(plan.get("recent_irrigation_history") or {}),
        "history": deepcopy(plan.get("historical_context") or {}),
    }
    # Current Phase 1 plans do not expose all raw weather fields. Preserve their
    # decisions and provenance by rebuilding only when raw evidence is present.
    if plan.get("success") is not True:
        return _unavailable_result(selected_date, generated_at, plan.get("status"))
    if plan.get("daily_program") or not evidence["weather"].get("observed_at"):
        result = _project_existing_plan(plan, generated_at)
        return result
    return build_rootline_specialist_result(evidence, selected_date, generated_at)


def _project_existing_plan(plan, now):
    recommendations = _recommendations_from_tasks(plan.get("candidate_tasks", []))
    irrigation_lifecycle = _irrigation_lifecycle(recommendations, plan.get("recent_irrigation_history"), now,
        operating_date=plan.get("operating_date"))
    generation = plan.get("evidence_generation") or UNAVAILABLE
    exceptions = _lifecycle_exceptions(irrigation_lifecycle)
    if exceptions:
        generation = sha256(json.dumps([generation, exceptions], sort_keys=True).encode()).hexdigest().upper()[:16]
    result_id = (
        f"ROOTLINE-RESULT-{str(plan.get('operating_date')).replace('-', '')}-"
        f"{generation}"
    )
    result = {
        "success": True,
        "contract_version": CONTRACT_VERSION,
        "result_id": result_id,
        "generation": generation,
        "operating_date": plan.get("operating_date"),
        "operating_timezone": "Africa/Johannesburg",
        "generated_at": now.isoformat(),
        "evidence_cutoff": _evidence_cutoff(plan, now),
        "plan_creation_evidence_cutoff": plan.get("evidence_observed_at") or UNAVAILABLE,
        "overall_status": _overall_status(recommendations),
        "evidence": {
            "provenance": "canonical_rootline_water_energy_plan",
            "freshness": {
                "power": plan.get("current_power", {}).get("status", UNAVAILABLE),
                "current_local_weather": UNAVAILABLE,
                "forecast": plan.get("forecast", {}).get("status", UNAVAILABLE),
                "water_observations": plan.get("tank_evidence", {}).get(
                    "status", UNAVAILABLE
                ),
            },
        },
        "current_power": deepcopy(plan.get("current_power") or {}),
        "current_local_weather": {
            "status": UNAVAILABLE,
            "reason": "Persisted Phase 1 plan does not contain current weather values.",
        },
        "forecast": deepcopy(plan.get("forecast") or {}),
        "battery_policy": deepcopy(plan.get("battery_reserve") or {}),
        "water_observations": deepcopy(plan.get("tank_evidence") or {}),
        "recommendations": recommendations,
        "irrigation_auxiliary_tasks": deepcopy(plan.get("irrigation_auxiliary_tasks") or []),
        "irrigation_lifecycle": irrigation_lifecycle,
        "next_reassessment": (
            {
                "trigger": "canonical_plan_reassessment",
                "at": plan["reassessment"]["next_time_or_trigger"],
                "also_on": deepcopy(plan["reassessment"].get("triggers") or []),
                "recovery_if_window_is_missed": plan.get("recovery_handling"),
                "automatic_command": False,
            }
            if isinstance(plan.get("reassessment"), dict)
            and plan["reassessment"].get("next_time_or_trigger")
            else {
                "trigger": "new_canonical_evidence_or_next_read",
                "at": now.isoformat(),
                "reason": "Recompose from current read models before owner use.",
            }
        ),
        "owner_questions": _questions_from_plan(plan),
        "outcome_separation": {
            "plan_or_recommendation": "available",
            "command_accepted": UNAVAILABLE,
            "electrical_load_observed": UNAVAILABLE,
            "physical_device_movement": UNAVAILABLE,
            "water_flow": UNAVAILABLE,
            "delivered_volume": UNAVAILABLE,
        },
        "authority": deepcopy(RESULT_AUTHORITY),
    }
    if plan.get("daily_program"):
        result["daily_program"] = deepcopy(plan["daily_program"])
        result["canonical_plan"] = {key: plan.get(key) for key in (
            "plan_id", "generation", "evidence_sha256", "evidence_observed_at")}
        result["current_local_weather"] = deepcopy(plan.get("current_local_weather") or {})
    result["owner_brief"] = _owner_brief(result)
    return result


def _recommendations(
    plan,
    evidence,
    now,
    forecast_delay_not_after=None,
    require_fresh_dry_forecast_release=False,
):
    tasks = {
        item.get("task_id"): item
        for item in plan.get("candidate_tasks", [])
        if isinstance(item, dict)
    }
    rain = plan.get("rain_capture", {})
    forecast_only_delay = (
        rain.get("forecast_replenishment_effect") == "meaningful_rain_candidate"
        and rain.get("current_rain_status") != "Hold"
    )
    water_demand = (
        evidence.get("water_demand")
        if isinstance(evidence.get("water_demand"), dict)
        else {}
    )
    delay_deadline = _forecast_delay_deadline(
        evidence.get("forecast"),
        now,
        not_after=forecast_delay_not_after,
    )
    delay_active = (
        forecast_only_delay
        and delay_deadline is not None
        and now < delay_deadline
    )
    result = []
    for identity, task_id in _RECOMMENDATION_TASKS:
        task = deepcopy(tasks.get(task_id) or {})
        status = _public_status(task.get("recommendation"))
        reason = task.get("live_adjustment_reason") or task.get("reason") or "Canonical task evidence is unavailable."
        reason = {"saved_serial_slot_not_yet_due": "This job is planned for its next available time below.",
            "current_local_weather_release_unproven": "Current local weather has not cleared this start.",
            "consumed_original_job_deferred_to_next_normal_program": "Today's job is deferred; its remaining work stays within the next day's normal allowance.",
            "remaining_objective_moves_to_next_normal_operating_date": "Today's remaining window cannot fit this job; retain it for the next normal plan.",
            "remaining_slot_moved_from_saved_time_using_live_availability": "The remaining job has moved to the next available time below."}.get(reason, reason)
        if identity == "borehole" and status != "Do Not Run" and forecast_only_delay and task.get("preferred_window") != "standing_supply_with_native_fail_stop":
            if water_demand.get("status") == "urgent":
                status, reason = _borehole_after_forecast_delay(plan, evidence)
            elif delay_active:
                status = "Hold"
                reason = (
                    "Forecast rain may justify only a bounded delay; it is not "
                    "observed rain or captured tank water."
                )
            elif (
                require_fresh_dry_forecast_release
                and _observed_local_rain(evidence, now) is not False
            ):
                status = "Hold"
                reason = (
                    "The bounded forecast delay expired, but fresh current local "
                    "weather showing no rain is required before releasing the "
                    "hold. Reassess read-only when that evidence is available."
                )
            else:
                status, reason = _borehole_after_forecast_delay(plan, evidence)
        if identity in set(IRRIGATION_ZONE_IDS):
            zone = next(
                (
                    item for item in evidence.get("irrigation", {}).get("zones", [])
                    if isinstance(item, dict) and item.get("zone_id") == identity
                ),
                {},
            )
            weather = (
                evidence.get("weather")
                if isinstance(evidence.get("weather"), dict) else {}
            )
            # The composed task already reconciles advisor, fresh need, parent
            # remainder and safety. Do not publish a second contrary decision.
        if identity == "solar_transfer_dependency":
            if status == "Recommend":
                status = "Hold"
            reason = (
                f"{reason} The independent solar transfer pump runs only when "
                "solar permits and is not controllable by ROOTLINE; monitor it "
                "as a dependency, do not treat this as an instruction to run it."
            )
        result.append(
            {
                "subject": identity,
                "status": status,
                "reason": reason,
                "preferred_window": task.get("preferred_window", UNAVAILABLE),
                "supported_by": _support_for(identity, plan),
                "needs": _genuine_needs(identity, status, plan, evidence),
                "command_authority": False,
                "hardware_control": False,
                "schedule_mutation": False,
                "workflow_activation": False,
                **_task_plan_projection(task),
            }
        )
    return result


def _borehole_after_forecast_delay(plan, evidence):
    tanks = plan.get("tank_evidence", {})
    demand = evidence.get("water_demand") if isinstance(
        evidence.get("water_demand"), dict
    ) else {}
    if demand.get("status") == "urgent":
        return "Recommend", (
            "Water continuity outranks grid avoidance; grid may be used only "
            "when genuinely necessary."
        )
    if tanks.get("storage_state") == "FULL" and demand.get("status") != "urgent":
        return "Do Not Run", "Storage was explicitly observed FULL."
    if demand.get("status") == "needed":
        return "Recommend", (
            "The forecast-only delay expired without observed rain or "
            "captured-water evidence; recover supported water-continuity work. "
            "Grid may be used only when genuinely necessary."
        )
    if tanks.get("status") in {"Unavailable", "stale"}:
        return "Needs Data", "A current storage observation is needed."
    return "Hold", "Water need is not yet proven after the forecast-only delay."


def _reassessment(
    plan,
    evidence,
    now,
    recommendations,
    forecast_delay_not_after=None,
):
    forecast_deadline = _forecast_delay_deadline(
        evidence.get("forecast"),
        now,
        not_after=forecast_delay_not_after,
    )
    held_for_forecast = any(
        item["subject"] == "borehole"
        and item["status"] == "Hold"
        and "bounded delay" in item["reason"]
        for item in recommendations
    )
    if held_for_forecast and forecast_deadline:
        return {
            "trigger": "bounded_forecast_rain_check",
            "at": forecast_deadline.isoformat(),
            "maximum_delay_minutes": FORECAST_RAIN_MAX_DELAY_MINUTES,
            "required_evidence": [
                "fresh_current_local_weather",
                "observed_rain_or_explicit_no_rain",
                "new_tank_observation_if_available",
            ],
            "recovery_if_rain_does_not_occur": (
                "Remove forecast-only suppression and reconsider supported water work."
            ),
        }
    plan_reassessment = plan.get("reassessment") if isinstance(plan, dict) else None
    has_explicit_task_window = any(
        isinstance(task, dict) and task.get("planned_start_at")
        for task in plan.get("candidate_tasks", [])
    )
    if (has_explicit_task_window and isinstance(plan_reassessment, dict)
            and plan_reassessment.get("next_time_or_trigger")):
        return {
            "trigger": "canonical_plan_reassessment",
            "at": plan_reassessment["next_time_or_trigger"],
            "also_on": deepcopy(plan_reassessment.get("triggers") or []),
            "recovery_if_window_is_missed": plan.get("recovery_handling"),
            "automatic_command": False,
        }
    freshness = [
        ("power", plan.get("current_power", {}).get("status")),
        ("weather", _freshness(evidence.get("weather"), now)),
        ("forecast", plan.get("forecast", {}).get("status")),
        ("tanks", plan.get("tank_evidence", {}).get("status")),
    ]
    stale = [name for name, state in freshness if state not in {"fresh", "aging"}]
    return {
        "trigger": "new_canonical_evidence" if not stale else "refresh_missing_or_stale_evidence",
        "at": (now + timedelta(minutes=30)).isoformat(),
        "also_on": ["material_power_change", "local_weather_change", "owner_water_observation"],
        "reason": (
            f"Refresh {', '.join(stale)}." if stale
            else "Keep advice current as conditions change."
        ),
    }


def _owner_questions(plan, evidence, recommendations):
    questions = []
    # Missing or stale tank telemetry is not an owner task. Within the
    # commissioned B/C envelope supply is assumed available unless the family
    # reports LOW/EMPTY or fresh canonical evidence proves an adverse state.
    demand = evidence.get("water_demand")
    if not isinstance(demand, dict) or demand.get("status") not in {
        "normal", "needed", "urgent", "standing_essential"
    }:
        questions.append(
            {
                "fact": "water_continuity_need",
                "question": "Is there a genuine water-continuity need today: normal, needed or urgent?",
                "why_needed": "Urgent continuity may justify grid use.",
                "required_now": False,
            }
        )
    return questions[:1]


def _evidence_summary(plan, evidence, now, evidence_origin):
    canonical = evidence_origin == "canonical_read_models"
    prefix = "canonical_" if canonical else "caller_supplied_canonical_shaped_"
    return {
        "provenance": {
            "origin": evidence_origin,
            "power": prefix + "current_power_read_model",
            "current_local_weather": prefix + "local_weather_read_model",
            "forecast": prefix + "forecast_read_model",
            "water_observations": prefix + "owner_observation_if_supplied",
            "irrigation": prefix + "rootline_daily_advisor",
            "policy_and_plan": prefix + "rootline_water_energy_plan_v1",
        },
        "freshness": {
            "power": plan["current_power"]["status"],
            "current_local_weather": _freshness(evidence.get("weather"), now),
            "forecast": plan["forecast"]["status"],
            "water_observations": plan["tank_evidence"]["status"],
        },
        "limitations": [
            "Forecast rain is not observed rain or captured tank water.",
            "No litres, flow, soil moisture, device movement or delivered volume are inferred.",
        ],
    }


def _current_weather(evidence, now):
    packet = evidence.get("weather") if isinstance(evidence.get("weather"), dict) else {}
    return {
        "status": _freshness(packet, now),
        "observed_at": packet.get("observed_at"),
        "age_minutes": _age_minutes(packet, now),
        "rain_rate_mm_h": packet.get("rain_rate_mm_h"),
        "rain_today_mm": packet.get("rain_today_mm"),
        "temperature_c": packet.get("temperature_c"),
        "wind_speed_kmh": packet.get("wind_speed_kmh"),
        "is_forecast": False,
    }


def _forecast(plan, evidence, now):
    packet = evidence.get("forecast") if isinstance(evidence.get("forecast"), dict) else {}
    return {
        "status": plan["forecast"]["status"],
        "source": deepcopy(packet.get("source") or {}),
        "observed_at": packet.get("observed_at"),
        "age_minutes": _age_minutes(packet, now),
        "confidence": plan["forecast"]["confidence"],
        "uncertainty": (
            "Forecast rain is not observed rain, may not materialize, and does "
            "not prove captured water."
        ),
        "solar_profile": plan["forecast"]["solar_profile"],
        "days": deepcopy(packet.get("days", [])),
        "is_current_local_weather": False,
    }


def _owner_brief(result):
    recommended_items = [
        item for item in result["recommendations"]
        if item["status"] == "Recommend"
    ]
    recommended = [item["subject"] for item in recommended_items]
    reasons = [
        f"{item['subject']}: {item['reason']}" for item in recommended_items
    ]
    constraints = [
        f"{item['subject']} ({item['status']}: {item['reason']})"
        for item in result["recommendations"]
        if item["status"] != "Recommend"
    ]
    question = (
        result["owner_questions"][0]["question"]
        if result["owner_questions"] else ""
    )
    return {
        "recommend_now": (
            ", ".join(recommended) if recommended else
            "No physical task is currently supported as a recommendation."
        ),
        "why": (reasons or constraints)[:3],
        "what_changed": (
            "Generated from the current evidence generation "
            f"{result['generation']}; compare result_id on the next read."
        ),
        "reassess": (
            f"{result['next_reassessment']['trigger']} at "
            f"{result['next_reassessment']['at']}"
        ),
        "family_fact_needed": question,
        "safety": "Advice only. ROOTLINE cannot send commands or control hardware.",
    }


def _support_for(identity, plan):
    mapping = {
        "borehole": ["current_power", "current_local_weather", "forecast", "water_observations", "water_policy"],
        "A12345": ["rootline_daily_advisor", "current_local_weather", "zone_operating_policy"],
        "E12345": ["rootline_daily_advisor", "current_local_weather", "zone_operating_policy"],
        "B12345": ["rootline_daily_advisor", "current_local_weather", "battery_policy"],
        "C12345": ["rootline_daily_advisor", "current_local_weather", "battery_policy"],
        "fertilizer_injection": ["irrigation_interlocks", "fertilizer_policy"],
        "fertilizer_mixing": ["fertilizer_policy", "battery_policy"],
        "solar_transfer_dependency": ["water_topology", "solar_availability"],
    }
    return mapping[identity]


def _genuine_needs(identity, status, plan, evidence):
    if status != "Needs Data":
        return []
    if identity in {"borehole", "solar_transfer_dependency"}:
        return ["current_owner_water_observation"] if (
            plan.get("tank_evidence", {}).get("status") in {UNAVAILABLE, "stale"}
        ) else []
    if identity in set(IRRIGATION_ZONE_IDS):
        return ["supported_daily_advisor_zone_evidence"]
    if identity.startswith("fertilizer"):
        return ["protected_relay_identity_and_physical_interlocks"]
    return []


def _forecast_delay_deadline(packet, now, not_after=None):
    if not isinstance(packet, dict):
        return None
    observed = _parse_time(packet.get("observed_at"))
    if observed is None:
        return None
    deadline = observed.astimezone(ZA_TZ) + timedelta(
        minutes=FORECAST_RAIN_MAX_DELAY_MINUTES
    )
    cap = _parse_time(not_after)
    return min(deadline, cap.astimezone(ZA_TZ)) if cap else deadline


def _overall_status(recommendations):
    statuses = {item["status"] for item in recommendations}
    if "Recommend" in statuses:
        return "Recommend"
    if "Hold" in statuses:
        return "Hold"
    if "Needs Data" in statuses:
        return "Needs Data"
    return "Do Not Run"


def _public_status(value):
    normalized = str(value or "").strip().lower().replace("_", " ")
    return {
        "recommend": "Recommend",
        "hold": "Hold",
        "needs data": "Needs Data",
        "do not run": "Do Not Run",
    }.get(normalized, "Needs Data")


def _recommendations_from_tasks(tasks):
    indexed = {
        item.get("task_id"): item for item in tasks if isinstance(item, dict)
    }
    result = []
    for identity, task_id in _RECOMMENDATION_TASKS:
        task = indexed.get(task_id, {})
        reason = task.get("live_adjustment_reason") or task.get("reason") or "Canonical task evidence is unavailable."
        if identity == "solar_transfer_dependency":
            reason += " The solar transfer pump is not controllable by ROOTLINE."
        result.append({
            "subject": identity,
            "status": _public_status(task.get("recommendation")),
            "reason": reason,
            "preferred_window": task.get("preferred_window", UNAVAILABLE),
            "supported_by": [],
            "needs": [],
            "command_authority": False,
            "hardware_control": False,
            "schedule_mutation": False,
            "workflow_activation": False,
            **_task_plan_projection(task),
        })
    return result


def _task_plan_projection(task):
    return {
        **{key: deepcopy(task[key]) for key in ("weekly_obligation", "current_weekly_obligation",
            "live_adjustment_reason", "eligibility_blocker", "incomplete_parent_job",
            "stale_incomplete_parent_jobs", "contained_parent_jobs", "owner_skip") if key in task},
        "zone_decision": task.get("zone_decision"),
        "planned_start_at": task.get("planned_start_at"),
        "planned_end_at": task.get("planned_end_at"),
        "program_task_id": task.get("program_task_id"),
        "carry_allocations": deepcopy(task.get("carry_allocations")),
        "planned_duration_minutes": task.get("planned_duration_minutes"),
        "weekly_cadence": deepcopy(task.get("weekly_cadence")),
        "recommendation_source": task.get("recommendation_source"),
        "advisory_plan_supported": task.get("advisory_plan_supported", False),
        "actuation_blocked": task.get("actuation_blocked", True),
    }


def _questions_from_plan(plan):
    if plan.get("tank_evidence", {}).get("status") in {UNAVAILABLE, "stale"}:
        return [{
            "fact": "current_tank_observation",
            "question": "If convenient, are the tanks LOW, OK or FULL, and when was that observed?",
            "why_needed": "It changes only water-availability recommendations.",
            "required_now": False,
        }]
    return []


def _zones_from_tasks(tasks):
    zones = []
    for item in tasks or []:
        task_id = str(item.get("task_id") or "")
        if task_id.startswith("irrigation_"):
            zones.append({
                "zone_id": task_id.removeprefix("irrigation_"),
                "recommendation": item.get("recommendation"),
            })
    return zones


def _packet_from_plan_power(value):
    value = value if isinstance(value, dict) else {}
    return {
        "observed_at": value.get("observed_at"),
        "stale_after_minutes": 15,
        "battery_soc_pct": value.get("battery_soc_pct"),
        "solar_power_w": value.get("solar_power_w"),
        "load_power_w": value.get("load_power_w"),
        "grid_power_w": value.get("grid_power_w"),
    }


def _packet_from_plan_weather(value):
    return deepcopy(value) if isinstance(value, dict) else {}


def _packet_from_plan_forecast(value):
    value = value if isinstance(value, dict) else {}
    return {
        "observed_at": value.get("observed_at"),
        "stale_after_minutes": 360,
        "days": deepcopy(value.get("days", [])),
        "source": deepcopy(value.get("source") or {}),
    }


def _packet_from_plan_tanks(value):
    value = value if isinstance(value, dict) else {}
    return {
        "storage_reported_count": value.get("storage_reported_count"),
        "reservoir_reported_count": value.get("reservoir_reported_count"),
        "storage_state": value.get("storage_state"),
        "reservoir_state": value.get("reservoir_state"),
        "observed_at": value.get("observed_at"),
        "reporter": value.get("reporter"),
        "source": value.get("source"),
        "storage_observed_at": value.get("storage_observed_at"),
        "storage_reporter": value.get("storage_reporter"),
        "storage_source": value.get("storage_source"),
        "reservoir_observed_at": value.get("reservoir_observed_at"),
        "reservoir_reporter": value.get("reservoir_reporter"),
        "reservoir_source": value.get("reservoir_source"),
    }


def _evidence_cutoff(plan, now):
    if isinstance(plan.get("daily_program"), dict):
        return plan.get("live_evidence_cutoff") or UNAVAILABLE
    return plan.get("evidence_observed_at") or now.isoformat()


def _freshness(packet, now):
    if not isinstance(packet, dict) or not packet.get("observed_at"):
        return UNAVAILABLE
    if packet.get("conflicting") is True:
        return "conflicting"
    age = _age_minutes(packet, now)
    try:
        threshold = float(packet.get("stale_after_minutes"))
    except (TypeError, ValueError):
        return UNAVAILABLE
    return "fresh" if age is not None and age <= threshold else "stale"


def _age_minutes(packet, now):
    observed = _parse_time(packet.get("observed_at")) if isinstance(packet, dict) else None
    if observed is None:
        return None
    age = (now.astimezone(timezone.utc) - observed.astimezone(timezone.utc)).total_seconds() / 60
    return round(age, 1) if age >= 0 else None


def _parse_time(value):
    try:
        result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return result if result.tzinfo is not None else None
    except (TypeError, ValueError):
        return None


def _number(value):
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _recommendation_for(result, subject):
    for item in (result or {}).get("recommendations") or []:
        if isinstance(item, dict) and item.get("subject") == subject:
            return item
    return {}


def _observed_local_rain(evidence, now):
    weather = evidence.get("weather") if isinstance(evidence, dict) else None
    freshness = _freshness(weather, now)
    if freshness != "fresh":
        return None
    rain_rate = _number(weather.get("rain_rate_mm_h"))
    rain_total_delta = _number(weather.get("rain_total_delta_mm"))
    if (rain_rate is not None and rain_rate > 0.2) or (
        rain_total_delta is not None and rain_total_delta > 0.2
    ):
        return True

    readings = _number(weather.get("fresh_readings_during_dry_interval"))
    dry_minutes = _number(weather.get("dry_interval_minutes"))
    total_unchanged = (
        rain_total_delta == 0
        or weather.get("rain_today_unchanged") is True
    )
    internally_consistent_dry = (
        weather.get("conflicting") is not True
        and rain_rate == 0
        and readings is not None
        and readings >= 2
        and dry_minutes is not None
        and dry_minutes >= 30
        and total_unchanged
    )
    if internally_consistent_dry:
        return False

    return None


def _as_za(value):
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(ZA_TZ)


def _unavailable_result(selected_date, now, reason, *, failure=None):
    from modules.telemetry.rootline_failure_diagnostics import sanitize_failure
    diagnostics = {}
    if failure is not None:
        try:
            diagnostics["failure_diagnostics"] = sanitize_failure(failure)
        except Exception:
            pass
    result = {
        **diagnostics,
        "success": False,
        "contract_version": CONTRACT_VERSION,
        "result_id": f"ROOTLINE-RESULT-{selected_date.replace('-', '')}-UNAVAILABLE",
        "generation": UNAVAILABLE,
        "operating_date": selected_date,
        "operating_timezone": "Africa/Johannesburg",
        "generated_at": now.isoformat(),
        "evidence_cutoff": UNAVAILABLE,
        "overall_status": "Needs Data",
        "reason": reason or "canonical_evidence_unavailable",
        "evidence": {
            "provenance": UNAVAILABLE,
            "freshness": {
                "power": UNAVAILABLE,
                "current_local_weather": UNAVAILABLE,
                "forecast": UNAVAILABLE,
                "water_observations": UNAVAILABLE,
            },
        },
        "current_power": {"status": UNAVAILABLE},
        "current_local_weather": {"status": UNAVAILABLE},
        "forecast": {"status": UNAVAILABLE},
        "battery_policy": {"status": UNAVAILABLE},
        "water_observations": {"status": UNAVAILABLE},
        "recommendations": [],
        "next_reassessment": {
            "trigger": "canonical_evidence_available",
            "at": now.isoformat(),
            "reason": "Retry a read-only composition when evidence is available.",
        },
        "owner_questions": [],
        "outcome_separation": {
            "plan_or_recommendation": UNAVAILABLE,
            "command_accepted": UNAVAILABLE,
            "electrical_load_observed": UNAVAILABLE,
            "physical_device_movement": UNAVAILABLE,
            "water_flow": UNAVAILABLE,
            "delivered_volume": UNAVAILABLE,
        },
        "authority": deepcopy(RESULT_AUTHORITY),
    }
    result["owner_brief"] = _owner_brief(result)
    return result
