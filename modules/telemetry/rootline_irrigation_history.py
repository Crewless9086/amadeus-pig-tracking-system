"""Canonical append-only ROOTLINE irrigation-history projection.

Uses the existing ``irrigation_events`` surface. Legacy rows are retained and
classified, never rewritten into successful watering. A planning epoch makes
absence authoritative only from its exact SAST cutoff through the transaction
snapshot cutoff.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from zoneinfo import ZoneInfo

SAST = ZoneInfo("Africa/Johannesburg")
from modules.telemetry.rootline_device_registry import IRRIGATION_ZONE_IDS, rootline_device_registry

ZONES = {zone: rootline_device_registry()[zone] for zone in IRRIGATION_ZONE_IDS}
PARENT_MIDNIGHT_CONTINUITY_MINUTES = 30
# Both the reader and locked cancellation rebuild account from these facts.
# Notification/OFF-attempt audit snapshots may copy a lifecycle state but are
# not a new claim, completion or source of verified runtime.
PARENT_ACCOUNTING_ACTIONS = (
    "record_eligibility", "claim_before_on", "mark_active", "record_completed",
    "record_job_resolution", "contain_zone", "record_ambiguous_shutdown",
    "record_claim_recovery", "record_execution_not_dispatched", "record_on_outcome",
)
CONTRACT = "rootline_irrigation_outcome_v1"
EPOCH_EVENT = "PLANNING_EPOCH_STARTED"
QUALIFYING_FIELDS = (
    "execution_id", "start_evidence_id", "maximum_runtime_minutes",
    "shutdown_evidence_id", "evidence_cutoff", "provenance",
)


MANAGED_ACCOUNTING_ACTIONS = (
    "record_auxiliary_completed", "claim_auxiliary_before_on",
    "claim_auxiliary_dispatch", "claim_auxiliary_off_attempt",
    "record_auxiliary_startup_aborted", "reconcile_unstarted_auxiliary",
    "record_auxiliary_control_pulse_stopped", "contain_auxiliary_device",
    "mark_auxiliary_active", "mark_active", "record_completed",
    "record_ambiguous_shutdown", "record_claim_recovery", "contain_zone",
    "record_fertilizer_sequence_completed", "record_execution_not_dispatched",
    "record_auxiliary_on_outcome", "record_auxiliary_off_outcome",
    "record_on_outcome", "claim_before_on", "claim_irrigation_dispatch",
    "mark_stopping", "claim_off_attempt", "record_off_outcome",
)


def _reporting_execution_rows(database_url, *, evidence_cutoff, connect=None):
    """One reporting invocation, one ordered statement; never command authority.

    PostgreSQL computes the original predicates, including malformed JSON.
    Separate deep copies keep projector mutation from changing the other view.
    A shared failure is re-raised for each reader's existing unavailable boundary.
    """
    from copy import deepcopy
    from threading import Lock
    if not isinstance(evidence_cutoff, datetime) or evidence_cutoff.tzinfo is None:
        raise ValueError("reporting_execution_cutoff_required")
    lock, loaded = Lock(), {}
    def read(kind, cutoff, cursor=None):
        if kind not in ("parent", "managed") or cutoff != evidence_cutoff:
            raise ValueError("reporting_execution_scope_mismatch")
        with lock:
            if not loaded:
                try:
                    from modules.oom_sakkie.bounded_postgres_read import connect_bounded_rootline_postgres
                    factory = connect or (lambda: connect_bounded_rootline_postgres(database_url=database_url))
                    from contextlib import ExitStack
                    with ExitStack() as resources:
                        if cursor is None:
                            connection = resources.enter_context(factory())
                            cursor = resources.enter_context(connection.cursor())
                        cursor.execute("""select payload, parent_match, managed_match
                                from (
                                  select review_json->'rootline_execution' as payload,
                                    review_json->'rootline_execution'->>'action'=any(%s) as parent_match,
                                    (jsonb_typeof(review_json->'rootline_execution') is distinct from 'object'
                                     or jsonb_typeof(review_json->'rootline_execution'->'action') is distinct from 'string'
                                     or review_json->'rootline_execution'->>'action'=any(%s)) as managed_match,
                                    created_at, review_event_id
                                  from public.sam_live_stock_conversation_review_events
                                  where event_source='rootline_irrigation_execution' and created_at<=%s
                                ) selected
                                where parent_match or managed_match
                                order by created_at,review_event_id""",
                                (list(PARENT_ACCOUNTING_ACTIONS), list(MANAGED_ACCOUNTING_ACTIONS), evidence_cutoff))
                        loaded["rows"] = cursor.fetchall()
                except Exception as exc:
                    loaded["error"] = exc
            if "error" in loaded:
                raise loaded["error"]
            index = 1 if kind == "parent" else 2
            return deepcopy([row[0] for row in loaded["rows"] if row[index] is True])
    return read


def read_canonical_irrigation_history(database_url=None, *, connect=None, now=None,
        evidence_cutoff=None, _execution_rows=None):
    now = _aware(now or datetime.now(timezone.utc))
    if connect is None:
        import os
        from modules.oom_sakkie.bounded_postgres_read import connect_bounded_rootline_postgres
        url = str(database_url or os.getenv("DATABASE_URL") or "").strip()
        if not url:
            return _unavailable("database_url_unavailable")
        connect = lambda: connect_bounded_rootline_postgres(database_url=url)
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("""select credit_json
                    from public.irrigation_water_credit_events
                    """ + (" where created_at <= %s" if evidence_cutoff is not None else "") +
                    " order by created_at,credit_id",
                    (evidence_cutoff,) if evidence_cutoff is not None else None)
                credit_rows = [row[0] for row in cursor.fetchall()]
                cursor.execute("select clock_timestamp()")
                snapshot_cutoff = _aware(cursor.fetchone()[0])
                cursor.execute("""select irrigation_event_id,event_at,event_type,zone_id,
                    planned_minutes,actual_minutes,details,source_id,actor,created_at
                    from public.irrigation_events
                    where (zone_id = any(%s) or event_type=%s)
                    """ + (" and event_at <= %s and created_at <= %s"
                        if evidence_cutoff is not None else "") +
                    " order by event_at,irrigation_event_id",
                    (list(ZONES), EPOCH_EVENT, evidence_cutoff, evidence_cutoff)
                    if evidence_cutoff is not None else (list(ZONES), EPOCH_EVENT))
                rows = cursor.fetchall()
                if _execution_rows is None:
                    cursor.execute("""select review_json->'rootline_execution'
                        from public.sam_live_stock_conversation_review_events
                        where event_source='rootline_irrigation_execution'
                          and review_json->'rootline_execution'->>'action'
                              = any(%s)
                          -- Exact literal predicate also qualifies generic prepared plans.
                          and review_json->'rootline_execution'->>'action'=any(ARRAY[
                            'record_eligibility','claim_before_on','mark_active','record_completed',
                            'record_job_resolution','contain_zone','record_ambiguous_shutdown',
                            'record_claim_recovery','record_execution_not_dispatched','record_on_outcome'
                          ]::text[])
                        """ + (" and created_at <= %s" if evidence_cutoff is not None else "") +
                        " order by created_at,review_event_id",
                        (list(PARENT_ACCOUNTING_ACTIONS), evidence_cutoff) if evidence_cutoff is not None
                        else (list(PARENT_ACCOUNTING_ACTIONS),))
                    execution_rows = [row[0] for row in cursor.fetchall()]
                else:
                    execution_rows = _execution_rows("parent", evidence_cutoff, cursor)
        result = project_canonical_irrigation_history(rows, snapshot_cutoff=min(now, snapshot_cutoff))
        _attach_parent_jobs(result, execution_rows, canonical_ordered=True)
        from modules.telemetry.rootline_water_credit import project_water_credits
        result["water_credits"] = project_water_credits(credit_rows)
        _attach_water_credits(result)
        return result
    except Exception as exc:
        return _unavailable(exc.__class__.__name__)


def project_canonical_irrigation_history(rows, *, snapshot_cutoff):
    cutoff = _aware(snapshot_cutoff)
    normalized = [_row(row) for row in rows]
    zones = {}
    for zone in sorted(ZONES):
        zone_rows = [row for row in normalized if row["zone_id"] == zone]
        epochs = [row for row in zone_rows if row["event_type"] == EPOCH_EVENT
                  and _trusted_typed_row(row)]
        epoch = max((_timestamp(row["details"].get("epoch_start")) for row in epochs), default=None)
        local_cutoff = cutoff.astimezone(SAST)
        week_start = (local_cutoff - timedelta(
            days=local_cutoff.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
        events, conflicts, seen = [], [], {}
        for row in zone_rows:
            details = row["details"]
            execution = str(details.get("execution_id") or "").strip()
            if not execution:
                events.append(_classified(row, _legacy_class(row), False))
                continue
            identity = f"{execution}|{row['event_type']}|{details.get('attempt', '')}"
            digest = _digest({key: row[key] for key in (
                "event_at", "event_type", "zone_id", "planned_minutes", "actual_minutes", "details")})
            if identity in seen:
                if seen[identity] != digest:
                    conflicts.append(identity)
                continue
            seen[identity] = digest
            qualifies, reason = _qualifies(row, cutoff)
            events.append(_classified(row, reason, qualifies))
        completed_days = sorted({event["event_at_sast"][:10] for event in events
                                 if event["qualifies_as_completed_watering"]})
        complete = epoch is not None and epoch.astimezone(SAST) <= week_start and not conflicts
        zones[zone] = {
            "planning_epoch_start": epoch.isoformat() if epoch else None,
            "complete_from": epoch.isoformat() if epoch else None,
            "complete_through": cutoff.isoformat() if complete else None,
            "epoch_complete_through": (cutoff.isoformat() if epoch is not None
                and epoch <= cutoff and not conflicts else None),
            "coverage_status": "complete" if complete else "Unavailable",
            "verified_completed_days": completed_days,
            "verified_completed_day_count": len(completed_days),
            "events": events,
            "conflicts": conflicts,
        }
    return {"status": "Available", "contract_version": CONTRACT,
            "snapshot_cutoff": cutoff.isoformat(), "zones": zones,
            "delivered_volume_inferred": False, "flow_inferred": False}


def _attach_water_credits(history):
    credits = (history.get("water_credits") or {}).get("by_execution") or {}
    for zone in (history.get("zones") or {}).values():
        for event in zone.get("events") or []:
            credit = credits.get(event.get("execution_id"))
            event["water_credit"] = ({"status": "Available", "credit_id": credit["credit_id"],
                "delivered_volume_litres": credit["delivered_volume_litres"],
                "credit_method": credit["credit_method"]} if credit else {
                "status": "Unknown", "delivered_volume_litres": "Unknown",
                "dependency": "measured_volume_or_supported_calibration_required"})


def _attach_parent_jobs(history, rows, *, canonical_ordered=False):
    """Project incomplete immutable jobs without treating a segment as a day close."""
    from modules.telemetry.rootline_irrigation_job_contract import (
        project_next_segment, validate_weather_stopped_execution,
    )
    from modules.telemetry.rootline_irrigation_execution_store import _verified_not_dispatched
    retired = {row.get("execution_id") for row in rows or ()
        if isinstance(row, dict) and _verified_not_dispatched(row, rows)}
    rows = [row for row in rows or () if not isinstance(row, dict)
        or row.get("execution_id") not in retired or row.get("action") == "record_eligibility"]
    _attach_latest_zone_executions(history, rows, canonical_ordered=canonical_ordered)
    completed_execution_ids = set()
    grouped = {}
    for raw in rows or ():
        row = raw if isinstance(raw, dict) else {}
        if (row.get("action") not in PARENT_ACCOUNTING_ACTIONS
                or row.get("action") == "record_on_outcome"):
            # ON outcome is needed above to prove a genuinely unsent claim.
            # Its copied `claimed` state is audit evidence, not another claim
            # after the real execution was contained and safely recovered.
            continue
        job_id = str(row.get("job_id") or "")
        if job_id:
            grouped.setdefault(job_id, []).append(row)
    by_zone = {}
    stale_by_zone = {zone: [] for zone in ZONES}
    contained_by_zone = {zone: [] for zone in ZONES}
    deferred_by_zone = {zone: [] for zone in ZONES}
    cutoff = _timestamp(history.get("snapshot_cutoff"))
    current_date = cutoff.astimezone(SAST).date().isoformat() if cutoff else None
    for events in grouped.values():
        authority = next((row for row in events
            if row.get("action") == "record_eligibility" and row.get("job_sha256")), None)
        if not authority:
            continue
        terminal_defer = next((row for row in events if _valid_terminal_defer(row)), None)
        job = {"contract_version": ("rootline_irrigation_job.v2" if authority.get("stop_mode") == "scheduled" else "rootline_irrigation_job.v1"),
            "job_id": authority.get("job_id"), "job_sha256": authority.get("job_sha256"),
            "zone_id": authority.get("zone_id"), "operating_date": authority.get("operating_date"),
            "requested_total_seconds": authority.get("requested_total_duration_seconds"),
            "requested_total_minutes": authority.get("requested_total_duration_minutes"),
            "governed_executable_seconds": authority.get("governed_executable_duration_seconds"),
            "maximum_segment_seconds": (authority.get("requested_total_duration_seconds") if authority.get("stop_mode") == "scheduled" else 3599),
            "expected_segment_count": authority.get("expected_segment_count"),
            "plan_identity": authority.get("plan_generation")}
        if terminal_defer is not None:
            if terminal_defer.get("reason") == "weather_stop_original_segments_exhausted":
                zone = str(job.get("zone_id") or "")
                candidate = {"job": job, "projection": {
                    "status": "job_deferred", "command_authority": False,
                    "current_segment": terminal_defer.get("current_segment"),
                    "cumulative_verified_runtime_seconds": terminal_defer.get("cumulative_verified_runtime_seconds"),
                    "remaining_seconds": terminal_defer.get("remaining_seconds")},
                    "remaining_seconds": terminal_defer.get("remaining_seconds"),
                    "resolution": terminal_defer, "next_action_owner": "ROOTLINE",
                    "next_trigger": "next_permitted_normal_irrigation_plan"}
                if zone in ZONES:
                    deferred_by_zone[zone].append(candidate)
                    # Today's consumed budget blocks a fresh same-day parent.
                    # Tomorrow it is evidence, not an unresolved-parent latch.
                    if job.get("operating_date") == current_date:
                        by_zone[zone] = candidate
            continue
        try:
            projection = project_next_segment(job, events, rearm_readback_off=True)
        except Exception:
            projection = {"status": "canonical_job_history_invalid", "command_authority": False}
        if projection.get("status") == "command_job_completed":
            continue
        if projection.get("status") == "job_deferred" and projection.get("command_duty_closed") is True:
            zone = str(job.get("zone_id") or "")
            candidate = {"job": job, "projection": projection, "remaining_seconds": projection["remaining_seconds"],
                "next_action_owner": "ROOTLINE", "next_trigger": "next_permitted_normal_irrigation_plan"}
            if zone in ZONES:
                deferred_by_zone[zone].append(candidate)
                if job.get("operating_date") == current_date:
                    by_zone[zone] = candidate
            continue
        if projection.get("status") == "job_completed":
            completed_execution_ids.update(str(row.get("execution_id") or "") for row in events
                if row.get("action") == "record_completed" and row.get("shutdown_verified") is True
                and row.get("segment_number") == job.get("expected_segment_count"))
            continue
        if projection.get("status") == "job_cancelled":
            cancelled = next(row for row in events
                if row.get("action") == "record_job_resolution" and row.get("resolution") == "Cancelled")
            zone = str(job.get("zone_id") or "")
            if zone in ZONES:
                deferred_by_zone[zone].append({"job": job, "projection": projection,
                    "remaining_seconds": cancelled.get("cancelled_unverified_remaining_seconds"),
                    "resolution": cancelled, "next_action_owner": "ROOTLINE",
                    "next_trigger": "next_permitted_normal_irrigation_plan",
                    "runtime_unverified": True})
            continue
        completed_segments = [row for row in events
            if row.get("action") == "record_completed"
            and row.get("state") == "Completed"
            and row.get("shutdown_verified") is True]
        stopped_segments = [row for row in events
            if row.get("action") == "record_completed" and row.get("state") == "Stopped"
            and validate_weather_stopped_execution(row)]
        terminal_ids = {row.get("execution_id") for row in stopped_segments}
        contained = [row for row in events if row.get("action") in {
            "contain_zone", "record_ambiguous_shutdown"}
            and row.get("execution_id") not in terminal_ids]
        if contained:
            zone = str(job.get("zone_id") or "")
            contained_ids = {str(row.get("execution_id") or "") for row in contained}
            prior_events = [row for row in events if not (
                str(row.get("execution_id") or "") in contained_ids
                and row.get("action") in {"claim_before_on", "mark_active",
                    "contain_zone", "record_ambiguous_shutdown"})]
            try:
                prior = project_next_segment(job, prior_events, rearm_readback_off=True)
            except Exception:
                prior = {"current_segment": None,
                    "cumulative_verified_runtime_seconds": None,
                    "remaining_seconds": None}
            if zone in ZONES:
                contained_by_zone[zone].append({"job": job,
                    "projection": {"status": "segment_contained",
                        "command_authority": False,
                        "current_segment": prior.get("current_segment"),
                        "cumulative_verified_runtime_seconds": prior.get(
                            "cumulative_verified_runtime_seconds")},
                    "completed_segment_count": len(completed_segments),
                    "remaining_seconds": prior.get("remaining_seconds"),
                    "resolution_reason": "segment_contained_without_verified_shutdown_or_runtime"})
            continue
        # Safe stopped slots consume authority without contributing full credit.
        # A never-started eligibility still cannot create a continuing parent.
        if not completed_segments and not stopped_segments:
            continue
        zone = str(job.get("zone_id") or "")
        candidate = {"job": job, "projection": projection,
            "completed_segment_count": len(completed_segments),
            "stopped_segment_count": len(stopped_segments),
            "consumed_segment_count": len(completed_segments) + len(stopped_segments),
            "remaining_seconds": projection.get("remaining_seconds")}
        if stopped_segments:
            candidate.update(stopped_executions=stopped_segments, next_action_owner="ROOTLINE",
                next_trigger="normal_automatic_reassessment")
        if zone in ZONES:
            continuation = _cross_midnight_continuation(
                job, completed_segments if not stopped_segments else [], cutoff, current_date)
            if current_date and job.get("operating_date") != current_date and not continuation:
                stale_by_zone[zone].append(candidate)
                continue
            if continuation:
                candidate["cross_operating_date_continuation"] = True
            if zone in by_zone:
                by_zone[zone] = {"job": {"job_id": "conflicting_incomplete_parent_jobs",
                    "zone_id": zone}, "projection": {
                        "status": "conflicting_incomplete_parent_jobs",
                        "command_authority": False}, "remaining_seconds": None}
            else:
                by_zone[zone] = candidate
    for zone, value in by_zone.items():
        history["zones"][zone]["incomplete_parent_job"] = value
    for zone, values in stale_by_zone.items():
        if values:
            history["zones"][zone]["stale_incomplete_parent_jobs"] = values
    for zone, values in contained_by_zone.items():
        if values:
            history["zones"][zone]["contained_parent_jobs"] = values
    for zone, values in deferred_by_zone.items():
        if values:
            history["zones"][zone]["deferred_parent_jobs"] = values
    _attribute_parent_operating_dates(history, rows, completed_execution_ids=completed_execution_ids)


def _cross_midnight_continuation(job, completed, cutoff, current_date):
    if not cutoff or not current_date or not completed or job.get("operating_date") == current_date:
        return False
    times = [_timestamp(row.get("completed_at")) for row in completed]
    latest = max((value for value in times if value is not None), default=None)
    # Preserve the same bounded handover either side of midnight.
    try:
        previous_date = (datetime.fromisoformat(current_date).date() - timedelta(days=1)).isoformat()
    except ValueError:
        return False
    return bool(latest and job.get("operating_date") == previous_date
        and latest.astimezone(SAST).date().isoformat() in {previous_date, current_date}
        and timedelta(0) <= cutoff-latest <= timedelta(minutes=PARENT_MIDNIGHT_CONTINUITY_MINUTES))


def _valid_terminal_defer(row):
    if not isinstance(row, dict) or row.get("resolution") != "Deferred" or row.get("terminal") is not True:
        return False
    keys = ("contract_version", "resolution", "terminal", "job_id", "job_sha256",
        "zone_id", "operating_date", "current_segment", "expected_segment_count",
        "cumulative_verified_runtime_seconds", "remaining_seconds", "reason")
    return row.get("resolution_sha256") == _digest({key: row.get(key) for key in keys})


def _attribute_parent_operating_dates(history, rows, *, completed_execution_ids=()):
    completions = {str(row.get("execution_id") or ""): row
        for row in rows or () if isinstance(row, dict) and row.get("action") == "record_completed"
        and str(row.get("operating_date") or "")}
    for zone in (history.get("zones") or {}).values():
        for event in zone.get("events") or ():
            completion = completions.get(str(event.get("execution_id") or "")) or {}
            operating_date = completion.get("operating_date")
            # Reconcile older typed history from its canonical execution without
            # rewriting it. A successful segment never closes a partial parent.
            if completion.get("job_id") and not event.get("command_job_completed") and str(completion.get("execution_id") or "") not in completed_execution_ids:
                event["qualifies_as_completed_watering"] = False
                event["classification"] = "verified_segment_parent_incomplete"
            if operating_date and (event.get("qualifies_as_completed_watering") is True or event.get("command_job_completed") is True):
                event["operating_date"] = operating_date
        zone["verified_completed_days"] = sorted({
            str(event.get("operating_date") or event.get("event_at_sast") or "")[:10]
            for event in zone.get("events") or ()
            if event.get("qualifies_as_completed_watering") is True})
        zone["verified_completed_day_count"] = len(zone["verified_completed_days"])


def _attach_latest_zone_executions(history, rows, *, canonical_ordered=False):
    """Expose current execution truth without creating a second state rail."""
    from modules.telemetry.rootline_irrigation_lifecycle import project_execution_shutdown_exceptions
    terminal_actions = {"record_completed", "contain_zone",
                        "record_ambiguous_shutdown", "record_claim_recovery"}
    grouped = {}
    for order, raw in enumerate(rows or ()):
        item = raw if isinstance(raw, dict) else {}
        execution_id = str(item.get("execution_id") or "").strip()
        zone_id = str(item.get("zone_id") or "").strip()
        if execution_id and zone_id in ZONES:
            grouped.setdefault((zone_id, execution_id), {"zone_id": zone_id, "events": []})[
                "events"].append((order, item))
    by_zone = {zone: [] for zone in ZONES}
    exceptions_by_zone = {zone: [] for zone in ZONES}
    for (_, execution_id), grouped_execution in grouped.items():
        events = grouped_execution["events"]
        exceptions_by_zone[grouped_execution["zone_id"]].extend(
            project_execution_shutdown_exceptions([item for _, item in events],
                evidence_cutoff=history.get("snapshot_cutoff"), canonical_ordered=canonical_ordered))
        terminal = next((entry for entry in reversed(events)
                         if str(entry[1].get("action") or "") in terminal_actions
                         and (entry[1].get("action") != "record_claim_recovery"
                              or entry[1].get("shutdown_verified") is True)), None)
        active = next((entry for entry in reversed(events)
                       if str(entry[1].get("action") or "") in {
                           "mark_active", "claim_before_on"}), None)
        selected = terminal or active
        if selected:
            by_zone[grouped_execution["zone_id"]].append({
                "execution_id": execution_id, "order": selected[0],
                "terminal": terminal is not None, "event": dict(selected[1])})
    for zone_id, candidates in by_zone.items():
        history["zones"][zone_id]["execution_exceptions"] = sorted(
            exceptions_by_zone[zone_id], key=lambda row: (row["execution_id"], row["kind"]))
        active = [candidate for candidate in candidates if not candidate["terminal"]]
        if len(active) > 1:
            history["zones"][zone_id]["latest_execution"] = {
                "state": "ambiguous", "reason": "conflicting_active_executions",
                "execution_count": len(active)}
            history["zones"][zone_id]["execution_projection_conflict"] = True
            continue
        selected = active[0] if active else (
            max(candidates, key=lambda item: item["order"]) if candidates else None)
        if selected:
            history["zones"][zone_id]["latest_execution"] = selected["event"]


def build_typed_history_event(*, event_id, event_at, event_type, zone_id, details,
                              planned_minutes=None, actual_minutes=None):
    if zone_id not in ZONES or not str(event_id or "").strip():
        raise ValueError("canonical_zone_and_event_identity_required")
    payload = dict(details or {})
    payload["contract_version"] = CONTRACT
    result = {"irrigation_event_id": event_id, "event_at": _aware(event_at).isoformat(),
            "event_type": event_type, "zone_id": zone_id,
            "planned_minutes": planned_minutes, "actual_minutes": actual_minutes,
            "details": payload, "source_id": "irrigation-controller-main",
            "actor": "ROOTLINE"}
    payload["event_sha256"] = _event_digest(result)
    return result


def _qualifies(row, cutoff):
    details = row["details"]
    if details.get("contract_version") != CONTRACT:
        return False, _legacy_class(row)
    if not _trusted_typed_row(row):
        return False, "typed_writer_or_digest_untrusted"
    from modules.telemetry.rootline_command_acceptance import duty_closed, job_completed, moment
    if details.get("acceptance_mode") == "command_accepted" and row["event_type"] in {"COMPLETED", "PARTIAL"}:
        execution = details.get("command_execution") or {}
        at = moment(details.get("evidence_cutoff"))
        closed = duty_closed(execution) and at is not None and at <= cutoff and row["event_at"] <= cutoff
        complete = closed and row["event_type"] == "COMPLETED" and job_completed(execution)
        return False, "accepted_command_programme_completed" if complete else "command_duty_closed" if closed else "command_completion_unproven"
    if row["event_type"] != "COMPLETED":
        return False, str(details.get("classification") or row["event_type"]).lower()
    if any(not str(details.get(field) or "").strip() for field in QUALIFYING_FIELDS):
        return False, "completion_evidence_incomplete"
    evidence_cutoff = _timestamp(details.get("evidence_cutoff"))
    if evidence_cutoff is None or evidence_cutoff > cutoff or row["event_at"] > cutoff:
        return False, "completion_cutoff_invalid"
    runtime = _number(details.get("verified_runtime_minutes"))
    maximum = _number(details.get("maximum_runtime_minutes"))
    if not (0 < (runtime or 0) <= (maximum or 0) <= (120 if details.get("stop_mode") == "scheduled" else 60)):
        return False, "runtime_or_fail_stop_invalid"
    if details.get("shutdown_verified") is not True:
        return False, "shutdown_unverified"
    if details.get("objective_satisfied") is not True:
        return False, "objective_not_satisfied"
    if details.get("job_id") and details.get("job_completed") is not True:
        return False, "verified_segment_parent_incomplete"
    return True, "verified_completed_watering"


def _trusted_typed_row(row):
    details = row["details"]
    supplied = details.get("event_sha256")
    return (row.get("source_id") == "irrigation-controller-main" and row.get("actor") == "ROOTLINE"
            and details.get("contract_version") == CONTRACT
            and supplied in {_event_digest(row), _pre_scale_event_digest(row)})


def _pre_scale_event_digest(row):
    """Verify rows signed before numeric(8,2) storage normalization.

    The precise runtime remains digest-bound in typed details, allowing the
    original writer payload to be reconstructed without trusting a rounded
    database column or weakening any identity/evidence field.
    """
    details = row.get("details") if isinstance(row.get("details"), dict) else {}
    precise_actual = details.get("verified_runtime_minutes")
    precise_planned = details.get("maximum_runtime_minutes")
    if (_stored_minutes(row.get("planned_minutes")) != _stored_minutes(precise_planned)
            or _stored_minutes(row.get("actual_minutes")) != _stored_minutes(precise_actual)):
        return None
    return _digest({"irrigation_event_id": row.get("irrigation_event_id"),
        "event_at": _digest_timestamp(row.get("event_at")),
        "event_type": row.get("event_type"), "zone_id": row.get("zone_id"),
        "planned_minutes": _number(precise_planned if precise_planned is not None
                                   else row.get("planned_minutes")),
        "actual_minutes": _number(precise_actual if precise_actual is not None
                                  else row.get("actual_minutes")),
        "details": {key:details.get(key) for key in sorted(details) if key!="event_sha256"}})


def _event_digest(row):
    details = row.get("details") if isinstance(row.get("details"), dict) else {}
    return _digest({"irrigation_event_id": row.get("irrigation_event_id"),
        # PostgreSQL normalizes timestamptz values to the connection timezone.
        # Bind the instant, not the caller/connection's equivalent offset string.
        "event_at": _digest_timestamp(row.get("event_at")),
        "event_type": row.get("event_type"), "zone_id": row.get("zone_id"),
        # These columns are numeric(8,2). Bind the value PostgreSQL persists,
        # otherwise sub-minute runtime precision makes a valid typed row fail
        # its read-time integrity check after database normalization.
        "planned_minutes": _stored_minutes(row.get("planned_minutes")),
        "actual_minutes": _stored_minutes(row.get("actual_minutes")),
        "details": {key:details.get(key) for key in sorted(details) if key!="event_sha256"}})


def _stored_minutes(value):
    if value is None:
        return None
    try:
        return float(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    except (InvalidOperation, TypeError, ValueError):
        return _number(value)


def _digest_timestamp(value):
    parsed = _timestamp(value)
    return parsed.astimezone(timezone.utc).isoformat() if parsed else None


def _legacy_class(row):
    if row["event_type"].upper() in {"ZONE_COMPLETED", "COMPLETED", "DONE"}:
        return "legacy_completion_unsupported"
    if "TEST" in row["event_type"].upper() or "COMMISSION" in row["event_type"].upper():
        return "commissioning_or_test"
    return "legacy_or_unsupported"


def _classified(row, classification, qualifies):
    return {"irrigation_event_id": row["irrigation_event_id"],
            "event_at_sast": row["event_at"].astimezone(SAST).isoformat(),
            "event_type": row["event_type"], "execution_id": row["details"].get("execution_id"),
            "classification": classification,
            "operating_date": row["details"].get("operating_date"),
            "command_job_completed": classification == "accepted_command_programme_completed",
            "commanded_runtime_seconds": row["details"].get("commanded_runtime_seconds"),
            "command_execution": row["details"].get("command_execution"),
            "qualifies_as_completed_watering": qualifies,
            "shutdown_verified": row["details"].get("shutdown_verified") is True,
            "objective_satisfied": row["details"].get("objective_satisfied") is True,
            "verified_runtime_minutes": row["details"].get("verified_runtime_minutes"),
            "maximum_runtime_minutes": row["details"].get("maximum_runtime_minutes"),
            "start_evidence_id": row["details"].get("start_evidence_id"),
            "shutdown_evidence_id": row["details"].get("shutdown_evidence_id"),
            "evidence_cutoff": row["details"].get("evidence_cutoff"),
            "provenance": row["details"].get("provenance"),
            "delivered_volume": "Unavailable", "flow": "Unavailable"}


def _row(row):
    if isinstance(row, dict):
        value = dict(row)
    else:
        keys = ("irrigation_event_id","event_at","event_type","zone_id","planned_minutes",
                "actual_minutes","details","source_id","actor","created_at")
        value = dict(zip(keys, row))
    value["event_at"] = _aware(value["event_at"])
    value["details"] = value.get("details") if isinstance(value.get("details"), dict) else {}
    return value


def _timestamp(value):
    try:
        return _aware(datetime.fromisoformat(str(value).replace("Z", "+00:00")))
    except (TypeError, ValueError):
        return None


def _aware(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def _number(value):
    try: return float(value)
    except (TypeError, ValueError): return None


def _digest(value):
    return sha256(json.dumps(value, sort_keys=True, default=str,
                             separators=(",", ":")).encode()).hexdigest()


def _unavailable(reason):
    return {"status": "Unavailable", "reason": reason, "contract_version": CONTRACT,
            "zones": {zone: {"coverage_status": "Unavailable", "complete_through": None,
                              "verified_completed_days": [], "events": []}
                      for zone in sorted(ZONES)}}
