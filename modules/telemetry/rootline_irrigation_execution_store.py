"""Durable ROOTLINE coordinator state on the existing append-only audit rail."""
from __future__ import annotations

import hashlib
import json
import os
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import socket
import time
import threading

EVENT_SOURCE = "rootline_irrigation_execution"

# Keep the exact production predicate visible to generic prepared plans. The
# parameter still binds source identity, and the fallback below preserves custom
# event sources. Full payloads and chronological history remain unchanged.
_ESKOM_HISTORY_SQL = """select review_json->'rootline_execution'
    from public.sam_live_stock_conversation_review_events
    where event_source=%s and event_source='rootline_irrigation_execution'
      and review_json->'rootline_execution'->>'device_key'=%s
      and review_json->'rootline_execution'->>'action' in
          ('claim_eskom_before_command','claim_eskom_dispatch','record_eskom_command_outcome','record_eskom_completed')
    order by created_at,review_event_id"""
_ESKOM_LOCKED_HISTORY_SQL = """select review_json->'rootline_execution'
    from public.sam_live_stock_conversation_review_events
    where event_source=%s and event_source='rootline_irrigation_execution'
      and review_json->'rootline_execution'->>'device_key'=%s
    order by created_at,review_event_id"""

# Fixed reviewed camp predicate also matches the partial index under generic plans.
# Keep every malformed envelope and historical proof; reducers remain unchanged.
_CAMP_INVENTORY_ACTIONS = frozenset(['claim_before_on', 'contain_zone', 'mark_active', 'mark_stopping', 'record_ambiguous_shutdown', 'record_auxiliary_on_outcome', 'record_claim_recovery', 'record_completed', 'record_execution_not_dispatched', 'record_on_outcome'])
_CAMP_INVENTORY_SQL = "select review_json->'rootline_execution' from public.sam_live_stock_conversation_review_events where event_source='rootline_irrigation_execution' and (jsonb_typeof(review_json->'rootline_execution') is distinct from 'object' or jsonb_typeof(review_json->'rootline_execution'->'action') is distinct from 'string' or review_json->'rootline_execution'->>'action'=any(ARRAY['claim_before_on','contain_zone','mark_active','mark_stopping','record_ambiguous_shutdown','record_auxiliary_on_outcome','record_claim_recovery','record_completed','record_execution_not_dispatched','record_on_outcome']::text[])) order by created_at desc,review_event_id desc"

# Full auxiliary history remains intact; fixed predicate permits its exact partial index.
_AUXILIARY_INVENTORY_ACTIONS = frozenset(['claim_auxiliary_before_on', 'claim_auxiliary_dispatch', 'claim_auxiliary_off_attempt', 'contain_auxiliary_device', 'mark_auxiliary_active', 'record_auxiliary_completed', 'record_auxiliary_control_pulse_stopped', 'record_auxiliary_off_outcome', 'record_auxiliary_on_outcome', 'record_auxiliary_startup_aborted', 'record_execution_not_dispatched', 'record_on_outcome'])
_AUXILIARY_INVENTORY_SQL = "select review_json->'rootline_execution' from public.sam_live_stock_conversation_review_events where event_source='rootline_irrigation_execution' and (jsonb_typeof(review_json->'rootline_execution') is distinct from 'object' or jsonb_typeof(review_json->'rootline_execution'->'action') is distinct from 'string' or review_json->'rootline_execution'->>'action'=any(ARRAY['claim_auxiliary_before_on','claim_auxiliary_dispatch','claim_auxiliary_off_attempt','contain_auxiliary_device','mark_auxiliary_active','record_auxiliary_completed','record_auxiliary_control_pulse_stopped','record_auxiliary_off_outcome','record_auxiliary_on_outcome','record_auxiliary_startup_aborted','record_execution_not_dispatched','record_on_outcome']::text[])) order by created_at desc,review_event_id desc"



class RootlineExecutionStoreUnavailable(RuntimeError):
    """Durable execution truth could not be loaded within its read deadline."""

    def __init__(self, action):
        super().__init__("rootline_execution_store_unavailable:" + str(action))
        self.action = str(action)


def rootline_irrigation_execution_store(action, payload):
    if action == "dispatch_controller_off":
        from modules.telemetry.rootline_controller_shutdown import dispatch_owned_off
        return dispatch_owned_off(dict(payload or {}))
    if action == "retire_controller_not_sent":
        return _retire_controller_not_sent(dict(payload or {}))
    if action == "satisfy_owner_eskom_request":
        from modules.telemetry.rootline_owner_controls import satisfy_owner_eskom_request
        return satisfy_owner_eskom_request(dict(payload or {}))
    if action == "load_owner_control_stop":
        from modules.telemetry.rootline_owner_controls import owner_stop_for_execution
        return owner_stop_for_execution(dict(payload or {}))
    if action in _A_COMMISSIONING_ACTIONS:
        return _a_commissioning_store(action, payload)
    if action == "record_auxiliary_startup_aborted":
        return {"success": False, "created": False, "status": "use_locked_auxiliary_startup_recovery"}
    if action == "recover_auxiliary_startup_containment":
        return _recover_auxiliary_startup_containment(dict(payload or {}))
    if action == "dispatch_auxiliary_off_edge":
        return _dispatch_auxiliary_off_edge(dict(payload or {}))
    if action == "record_execution_not_dispatched":
        return {"success": False, "created": False, "status": "use_locked_no_send_retirement"}
    if action in {"load_active", "load_off_attempts", "load_zone_containment",
                  "load_active_auxiliary", "load_active_auxiliaries", "load_auxiliary_off_attempts",
                  "load_auxiliary_containment", "load_auxiliary_history",
                  "load_auxiliary_physical_outcome", "load_job_events",
                  "load_active_borehole", "load_borehole_off_attempts", "load_borehole_shutdown_history", "load_eskom_events",
                  "load_notification_transitions", "load_notification_disposition"}:
        return _load(action, payload)
    body = dict(payload or {})
    if action == "claim_notification_recovery_epoch":
        return _claim_notification_recovery_epoch()
    if action == "assess_borehole_conditions":
        return _assess_borehole_conditions(body)
    if action == "dispatch_borehole_off_edge":
        return _dispatch_borehole_off_edge(body)
    if action == "record_borehole_aborted":
        return _record_borehole_aborted(body)
    if action == "retire_not_dispatched_execution":
        return _retire_not_dispatched_execution(body)
    if action in {"dispatch_auxiliary_on_edge", "dispatch_borehole_on_edge", "dispatch_irrigation_on_edge"}:
        return _dispatch_managed_on_edge(body, borehole=action == "dispatch_borehole_on_edge", irrigation=action == "dispatch_irrigation_on_edge")
    # Historical outcomes must remain appendable while command locks are held.
    # Fresh retirement proofs re-read them; they do not authorize a new command.
    if action in {"claim_auxiliary_off_attempt", "claim_borehole_off_attempt",
                  "mark_auxiliary_active", "mark_borehole_active",
                  "contain_auxiliary_device", "contain_borehole",
                  "record_auxiliary_completed", "record_auxiliary_control_pulse_stopped",
                  "record_borehole_completed"}:
        return _guarded_managed_transition(action, body)
    if action == "reconcile_unstarted_auxiliary":
        return _reconcile_unstarted_auxiliary(body)
    if action == "dispatch_eskom_command_edge":
        return _dispatch_eskom_command_edge(body)
    execution_id = str(body.get("execution_id") or "").strip()
    if not execution_id:
        return {"success": False, "created": False}
    if action == "claim_before_on":
        return _bounded_claim(action, _claim_irrigation_output, body)
    if action == "claim_auxiliary_before_on":
        return _bounded_claim(action, _claim_single_auxiliary, body)
    if action == "claim_borehole_before_on":
        return _bounded_claim(action, _claim_borehole_material_load, body)
    if action == "adopt_borehole_observed_on":
        return _bounded_claim(action,
            lambda value: _claim_borehole_material_load(value, adopt=True), body)
    if action == "claim_eskom_before_command":
        return _bounded_claim(action, _claim_eskom_command, body)
    if action == "record_eskom_completed":
        return _complete_eskom_command(body)
    if action == "mark_stopping":
        return _mark_parent_stopping(body)
    if action == "confirm_irrigation_controller":
        return _confirm_irrigation_controller(body)
    if action == "dispatch_irrigation_off_edge":
        return _dispatch_irrigation_off_edge(body)
    if action == "record_completed":
        return _record_parent_terminal_atomic(action, body)
    if action == "record_job_resolution" and body.get("resolution") == "Cancelled":
        return _record_parent_terminal_atomic(action, body)
    history_created = None
    event_id = _event_id(action, body)
    from modules.sales.sam_live_stock_launch_control import (
        build_sam_live_stock_review_event, record_sam_live_stock_review_event,
    )
    from modules.oom_sakkie.bounded_postgres_read import connect_bounded_rootline_postgres
    event = build_sam_live_stock_review_event(
        {"conversation_id": execution_id}, {}, {},
        {"score": 0, "safe_to_send": False, "recommended_action": action},
        event_source=EVENT_SOURCE)
    event.update({"review_event_id": event_id,
        "chatwoot_conversation_id": execution_id,
        "review_json": {"rootline_execution": _stored_event_body(action, body, event_id)},
        "decision_json": {}, "facts_json": {},
        "customer_message_excerpt": "", "sam_reply_excerpt": ""})
    def connect_for_event():
        connection=connect_bounded_rootline_postgres(
            database_url=os.environ.get("DATABASE_URL"),read_only=False)
        try:
            if action in {"mark_active","mark_stopping","record_completed","contain_zone",
                    "record_ambiguous_shutdown","record_claim_recovery"}:
                # Serialize parent state transitions with an injection claim's final
                # active-parent check. Lock order is identical everywhere.
                connection.execute("select pg_advisory_xact_lock(%s)",(1874320911,))
                connection.execute("select pg_advisory_xact_lock(%s)",(1874320912,))
            if action in {"record_eskom_completed", "record_eskom_command_outcome"}:
                connection.execute("select pg_advisory_xact_lock(%s)",(1874320914,))
        except BaseException:
            connection.close()
            raise
        return connection
    result, status = record_sam_live_stock_review_event(event,
        connect_factory=connect_for_event,
        **({"durable_receipt": True} if action == "record_fertilizer_sequence_completed"
            and body.get("completion_contract") == "rootline_closed_fertilizer_sequence.v1" else {}))
    if status >= 500 and str(result.get("error_type") or "") in {
            "OperationalError", "ConnectionTimeout", "PoolTimeout",
            "QueryCanceled", "QueryCanceledError", "LockNotAvailable"}:
        raise RootlineExecutionStoreUnavailable(action)
    success = status < 400 and result.get("success") is True
    if history_created is None:
        history_created = _append_history(action, body) if success else False
    return {**result, "success": success,
            "created": result.get("created", status < 300),
            "history_event_created": history_created}


class _AtomicTerminalWriteFailed(RuntimeError):
    pass


_PARENT_IMMUTABLE = ("execution_id", "zone_id", "device_id", "channel", "job_id",
    "job_sha256", "segment_number", "segment_identity", "claimed_at",
    "primary_stop_deadline", "native_fail_stop_deadline", "planned_runtime_seconds",
    "on_attempts", "start_evidence", "cumulative_verified_runtime_seconds",
    "eligibility_id", "eligibility_sha256", "consumption_key", "operating_date",
    "expected_segment_count", "requested_total_duration_seconds", "requested_total_duration_minutes",
    "governed_executable_duration_seconds", "segment_requested_seconds", "commissioning_id",
    "controller_safety_generation", "stop_mode")


def _same_parent(left, right):
    return all(left.get(key) == right.get(key) for key in _PARENT_IMMUTABLE)


def _dispatch_irrigation_off_edge(body):
    """Reuse the bounded OFF slots and sender locks; a receipt fences later senders."""
    from modules.oom_sakkie.bounded_postgres_read import connect_bounded_rootline_postgres
    from modules.telemetry.rootline_command_acceptance import accepted
    dispatch = body.get("dispatch")
    if not callable(dispatch):
        return {"provider_command_attempted": False, "outcome": None}
    slot = {"execution_id": body.get("execution_id"), "attempt": body.get("attempt"),
        "idempotency_key": f"{body.get('execution_id')}:OFF:{body.get('attempt')}"}
    if type(slot["attempt"]) is not int or not 1 <= slot["attempt"] <= 3:
        return {"provider_command_attempted": False, "outcome": None}
    claimed = rootline_irrigation_execution_store("claim_off_attempt", slot)
    if claimed.get("created") is not True:
        return {"provider_command_attempted": False, "outcome": None}
    with connect_bounded_rootline_postgres(database_url=os.environ.get("DATABASE_URL"),
            read_only=False, read_committed=True) as connection:
        with connection.cursor() as cursor:
            cursor.execute("select pg_advisory_xact_lock(%s)", (1874320911,))
            cursor.execute("select pg_advisory_xact_lock(%s)", (1874320912,))
            rows = _managed_edge_rows(cursor, body["execution_id"])
            claim = next((row for row in rows if row.get("action") == "claim_before_on"), None)
            if claim is None or any(claim.get(key) != body.get(key) for key in _PARENT_IMMUTABLE if key != "on_attempts"):
                return {"provider_command_attempted": False, "outcome": None}
            prior = next((row.get("outcome") for row in rows if row.get("action") == "record_off_outcome"
                and accepted(row.get("outcome"), body, "OFF")), None)
            if prior is not None:
                return {"provider_command_attempted": False, "outcome": prior}
            if any(_terminal_closes_active(row) for row in rows):
                return {"provider_command_attempted": False, "outcome": None}
            try:
                outcome = dispatch()
            except Exception:
                outcome = {"accepted_unambiguous": False, "status": "irrigation_off_outcome_unknown"}
            if not isinstance(outcome, dict):
                outcome = {"accepted_unambiguous": False, "status": "irrigation_off_outcome_unknown"}
            _insert_managed_event(cursor, "record_off_outcome", {**slot, "outcome": outcome})
            return {"provider_command_attempted": True, "outcome": outcome}


def _confirm_irrigation_controller(body):
    """Append confirmation to the same Active rail, serialized with parent OFF."""
    from modules.oom_sakkie.bounded_postgres_read import connect_bounded_rootline_postgres
    from modules.telemetry.rootline_camp_confirmation import confirmed
    with connect_bounded_rootline_postgres(database_url=os.environ.get("DATABASE_URL"),
            read_only=False, read_committed=True) as connection:
        connection.execute("select pg_advisory_xact_lock(%s)", (1874320911,))
        connection.execute("select pg_advisory_xact_lock(%s)", (1874320912,))
        rows = [row[0] for row in connection.execute("""select review_json->'rootline_execution'
            from public.sam_live_stock_conversation_review_events
            where event_source=%s and review_json->'rootline_execution'->>'execution_id'=%s
            order by created_at,review_event_id""", (EVENT_SOURCE, body.get("execution_id"))).fetchall()]
        if any(row.get("action") in {"mark_stopping", "contain_zone", "record_completed",
                "record_claim_recovery", "record_ambiguous_shutdown", "claim_off_attempt", "record_off_outcome"}
                for row in rows):
            return {"success": False, "created": False, "status": "parent_confirmation_retired"}
        active = next((row for row in reversed(rows) if row.get("action") == "mark_active"), None)
        if active is None or not _same_parent(active, body) or active.get("command_on_receipt") != body.get("command_on_receipt"):
            return {"success": False, "created": False, "status": "parent_confirmation_preimage_changed"}
        if confirmed(active):
            return {"success": True, "created": False, "execution": active}
        now = connection.execute("select clock_timestamp()").fetchone()[0]
        deadline = _time(active.get("primary_stop_deadline"))
        if deadline is None or now >= deadline:
            return {"success": False, "created": False, "status": "parent_confirmation_deadline_reached"}
        candidate = {**active, "controller_confirmation": body.get("controller_confirmation")}
        if not confirmed(candidate) or _time(candidate["controller_confirmation"]["confirmed_at"]) > now:
            return {"success": False, "created": False, "status": "parent_controller_report_invalid"}
        candidate.pop("event_id", None)
        result = _write_terminal_review(connection, "mark_active", candidate)
        return {**result, "execution": result["resolution"]}


def _mark_parent_stopping(body):
    """First locked stop wins; stale ticks cannot change its reason or deadlines."""
    from modules.oom_sakkie.bounded_postgres_read import (
        connect_bounded_rootline_postgres, is_database_unavailable,
    )
    try:
        with connect_bounded_rootline_postgres(
                database_url=os.environ.get("DATABASE_URL"), read_only=False) as connection:
            connection.execute("select pg_advisory_xact_lock(%s)", (1874320911,))
            connection.execute("select pg_advisory_xact_lock(%s)", (1874320912,))
            rows = [row[0] for row in connection.execute("""select review_json->'rootline_execution'
                from public.sam_live_stock_conversation_review_events
                where event_source=%s and review_json->'rootline_execution'->>'execution_id'=%s
                order by created_at,review_event_id""", (EVENT_SOURCE, body.get("execution_id"))).fetchall()]
            if any(_terminal_closes_active(row) for row in rows):
                return {"success": True, "created": False, "status": "parent_already_terminal"}
            active = next((row for row in reversed(rows) if row.get("action") == "mark_active"), None)
            from modules.telemetry.rootline_command_acceptance import command_execution
            if (active is None and (body.get("reason") == "restart_after_pre_on_claim" or command_execution(body))
                    and body.get("weather_stop_evidence") is None):
                active = next((row for row in reversed(rows) if row.get("action") == "claim_before_on"), None)
            if active is None or not _same_parent(active, body):
                return {"success": False, "created": False, "status": "canonical_active_parent_changed"}
            prior = next((row for row in rows if row.get("action") == "mark_stopping"), None)
            if prior is not None:
                if not _same_parent(active, prior):
                    return {"success": False, "created": False, "status": "canonical_stopping_parent_changed"}
                return {"success": True, "created": False, "execution": prior, "active_execution": active}
            result = _write_terminal_review(connection, "mark_stopping", body)
            return {**result, "execution": result["resolution"], "active_execution": active}
    except _AtomicTerminalWriteFailed as exc:
        return {"success": False, "created": False, "status": str(exc)}
    except Exception as exc:
        if is_database_unavailable(exc):
            raise RootlineExecutionStoreUnavailable("mark_stopping") from exc
        raise


def _weather_terminal_resolution(body, events):
    """Close only the original exhausted segment budget, preserving unmet need."""
    from modules.telemetry.rootline_irrigation_job_contract import project_next_segment
    if not body.get("job_id") or not any(row.get("state") == "Stopped" for row in events):
        return None
    from modules.telemetry.rootline_irrigation_history import PARENT_ACCOUNTING_ACTIONS
    events = [row for row in events if row.get("action") in PARENT_ACCOUNTING_ACTIONS]
    authority = next((row for row in events if row.get("action") == "record_eligibility"
        and row.get("job_sha256") == body.get("job_sha256")), {})
    job = {"contract_version": ("rootline_irrigation_job.v2" if body.get("stop_mode") == "scheduled" else "rootline_irrigation_job.v1"), "job_id": body.get("job_id"),
        "job_sha256": body.get("job_sha256"), "zone_id": body.get("zone_id"),
        "operating_date": body.get("operating_date"),
        "requested_total_seconds": body.get("requested_total_duration_seconds"),
        "requested_total_minutes": body.get("requested_total_duration_minutes"),
        "governed_executable_seconds": body.get("governed_executable_duration_seconds"),
        "maximum_segment_seconds": (body.get("requested_total_duration_seconds") if body.get("stop_mode") == "scheduled" else 3599), "expected_segment_count": body.get("expected_segment_count"),
        "plan_identity": authority.get("plan_generation")}
    projection = project_next_segment(job, events, rearm_readback_off=True)
    if projection.get("status") != "job_deferred":
        return None
    material = {"contract_version": "rootline_irrigation_job_resolution.v1",
        "resolution": "Deferred", "terminal": True, "job_id": job["job_id"],
        "job_sha256": job["job_sha256"], "zone_id": job["zone_id"],
        "operating_date": job["operating_date"],
        "current_segment": projection["current_segment"],
        "expected_segment_count": job["expected_segment_count"],
        "cumulative_verified_runtime_seconds": projection["cumulative_verified_runtime_seconds"],
        "remaining_seconds": projection["remaining_seconds"], "reason": projection["reason"]}
    digest = _event_digest(material)
    return {**material, "resolution_sha256": digest,
        "execution_id": "ROOTLINE-JOB-RESOLUTION-" + digest[:24].upper(),
        "next_action_owner": "ROOTLINE", "next_trigger": "next_permitted_normal_irrigation_plan"}


def _record_parent_terminal_atomic(action, body):
    """Serialize cancellation with BOTH completion rails, not just its audit row."""
    from modules.oom_sakkie.bounded_postgres_read import (
        connect_bounded_rootline_postgres, is_database_unavailable,
    )
    body = dict(body)
    controller = body.pop("_current_controller", None)
    try:
        with connect_bounded_rootline_postgres(
                database_url=os.environ.get("DATABASE_URL"), read_only=False) as connection:
            # Same order as parent transitions and auxiliary final-edge checks.
            connection.execute("select pg_advisory_xact_lock(%s)", (1874320911,))
            connection.execute("select pg_advisory_xact_lock(%s)", (1874320912,))
            now = connection.execute("select clock_timestamp()").fetchone()[0]
            with connection.cursor() as cursor:
                cursor.execute("""select review_json->'rootline_execution',created_at
                    from public.sam_live_stock_conversation_review_events
                    where event_source=%s
                      and (review_json->'rootline_execution'->>'job_id'=%s
                           or review_json->'rootline_execution'->>'execution_id'=%s)
                    order by created_at,review_event_id""",
                    (EVENT_SOURCE, body.get("job_id"), body.get("execution_id")))
                rows = cursor.fetchall()
            events = [row[0] for row in rows]
            if action == "record_job_resolution":
                from modules.telemetry.rootline_parent_job_resolution import (
                    _recorded_cancellation, build_contained_parent_cancellation,
                )
                prior = _recorded_cancellation(events, body, expected=body)
                if prior is not None:
                    return {"success": True, "created": False, "resolution": prior,
                            "history_event_created": False}
                parent = _locked_contained_parent(connection, body, rows, now)
                rebuilt = build_contained_parent_cancellation(parent=parent,
                    controller=controller, authorization={
                        "mission_id": body.get("mission_id"),
                        "decision": "cancel_unverified_remainder",
                        "owner_principal": body.get("owner_principal"),
                        "job_id": body.get("job_id"), "job_sha256": body.get("job_sha256")},
                    now=now)
                if body != rebuilt:
                    raise ValueError("contained_parent_cancellation_preimage_changed")
                result = _write_terminal_review(connection, action, rebuilt)
                _recover_cancelled_parent_outputs(connection, events, controller, rebuilt)
                return {**result, "history_event_created": False}

            # A duplicate callback may still be acknowledged after the remainder
            # was cancelled, but must not repair/create any missing history then.
            existing = _read_terminal_review(connection, action, body)
            if existing is not None:
                exact = (existing == _stored_event_body(action, body, _event_id(action, body))
                    and _append_history(action, body, connection=connection, append=False))
                if exact:
                    return {"success": True, "created": False, "history_event_created": False}
                from modules.telemetry.rootline_irrigation_job_contract import validate_weather_stopped_execution
                barrier = next((row for row in events if row.get("action") == "mark_stopping"
                    and row.get("execution_id") == body.get("execution_id")), None)
                if (validate_weather_stopped_execution(body) and validate_weather_stopped_execution(existing)
                        and barrier is not None and _same_parent(body, existing)
                        and _same_parent(barrier, existing)
                        and all(body.get(key) == existing.get(key) == barrier.get(key)
                            for key in ("weather_stop_evidence", "stop_requested_at", "reason"))
                        and _append_history(action, existing, connection=connection, append=False)):
                    # The competing payload is refused. Return the immutable first
                    # proof, read under both locks, for truthful coordinator recovery.
                    return {"success": False, "created": False, "history_event_created": False,
                        "status": "canonical_weather_stop_already_committed", "canonical_execution": existing}
                raise _AtomicTerminalWriteFailed("canonical_history_completion_unproven")
            from modules.telemetry.rootline_command_acceptance import command_execution, terminal_matches_rows
            prior_command = next((row for row in events if row.get("action") == "record_completed"
                and row.get("execution_id") == body.get("execution_id")), None)
            if (command_execution(body) and prior_command is not None
                    and terminal_matches_rows(body, events) and terminal_matches_rows(prior_command, events)
                    and _same_parent(body, prior_command)
                    and all(body.get(key) == prior_command.get(key) for key in (
                        "command_on_receipt", "command_off_receipt", "reason", "controller_confirmation",
                        "controller_contradiction", "command_program_completed", "command_job_completed"))
                    and _append_history(action, prior_command, connection=connection, append=False)):
                return {"success": True, "created": False, "history_event_created": False,
                    "canonical_execution": prior_command}
            if any(row.get("action") == "record_completed"
                   and row.get("execution_id") == body.get("execution_id") for row in events):
                raise ValueError("canonical_completion_history_conflict")
            if any(row.get("action") == "record_job_resolution"
                   and row.get("resolution") == "Cancelled" for row in events):
                raise ValueError("cancelled_parent_completion_refused")
            barrier = next((row for row in events if row.get("action") == "mark_stopping"
                and row.get("execution_id") == body.get("execution_id")), None)
            from modules.telemetry.rootline_command_acceptance import command_execution, terminal_matches_rows
            if command_execution(body):
                if not terminal_matches_rows(body, events):
                    raise ValueError("command_terminal_receipt_unproven")
                if not _append_history(action, body, connection=connection):
                    raise _AtomicTerminalWriteFailed("canonical_history_completion_unproven")
                result = _write_terminal_review(connection, action, body)
                return {**result, "history_event_created": True, "physical_state": "Unverified"}
            weather_stop = body.get("state") == "Stopped" or body.get("weather_stop_evidence") is not None
            if weather_stop:
                from modules.telemetry.rootline_irrigation_job_contract import validate_weather_stopped_execution
                if (not validate_weather_stopped_execution(body) or barrier is None
                        or not _same_parent(barrier, body)
                        or barrier.get("weather_stop_evidence") != body.get("weather_stop_evidence")
                        or barrier.get("stop_requested_at") != body.get("stop_requested_at")
                        or barrier.get("reason") != body.get("reason")):
                    raise ValueError("canonical_weather_stop_preimage_changed")
            elif barrier is not None and barrier.get("weather_stop_evidence") is not None:
                raise ValueError("canonical_weather_stop_cannot_complete")
            terminal_body = _stored_event_body(action, body, _event_id(action, body))
            resolution = _weather_terminal_resolution(terminal_body, [*events, terminal_body])
            if not _append_history(action, body, connection=connection):
                raise _AtomicTerminalWriteFailed("canonical_history_completion_unproven")
            result = _write_terminal_review(connection, action, body)
            if resolution is not None:
                _write_terminal_review(connection, "record_job_resolution", resolution)
            return {**result, "history_event_created": True, "parent_resolution": resolution}
    except _AtomicTerminalWriteFailed as exc:
        # This is outside the connection context: both rails have rolled back.
        return {"success": False, "created": False, "status": str(exc),
                "history_event_created": False}
    except Exception as exc:
        if is_database_unavailable(exc):
            raise RootlineExecutionStoreUnavailable(action) from exc
        raise


def _locked_contained_parent(connection, body, rows, now):
    from modules.telemetry.rootline_irrigation_history import (
        _attach_parent_jobs, project_canonical_irrigation_history,
    )
    events = [row[0] for row in rows]
    # A new active/stopping transition after containment cannot be erased by
    # the contained-parent projector's deliberate exclusion of old claims.
    latest = {}
    transitions = {"claim_before_on", "mark_active", "mark_stopping", "record_completed",
                   "contain_zone", "record_ambiguous_shutdown", "record_claim_recovery"}
    for row in events:
        if row.get("action") in transitions:
            latest[row.get("execution_id")] = row
    if any(row.get("action") in {"claim_before_on", "mark_active", "mark_stopping"}
           for row in latest.values()):
        raise ValueError("contained_parent_execution_changed")
    executions = sorted({str(row.get("execution_id")) for row in events if row.get("execution_id")})
    with connection.cursor() as cursor:
        cursor.execute("""select irrigation_event_id,event_at,event_type,zone_id,
            planned_minutes,actual_minutes,details,source_id,actor,created_at
            from public.irrigation_events
            where details->>'execution_id'=any(%s)
            order by event_at,irrigation_event_id""", (executions,))
        history_rows = cursor.fetchall()
    completed = {row.get("execution_id") for row in events if row.get("action") == "record_completed"}
    if any(row[2] in {"PARTIAL", "COMPLETED"}
           and row[6].get("execution_id") not in completed for row in history_rows):
        # Legacy history-first completion failures remain evidence, not permission
        # to cancel their possibly credited runtime as unverified remainder.
        raise ValueError("contained_parent_completion_history_unreconciled")
    history = project_canonical_irrigation_history(history_rows, snapshot_cutoff=now)
    _attach_parent_jobs(history, events, canonical_ordered=True)
    parents = ((history.get("zones") or {}).get(body.get("zone_id")) or {}).get(
        "contained_parent_jobs") or []
    matches = [parent for parent in parents if
        (parent.get("job") or {}).get("job_id") == body.get("job_id")
        and (parent.get("job") or {}).get("job_sha256") == body.get("job_sha256")]
    if len(matches) != 1:
        raise ValueError("exact_contained_parent_not_current")
    return matches[0]


def _recover_cancelled_parent_outputs(connection, events, controller, resolution):
    """Release only the exact contained output using the cancellation's OFF proof.

    The original claim, consumption key and unknown runtime remain unchanged.
    This append and cancellation commit together under both existing locks.
    """
    from modules.telemetry.rootline_ifttt_transport import output_evidence_from_snapshot
    from modules.telemetry.rootline_device_registry import commissioned_irrigation_contract
    contained = {row.get("execution_id"): (index, row)
        for index, row in enumerate(events)
        if row.get("action") in {"contain_zone", "record_ambiguous_shutdown"}
        and all(row.get(key) == resolution.get(key) for key in ("job_id", "job_sha256", "zone_id"))}
    for index, previous in contained.values():
        if any(_verified_terminal_containment_resolution(previous, row) for row in events[index+1:]):
            continue
        binding = commissioned_irrigation_contract(previous["zone_id"])
        output = output_evidence_from_snapshot(controller,
            device_id=binding["device_id"], channel=binding["channel"])
        recovered = {key: value for key, value in previous.items() if key not in {"action", "event_id"}}
        recovered.update(state="contained_off_reconciled", shutdown_verified=True,
            shutdown_evidence=output, original_runtime_unverified=True,
            parent_resolution_id=resolution["execution_id"],
            reason="interrupted_parent_reconciled_from_current_off")
        _write_terminal_review(connection, "record_claim_recovery", recovered)


def _read_terminal_review(connection, action, body):
    with connection.cursor() as cursor:
        cursor.execute("""select review_json->'rootline_execution'
            from public.sam_live_stock_conversation_review_events
            where review_event_id=%s and event_source=%s""", (_event_id(action, body), EVENT_SOURCE))
        row = cursor.fetchone()
    return row[0] if row else None


def _write_terminal_review(connection, action, body):
    from modules.sales.sam_live_stock_launch_control import (
        build_sam_live_stock_review_event, record_sam_live_stock_review_event,
    )
    execution_id = str(body.get("execution_id") or "")
    event_id = _event_id(action, body)
    event = build_sam_live_stock_review_event(
        {"conversation_id": execution_id}, {}, {},
        {"score": 0, "safe_to_send": False, "recommended_action": action},
        event_source=EVENT_SOURCE)
    event.update({"review_event_id": event_id, "chatwoot_conversation_id": execution_id,
        "review_json": {"rootline_execution": _stored_event_body(action, body, event_id)},
        "decision_json": {}, "facts_json": {},
        "customer_message_excerpt": "", "sam_reply_excerpt": ""})
    # The canonical writer borrows this connection; only the outer context may
    # commit/rollback. Its caught failures must become an outer rollback.
    # now() would retain the transaction's pre-lock start time and could place
    # a waiting writer before the state it just revalidated.
    recorded_at = connection.execute("select clock_timestamp()").fetchone()[0]
    result, status = record_sam_live_stock_review_event(event,
        connect_factory=lambda: nullcontext(connection), created_at=recorded_at)
    if status >= 400 or result.get("success") is not True:
        raise _AtomicTerminalWriteFailed("canonical_terminal_audit_write_unproven")
    stored = _read_terminal_review(connection, action, body)
    if stored != _stored_event_body(action, body, event_id):
        raise _AtomicTerminalWriteFailed("canonical_terminal_audit_readback_mismatch")
    return {**result, "success": True, "resolution": stored}


def _stored_event_body(action, body, event_id):
    """Canonical action is store-owned and cannot be shadowed by loaded state."""
    return {**dict(body or {}), "action": action, "event_id": event_id}


def _event_id(action, body):
    execution = str(body.get("execution_id") or "")
    if action in {"claim_before_on", "claim_auxiliary_before_on", "claim_borehole_before_on", "claim_eskom_before_command"}:
        material = f"{execution}:CLAIM"
    elif action == "record_completed" and body.get("state") == "Stopped":
        material = f"{execution}:WEATHER-STOPPED"
    elif action == "claim_notification_recovery_epoch":
        material = f"{execution}:NOTIFICATION-RECOVERY-EPOCH"
    elif action == "claim_notification":
        material = f"{execution}:NOTIFY:{body.get('notification_state')}"
    elif action == "record_fertilizer_sequence_completed":
        material = f"{execution}:CONTROLLER-SEQUENCE-COMPLETED"
    elif action == "record_eskom_completed":
        material = f"{execution}:ESKOM-COMPLETED"
    elif action in {"claim_auxiliary_dispatch", "claim_borehole_dispatch"}:
        material = f"{execution}:MANAGED-DISPATCH"
    elif action == "record_borehole_aborted":
        material = f"{execution}:BOREHOLE-ABORTED"
    elif action == "record_execution_not_dispatched":
        material = f"{execution}:PROVEN-NO-SEND"
    elif action == "record_auxiliary_startup_aborted":
        material = f"{execution}:STARTUP-ABORTED"
    elif action == "reconcile_unstarted_auxiliary":
        material = f"{execution}:UNSTARTED-RECONCILIATION"
    elif action == "claim_eskom_dispatch":
        material = f"{execution}:ESKOM-DISPATCH"
    elif (action == "record_job_resolution"
            and body.get("contract_version") == "rootline_parent_job_terminal_resolution.v1"
            and body.get("resolution") == "Cancelled"):
        material = f"{body.get('job_id')}:{body.get('job_sha256')}:CANCELLED"
    elif (action == "record_job_resolution" and body.get("resolution") == "Deferred"
            and body.get("terminal") is True):
        material = f"{body.get('job_id')}:{body.get('job_sha256')}:DEFERRED"
    elif action in {"claim_off_attempt", "claim_auxiliary_off_attempt",
                    "claim_borehole_off_attempt"}:
        material = f"{execution}:OFF:{int(body.get('attempt') or 0)}"
    else:
        material = json.dumps({"action": action, "body": body}, sort_keys=True,
                              separators=(",", ":"), default=str)
    return "ROOTLINE-EXEC-" + hashlib.sha256(material.encode()).hexdigest()[:32].upper()



# Private capability: only the exact canonical store behind the admission guard
# may borrow a connection, and only during one eligibility-builder invocation.
_CANONICAL_EXECUTION_STORE = rootline_irrigation_execution_store
_eligibility_reader_owner = ContextVar("rootline_eligibility_reader_owner", default=None)
_eligibility_read_scope = ContextVar("rootline_eligibility_read_scope", default=None)
_eligibility_read_call = ContextVar("rootline_eligibility_read_call", default=None)
_ELIGIBILITY_READ_ACTIONS = frozenset({"load_zone_containment", "load_job_events"})


class _EligibilityReaderCapability:
    def __init__(self, guarded_store):
        self.guarded_store = guarded_store
        self.thread = threading.get_ident()
        self.active = True
        self.context_token = _eligibility_reader_owner.set(self)


def _release_eligibility_reader(capability):
    if capability is not None:
        capability.active = False
        _eligibility_reader_owner.reset(capability.context_token)


def _bind_eligibility_reader(original_store, guarded_store):
    if original_store is _CANONICAL_EXECUTION_STORE:
        return _EligibilityReaderCapability(guarded_store)
    return None


@contextmanager
def _eligibility_reader_call(capability, guarded_store, action):
    scope = _eligibility_read_scope.get()
    admitted = (scope is not None and capability is scope.capability
        and capability.active and capability.guarded_store is guarded_store
        and capability.thread == threading.get_ident()
        and action in _ELIGIBILITY_READ_ACTIONS)
    token = _eligibility_read_call.set(scope if admitted else None)
    try:
        yield
    finally:
        _eligibility_read_call.reset(token)


class _EligibilityReadScope:
    def __init__(self, capability, deadline):
        self.capability, self.deadline = capability, deadline
        self.connection = None
        self.context_token = None
        self.valid = True

    def invalidate(self):
        self.valid = False
        connection, self.connection = self.connection, None
        if connection is not None:
            try:
                connection.rollback()
            finally:
                connection.close()

    @contextmanager
    def borrow(self):
        from modules.telemetry.rootline_cycle_budget import cycle_budget, remaining_seconds
        from modules.oom_sakkie.bounded_postgres_read import connect_bounded_rootline_postgres
        try:
            if (not self.valid or not self.capability.active
                    or self.capability.thread != threading.get_ident()
                    or _eligibility_read_scope.get() is not self
                    or _eligibility_read_call.get() is not self):
                raise RootlineExecutionStoreUnavailable("eligibility_read_scope_identity")
            # Token reset is context-specific, unlike ContextVar values copied
            # by copy_context(). Probe ownership before borrowing, then replace
            # the consumed token for the next read and unconditional exit.
            try:
                _eligibility_read_scope.reset(self.context_token)
            except (ValueError, RuntimeError) as exc:
                raise RootlineExecutionStoreUnavailable("eligibility_read_context") from exc
            self.context_token = _eligibility_read_scope.set(self)
            # cycle_budget and the existing connection wrapper retain the
            # minimum entry/current deadline for acquisition and every SELECT.
            with cycle_budget(deadline=self.deadline):
                remaining_seconds()
                if self.connection is None:
                    self.connection = connect_bounded_rootline_postgres(
                        database_url=os.environ.get("DATABASE_URL"),
                        read_only=True, read_committed=True)
                    with self.connection.cursor() as cursor:
                        cursor.execute("select current_setting('transaction_isolation'),"
                            "current_setting('transaction_read_only')", ())
                        if cursor.fetchone() != ("read committed", "on"):
                            raise RootlineExecutionStoreUnavailable("eligibility_read_settings")
                yield self.connection
                remaining_seconds()
        except BaseException:
            self.invalidate()
            raise


@contextmanager
def _bounded_eligibility_reads(capability, guarded_store):
    from modules.telemetry.rootline_cycle_budget import work_deadline
    if (type(capability) is not _EligibilityReaderCapability or not capability.active
            or capability.guarded_store is not guarded_store
            or capability.thread != threading.get_ident() or work_deadline() is None):
        raise RootlineExecutionStoreUnavailable("eligibility_read_capability")
    if _eligibility_read_scope.get() is not None:
        raise RootlineExecutionStoreUnavailable("eligibility_read_scope_nested")
    if _eligibility_reader_owner.get() is not capability:
        raise RootlineExecutionStoreUnavailable("eligibility_reader_owner")
    try:
        _eligibility_reader_owner.reset(capability.context_token)
    except (ValueError, RuntimeError) as exc:
        raise RootlineExecutionStoreUnavailable("eligibility_reader_context") from exc
    capability.context_token = _eligibility_reader_owner.set(capability)
    scope = _EligibilityReadScope(capability, work_deadline())
    scope.context_token = _eligibility_read_scope.set(scope)
    try:
        yield
    finally:
        try:
            scope.invalidate()
        finally:
            _eligibility_read_scope.reset(scope.context_token)


_NOTIFICATION_EPOCH_ID = "ROOTLINE-OWNER-NOTIFICATION-RECOVERY-V1"


def _claim_notification_recovery_epoch():
    """One server-timed boundary on the existing event rail; never reset on deploy."""
    from modules.oom_sakkie.bounded_postgres_read import connect_bounded_rootline_postgres
    with connect_bounded_rootline_postgres(
            database_url=os.environ.get("DATABASE_URL"), read_only=False) as connection:
        connection.execute("select pg_advisory_xact_lock(hashtextextended(%s,0))",
            ("rootline-owner-notification-recovery-v1",))
        event_id = _event_id("claim_notification_recovery_epoch", {"execution_id": _NOTIFICATION_EPOCH_ID})
        prior = connection.execute("""select review_json->'rootline_execution'
            from public.sam_live_stock_conversation_review_events
            where event_source=%s and review_event_id=%s""", (EVENT_SOURCE, event_id)).fetchone()
        if prior:
            return {"success": True, "created": False, "epoch": prior[0]}
        since, at = connection.execute("""select
            date_trunc('day',clock_timestamp() at time zone 'Africa/Johannesburg')
                at time zone 'Africa/Johannesburg', clock_timestamp()""").fetchone()
        body = {"execution_id": _NOTIFICATION_EPOCH_ID, "since": since.isoformat(),
            "initialized_at": at.isoformat(), "recovery_contract": "rootline_owner_notifications.v1",
            "historical_before_cutoff": "preserved_not_claimed_delivered"}
        written = _write_terminal_review(connection, "claim_notification_recovery_epoch", body)
        return {**written, "epoch": written.get("resolution")}


def _load_connection(action):
    from modules.oom_sakkie.bounded_postgres_read import connect_bounded_rootline_postgres
    sender = _COMMAND_ON_SENDER.get()
    capability = sender.get("read_capability") if isinstance(sender, dict) else None
    if action == "load_active" and type(capability) is _CommandOnReadCapability:
        return capability.borrow()
    scope = _eligibility_read_scope.get()
    if (scope is not None and action in _ELIGIBILITY_READ_ACTIONS
            and _eligibility_read_call.get() is scope):
        return scope.borrow()
    return connect_bounded_rootline_postgres(database_url=os.environ.get("DATABASE_URL"))


def _load(action, payload, *, connection=None):
    from modules.oom_sakkie.bounded_postgres_read import (
        connect_bounded_rootline_postgres, is_database_unavailable,
    )
    connection_ready = False
    try:
      with (nullcontext(connection) if connection is not None else _load_connection(action)) as connection:
        with connection.cursor() as cursor:
            connection_ready = True
            if action == "load_notification_disposition":
                from modules.telemetry.rootline_notification_disposition import suppressed_ids
                body = dict(payload or {})
                ids = suppressed_ids(cursor, [(body.get("transition"), body.get("review_event_id"))], body, source=EVENT_SOURCE)
                return {"checked": True, "suppressed": body.get("review_event_id") in ids}
            if action == "load_notification_transitions":
                # The initial server-day boundary persists across midnight/redeploy.
                epoch_id = _event_id("claim_notification_recovery_epoch", {"execution_id": _NOTIFICATION_EPOCH_ID})
                cursor.execute("""select review_json->'rootline_execution'
                    from public.sam_live_stock_conversation_review_events
                    where event_source=%s and review_event_id=%s""", (EVENT_SOURCE, epoch_id))
                found = cursor.fetchone()
                if not found:
                    return {"epoch": None, "transitions": []}
                epoch = found[0]
                from modules.telemetry.rootline_notification_disposition import load_candidates
                return load_candidates(cursor, epoch, payload, source=EVENT_SOURCE)
            if action == "load_eskom_events":
                query = (_ESKOM_HISTORY_SQL if EVENT_SOURCE == "rootline_irrigation_execution" else
                    """select review_json->'rootline_execution'
                    from public.sam_live_stock_conversation_review_events
                    where event_source=%s and review_json->'rootline_execution'->>'device_key'=%s
                      and review_json->'rootline_execution'->>'action' in
                          ('claim_eskom_before_command','claim_eskom_dispatch','record_eskom_command_outcome','record_eskom_completed')
                    order by created_at,review_event_id""")
                cursor.execute(query, (EVENT_SOURCE,str(payload or "")))
                return [row[0] if isinstance(row[0],dict) else json.loads(row[0]) for row in cursor.fetchall()]
            if action in {"load_active", "load_active_auxiliary", "load_active_auxiliaries", "load_active_borehole"}:
                borehole=action=="load_active_borehole"
                if borehole:
                    return _load_active_borehole(cursor)
                auxiliary=action in {"load_active_auxiliary", "load_active_auxiliaries"}
                claim_action=("claim_borehole_before_on" if borehole else
                    "claim_auxiliary_before_on" if auxiliary else "claim_before_on")
                active_action=("mark_borehole_active" if borehole else
                    "mark_auxiliary_active" if auxiliary else "mark_active")
                terminal_actions=({"record_borehole_completed","contain_borehole"}
                    if borehole else {"record_auxiliary_completed",
                    "record_auxiliary_control_pulse_stopped","contain_auxiliary_device"}
                    if auxiliary else {"record_completed","contain_zone",
                        "record_ambiguous_shutdown","record_claim_recovery"})
                relevant_actions = terminal_actions | {claim_action, active_action,
                    "record_execution_not_dispatched", "record_on_outcome", "record_auxiliary_on_outcome"}
                if auxiliary:
                    relevant_actions.update({"claim_auxiliary_dispatch", "claim_auxiliary_off_attempt",
                        "record_auxiliary_off_outcome", "record_auxiliary_startup_aborted"})
                if not auxiliary and not borehole:
                    relevant_actions.add("mark_stopping")
                # Keep malformed and legacy JSON-string envelopes for the existing
                # reducer: filtering them out could turn a failed read into idle.
                if (not auxiliary and EVENT_SOURCE == "rootline_irrigation_execution"
                        and relevant_actions == _CAMP_INVENTORY_ACTIONS):
                    cursor.execute(_CAMP_INVENTORY_SQL)
                elif (auxiliary and EVENT_SOURCE == "rootline_irrigation_execution"
                        and relevant_actions == _AUXILIARY_INVENTORY_ACTIONS):
                    cursor.execute(_AUXILIARY_INVENTORY_SQL)
                else:
                    cursor.execute("""select review_json->'rootline_execution'
                        from public.sam_live_stock_conversation_review_events
                        where event_source=%s
                          and (jsonb_typeof(review_json->'rootline_execution')
                                   is distinct from 'object'
                               or jsonb_typeof(review_json->'rootline_execution'->'action')
                                   is distinct from 'string'
                               or review_json->'rootline_execution'->>'action'=any(%s))
                        order by created_at desc,review_event_id desc""", (EVENT_SOURCE, sorted(relevant_actions)))
                loaded = [row[0] if isinstance(row[0], dict) else json.loads(row[0])
                    for row in cursor.fetchall()]
                terminal = {row.get("execution_id") for row in loaded
                    if _verified_not_dispatched(row, loaded)}
                candidates = {}
                for item in loaded:
                    identity = str(item.get("execution_id") or "")
                    if item.get("action") in terminal_actions:
                        if _terminal_closes_active(item, auxiliary=auxiliary, borehole=borehole):
                            from modules.telemetry.rootline_command_acceptance import terminal_matches_rows
                            if not item.get("injector_timing_contract") or terminal_matches_rows(item, list(reversed(loaded))):
                                terminal.add(identity)
                    elif _recoverable_stopping_candidate(item, auxiliary=auxiliary,
                                                          borehole=borehole):
                        candidates.setdefault(identity,item)
                    elif _is_active_candidate(item, active_action, claim_action):
                        candidates.setdefault(identity, item)
                active = []
                for identity, item in candidates.items():
                    if identity not in terminal:
                        if auxiliary and payload is not None and item.get("auxiliary_device_id") != payload:
                            continue
                        if item.get("action") == claim_action:
                            item = {**item, "state": "claimed_recovery_required"}
                        if _no_send_preimage(loaded, identity) is not None:
                            item = {**item, "on_not_dispatched": True}
                        if auxiliary and item.get("injector_timing_contract") is not None and item.get("state") == "Active":
                            from modules.telemetry.rootline_command_acceptance import injector_target_matches_rows
                            interrupted = any(row.get("execution_id") == identity and (
                                row.get("action") in {"claim_auxiliary_off_attempt", "record_auxiliary_off_outcome", "contain_auxiliary_device"}
                                or row.get("manual_isolation_active") is True or row.get("manual_off_active") is True)
                                for row in loaded)
                            target_proven = injector_target_matches_rows(item, list(reversed(loaded)))
                            if interrupted or not target_proven:
                                item = {**item, "state": "claimed_recovery_required", "target_activation_unproven": not target_proven}
                                if not target_proven:
                                    item.pop("injector_target", None)
                        active.append(item)
                if action == "load_active_auxiliaries":
                    return active
                if auxiliary and len(active) > 1:
                    # A caller without an exact device must never accidentally
                    # supervise a sibling when both independently own work.
                    raise RootlineExecutionStoreUnavailable("auxiliary_device_selector_required")
                return active[0] if active else None
            if action == "load_job_events":
                cursor.execute("""select review_json->'rootline_execution'
                    from public.sam_live_stock_conversation_review_events
                    where event_source=%s
                      and review_json->'rootline_execution'->>'job_id'=%s
                      and review_json->'rootline_execution'->>'action'
                          in ('claim_before_on','mark_active','record_completed','record_job_resolution',
                              'record_execution_not_dispatched','record_on_outcome')
                    order by created_at,review_event_id""", (EVENT_SOURCE, str(payload or "")))
                events = [row[0] if isinstance(row[0],dict) else json.loads(row[0])
                        for row in cursor.fetchall()]
                retired = {row.get("execution_id") for row in events if _verified_not_dispatched(row, events)}
                return [row for row in events if row.get("execution_id") not in retired]
            if action == "load_borehole_shutdown_history":
                cursor.execute("""select review_json->'rootline_execution'
                    from public.sam_live_stock_conversation_review_events
                    where event_source=%s
                      and review_json->'rootline_execution'->>'execution_id'=%s
                      and review_json->'rootline_execution'->>'action' in
                        ('claim_borehole_off_attempt','record_borehole_off_outcome')
                    order by created_at,review_event_id""", (EVENT_SOURCE, str(payload or "")))
                return [row[0] if isinstance(row[0], dict) else json.loads(row[0]) for row in cursor.fetchall()]
            if action in {"load_off_attempts","load_auxiliary_off_attempts","load_borehole_off_attempts"}:
                outcome_action=("record_borehole_off_outcome" if action=="load_borehole_off_attempts"
                    else "record_auxiliary_off_outcome" if action=="load_auxiliary_off_attempts"
                    else "record_off_outcome")
                cursor.execute("""select review_json->'rootline_execution'
                    from public.sam_live_stock_conversation_review_events
                    where event_source=%s
                      and review_json->'rootline_execution'->>'execution_id'=%s
                      and review_json->'rootline_execution'->>'action'=%s
                    order by created_at""", (EVENT_SOURCE, str(payload or ""),outcome_action))
                return [row[0] if isinstance(row[0], dict) else json.loads(row[0])
                        for row in cursor.fetchall()]
            if action == "load_auxiliary_containment":
                return _auxiliary_containment_state(cursor, str(payload or ""))
            if action == "load_auxiliary_history":
                cursor.execute("""select review_json->'rootline_execution'
                    from public.sam_live_stock_conversation_review_events
                    where event_source=%s
                      and review_json->'rootline_execution'->>'action' in (
                          'record_auxiliary_completed','claim_auxiliary_before_on',
                          'mark_auxiliary_active','contain_auxiliary_device','record_auxiliary_startup_aborted',
                          'record_execution_not_dispatched','record_auxiliary_on_outcome','record_auxiliary_off_outcome')
                      and review_json->'rootline_execution'->>'execution_id' in (
                        select review_json->'rootline_execution'->>'execution_id'
                        from public.sam_live_stock_conversation_review_events
                        where event_source=%s and review_json->'rootline_execution'->>'auxiliary_device_id'=%s)
                    order by created_at,review_event_id""", (EVENT_SOURCE, EVENT_SOURCE, str(payload or "")))
                return [row[0] if isinstance(row[0], dict) else json.loads(row[0])
                        for row in cursor.fetchall()]
            if action == "load_auxiliary_physical_outcome":
                cursor.execute("""select review_json->'rootline_execution'
                    from public.sam_live_stock_conversation_review_events
                    where event_source=%s
                      and review_json->'rootline_execution'->>'execution_id'=%s
                      and review_json->'rootline_execution'->>'action'=
                          'record_auxiliary_physical_outcome'
                    order by created_at desc limit 1""", (EVENT_SOURCE, str(payload or "")))
                row = cursor.fetchone()
                return row[0] if row and isinstance(row[0], dict) else json.loads(row[0]) if row else None
            cursor.execute("""select created_at,review_json->'rootline_execution'
                from public.sam_live_stock_conversation_review_events
                where event_source=%s and event_source='rootline_irrigation_execution'
                  and review_json->'rootline_execution'->>'zone_id'=%s
                  and review_json->'rootline_execution'->>'action'
                      in ('contain_zone','release_zone_containment')
                order by created_at desc limit 2""", (EVENT_SOURCE, str(payload or "")))
            latest = cursor.fetchall()
            if len(latest) > 1 and latest[0][0] == latest[1][0]:
                # Equal ingestion times do not establish which hold/release is newer.
                raise RootlineExecutionStoreUnavailable("load_zone_containment")
            row = latest[0] if latest else None
            if not row or row[1].get("action") == "release_zone_containment":
                return {"contained": False}
            contained_at, evidence = row
            execution_id = str(evidence.get("execution_id") or "")
            cursor.execute("""select review_json->'rootline_execution'
                from public.sam_live_stock_conversation_review_events
                where event_source=%s
                  and review_json->'rootline_execution'->>'execution_id'=%s
                  and review_json->'rootline_execution'->>'action'
                      in ('record_on_outcome','record_ambiguous_shutdown',
                          'record_completed','record_claim_recovery')
                  and created_at>%s
                order by created_at""", (EVENT_SOURCE, execution_id, contained_at))
            for detail_row in cursor.fetchall():
                detail = detail_row[0]
                if _verified_terminal_containment_resolution(evidence, detail):
                    return {"contained": False, "resolution_evidence": detail}
                if detail.get("action") == "record_on_outcome":
                    evidence["transport_status"] = (detail.get("on_outcome") or {}).get("status")
                elif detail.get("action") == "record_ambiguous_shutdown":
                    evidence["shutdown_verified"] = detail.get("shutdown_verified") is True
                    evidence["shutdown_evidence"] = detail.get("shutdown_evidence")
            return {"contained": True, "evidence": evidence}
    except Exception as exc:
      if is_database_unavailable(exc):
        from modules.telemetry.rootline_failure_diagnostics import sanitize_failure
        unavailable = RootlineExecutionStoreUnavailable(action)
        try:
            measured = sanitize_failure(getattr(exc, "failure_diagnostics", None))
        except Exception:
            measured = {}
        unavailable.failure_diagnostics = sanitize_failure({
            **measured,
            **({"read_stage": "connection_setup"} if not connection_ready else {}),
            "cause_type": type(exc).__name__, "sqlstate": getattr(exc, "sqlstate", None)})
        raise unavailable from exc
      raise


def _verified_terminal_containment_resolution(containment, terminal):
    """Accept only later canonical OFF proof for the exact contained execution."""
    if not isinstance(containment, dict) or not isinstance(terminal, dict):
        return False
    from modules.telemetry.rootline_command_acceptance import duty_closed
    if (terminal.get("action") == "record_completed" and duty_closed(terminal)
            and terminal.get("execution_id") == containment.get("execution_id")
            and terminal.get("zone_id") == containment.get("zone_id")):
        return True
    if (terminal.get("action") not in {"record_completed", "record_claim_recovery"}
            or terminal.get("execution_id") != containment.get("execution_id")
            or terminal.get("zone_id") != containment.get("zone_id")
            or terminal.get("shutdown_verified") is not True):
        return False
    shutdown = terminal.get("shutdown_evidence")
    return (isinstance(shutdown, dict)
            and shutdown.get("authoritative") is True
            and shutdown.get("state") == "OFF")


def _terminal_closes_active(item, *, auxiliary=False, borehole=False):
    from modules.telemetry.rootline_command_acceptance import command_execution, duty_closed
    if command_execution(item):
        return item.get("action") in {"record_completed", "record_auxiliary_completed", "record_auxiliary_control_pulse_stopped", "record_borehole_completed"} and duty_closed(item)
    action = str(item.get("action") or "") if isinstance(item, dict) else ""
    if borehole:
        # Aborts additionally require the original canonical claim and OFF
        # barrier, checked by _borehole_terminal_proven. A containment summary
        # alone never releases a claim.
        return _verified_borehole_completion(item)
    if auxiliary:
        return (action in {"record_auxiliary_completed",
                "record_auxiliary_control_pulse_stopped"}
            or (action == "contain_auxiliary_device"
                and item.get("shutdown_verified") is True))
    if action == "record_completed":
        if item.get("state") == "Stopped" or item.get("weather_stop_evidence") is not None:
            from modules.telemetry.rootline_irrigation_job_contract import validate_weather_stopped_execution
            return validate_weather_stopped_execution(item)
        return True
    if action in {"contain_zone", "record_ambiguous_shutdown", "record_claim_recovery"}:
        return item.get("shutdown_verified") is True
    return False


_EVIDENCE_ID_TRIM_CODEPOINTS = (
    9, 10, 11, 12, 13, 28, 29, 30, 31, 32, 133, 160, 5760,
    8192, 8193, 8194, 8195, 8196, 8197, 8198, 8199, 8200, 8201, 8202,
    8232, 8233, 8239, 8287, 12288,
)
_EVIDENCE_ID_TRIM_CHARS = "".join(chr(value) for value in _EVIDENCE_ID_TRIM_CODEPOINTS)
_EVIDENCE_ID_TRIM_SQL = "(" + "||".join(
    f"chr({value})" for value in _EVIDENCE_ID_TRIM_CODEPOINTS) + ")"


def _normalize_evidence_id(value):
    """Apply the explicit evidence-ID boundary contract shared with PostgreSQL."""
    return str(value or "").strip(_EVIDENCE_ID_TRIM_CHARS)


def _verified_borehole_completion(item):
    """Require execution-bound canonical and authoritative provider final OFF."""
    if not isinstance(item, dict) or item.get("action") != "record_borehole_completed":
        return False
    from modules.telemetry.rootline_command_acceptance import command_execution, duty_closed
    if command_execution(item):
        return duty_closed(item)
    execution_id = str(item.get("execution_id") or "")
    canonical = item.get("canonical_completion_evidence") or {}
    provider = item.get("provider_final_off_evidence") or {}
    physical = item.get("physical_completion_evidence") or {}
    provider_mode = item.get("operational_proof") == "provider_app_on_to_off"
    evidence = (canonical, provider) if provider_mode else (canonical, provider, physical)
    evidence_ids = tuple(_normalize_evidence_id(row.get("evidence_id"))
        for row in evidence)
    identities_match = bool(execution_id) and all(
        str(row.get("execution_id") or "") == execution_id
        for row in evidence)
    evidence_domains_distinct = (all(evidence_ids)
        and len(set(evidence_ids)) == len(evidence_ids))
    return (item.get("shutdown_verified") is True and identities_match
        and evidence_domains_distinct
        and canonical.get("final_state") == "OFF"
        and provider.get("authoritative") is True and provider.get("state") == "OFF"
        and ((provider_mode
              and (item.get("provider_start_evidence") or {}).get("authoritative") is True
              and (item.get("provider_start_evidence") or {}).get("state") == "ON")
             or (not provider_mode and physical.get("pump_stopped") is True
                 and physical.get("water_flow_stopped") is True)))


_BOREHOLE_ABORT_CONTRACT = "rootline_borehole_aborted_start.v1"
_BOREHOLE_STATE_ACTIONS = {
    "claim_borehole_before_on", "mark_borehole_active", "claim_borehole_off_attempt",
    "record_borehole_completed", "record_borehole_aborted", "contain_borehole",
    "record_execution_not_dispatched", "record_borehole_on_outcome",
}


# One statement keeps candidate selection and the conservative envelope guard on
# the same snapshot. Only the first candidate may short-circuit the unchanged
# reducer; closed/legacy/malformed histories retain the complete original read.
# Materialize identity metadata only: full historical receipts can spill tens of
# megabytes. Fetch only the selected duty bodies by their existing primary keys.
_BOREHOLE_CANDIDATE_SQL = """with ledger as materialized (
    select b.body->>'action' as action,
        b.body->>'execution_id' as identity,
        b.body->>'state' as state,
        (jsonb_typeof(b.body) is not distinct from 'object'
         and jsonb_typeof(b.body->'action') is not distinct from 'string'
         and jsonb_typeof(b.body->'execution_id') is not distinct from 'string') as supported,
        created_at, review_event_id
    from (select review_json,created_at,review_event_id,event_source
        from public.sam_live_stock_conversation_review_events where event_source='rootline_irrigation_execution' and (jsonb_typeof(review_json->'rootline_execution') is distinct from 'object' or jsonb_typeof(review_json->'rootline_execution'->'action') is distinct from 'string' or review_json->'rootline_execution'->>'action'=any(ARRAY['claim_borehole_before_on','claim_borehole_off_attempt','contain_borehole','mark_borehole_active','record_borehole_aborted','record_borehole_completed','record_borehole_on_outcome','record_execution_not_dispatched']::text[]))
        order by created_at desc,review_event_id desc offset 0) inventory
    cross join lateral (select review_json->'rootline_execution' as body offset 0) b
    where event_source=%s
      and (jsonb_typeof(b.body) is distinct from 'object'
        or jsonb_typeof(b.body->'action') is distinct from 'string'
        or b.body->>'action'=any(%s))
), envelope_guard as (
    select coalesce(bool_and(supported),false) as supported from ledger
), candidate as (
    select identity from ledger
    where action='claim_borehole_before_on'
       or (action='mark_borehole_active' and state='Active')
    order by created_at desc,review_event_id limit 1
)
select g.supported, e.review_json->'rootline_execution'
from envelope_guard g left join candidate c on g.supported
left join ledger l on g.supported and l.identity=c.identity
left join public.sam_live_stock_conversation_review_events e
    on e.review_event_id=l.review_event_id
order by l.created_at desc,l.review_event_id"""


# Idle proof only: compact rows retain exactly the reducer's proof inputs.
# Complex groups stay whole. A compact active result never becomes execution state.
_BOREHOLE_IDLE_SQL = """with ledger as materialized (
    select case when jsonb_typeof(b.body)='object' then
        (select coalesce(jsonb_object_agg(key,value),'{}'::jsonb)
         from jsonb_each(b.body) where key=any(case when b.body->>'action'='record_borehole_completed'
            then array['action','execution_id','acceptance_mode','device_id','channel',
                'claimed_at','command_duty_closed','command_off_receipt','shutdown_verified','operational_proof',
                'canonical_completion_evidence','provider_final_off_evidence',
                'physical_completion_evidence','provider_start_evidence']
            else array['action','execution_id','state'] end))
        else b.body end as compact_body,
        b.body->>'execution_id' as identity,
        (jsonb_typeof(b.body) is not distinct from 'object'
         and jsonb_typeof(b.body->'action') is not distinct from 'string'
         and jsonb_typeof(b.body->'execution_id') is not distinct from 'string') as row_supported,
        (b.body->>'action' in ('record_borehole_aborted','record_execution_not_dispatched')
         or b.body->'terminal_contract' is not null and b.body->'terminal_contract'<>'null'::jsonb) as whole_record,
        created_at, review_event_id
    from (select review_json,created_at,review_event_id,event_source
        from public.sam_live_stock_conversation_review_events where event_source='rootline_irrigation_execution' and (jsonb_typeof(review_json->'rootline_execution') is distinct from 'object' or jsonb_typeof(review_json->'rootline_execution'->'action') is distinct from 'string' or review_json->'rootline_execution'->>'action'=any(ARRAY['claim_borehole_before_on','claim_borehole_off_attempt','contain_borehole','mark_borehole_active','record_borehole_aborted','record_borehole_completed','record_borehole_on_outcome','record_execution_not_dispatched']::text[]))
        order by created_at desc,review_event_id desc offset 0) inventory
    cross join lateral (select review_json->'rootline_execution' as body offset 0) b
    where event_source=%s
      and (jsonb_typeof(b.body) is distinct from 'object'
        or jsonb_typeof(b.body->'action') is distinct from 'string'
        or b.body->>'action'=any(%s))
), guarded as (
    select *, bool_and(row_supported) over () as supported,
        bool_or(whole_record) over (partition by identity) as whole_group
    from ledger
)
select supported, case when supported is not true or whole_group is true then
    (select e.review_json->'rootline_execution'
     from public.sam_live_stock_conversation_review_events e
     where e.review_event_id=g.review_event_id)
    else compact_body end
from guarded g order by created_at desc,review_event_id"""


def _borehole_inventory_query(cursor, statement, parameters, *, stage):
    """Retain finite query failure evidence without changing SQL or exceptions."""
    started = None
    try:
        started = time.monotonic()
    except Exception:
        pass  # Diagnostics must not prevent the original query.
    try:
        cursor.execute(statement, parameters)
        return cursor.fetchall()
    except Exception as exc:
        from modules.telemetry.rootline_failure_diagnostics import sanitize_failure
        try:
            measured = sanitize_failure(getattr(exc, "failure_diagnostics", None))
            if "query_elapsed_ms" not in measured and started is not None:
                try:
                    elapsed = time.monotonic() - started
                    if elapsed >= 0:
                        measured["query_elapsed_ms"] = int(elapsed * 1000)
                except Exception:
                    pass
            exc.failure_diagnostics = sanitize_failure({**measured, "read_stage": stage})
        except Exception:
            pass  # Diagnostics must never replace the original read failure.
        raise


def _load_active_borehole(cursor):
    selected = _borehole_inventory_query(cursor, _BOREHOLE_CANDIDATE_SQL,
        (EVENT_SOURCE, sorted(_BOREHOLE_STATE_ACTIONS)), stage="candidate")
    if (selected and all(len(row) == 2 and row[0] is True
                         and isinstance(row[1], dict) for row in selected)):
        active = _active_borehole([row[1] for row in selected])
        if active is not None:
            return active
        compact = _borehole_inventory_query(cursor, _BOREHOLE_IDLE_SQL,
            (EVENT_SOURCE, sorted(_BOREHOLE_STATE_ACTIONS)), stage="idle")
        if all(len(row) == 2 and row[0] is True and isinstance(row[1], dict)
               for row in compact):
            try:
                if _active_borehole([row[1] for row in compact]) is None:
                    return None
            except Exception:
                pass  # Preserve the original full reducer's malformed-history result.
    return _active_borehole(_borehole_state_rows(cursor))

def _borehole_state_rows(cursor):
    loaded = _borehole_inventory_query(cursor, """select review_json->'rootline_execution'
        from public.sam_live_stock_conversation_review_events
        where event_source=%s
          and (jsonb_typeof(review_json->'rootline_execution') is distinct from 'object'
            or jsonb_typeof(review_json->'rootline_execution'->'action') is distinct from 'string'
            or review_json->'rootline_execution'->>'action'=any(%s))
        order by created_at desc,review_event_id""", (EVENT_SOURCE, sorted(_BOREHOLE_STATE_ACTIONS)), stage="full_fallback")
    return [row[0] if isinstance(row[0], dict) else json.loads(row[0])
            for row in loaded]


def _borehole_abort_canonical(claim, barrier, provider, read_started_at, aborted_at):
    evidence = {"execution_id": claim["execution_id"], "device_key": claim["device_key"],
        "consumption_key": claim["consumption_key"], "claim_event_id": claim["event_id"],
        "claim_sha256": _event_digest(claim), "off_barrier_event_id": barrier["event_id"],
        "off_barrier_sha256": _event_digest(barrier), "final_state": "OFF"}
    return {**evidence, "evidence_id": "CANONICAL-ABORT-" + _event_digest({
        **evidence, "provider_final_off_evidence": provider,
        "abort_read_started_at": read_started_at, "aborted_at": aborted_at})}


def _verified_borehole_abort(item, rows):
    """A failed startup retires only with its actual canonical claim and OFF fence."""
    from datetime import timedelta
    if (not isinstance(item, dict) or item.get("action") != "record_borehole_aborted"
            or item.get("terminal_contract") != _BOREHOLE_ABORT_CONTRACT
            or item.get("state") != "Aborted" or item.get("shutdown_verified") is not True
            or item.get("operational_proof") != "startup_aborted_provider_off"
            or item.get("objective_satisfied") is not False
            or item.get("event_id") != _event_id("record_borehole_aborted", item)):
        return False
    identity = item.get("execution_id")
    matching = [row for row in rows if row.get("execution_id") == identity]
    claims = [row for row in matching if row.get("action") == "claim_borehole_before_on"]
    if (len(claims) != 1 or not _valid_borehole_eligibility(claims[0])
            or sum(row.get("action") == "record_borehole_aborted" for row in matching) > 1
            or any(row.get("action") in {"mark_borehole_active", "record_borehole_completed"}
                   for row in matching)):
        return False
    claim = claims[0]
    if (claim.get("event_id") != _event_id("claim_borehole_before_on", claim)
            or not _managed_claim_matches(matching, item, _managed_family(borehole=True))):
        return False
    canonical = item.get("canonical_abort_evidence")
    provider = item.get("provider_final_off_evidence")
    if not isinstance(canonical, dict) or not isinstance(provider, dict):
        return False
    barriers = [row for row in matching if row.get("action") == "claim_borehole_off_attempt"
        and row.get("event_id") == canonical.get("off_barrier_event_id")
        and type(row.get("attempt")) is int and 1 <= row["attempt"] <= 3
        and row.get("event_id") == _event_id("claim_borehole_off_attempt", row)]
    started, observed, finished = map(_time, (item.get("abort_read_started_at"),
        provider.get("retrieved_at"), item.get("aborted_at")))
    if (len(barriers) != 1 or any(at is None or at.tzinfo is None
            for at in (started, observed, finished))
            or not started <= observed <= finished or finished-observed > timedelta(minutes=5)
            or provider.get("execution_id") != identity
            or provider.get("device_id") != "1002851416"
            or type(provider.get("channel")) is not int or provider["channel"] != 1
            or provider.get("authoritative") is not True or provider.get("state") != "OFF"
            or not _sha256_text(provider.get("evidence_id"))):
        return False
    return canonical == _borehole_abort_canonical(claim, barriers[0], provider,
        item["abort_read_started_at"], item["aborted_at"])


def _borehole_terminal_proven(rows):
    return any(_verified_borehole_completion(row) or _verified_borehole_abort(row, rows)
               or _verified_not_dispatched(row, rows)
               for row in rows)


def _active_borehole(rows):
    """Use identical terminal proof for inventory and locked new-claim admission."""
    candidates = {}
    by_execution = {}
    for row in rows:
        if isinstance(row.get("action"), (list, dict)):
            raise RootlineExecutionStoreUnavailable("borehole_event_action_invalid")
        identity = str(row.get("execution_id") or "")
        by_execution.setdefault(identity, []).append(row)
        if _is_active_candidate(row, "mark_borehole_active", "claim_borehole_before_on"):
            candidates.setdefault(identity, row)
    for identity, row in candidates.items():
        if not _borehole_terminal_proven(by_execution[identity]):
            result = ({**row, "state": "claimed_recovery_required"}
                if row.get("action") == "claim_borehole_before_on" else row)
            if _no_send_preimage(by_execution[identity], identity) is not None:
                result = {**result, "on_not_dispatched": True}
            from modules.telemetry.rootline_borehole_conditions import continuous_borehole
            if continuous_borehole(result):
                stopping = next((item for item in by_execution[identity]
                    if item.get("action") == "claim_borehole_off_attempt"), None)
                if stopping is not None:
                    result = {**result, "stop_requested": True,
                        "stop_reason": stopping.get("stop_reason") or stopping.get("reason") or "conditional_stop_pending",
                        "stop_trigger": stopping.get("stop_trigger")}
            return result
    return None


def _is_active_candidate(item, active_action, claim_action):
    action = item.get("action") if isinstance(item, dict) else None
    return (action == claim_action
            or (action == active_action and item.get("state") == "Active"))


def _recoverable_stopping_candidate(item, *, auxiliary=False, borehole=False):
    """A zone stop belongs only to the B/C loader, never a managed device."""
    return (not auxiliary and not borehole and isinstance(item, dict)
            and item.get("action") == "mark_stopping")


def _bounded_claim(action, claim, body):
    from modules.oom_sakkie.bounded_postgres_read import is_database_unavailable
    try:
        return claim(body)
    except Exception as exc:
        if is_database_unavailable(exc):
            raise RootlineExecutionStoreUnavailable(action) from exc
        raise


def _local_mixer_no_dispatch_preimage(rows, identity):
    """Local callback absence, never a fabricated provider/controller response."""
    from modules.telemetry.rootline_mixer_reservations import _canonical, _body, _IMMUTABLE
    from modules.telemetry.rootline_command_acceptance import command_execution
    if any(not isinstance(r, dict) for r in rows):
        return None
    matching = [r for r in rows if r.get("execution_id") == identity]
    if any(r.get("manual_off_active") is True or r.get("manual_isolation_active") is True for r in matching):
        return None
    matching = [r for r in matching if r.get("action") != "record_notification_delivery"]
    claims = [r for r in matching if r.get("action") == "claim_auxiliary_before_on"]
    outcomes = [r for r in matching if r.get("action") == "record_auxiliary_on_outcome"]
    if len(claims) != 1 or len(outcomes) != 1:
        return None
    claim, outcome = claims[0], outcomes[0]
    on = outcome.get("on_outcome")
    if not isinstance(on, dict):
        return None
    if (not command_execution(claim) or claim.get("auxiliary_device_id") != "FERTILIZER-MIXER-CH2"
            or claim.get("device_id") != "100204d497" or type(claim.get("channel")) is not int
            or claim["channel"] != 2 or claim.get("device_type") != "fertilizer_mixer"
            or claim.get("state") != "claimed" or type(claim.get("on_attempts")) is not int or claim.get("on_attempts") != 0
            or not claim.get("provider_capacity_permit")
            or on.get("status") != "managed_start_ownership_retired"
            or on.get("accepted_unambiguous") is not False
            or (on.get("provider_command_attempted") is not None and on.get("provider_command_attempted") is not False)
            or set(on) - {"status", "accepted_unambiguous", "provider_command_attempted"}):
        return None
    allowed = {"claim_auxiliary_before_on", "record_auxiliary_on_outcome",
        "record_auxiliary_eligibility", "claim_auxiliary_off_attempt", "record_auxiliary_off_outcome",
        "contain_auxiliary_device", "record_notification_delivery", "record_execution_not_dispatched"}
    for row in matching:
        if (row.get("action") not in allowed
                or row.get("manual_off_active") is True or row.get("manual_isolation_active") is True
                or row.get("command_on_receipt") is not None
                or any(k in row and row[k] != claim.get(k) for k in _IMMUTABLE)
                or (not _canonical(row) and (row.get("action") != "contain_auxiliary_device"
                    or row.get("event_id") != _event_id(row["action"],
                        {**_body(row), "action":claim["action"], "event_id":claim["event_id"]})))):
            return None
    off_claims = [r for r in matching if r.get("action") == "claim_auxiliary_off_attempt"]
    attempts = [r.get("attempt") for r in off_claims]
    if any(type(n) is not int or n < 1 for n in attempts) or len(set(attempts)) != len(attempts):
        return None
    for row in matching:
        if row.get("action") == "record_auxiliary_off_outcome":
            if type(row.get("attempt")) is not int or row["attempt"] not in attempts:
                return None
    # Late results of already claimed OFF attempts cannot cause an ON. Their
    # exact canonical binding remains checked above; new OFF claims/holds do
    # change the retirement preimage and retain ownership.
    # Every provider callback requires a committed claim_auxiliary_dispatch.
    # That action is deliberately absent from the allowlist, including replay.
    return claim, outcome


def _verified_local_mixer_no_dispatch(item, rows):
    from modules.telemetry.rootline_command_acceptance import command_confirmed, digest, moment
    proof = _local_mixer_no_dispatch_preimage(rows, item.get("execution_id"))
    if proof is None:
        return False
    claim, outcome = proof
    prior = item.get("prior_confirmed_terminal") or {}
    session = claim.get("mixer_session") or {}
    if not isinstance(prior, dict) or not isinstance(session, dict):
        return False
    at = moment(item.get("retired_at")); claimed = moment(claim.get("claimed_at"))
    prior_receipt = prior.get("command_off_receipt")
    if not isinstance(prior_receipt, dict):
        return False
    stopped = moment(prior_receipt.get("accepted_at"))
    related = [r for r in rows if r.get("execution_id") == claim["execution_id"]]
    return (item.get("action") == "record_execution_not_dispatched"
        and item.get("event_id") == _event_id("record_execution_not_dispatched", item)
        and item.get("not_dispatched_verified") is True and item.get("shutdown_verified") is False
        and item.get("objective_satisfied") is False and type(item.get("accounted_mixing_seconds")) is int and item.get("accounted_mixing_seconds") == 0
        and item.get("claim_sha256") == _event_digest(claim)
        and item.get("outcome_sha256") == _event_digest(outcome)
        and item.get("claim_event_id") == claim.get("event_id")
        and item.get("outcome_event_id") == outcome.get("event_id")
        and prior.get("execution_id") == session.get("predecessor_execution_id")
        and prior.get("event_id") == session.get("predecessor_terminal_event_id")
        and digest(prior) == session.get("predecessor_terminal_sha256")
        and prior.get("device_id") == claim.get("device_id") and prior.get("channel") == claim.get("channel")
        and _terminal_closes_active(prior, auxiliary=True)
        and command_confirmed(prior.get("command_off_receipt"), prior, "OFF")
        and all(t is not None for t in (stopped, claimed, at)) and stopped <= claimed <= at
        and item in related
        and item.get("retired_history_sha256") == _event_digest(sorted(
            [r for r in related if r.get("action") not in {"record_notification_delivery", "record_auxiliary_eligibility", "record_auxiliary_off_outcome", "record_execution_not_dispatched"}],
            key=lambda r:r["event_id"]))
        and len([r for r in related if r.get("action") == "record_execution_not_dispatched"]) == 1)


def _backend_auxiliary_no_send_preimage(rows, identity):
    """Validate the backend's pre-command failure, not controller/physical OFF."""
    from modules.telemetry.rootline_mixer_reservations import _canonical, _body, _IMMUTABLE
    from modules.telemetry.rootline_command_acceptance import command_execution
    from modules.telemetry.rootline_device_registry import get_device_contract
    if any(not isinstance(r, dict) for r in rows):
        return None
    matching = [r for r in rows if r.get("execution_id") == identity]
    if any(r.get("manual_off_active") is True or r.get("manual_isolation_active") is True for r in matching):
        return None
    matching = [r for r in matching if r.get("action") != "record_notification_delivery"]
    selected = {}
    for action in ("claim_auxiliary_before_on", "claim_auxiliary_dispatch", "record_auxiliary_on_outcome"):
        found = [r for r in matching if r.get("action") == action]
        if len(found) != 1:
            return None
        selected[action] = found[0]
    claim = selected["claim_auxiliary_before_on"]
    outcome = selected["record_auxiliary_on_outcome"]
    result = outcome.get("on_outcome")
    contract = get_device_contract(claim.get("auxiliary_device_id")) or {}
    if (claim.get("auxiliary_device_id") not in {"FERTILIZER-MIXER-CH2", "FERTILIZER-INJECTION-CH1"}
            or not command_execution(claim) or claim.get("state") != "claimed"
            or type(claim.get("on_attempts")) is not int or claim["on_attempts"] != 0
            or type(claim.get("channel")) is not int
            or any(claim.get(k) != contract.get(k) for k in ("device_id", "device_type", "channel"))
            or not str(claim.get("provider_capacity_permit") or "").startswith("home_assistant:")
            or not isinstance(result, dict)
            or result.get("provider_command_attempted") is not False
            or result.get("accepted_unambiguous") is not False):
        return None
    ha_unsent = (result.get("status") == "home_assistant_command_not_sent"
        and result.get("provider") == "home_assistant"
        and not set(result) - {"status", "provider", "provider_command_attempted", "accepted_unambiguous", "diagnostic"})
    local_unsent = (result.get("status") in {"shared_fertilizer_pump_busy", "owner_automatic_start_paused",
            "managed_start_ownership_retired", "parent_edge_authority_revoked"}
        and result.get("provider") == "rootline_backend"
        and result.get("no_send_contract") == "rootline_locked_auxiliary_rejection.v1"
        and set(result) == {"status", "provider", "provider_command_attempted", "accepted_unambiguous", "no_send_contract"})
    if not (ha_unsent or local_unsent):
        return None
    immutable = set(_IMMUTABLE) | {"zone_id", "zone_execution_id", "job_id", "job_sha256", "segment_identity",
        "pulse_number", "phase_number", "injector_timing_contract", "provider_capacity_permit"}
    allowed = set(selected) | {"record_auxiliary_eligibility", "claim_auxiliary_off_attempt",
        "record_auxiliary_off_outcome", "contain_auxiliary_device", "record_notification_delivery", "record_execution_not_dispatched"}
    for row in matching:
        if (row.get("action") not in allowed or row.get("command_on_receipt") is not None
                or row.get("manual_off_active") is True or row.get("manual_isolation_active") is True
                or any(k in row and row[k] != claim.get(k) for k in immutable)
                or (not _canonical(row) and (row.get("action") != "contain_auxiliary_device"
                    or row.get("event_id") != _event_id(row["action"],
                        {**_body(row), "action":claim["action"], "event_id":claim["event_id"]})))):
            return None
    attempts = [r.get("attempt") for r in matching if r.get("action") == "claim_auxiliary_off_attempt"]
    if any(type(n) is not int or n < 1 for n in attempts) or len(set(attempts)) != len(attempts):
        return None
    if any(type(r.get("attempt")) is not int or r["attempt"] not in attempts
            for r in matching if r.get("action") == "record_auxiliary_off_outcome"):
        return None
    return claim, outcome


def _backend_no_send_history_digest(rows, identity):
    return _event_digest(sorted([r for r in rows if r.get("execution_id") == identity
        and r.get("action") not in {"record_notification_delivery", "record_auxiliary_eligibility",
            "record_auxiliary_off_outcome", "record_execution_not_dispatched"}], key=lambda r:r["event_id"]))


def _verified_backend_auxiliary_no_send(item, rows):
    proof = _backend_auxiliary_no_send_preimage(rows, item.get("execution_id"))
    if proof is None:
        return False
    claim, outcome = proof
    related = [r for r in rows if r.get("execution_id") == claim["execution_id"]]
    return (item.get("action") == "record_execution_not_dispatched"
        and item.get("event_id") == _event_id("record_execution_not_dispatched", item)
        and item.get("not_dispatched_verified") is True and item.get("shutdown_verified") is False
        and item.get("objective_satisfied") is False and item.get("physical_state") == "Unverified"
        and type(item.get("accounted_mixing_seconds")) is int and item["accounted_mixing_seconds"] == 0
        and all(item.get(k) == v for k, v in _no_send_binding(claim, outcome).items())
        and _time(item.get("retired_at")) is not None and _time(claim.get("claimed_at")) is not None
        and _time(item["retired_at"]) >= _time(claim["claimed_at"])
        and item.get("retired_history_sha256") == _backend_no_send_history_digest(rows, claim["execution_id"])
        and item in related and len([r for r in related if r.get("action") == "record_execution_not_dispatched"]) == 1)


def _no_send_preimage(rows, execution_id):
    local = _local_mixer_no_dispatch_preimage(rows, execution_id)
    if local is not None:
        return local
    matching = [row for row in rows if row.get("execution_id") == execution_id]
    claims = [row for row in matching if row.get("action") in {
        "claim_before_on", "claim_auxiliary_before_on", "claim_borehole_before_on"}]
    outcomes = [row for row in matching if row.get("action") in {
        "record_on_outcome", "record_auxiliary_on_outcome", "record_borehole_on_outcome"}]
    if (len(claims) != 1 or len(outcomes) != 1
            or not isinstance(outcomes[0].get("on_outcome"), dict)
            or (outcomes[0].get("on_outcome") or {}).get("provider_command_attempted") is not False
            or (outcomes[0].get("on_outcome") or {}).get("accepted_unambiguous") is not False
            or any(row.get("action") in {"mark_active", "mark_auxiliary_active", "mark_borehole_active"}
                for row in matching)):
        return None
    claim = claims[0]
    if not claim.get("provider_capacity_permit"):
        return None
    return claim, outcomes[0]


def _verified_not_dispatched(item, rows):
    from datetime import timedelta
    if isinstance(item, dict) and item.get("terminal_contract") == "rootline_backend_auxiliary_no_send.v1":
        return _verified_backend_auxiliary_no_send(item, rows)
    if isinstance(item, dict) and item.get("terminal_contract") == "rootline_local_mixer_no_dispatch.v1":
        return _verified_local_mixer_no_dispatch(item, rows)
    if isinstance(item, dict) and item.get("terminal_contract") == "rootline_controller_no_send.v1":
        proof = _controller_no_send_preimage(rows, item.get("execution_id"))
        if proof is None:
            return False
        claim, outcome = proof
        return (item.get("action") == "record_execution_not_dispatched"
            and item.get("event_id") == _event_id("record_execution_not_dispatched", item)
            and item.get("not_dispatched_verified") is True and item.get("shutdown_verified") is False
            and item.get("claim_sha256") == _event_digest(claim)
            and item.get("outcome_sha256") == _event_digest(outcome)
            and item.get("claim_event_id") == claim.get("event_id")
            and item.get("outcome_event_id") == outcome.get("event_id"))
    if (not isinstance(item, dict) or item.get("action") != "record_execution_not_dispatched"
            or item.get("terminal_contract") != "rootline_proven_no_send.v1"
            or item.get("not_dispatched_verified") is not True
            or item.get("event_id") != _event_id("record_execution_not_dispatched", item)):
        return False
    preimage = _no_send_preimage(rows, item.get("execution_id"))
    if not preimage:
        return False
    claim, outcome = preimage
    evidence = item.get("shutdown_evidence") or {}
    started, observed, finished = map(_time, (item.get("read_started_at"),
        evidence.get("retrieved_at"), item.get("retired_at")))
    device = claim.get("device_id") or ("1002851416" if claim.get("device_key") ==
        "ewelink:ewelink_owner_account:1002851416:1" else None)
    channel = claim.get("channel") or (1 if device == "1002851416" else None)
    return (item.get("claim_event_id") == claim.get("event_id")
        and item.get("claim_sha256") == _event_digest(claim)
        and item.get("outcome_event_id") == outcome.get("event_id")
        and item.get("outcome_sha256") == _event_digest(outcome)
        and evidence.get("authoritative") is True and evidence.get("state") == "OFF"
        and evidence.get("device_id") == device and evidence.get("channel") == channel
        and _sha256_text(evidence.get("evidence_id") or evidence.get("response_digest"))
        and all(at is not None and at.tzinfo is not None for at in (started, observed, finished))
        and started <= observed <= finished and finished-observed <= timedelta(seconds=60))


def _no_send_binding(claim, outcome):
    device = claim.get("device_id") or ("1002851416" if claim.get("device_key") ==
        "ewelink:ewelink_owner_account:1002851416:1" else None)
    return {"execution_id": claim["execution_id"], "device_id": device,
        "channel": claim.get("channel") or (1 if device == "1002851416" else None),
        "claim_event_id": claim["event_id"], "claim_sha256": _event_digest(claim),
        "outcome_event_id": outcome["event_id"], "outcome_sha256": _event_digest(outcome)}


def _controller_no_send_preimage(rows, identity):
    from modules.telemetry.rootline_command_acceptance import command_execution
    preimage = _no_send_preimage(rows, identity)
    if preimage is None:
        return None
    claim, outcome = preimage
    result = outcome.get("on_outcome") or {}
    proof = result.get("controller_response") or {}
    if (not command_execution(claim) or result.get("status") != "controller_not_sent"
            or proof.get("version") != "rootline_controller_command.v1"
            or proof.get("accepted") is not False or proof.get("controller_command_attempted") is not False
            or proof.get("status") != "controller_not_sent" or proof.get("state") != "ON"
            or proof.get("device_id") != claim.get("device_id") or proof.get("channel") != claim.get("channel")
            or proof.get("attempt_id") != identity+":ON"
            or _time(proof.get("issued_at")) is None or _time(proof.get("consumed_at")) is None
            or _time(proof.get("expires_at")) is None
            or not timedelta(0) < _time(proof["expires_at"])-_time(proof["issued_at"]) <= timedelta(seconds=60)
            or not _time(claim["claimed_at"]) <= _time(proof["issued_at"]) <= _time(proof["consumed_at"]) <= _time(proof["expires_at"])
            or any(row.get("action") in {"claim_off_attempt", "claim_auxiliary_off_attempt", "claim_borehole_off_attempt"}
                for row in rows)):
        return None
    return preimage


def _retire_controller_not_sent(body):
    from modules.oom_sakkie.bounded_postgres_read import connect_bounded_rootline_postgres
    with connect_bounded_rootline_postgres(database_url=os.environ.get("DATABASE_URL"),
            read_only=False, read_committed=True) as connection, connection.cursor() as cursor:
        cursor.execute("select pg_advisory_xact_lock(%s)", (1874320911,))
        cursor.execute("select pg_advisory_xact_lock(%s)", (1874320912,))
        rows = _managed_edge_rows(cursor, body.get("execution_id"))
        existing = next((row for row in rows if _verified_not_dispatched(row, rows)), None)
        if existing:
            return {"success": True, "created": False, "execution": existing}
        backend = _backend_auxiliary_no_send_preimage(rows, body.get("execution_id"))
        if backend is not None:
            claim, outcome = backend
            cursor.execute("select clock_timestamp()")
            now = cursor.fetchone()[0]
            retired = {**claim, **_no_send_binding(claim, outcome), "state":"NotDispatched",
                "terminal_contract":"rootline_backend_auxiliary_no_send.v1", "not_dispatched_verified":True,
                "shutdown_verified":False, "physical_state":"Unverified", "objective_satisfied":False,
                "accounted_mixing_seconds":0, "retired_at":now.isoformat(),
                "retired_history_sha256":_backend_no_send_history_digest(rows, claim["execution_id"])}
            retired = _stored_event_body("record_execution_not_dispatched", retired,
                _event_id("record_execution_not_dispatched", retired))
            if not _verified_backend_auxiliary_no_send(retired, rows+[retired]):
                return {"success":False,"created":False,"status":"backend_no_send_binding_unproven"}
            saved = _insert_managed_event(cursor, "record_execution_not_dispatched", retired)
            return {**saved, "execution":retired}
        preimage = _controller_no_send_preimage(rows, body.get("execution_id"))
        local = _local_mixer_no_dispatch_preimage(rows, body.get("execution_id")) if preimage is None else None
        if local is not None:
            from modules.telemetry.rootline_mixer_reservations import closed_command_session, closed_recovered_command_session
            claim, outcome = local
            session = claim.get("mixer_session")
            if not isinstance(session, dict):
                return {"success":False,"created":False,"status":"local_no_dispatch_session_unproven"}
            prior_rows = _managed_edge_rows(cursor, session.get("predecessor_execution_id"))
            cursor.execute("select clock_timestamp()")
            now = cursor.fetchone()[0]
            closed = closed_command_session(prior_rows, now=now) or closed_recovered_command_session(prior_rows, now=now)
            if closed is None:
                return {"success":False,"created":False,"status":"local_no_dispatch_prior_off_unproven"}
            retired = {**claim, **_no_send_binding(claim, outcome), "state":"NotDispatched",
                "terminal_contract":"rootline_local_mixer_no_dispatch.v1", "not_dispatched_verified":True,
                "shutdown_verified":False,"physical_state":"Unverified","objective_satisfied":False,
                "accounted_mixing_seconds":0,"retired_at":now.isoformat(),
                "prior_confirmed_terminal":closed["terminal"],
                "retired_history_sha256":_event_digest(sorted(
                    [r for r in rows if r.get("action") not in {"record_notification_delivery", "record_auxiliary_eligibility", "record_auxiliary_off_outcome"}],
                    key=lambda r:r["event_id"]))}
            retired["event_id"] = _event_id("record_execution_not_dispatched", retired)
            retired["action"] = "record_execution_not_dispatched"
            if not _verified_local_mixer_no_dispatch(retired, rows+[retired]):
                return {"success":False,"created":False,"status":"local_no_dispatch_binding_unproven"}
            saved = _insert_managed_event(cursor, "record_execution_not_dispatched", retired)
            return {**saved,"execution":_stored_event_body("record_execution_not_dispatched",retired,saved["event_id"])}
        if preimage is None:
            return {"success": False, "created": False, "status": "controller_no_send_unproven"}
        claim, outcome = preimage
        cursor.execute("select clock_timestamp()")
        now = cursor.fetchone()[0]
        retired = {**claim, **_no_send_binding(claim, outcome), "state": "NotDispatched",
            "terminal_contract": "rootline_controller_no_send.v1", "not_dispatched_verified": True,
            "shutdown_verified": False, "physical_state": "Unverified", "objective_satisfied": False,
            "retired_at": now.isoformat()}
        saved = _insert_managed_event(cursor, "record_execution_not_dispatched", retired)
        return {**saved, "execution": _stored_event_body("record_execution_not_dispatched", retired, saved["event_id"])}


def _no_send_pending(stage, reason, *, status="no_send_off_proof_pending", unknown=False):
    return {"success": False, "created": False, "status": status,
        "no_send_stage": stage, "no_send_reason": reason,
        # This existing scheduler projection retains the precise sanitized code.
        "error_type": "no_send_" + stage + "_" + reason,
        **({"effects_unknown": True} if unknown else {})}


def _no_send_exception(exc, stage):
    from modules.telemetry.rootline_ewelink_readback import no_send_failure
    safe = no_send_failure(exc, stage)
    return _no_send_pending(safe.stage, safe.reason, unknown=stage == "terminal_commit")


def _retire_not_dispatched_execution(body):
    """Prepare identity only, then prove fresh OFF against the exact locked preimage."""
    from modules.oom_sakkie.bounded_postgres_read import connect_bounded_rootline_postgres
    from modules.telemetry.rootline_cycle_budget import cycle_budget, work_deadline, on_deadline
    from modules.telemetry.rootline_ewelink_request_budget import execution_duty
    identity = str(body.get("execution_id") or "")
    if not identity or not callable(body.get("read_final_off")):
        return _no_send_pending("preimage", "reader_or_identity_missing")
    prepare = body.get("prepare_final_off")
    if not callable(prepare):
        return _retire_no_send_locked(body)
    # Mandatory OFF retains its own safety rail. Optional no-send preparation
    # still inherits the original automatic cycle's deadline while it is masked.
    parent = work_deadline() if work_deadline() is not None else on_deadline()
    stage = "preliminary_preimage"
    try:
        with cycle_budget(deadline=parent) if parent is not None else nullcontext():
            with connect_bounded_rootline_postgres(database_url=os.environ.get("DATABASE_URL"),
                    read_only=True) as connection, connection.cursor() as cursor:
                rows = _managed_edge_rows(cursor, identity)
            existing = next((row for row in rows if _verified_not_dispatched(row, rows)), None)
            if existing:
                return {"success": True, "created": False, "execution": existing,
                    "status": "execution_not_dispatched"}
            preimage = _no_send_preimage(rows, identity)
            if not preimage:
                return _no_send_pending("preimage", "unproven", status="no_send_preimage_unproven")
            claim, outcome = preimage
            binding = _no_send_binding(claim, outcome)
            stage = "preparation"
            with execution_duty(claim), prepare(binding) as prepared:
                result = _retire_no_send_locked(body, prepared=prepared, expected=binding)
                # The helper returns only AFTER its connection context has
                # acknowledged commit. Unknown commits never reach housekeeping.
                if result.get("success") is True and result.get("created") is True:
                    result["cleanup_status"] = prepared.after_commit(result["execution"])
                return result
    except Exception as exc:
        return _no_send_exception(exc, stage)


def _retire_no_send_locked(body, *, prepared=None, expected=None):
    from modules.oom_sakkie.bounded_postgres_read import connect_bounded_rootline_postgres
    from modules.telemetry.rootline_ewelink_request_budget import execution_duty
    from modules.telemetry.rootline_cycle_budget import cycle_budget
    identity = str(body["execution_id"])
    stage = "hardware_lock"
    try:
        with connect_bounded_rootline_postgres(database_url=os.environ.get("DATABASE_URL"),
                read_only=False, reuse_local_settings=prepared is not None,
                read_committed=True) as connection, connection.cursor() as cursor:
            cursor.execute("select pg_advisory_xact_lock(%s)", (1874320911,))
            cursor.execute("select pg_advisory_xact_lock(%s)", (1874320912,))
            stage = "locked_preimage"
            rows = _managed_edge_rows(cursor, identity)
            existing = next((row for row in rows if _verified_not_dispatched(row, rows)), None)
            if existing:
                return {"success": True, "created": False, "execution": existing,
                    "status": "execution_not_dispatched"}
            preimage = _no_send_preimage(rows, identity)
            if not preimage:
                return _no_send_pending("preimage", "unproven", status="no_send_preimage_unproven")
            claim, outcome = preimage
            binding = _no_send_binding(claim, outcome)
            if expected is not None and binding != expected:
                return _no_send_pending("preimage", "changed_during_preparation")
            started = connection.execute("select clock_timestamp()").fetchone()[0]
            deadline = started+timedelta(seconds=8)
            final_deadline = time.monotonic()+max(0,
                (deadline-datetime.now(timezone.utc)).total_seconds())
            # The same read bound governs final revalidation and admission of
            # the deterministic terminal write. Commit acknowledgement may
            # remain uncertain after an already-admitted in-flight write.
            with cycle_budget(deadline=final_deadline):
                stage = "final_read"
                try:
                    with execution_duty(claim, deadline=deadline):
                        evidence = (prepared.read_locked(binding=binding, connection=connection,
                            deadline=deadline) if prepared is not None else body["read_final_off"]())
                except Exception as exc:
                    return _no_send_exception(exc, stage)
                stage = "final_preimage"
                rows = _managed_edge_rows(cursor, identity)
                current = _no_send_preimage(rows, identity)
                if current is None or _no_send_binding(*current) != binding:
                    return _no_send_pending("preimage", "changed_during_final_read")
                finished = connection.execute("select clock_timestamp()").fetchone()[0]
                retired = {**claim, "state": "NotDispatched", "terminal_contract": "rootline_proven_no_send.v1",
                    "not_dispatched_verified": True, "shutdown_verified": True,
                    "objective_satisfied": False, "claim_event_id": claim["event_id"],
                    "claim_sha256": binding["claim_sha256"], "outcome_event_id": outcome["event_id"],
                    "outcome_sha256": binding["outcome_sha256"], "shutdown_evidence": evidence,
                    "read_started_at": started.isoformat(), "retired_at": finished.isoformat()}
                retired = _stored_event_body("record_execution_not_dispatched", retired,
                    _event_id("record_execution_not_dispatched", retired))
                if not _verified_not_dispatched(retired, rows):
                    return _no_send_pending("final_proof", "unproven")
                stage = "terminal_insert"
                result = _insert_managed_event(cursor, "record_execution_not_dispatched", retired)
                if result.get("created") is not True:
                    actual = _managed_edge_rows(cursor, identity)
                    existing = next((row for row in actual if _verified_not_dispatched(row, actual)), None)
                    if existing is None:
                        return _no_send_pending("terminal_insert", "conflicting_identity")
                    retired = existing
                stage = "terminal_commit"
                return {**result, "execution": retired, "status": "execution_not_dispatched"}
    except Exception as exc:
        return _no_send_exception(exc, stage)


def _not_dispatched_ids(cursor):
    """Verify stored terminal markers against their actual canonical preimages."""
    cursor.execute("""select review_json->'rootline_execution'
        from public.sam_live_stock_conversation_review_events
        where event_source=%s
          and review_json->'rootline_execution'->>'action'='record_execution_not_dispatched'""",
        (EVENT_SOURCE,))
    terminals = [row[0] for row in cursor.fetchall()]
    identities = [row.get("execution_id") for row in terminals if isinstance(row, dict)]
    if not identities:
        return []
    cursor.execute("""select review_json->'rootline_execution'
        from public.sam_live_stock_conversation_review_events
        where event_source=%s and chatwoot_conversation_id=any(%s)""", (EVENT_SOURCE, identities))
    events = [row[0] for row in cursor.fetchall()]
    return [row["execution_id"] for row in terminals if _verified_not_dispatched(row, events)]


def _automatic_eskom_off_allowed(connection, body):
    if body.get("automatic_off_only") is not True:
        return True
    from modules.telemetry.rootline_owner_controls import read_owner_controls, pending_owner_request
    current = connection.execute("select clock_timestamp()").fetchone()[0]
    controls = read_owner_controls(connection, now=current)
    return (body.get("desired_state") == "OFF" and not body.get("owner_request_id")
        and controls["devices"]["eskom"]["mode"] == "automatic"
        and pending_owner_request(controls, "eskom", current) is None)


def _claim_eskom_command(body):
    """Consume one grid transition; an unresolved claim forbids another one."""
    from modules.oom_sakkie.bounded_postgres_read import connect_bounded_rootline_postgres
    key=str(body.get("device_key") or ""); device=str(body.get("device_id") or "")
    decision=body.get("decision") or {}; previous=body.get("previous_readback") or {}
    if (key != "ifttt_smartlife:smartlife_owner_account:"+device+":1"
            or not device or body.get("desired_state") not in {"ON","OFF"}
            or decision.get("eskom_fresh") is not True
            or decision.get("eskom_requested_state") != body.get("desired_state")
            or previous.get("authoritative") is not True or previous.get("device_id") != device
            or previous.get("state") == body.get("desired_state")):
        return {"success":False,"created":False,"status":"eskom_claim_invalid"}
    with connect_bounded_rootline_postgres(database_url=os.environ.get("DATABASE_URL"),
            read_only=False, read_committed=True) as connection, connection.cursor() as cursor:
        cursor.execute("select pg_advisory_xact_lock(%s)",(1874320914,))
        cursor.execute("""select 1 from app_private.rootline_device_registry r
            where r.device_key=%s and r.evidence_digest=%s
              and r.commissioning_stage='standing_active' and not r.authority_revoked
              and exists(select 1 from app_private.rootline_standing_authorities a
                where a.standing_authority_id=r.standing_authority_id
                  and a.version=r.standing_authority_version and a.active and not a.revoked
                  and not exists(select 1 from app_private.rootline_authority_events e
                    where e.standing_authority_id=a.standing_authority_id and e.version=a.version
                      and e.event_type in ('revoked','superseded')))""",(key,body.get("baseline_sha256")))
        if not cursor.fetchone():
            return {"success":True,"created":False,"status":"eskom_canonical_authority_changed"}
        pending_query = """select 1 from public.sam_live_stock_conversation_review_events c
            where c.event_source=%s and c.review_json->'rootline_execution'->>'device_key'=%s
              and c.review_json->'rootline_execution'->>'action'='claim_eskom_before_command'
              and not exists(select 1 from public.sam_live_stock_conversation_review_events t
                where t.event_source=%s and t.review_json->'rootline_execution'->>'action'='record_eskom_completed'
                  and t.review_json->'rootline_execution'->>'execution_id'=c.review_json->'rootline_execution'->>'execution_id')
            limit 1"""
        if EVENT_SOURCE == "rootline_irrigation_execution":
            pending_query = pending_query.replace("where c.event_source=%s", "where c.event_source=%s and c.event_source='rootline_irrigation_execution'").replace("where t.event_source=%s", "where t.event_source=%s and t.event_source='rootline_irrigation_execution'")
        cursor.execute(pending_query,(EVENT_SOURCE,key,EVENT_SOURCE))
        if cursor.fetchone():
            return {"success":True,"created":False,"status":"eskom_pending_command"}
        latest_query = """select review_json->'rootline_execution'->>'execution_id'
            from public.sam_live_stock_conversation_review_events
            where event_source=%s and review_json->'rootline_execution'->>'device_key'=%s
              and review_json->'rootline_execution'->>'action'='record_eskom_completed'
            order by created_at desc,review_event_id desc limit 1"""
        if EVENT_SOURCE == "rootline_irrigation_execution":
            latest_query = latest_query.replace("where event_source=%s", "where event_source=%s and event_source='rootline_irrigation_execution'")
        cursor.execute(latest_query,(EVENT_SOURCE,key))
        latest=cursor.fetchone()
        if (latest[0] if latest else None)!=body.get("expected_transition_id"):
            return {"success":True,"created":False,"status":"eskom_observation_version_changed"}
        event_id=_event_id("claim_eskom_before_command",body)
        from modules.telemetry.rootline_owner_controls import bind_owner_start
        if not _automatic_eskom_off_allowed(connection, body) or not bind_owner_start(cursor, "ESKOM-GRID", body):
            return {"success":True,"created":False,"status":"owner_eskom_command_held"}
        cursor.execute("""insert into public.sam_live_stock_conversation_review_events
            (review_event_id,chatwoot_conversation_id,source_agent,event_source,recommended_action,review_json)
            values(%s,%s,'rootline_backend',%s,'claim_eskom_before_command',%s::jsonb)
            on conflict(review_event_id) do nothing""",(event_id,body["execution_id"],EVENT_SOURCE,
                json.dumps({"rootline_execution":_stored_event_body("claim_eskom_before_command",body,event_id)},
                    sort_keys=True,separators=(",",":"),default=str)))
        return {"success":True,"created":cursor.rowcount==1}


def _eskom_locked_events(connection, body):
    connection.execute("select pg_advisory_xact_lock(%s)",(1874320914,))
    query = (_ESKOM_LOCKED_HISTORY_SQL if EVENT_SOURCE == "rootline_irrigation_execution" else
        """select review_json->'rootline_execution'
        from public.sam_live_stock_conversation_review_events
        where event_source=%s and review_json->'rootline_execution'->>'device_key'=%s
        order by created_at,review_event_id""")
    return [row[0] for row in connection.execute(query,(EVENT_SOURCE,body.get("device_key"))).fetchall()]


def _dispatch_eskom_command_edge(body):
    """Keep the exclusive transition fence until the provider has returned.

    The claim committed earlier is never undone. If this transaction loses its
    outcome, no later tick may resend or complete that unresolved claim.
    """
    from modules.oom_sakkie.bounded_postgres_read import connect_bounded_rootline_postgres
    from modules.telemetry.rootline_energy_policy import managed_energy_decision
    from modules.telemetry.rootline_owner_controls import owner_start_allowed
    from datetime import datetime, timedelta
    body=dict(body); dispatch=body.pop("dispatch",None)
    if not callable(dispatch):
        return {"success":False,"dispatched":False}
    # Commit a single-use dispatch reservation before entering the provider
    # transaction. An interrupted sender cannot reopen its edge on rollback.
    with connect_bounded_rootline_postgres(database_url=os.environ.get("DATABASE_URL"),
            read_only=False, read_committed=True) as connection:
        rows=_eskom_locked_events(connection,body)
        if not _automatic_eskom_off_allowed(connection, body) or not owner_start_allowed(connection, "ESKOM-GRID", execution=body):
            return {"success":False,"dispatched":False,"status":"owner_eskom_automation_paused"}
        matching=[row for row in rows if row.get("execution_id")==body.get("execution_id")]
        if (not any(row.get("action")=="claim_eskom_before_command" for row in matching)
                or any(row.get("action") in {"claim_eskom_dispatch","record_eskom_command_outcome",
                    "record_eskom_completed"} for row in matching)):
            return {"success":False,"dispatched":False,"status":"eskom_dispatch_already_consumed"}
        _write_terminal_review(connection,"claim_eskom_dispatch",{
            "execution_id":body.get("execution_id"),"device_key":body.get("device_key")})
    with connect_bounded_rootline_postgres(database_url=os.environ.get("DATABASE_URL"),
            read_only=False, read_committed=True) as connection:
        rows=_eskom_locked_events(connection,body)
        if not _automatic_eskom_off_allowed(connection, body) or not owner_start_allowed(connection, "ESKOM-GRID", execution=body):
            return {"success":False,"dispatched":False,"status":"owner_eskom_automation_paused"}
        matching=[row for row in rows if row.get("execution_id")==body.get("execution_id")]
        claim=next((row for row in matching if row.get("action")=="claim_eskom_before_command"),None)
        if (claim is None or any(row.get("action") in {"record_eskom_command_outcome",
                "record_eskom_completed"} for row in matching)
                or any(claim.get(key)!=value for key,value in body.items())):
            return {"success":False,"dispatched":False,"status":"eskom_edge_claim_changed"}
        current=connection.execute("select clock_timestamp()").fetchone()[0]
        from modules.telemetry.rootline_owner_controls import read_owner_controls, owner_request_for_execution
        controls = read_owner_controls(connection, now=current)
        owner_request = owner_request_for_execution(controls, "eskom", body.get("execution_id"), current)
        decision=managed_energy_decision(body.get("power_evidence"),now=current,
            owner_controls=controls, owner_request=owner_request)
        try:
            observed=datetime.fromisoformat(body["previous_readback"]["retrieved_at"].replace("Z","+00:00"))
            fresh=timedelta(0)<=current-observed<=timedelta(minutes=2)
        except (KeyError,TypeError,ValueError): fresh=False
        if not fresh or not decision["eskom_fresh"] or decision["eskom_requested_state"]!=body.get("desired_state"):
            return {"success":False,"dispatched":False,"status":"eskom_edge_evidence_stale"}
        authority=connection.execute("""select 1 from app_private.rootline_device_registry r
            where r.device_key=%s and r.evidence_digest=%s
              and r.commissioning_stage='standing_active' and not r.authority_revoked
              and exists(select 1 from app_private.rootline_standing_authorities a
                where a.standing_authority_id=r.standing_authority_id
                  and a.version=r.standing_authority_version and a.active and not a.revoked
                  and not exists(select 1 from app_private.rootline_authority_events e
                    where e.standing_authority_id=a.standing_authority_id and e.version=a.version
                      and e.event_type in ('revoked','superseded')))""",
            (body.get("device_key"),body.get("baseline_sha256"))).fetchone()
        if not authority:
            return {"success":False,"dispatched":False,"status":"eskom_edge_authority_changed"}
        outcome=dispatch()
        returned_at=connection.execute("select clock_timestamp()").fetchone()[0]
        saved=_write_terminal_review(connection,"record_eskom_command_outcome",{
            **body,"outcome":outcome,"dispatch_returned_at":returned_at.isoformat()})
        return {**saved,"dispatched":outcome.get("command_not_sent") is not True}


def _complete_eskom_command(body):
    from modules.oom_sakkie.bounded_postgres_read import connect_bounded_rootline_postgres
    from datetime import datetime, timedelta
    with connect_bounded_rootline_postgres(database_url=os.environ.get("DATABASE_URL"),
            read_only=False) as connection:
        rows=_eskom_locked_events(connection,body)
        matching=[row for row in rows if row.get("execution_id")==body.get("execution_id")]
        claim=next((row for row in matching if row.get("action")=="claim_eskom_before_command"),None)
        outcome=next((row for row in matching if row.get("action")=="record_eskom_command_outcome"),None)
        readback=body.get("readback") or {}
        try:
            observed=datetime.fromisoformat(readback["retrieved_at"].replace("Z","+00:00"))
            returned=datetime.fromisoformat(outcome["dispatch_returned_at"].replace("Z","+00:00"))
            current=connection.execute("select clock_timestamp()").fetchone()[0]
            current_after_sender=returned<=observed<=current and current-observed<=timedelta(minutes=2)
        except (KeyError,TypeError,ValueError): current_after_sender=False
        if (not claim or not outcome or (outcome.get("outcome") or {}).get("command_not_sent") is True
                or not current_after_sender
                or readback.get("authoritative") is not True or readback.get("device_id")!=claim.get("device_id")
                or readback.get("state")!=claim.get("desired_state")):
            return {"success":False,"created":False,"status":"eskom_sender_outcome_unproven"}
        return _write_terminal_review(connection,"record_eskom_completed",body)


def _claim_irrigation_output(body):
    """Atomically serialize irrigation and consume one governed output authority."""
    from modules.oom_sakkie.bounded_postgres_read import connect_bounded_rootline_postgres
    execution_id = str(body["execution_id"])
    consumption_key = str(body.get("consumption_key") or "").strip()
    zone_id = str(body.get("zone_id") or "").strip()
    operating_date = str(body.get("operating_date") or "").strip()
    eligibility_id = str(body.get("eligibility_id") or "").strip()
    eligibility_sha256 = str(body.get("eligibility_sha256") or "").strip()
    try:
        from modules.telemetry.rootline_device_registry import commissioned_irrigation_contract
        commissioned_irrigation_contract(zone_id)
    except ValueError:
        return {"success": False, "created": False,
                "status": "irrigation_output_not_commissioned"}
    if (not consumption_key or not _valid_iso_date(operating_date) or not eligibility_id
            or len(eligibility_sha256) != 64):
        return {"success": False, "created": False,
                "status": "daily_dispatch_identity_incomplete"}
    event_id = _event_id("claim_before_on", body)
    with connect_bounded_rootline_postgres(database_url=os.environ.get("DATABASE_URL"),
                                           read_only=False, read_committed=True) as connection:
        with connection.cursor() as cursor:
            cursor.execute("select pg_advisory_xact_lock(%s)", (1874320911,))
            if _a_commissioning_unresolved(connection):
                return {"success": True, "created": False, "status": "a_commissioning_unresolved"}
            retired_no_send = _not_dispatched_ids(cursor)
            cursor.execute("""select 1 from public.sam_live_stock_conversation_review_events
                where review_event_id=%s""", (event_id,))
            if cursor.fetchone():
                return {"success": True, "created": False, "status": "execution_replay"}
            if body.get("job_id"):
                cursor.execute("""select review_json->'rootline_execution'->>'resolution'
                    from public.sam_live_stock_conversation_review_events
                    where event_source=%s
                      and review_json->'rootline_execution'->>'job_id'=%s
                      and review_json->'rootline_execution'->>'action'='record_job_resolution'
                      and (review_json->'rootline_execution'->>'resolution'='Cancelled'
                          or (review_json->'rootline_execution'->>'resolution'='Deferred'
                              and review_json->'rootline_execution'->>'terminal'='true'))
                    limit 1""", (EVENT_SOURCE, str(body["job_id"])))
                resolution = cursor.fetchone()
                if resolution:
                    return {"success": True, "created": False,
                        "status": "parent_job_cancelled" if resolution[0] == "Cancelled" else "parent_job_deferred"}
            cursor.execute("""select 1
                from public.sam_live_stock_conversation_review_events
                where event_source=%s
                  and review_json->'rootline_execution'->>'action'='claim_before_on'
                  and review_json->'rootline_execution'->>'consumption_key'=%s
                  and not (review_json->'rootline_execution'->>'execution_id'=any(%s))
                limit 1""", (EVENT_SOURCE, consumption_key, retired_no_send))
            if cursor.fetchone():
                return {"success": True, "created": False,
                        "status": "eligibility_already_consumed"}
            blocked = _daily_dispatch_blocker(cursor, execution_id=execution_id,
                eligibility_id=eligibility_id, eligibility_sha256=eligibility_sha256,
                zone_id=zone_id, operating_date=operating_date,
                job_id=str(body.get("job_id") or ""),
                segment_number=int(body.get("segment_number") or 0), claim_body=body)
            if blocked:
                return {"success": True, "created": False, "status": blocked}
            cursor.execute(f"""select 1
                from public.sam_live_stock_conversation_review_events claim
                where claim.event_source=%s
                  and not (claim.review_json->'rootline_execution'->>'execution_id'=any(%s))
                  and claim.review_json->'rootline_execution'->>'action'
                      in ('claim_before_on')
                  and not exists (
                    select 1 from public.sam_live_stock_conversation_review_events terminal
                    where terminal.event_source=%s
                      and terminal.review_json->'rootline_execution'->>'execution_id'=
                          claim.review_json->'rootline_execution'->>'execution_id'
                      and ((claim.review_json->'rootline_execution'->>'action'='claim_before_on'
                        and (terminal.review_json->'rootline_execution'->>'action'='record_completed'
                          or (terminal.review_json->'rootline_execution'->>'action'
                                in ('contain_zone','record_ambiguous_shutdown','record_claim_recovery')
                              and terminal.review_json->'rootline_execution'->>'shutdown_verified'='true')))
                        or (claim.review_json->'rootline_execution'->>'action'='claim_borehole_before_on'
                          and terminal.review_json->'rootline_execution'->>'action'='record_borehole_completed'
                          and terminal.review_json->'rootline_execution'->>'shutdown_verified'='true'
                          and length(btrim(coalesce(terminal.review_json->'rootline_execution'->'canonical_completion_evidence'->>'evidence_id',''),{_EVIDENCE_ID_TRIM_SQL}))>0
                          and terminal.review_json->'rootline_execution'->'canonical_completion_evidence'->>'execution_id'=
                            terminal.review_json->'rootline_execution'->>'execution_id'
                          and terminal.review_json->'rootline_execution'->'canonical_completion_evidence'->>'final_state'='OFF'
                          and length(btrim(coalesce(terminal.review_json->'rootline_execution'->'provider_final_off_evidence'->>'evidence_id',''),{_EVIDENCE_ID_TRIM_SQL}))>0
                          and terminal.review_json->'rootline_execution'->'provider_final_off_evidence'->>'execution_id'=
                            terminal.review_json->'rootline_execution'->>'execution_id'
                          and terminal.review_json->'rootline_execution'->'provider_final_off_evidence'->>'authoritative'='true'
                          and terminal.review_json->'rootline_execution'->'provider_final_off_evidence'->>'state'='OFF'
                          and length(btrim(coalesce(terminal.review_json->'rootline_execution'->'physical_completion_evidence'->>'evidence_id',''),{_EVIDENCE_ID_TRIM_SQL}))>0
                          and terminal.review_json->'rootline_execution'->'physical_completion_evidence'->>'execution_id'=
                            terminal.review_json->'rootline_execution'->>'execution_id'
                          and btrim(terminal.review_json->'rootline_execution'->'canonical_completion_evidence'->>'evidence_id',{_EVIDENCE_ID_TRIM_SQL}) <>
                            btrim(terminal.review_json->'rootline_execution'->'provider_final_off_evidence'->>'evidence_id',{_EVIDENCE_ID_TRIM_SQL})
                          and btrim(terminal.review_json->'rootline_execution'->'canonical_completion_evidence'->>'evidence_id',{_EVIDENCE_ID_TRIM_SQL}) <>
                            btrim(terminal.review_json->'rootline_execution'->'physical_completion_evidence'->>'evidence_id',{_EVIDENCE_ID_TRIM_SQL})
                          and btrim(terminal.review_json->'rootline_execution'->'provider_final_off_evidence'->>'evidence_id',{_EVIDENCE_ID_TRIM_SQL}) <>
                            btrim(terminal.review_json->'rootline_execution'->'physical_completion_evidence'->>'evidence_id',{_EVIDENCE_ID_TRIM_SQL})
                          and terminal.review_json->'rootline_execution'->'physical_completion_evidence'->>'pump_stopped'='true'
                          and terminal.review_json->'rootline_execution'->'physical_completion_evidence'->>'water_flow_stopped'='true')))
                limit 1""", (EVENT_SOURCE, retired_no_send, EVENT_SOURCE))
            if cursor.fetchone():
                return {"success": True, "created": False, "status": "controller_active"}
            from modules.telemetry.rootline_owner_controls import bind_owner_start
            if not bind_owner_start(cursor, zone_id, body):
                return {"success":True,"created":False,"status":"owner_irrigation_start_held"}
            cursor.execute("""insert into public.sam_live_stock_conversation_review_events
                (review_event_id, chatwoot_conversation_id, source_agent, event_source,
                 recommended_action, review_json)
                values (%s,%s,'rootline_backend',%s,'claim_before_on',%s::jsonb)
                on conflict (review_event_id) do nothing""",
                (event_id, execution_id, EVENT_SOURCE, json.dumps({
                    "rootline_execution": {"action": "claim_before_on",
                                           "event_id": event_id, **body}},
                    sort_keys=True, separators=(",", ":"), default=str)))
            return {"success": True, "created": cursor.rowcount == 1,
                    "status": "claimed" if cursor.rowcount == 1 else "execution_replay"}


def _daily_dispatch_blocker(cursor, *, execution_id, eligibility_id,
                            eligibility_sha256, zone_id, operating_date,
                            job_id="", segment_number=0, claim_body=None):
    """Evaluate signed authority, completion and accepted-ON under caller's lock."""
    cursor.execute("""select review_json->'rootline_execution' from public.sam_live_stock_conversation_review_events
        where event_source=%s
          and review_json->'rootline_execution'->>'action'='record_eligibility'
          and review_json->'rootline_execution'->>'execution_id'=%s
          and review_json->'rootline_execution'->>'eligibility_id'=%s
          and review_json->'rootline_execution'->>'eligibility_sha256'=%s
          and review_json->'rootline_execution'->>'operating_date'=%s
          and review_json->'rootline_execution'->>'zone_id'=%s
          and (%s <= 1 or review_json->'rootline_execution'->>'predecessor_off_rearm_verified'='true')
          limit 1""",
        (EVENT_SOURCE, execution_id, eligibility_id, eligibility_sha256,
         operating_date, zone_id, segment_number))
    eligibility_row = cursor.fetchone()
    if not eligibility_row:
        return "canonical_eligibility_unproven"
    canonical = eligibility_row[0] if isinstance(eligibility_row[0], dict) else {}
    if (claim_body or {}).get("stop_mode") == "scheduled" or canonical.get("stop_mode") == "scheduled":
        cursor.execute("select clock_timestamp()")
        if not _scheduled_irrigation_claim_valid(claim_body or {}, canonical, cursor.fetchone()[0]):
            return "canonical_scheduled_claim_unproven"
    if segment_number > 1:
        if not job_id:
            return "job_identity_incomplete"
        cursor.execute("""select 1 from public.sam_live_stock_conversation_review_events
            where event_source=%s
              and review_json->'rootline_execution'->>'action'='record_completed'
              and review_json->'rootline_execution'->>'job_id'=%s
              and (review_json->'rootline_execution'->>'segment_number')::int=%s
              and review_json->'rootline_execution'->>'shutdown_verified'='true'
            limit 1""", (EVENT_SOURCE, job_id, segment_number-1))
        if not cursor.fetchone():
            return "prior_segment_off_rearm_unproven"
        retired_no_send = _not_dispatched_ids(cursor)
        cursor.execute("""select 1 from public.sam_live_stock_conversation_review_events
            where event_source=%s
              and review_json->'rootline_execution'->>'action'='claim_before_on'
              and review_json->'rootline_execution'->>'job_id'=%s
              and (review_json->'rootline_execution'->>'segment_number')::int=%s
              and not (review_json->'rootline_execution'->>'execution_id'=any(%s))
            limit 1""", (EVENT_SOURCE, job_id, segment_number, retired_no_send))
        return "job_segment_already_claimed" if cursor.fetchone() else None
    # Reuse the canonical typed-history verifier rather than approximating its
    # digest, evidence, cutoff, runtime and replay rules in SQL. These rows and
    # the database clock are read inside the same advisory-locked transaction.
    cursor.execute("select clock_timestamp()")
    snapshot_cutoff = cursor.fetchone()[0]
    cursor.execute("""select irrigation_event_id,event_at,event_type,zone_id,
        planned_minutes,actual_minutes,details,source_id,actor,created_at
        from public.irrigation_events
        where zone_id=%s or event_type='PLANNING_EPOCH_STARTED'
        order by event_at,irrigation_event_id""", (zone_id,))
    from modules.telemetry.rootline_irrigation_history import project_canonical_irrigation_history
    history = project_canonical_irrigation_history(
        cursor.fetchall(), snapshot_cutoff=snapshot_cutoff)
    completed_days = history["zones"][zone_id]["verified_completed_days"]
    if operating_date in completed_days:
        return "zone_daily_completion_already_credited"
    cursor.execute("""select 1
        from public.sam_live_stock_conversation_review_events claim
        where claim.event_source=%s
          and claim.review_json->'rootline_execution'->>'action'='claim_before_on'
          and claim.review_json->'rootline_execution'->>'zone_id'=%s
          and claim.review_json->'rootline_execution'->>'operating_date'=%s
          and exists (select 1
            from public.sam_live_stock_conversation_review_events outcome
            where outcome.event_source=%s
              and outcome.review_json->'rootline_execution'->>'action'='record_on_outcome'
              and outcome.review_json->'rootline_execution'->>'execution_id'=
                  claim.review_json->'rootline_execution'->>'execution_id'
              and outcome.review_json->'rootline_execution'->'on_outcome'->>
                  'accepted_unambiguous'='true') limit 1""",
        (EVENT_SOURCE, zone_id, operating_date, EVENT_SOURCE))
    if cursor.fetchone():
        return "zone_daily_on_already_accepted"
    return None


def _valid_iso_date(value):
    from datetime import date
    try:
        return date.fromisoformat(str(value)).isoformat() == str(value)
    except (TypeError, ValueError):
        return False


def _shared_fertilizer_pump_busy(cursor, body):
    """Read the opposite pump duty while the existing command locks are held."""
    pair = {"FERTILIZER-MIXER-CH2": ("FERTILIZER-INJECTION-CH1", 1),
        "FERTILIZER-INJECTION-CH1": ("FERTILIZER-MIXER-CH2", 2)}
    counterpart = pair.get(body.get("auxiliary_device_id"))
    if counterpart is None:
        return False
    identity, channel = counterpart
    containment = _auxiliary_containment_state(cursor, identity)
    cursor.execute("""select event.review_json->'rootline_execution'
        from public.sam_live_stock_conversation_review_events event
        where event.event_source=%s and (jsonb_typeof(event.review_json->'rootline_execution') is distinct from 'object'
          or jsonb_typeof(event.review_json->'rootline_execution'->'action') is distinct from 'string'
          or event.review_json->'rootline_execution'->>'execution_id' in
          (select own.review_json->'rootline_execution'->>'execution_id'
           from public.sam_live_stock_conversation_review_events own
           where own.event_source=%s and
             (own.review_json->'rootline_execution'->>'auxiliary_device_id'=%s
              or (own.review_json->'rootline_execution'->>'device_id'='100204d497'
                  and own.review_json->'rootline_execution'->>'channel'=%s))))
        order by event.created_at,event.review_event_id""", (EVENT_SOURCE, EVENT_SOURCE, identity, str(channel)))
    rows = [row[0] for row in cursor.fetchall()]
    if any(not isinstance(row, dict) or not isinstance(row.get("action"), str)
            or not isinstance(row.get("execution_id"), str) or not row["execution_id"] for row in rows):
        return True
    groups = {}
    for row in rows:
        groups.setdefault(row.get("execution_id"), []).append(row)
    from modules.telemetry.rootline_command_acceptance import command_execution, command_confirmed, terminal_matches_rows
    for history in groups.values():
        if any(row.get("manual_off_active") is True or row.get("manual_isolation_active") is True for row in history):
            return True
        obligations = [row for row in history if row.get("action") in {
            "claim_auxiliary_before_on", "claim_auxiliary_dispatch", "mark_auxiliary_active",
            "record_auxiliary_on_outcome", "claim_auxiliary_off_attempt", "record_auxiliary_off_outcome"}]
        if any(_verified_not_dispatched(row, history)
                or _verified_auxiliary_startup_abort(row, history)
                or _verified_unstarted_auxiliary_reconciliation(row, history) for row in history):
            continue
        held = [row for row in history if row.get("action") == "contain_auxiliary_device"]
        command_hold = bool(held) and any(command_execution(row) for row in history)
        # A later strict command OFF terminal may close an earlier automatic
        # hold. Physical compatibility cannot clear a command-mode hold.
        if held and not command_hold:
            from modules.telemetry.rootline_irrigation_lifecycle import auxiliary_shutdown_unverified
            evidence_ids = {row.get("shutdown_evidence", {}).get("evidence_id")
                for row in history if isinstance(row.get("shutdown_evidence"), dict)}
            conflicts = [row for row in rows if row not in history
                and isinstance(row.get("shutdown_evidence"), dict)
                and row["shutdown_evidence"].get("evidence_id") in evidence_ids]
            if auxiliary_shutdown_unverified(history+conflicts, evidence_cutoff=datetime.now(timezone.utc)):
                return True
            continue
        if not obligations:
            if command_hold:
                return True
            continue
        claims = [row for row in history if row.get("action") == "claim_auxiliary_before_on"]
        if len(claims) != 1:
            return True
        last_obligation = max(index for index, row in enumerate(history) if row in obligations or row in held)
        def closes(row):
            if (history.index(row) <= last_obligation or not _terminal_closes_active(row, auxiliary=True)
                    or not _managed_claim_matches(history, row, _managed_family(borehole=False))):
                return False
            if command_execution(row):
                if command_hold:
                    outcome = history[last_obligation]
                    last_hold = max(index for index, value in enumerate(history) if value in held)
                    if not (outcome.get("action") == "record_auxiliary_off_outcome"
                            and type(outcome.get("attempt")) is int and outcome["attempt"] > 0
                            and (row.get("command_off_receipt") or {}).get("idempotency_key")
                                == str(row.get("execution_id")) + ":OFF:" + str(outcome["attempt"])
                            and outcome.get("outcome") == row.get("command_off_receipt")
                            and any(value.get("action") == "claim_auxiliary_off_attempt"
                                and type(value.get("attempt")) is int
                                and value["attempt"] == outcome.get("attempt")
                                for value in history[last_hold+1:last_obligation])):
                        return False
                return terminal_matches_rows(row, history) and command_confirmed(row.get("command_off_receipt"), row, "OFF")
            if command_hold:
                return False
            from modules.telemetry.rootline_irrigation_lifecycle import controller_readback_time
            from modules.telemetry.rootline_command_acceptance import moment
            stopped = controller_readback_time(row, "shutdown_evidence", "OFF")
            claimed = moment(claims[0].get("claimed_at"))
            return row.get("shutdown_verified") is True and stopped is not None and claimed is not None and stopped >= claimed
        closed = any(closes(row) for row in history)
        if not closed and not command_hold and identity == "FERTILIZER-MIXER-CH2":
            # Previously validated mixer receipts retain their original closure
            # contract; adopting the interlock must not reopen historical duties.
            from modules.telemetry.rootline_mixer_reservations import (
                closed_command_session, closed_recovered_command_session,
                closed_legacy_provider_session, closed_interrupted_command_session)
            at = datetime.now(timezone.utc)
            proof = (closed_command_session(history, now=at)
                or closed_recovered_command_session(history, now=at)
                or closed_legacy_provider_session(history, now=at)
                or closed_interrupted_command_session(history, now=at))
            closed = (proof is not None and history.index(proof["terminal"]) > last_obligation
                and proof["terminal"].get("controller_acceptance_required") is not True)
        if not closed:
            return True
    if containment.get("contained") is True and not any(
            row.get("action") == "contain_auxiliary_device" for row in rows):
        return True  # A missing held history is not proof that the pump is free.
    return False


def _claim_single_auxiliary(body):
    """Atomically consume one auxiliary artifact without blocking its B/C zone."""
    from modules.oom_sakkie.bounded_postgres_read import connect_bounded_rootline_postgres
    execution_id=str(body["execution_id"]);consumption_key=str(body.get("consumption_key") or "")
    auxiliary_id=str(body.get("auxiliary_device_id") or "")
    if not consumption_key or not auxiliary_id:
        return {"success":False,"created":False,"status":"auxiliary_claim_incomplete"}
    event_id=_event_id("claim_auxiliary_before_on",body)
    with connect_bounded_rootline_postgres(database_url=os.environ.get("DATABASE_URL"),
                                           read_only=False,
                                           read_committed=True) as connection:
        with connection.cursor() as cursor:
            cursor.execute("select pg_advisory_xact_lock(%s)",(1874320911,))
            cursor.execute("select pg_advisory_xact_lock(%s)",(1874320912,))
            if _shared_fertilizer_pump_busy(cursor, body):
                return {"success": True, "created": False, "status": "shared_fertilizer_pump_busy"}
            retired_no_send = _not_dispatched_ids(cursor)
            cursor.execute("""select review_json->'rootline_execution'
                from public.sam_live_stock_conversation_review_events
                where event_source=%s
                  and review_json->'rootline_execution'->>'action'='record_auxiliary_eligibility'
                  and review_json->'rootline_execution'->>'eligibility_id'=%s limit 1""",
                (EVENT_SOURCE,body.get("eligibility_id")))
            row=cursor.fetchone()
            canonical=row[0] if row and isinstance(row[0],dict) else {}
            if (body.get("stop_mode")=="scheduled" or canonical.get("stop_mode")=="scheduled"
                    or canonical.get("contract_version")=="rootline_auxiliary_eligibility.v2"):
                cursor.execute("select clock_timestamp()")
                claim_now=cursor.fetchone()[0]
                if not _scheduled_auxiliary_claim_valid(body,canonical,claim_now):
                    return {"success":False,"created":False,"status":"canonical_auxiliary_claim_unproven"}
            if body.get("device_type") == "fertilizer_injection_valve":
                job_id=str(body.get("job_id") or "");job_sha=str(body.get("job_sha256") or "")
                segment=str(body.get("segment_identity") or "");zone=str(body.get("zone_id") or "")
                zone_execution=str(body.get("zone_execution_id") or "")
                if (not job_id.startswith("ROOTLINE-IRRIGATION-JOB-") or len(job_sha)!=64
                        or not segment.startswith("ROOTLINE-JOB-SEGMENT-") or not zone
                        or not zone_execution):
                    return {"success":False,"created":False,
                        "status":"irrigation_job_binding_incomplete"}
                cursor.execute("""select 1 from public.sam_live_stock_conversation_review_events claim
                    where claim.event_source=%s
                      and claim.review_json->'rootline_execution'->>'action'='claim_before_on'
                      and claim.review_json->'rootline_execution'->>'job_id'=%s
                      and claim.review_json->'rootline_execution'->>'job_sha256'=%s
                      and claim.review_json->'rootline_execution'->>'segment_identity'=%s
                      and claim.review_json->'rootline_execution'->>'zone_id'=%s
                      and claim.review_json->'rootline_execution'->>'execution_id'=%s
                      and exists (select 1 from public.sam_live_stock_conversation_review_events active
                        where active.event_source=%s
                          and active.review_json->'rootline_execution'->>'action'='mark_active'
                          and active.review_json->'rootline_execution'->>'execution_id'=
                              claim.review_json->'rootline_execution'->>'execution_id')
                      and not exists (select 1 from public.sam_live_stock_conversation_review_events terminal
                        where terminal.event_source=%s
                          and terminal.review_json->'rootline_execution'->>'execution_id'=
                              claim.review_json->'rootline_execution'->>'execution_id'
                          and terminal.review_json->'rootline_execution'->>'action'
                              in ('record_completed','contain_zone','record_ambiguous_shutdown',
                                  'record_claim_recovery'))
                      and not exists (select 1 from public.sam_live_stock_conversation_review_events stopping
                        where stopping.event_source=%s
                          and stopping.review_json->'rootline_execution'->>'execution_id'=
                              claim.review_json->'rootline_execution'->>'execution_id'
                          and stopping.review_json->'rootline_execution'->>'action'='mark_stopping')
                    limit 1""",(EVENT_SOURCE,job_id,job_sha,segment,zone,zone_execution,
                        EVENT_SOURCE,EVENT_SOURCE,EVENT_SOURCE))
                if not cursor.fetchone():
                    return {"success":True,"created":False,
                        "status":"eligible_irrigation_segment_not_active"}
            cursor.execute("""select 1 from public.sam_live_stock_conversation_review_events
                where event_source=%s and (review_event_id=%s or
                  (review_json->'rootline_execution'->>'action'='claim_auxiliary_before_on'
                   and review_json->'rootline_execution'->>'consumption_key'=%s
                   and not (review_json->'rootline_execution'->>'execution_id'=any(%s)))) limit 1""",
                (EVENT_SOURCE,event_id,consumption_key,retired_no_send))
            if cursor.fetchone():
                return {"success":True,"created":False,"status":"eligibility_already_consumed"}
            # The global and auxiliary locks serialize these budget checks with
            # every new claim. A changed plan cannot purchase a second pulse or
            # refund a mixer reservation after uncertain/failed execution.
            if body.get("device_type") == "fertilizer_injection_valve":
                cursor.execute("""select 1 from public.sam_live_stock_conversation_review_events
                    where event_source=%s
                      and review_json->'rootline_execution'->>'action'='claim_auxiliary_before_on'
                      and review_json->'rootline_execution'->>'zone_execution_id'=%s
                      and review_json->'rootline_execution'->>'pulse_number'=%s
                      and not (review_json->'rootline_execution'->>'execution_id'=any(%s)) limit 1""",
                    (EVENT_SOURCE, str(body.get("zone_execution_id") or ""),
                     str(body.get("pulse_number") or ""), retired_no_send))
                if cursor.fetchone():
                    return {"success":True,"created":False,"status":"pulse_already_claimed"}
            elif body.get("device_type") == "fertilizer_mixer":
                history = _mixer_reservation_rows(cursor)
                from modules.telemetry.rootline_auxiliary_management import mixing_daily_accounting
                from modules.telemetry.rootline_command_acceptance import MODE, moment
                cursor.execute("select clock_timestamp()")
                at = cursor.fetchone()[0]
                account = mixing_daily_accounting(history, now=at)
                if body.get("acceptance_mode") == MODE or body.get("mixer_session") is not None:
                    from modules.telemetry.rootline_mixer_reservations import session_shape
                    current = account
                    session = body.get("mixer_session")
                    claimed = moment(body.get("claimed_at"))
                    from zoneinfo import ZoneInfo
                    midnight = at.astimezone(ZoneInfo("Africa/Johannesburg")).replace(
                        hour=0, minute=0, second=0, microsecond=0)+timedelta(days=1)
                    if (body.get("acceptance_mode") != MODE or claimed is None
                            or not current["session_history_valid"]
                            or not session_shape(session, now=at, duration=body.get("maximum_duration_seconds"))
                            or session != current["mixer_session"]
                            or claimed+timedelta(seconds=body["maximum_duration_seconds"]) > midnight):
                        return {"success":True,"created":False,"status":"mixer_session_history_changed"}
                    addition = 0 if session["kind"] == "continuation" else body["maximum_duration_seconds"]
                    if current["session_reserved_microseconds"] + addition*1_000_000 > 1800*1_000_000:
                        return {"success":True,"created":False,"status":"daily_mixing_budget_unavailable"}
                else:
                    # Legacy physical-mode callers retain conservative full
                    # reservations; they cannot spend a command-mode remainder.
                    addition = body.get("maximum_duration_seconds")
                    if type(addition) is not int or not 0 < addition <= 1800:
                        return {"success":False,"created":False,"status":"daily_mixing_budget_unavailable"}
                if (not account["history_valid"] or account["reserved_seconds"] + addition > 1800
                        or account["sessions"] >= 6):
                    return {"success":True,"created":False,"status":"daily_mixing_budget_unavailable"}
            cursor.execute("""select 1 from public.sam_live_stock_conversation_review_events claim
                where claim.event_source=%s
                  and not (claim.review_json->'rootline_execution'->>'execution_id'=any(%s))
                  and claim.review_json->'rootline_execution'->>'action'='claim_auxiliary_before_on'
                  and (claim.review_json->'rootline_execution'->>'auxiliary_device_id'=%s
                    or (claim.review_json->'rootline_execution'->>'device_id'=%s
                        and claim.review_json->'rootline_execution'->>'channel'=%s))
                  and not exists (select 1 from public.sam_live_stock_conversation_review_events terminal
                    where terminal.event_source=%s
                      and terminal.review_json->'rootline_execution'->>'execution_id'=
                          claim.review_json->'rootline_execution'->>'execution_id'
                      and (terminal.review_json->'rootline_execution'->>'action'
                          in ('record_auxiliary_completed','record_auxiliary_control_pulse_stopped')
                        or (terminal.review_json->'rootline_execution'->>'action'=
                              'contain_auxiliary_device'
                            and terminal.review_json->'rootline_execution'->>
                              'shutdown_verified'='true'))) limit 1""",
                (EVENT_SOURCE,retired_no_send,auxiliary_id,str(body.get("device_id") or ""),
                 str(body.get("channel") or ""),EVENT_SOURCE))
            if cursor.fetchone():
                return {"success":True,"created":False,"status":"auxiliary_active"}
            if _auxiliary_containment_state(cursor, auxiliary_id)["contained"]:
                return {"success":True,"created":False,"status":"auxiliary_contained"}
            from modules.telemetry.rootline_owner_controls import bind_owner_start
            if not bind_owner_start(cursor, auxiliary_id, body):
                return {"success":True,"created":False,"status":"owner_auxiliary_start_held"}
            cursor.execute("""insert into public.sam_live_stock_conversation_review_events
                (review_event_id,chatwoot_conversation_id,source_agent,event_source,
                 recommended_action,review_json)
                values (%s,%s,'rootline_backend',%s,'claim_auxiliary_before_on',%s::jsonb)
                on conflict (review_event_id) do nothing""",(event_id,execution_id,EVENT_SOURCE,
                json.dumps({"rootline_execution":{"action":"claim_auxiliary_before_on",
                    "event_id":event_id,**body}},sort_keys=True,separators=(",",":"),default=str)))
            return {"success":True,"created":cursor.rowcount==1,
                "status":"claimed" if cursor.rowcount==1 else "execution_replay"}


def _mixer_reservation_rows(cursor):
    """Complete mixer histories through the caller's existing locked snapshot.

    Select by any canonical mixer binding, then include sparse dispatch/OFF
    rows by execution identity. No date, action or row limit can hide a claim,
    an ambiguous attempt, or a child from another planning generation.
    """
    # Keep full JSON evidence out of the all-history materialization and sort.
    # jsonb_to_record extracts the binding fields together; non-object bodies
    # have no named binding/identity, just as with the original ->> predicates.
    # Fetch complete selected bodies by their existing primary key in this same
    # statement, preserving the caller's transaction snapshot and row ordering.
    cursor.execute("""with source_events as materialized (
    select events.review_event_id, events.created_at, binding.execution_id,
        (binding.auxiliary_device_id='FERTILIZER-MIXER-CH2'
        or binding.device_type='fertilizer_mixer'
        or (binding.device_id='100204d497' and binding.channel='2')) as mixer_binding
    from public.sam_live_stock_conversation_review_events events
    cross join lateral jsonb_to_record(case
        when jsonb_typeof(events.review_json->'rootline_execution')='object'
        then events.review_json->'rootline_execution' else '{}'::jsonb end)
        as binding(execution_id text, auxiliary_device_id text, device_type text, device_id text, channel text)
    where events.event_source=%s
), mixer_executions as (
    select distinct execution_id from source_events
    where execution_id is not null and mixer_binding
), selected_events as materialized (
    select source_events.review_event_id, source_events.created_at
    from source_events join mixer_executions using (execution_id)
)
select events.review_json->'rootline_execution'
from selected_events join public.sam_live_stock_conversation_review_events events using (review_event_id)
where events.event_source=%s
order by selected_events.created_at, selected_events.review_event_id""", (EVENT_SOURCE, EVENT_SOURCE))
    return [row[0] if isinstance(row[0], dict) else json.loads(row[0]) for row in cursor.fetchall()]


def _claim_borehole_material_load(body, *, adopt=False):
    """Reserve the existing ROOTLINE material-load rail; this issues no command."""
    from modules.oom_sakkie.bounded_postgres_read import connect_bounded_rootline_postgres
    execution_id=str(body.get("execution_id") or "")
    digest=str(body.get("eligibility_sha256") or "")
    key=str(body.get("consumption_key") or "")
    if (not execution_id or len(digest)!=64 or key != "borehole:"+digest
            or body.get("device_key") != "ewelink:ewelink_owner_account:1002851416:1"):
        return {"success":False,"created":False,"status":"borehole_claim_incomplete"}
    action = "mark_borehole_active" if adopt else "claim_borehole_before_on"
    event_id=_event_id(action,body)
    with connect_bounded_rootline_postgres(database_url=os.environ.get("DATABASE_URL"),
                                           read_only=False,
                                           read_committed=True) as connection:
      with connection.cursor() as cursor:
        # The common output lock serializes admission, not operating duration.
        # Only a prior borehole claim conflicts; other devices own their outputs.
        cursor.execute("select pg_advisory_xact_lock(%s)",(1874320911,))
        if adopt:
            cursor.execute("select pg_advisory_xact_lock(%s)",(1874320912,))
        cursor.execute("""select review_json->'rootline_execution'
          from public.sam_live_stock_conversation_review_events
          where event_source=%s and review_json->'rootline_execution'->>'action'='record_borehole_eligibility'
          and review_json->'rootline_execution'->>'execution_id'=%s
          and review_json->'rootline_execution'->>'eligibility_sha256'=%s
          order by created_at desc limit 1""",
          (EVENT_SOURCE,execution_id,digest))
        row=cursor.fetchone()
        canonical=row[0] if row and isinstance(row[0],dict) else None
        immutable=("execution_id","eligibility_sha256","consumption_key","device_key",
          "baseline_sha256","registry_generation","need_sha256","evidence_sha256",
          "requested_seconds","assessed_at","gates","blockers","contract_version",
          "native_fail_stop_seconds","provider_evidence","operation",
          "commissioned_native_fail_stop_seconds","stop_mode","device_id","channel","auxiliary_device_id",
          "condition_evidence", "energy_context", "start_gates", "adoption_interlocks", "acceptance_mode")
        if (not _valid_borehole_eligibility(canonical)
                or not _valid_borehole_eligibility(body)
                or any(body.get(field)!=canonical.get(field) for field in immutable)):
            return {"success":True,"created":False,"status":"canonical_borehole_eligibility_unproven"}
        if body.get("contract_version") == "rootline_borehole_runtime_eligibility.v3":
            from modules.telemetry.rootline_borehole_commissioning import _borehole_provider_configuration
            cursor.execute("select clock_timestamp()")
            now = cursor.fetchone()[0]
            claimed = _time(body.get("claimed_at"))
            deadline = _time(body.get("primary_stop_deadline"))
            native_deadline = _time(body.get("native_fail_stop_deadline"))
            if (not _borehole_provider_configuration(body.get("provider_evidence"), now=now)
                    or claimed is None or not timedelta(0) <= now-claimed <= timedelta(seconds=30)
                    or deadline != claimed+timedelta(seconds=body["requested_seconds"])
                    or native_deadline != claimed+timedelta(seconds=body["native_fail_stop_seconds"])
                    or deadline <= now
                    or body.get("operation") != ("adopt_observed_on" if adopt else "command_off_to_on")):
                return {"success":False,"created":False,"status":"borehole_current_observation_unproven"}
        elif body.get("contract_version") == "rootline_borehole_runtime_eligibility.v5":
            from modules.telemetry.rootline_borehole_commissioning import (
                _continuous_borehole_off, _continuous_borehole_on, _continuous_adoption_stop, _command_borehole_off)
            from modules.telemetry.rootline_cycle_budget import CYCLE_WORK_SECONDS
            cursor.execute("select clock_timestamp()")
            now = cursor.fetchone()[0]
            claimed = _time(body.get("claimed_at")); assessed = _time(body.get("assessed_at"))
            proof = body.get("claim_provider_evidence") or {}
            observed = _time(proof.get("retrieved_at") or proof.get("observed_at"))
            observed_state = _continuous_borehole_on if adopt else _continuous_borehole_off
            from modules.telemetry.rootline_command_acceptance import command_execution, route_valid
            command_mode = command_execution(body)
            expected_operation = ("adopt_reported_on" if adopt else "command_on") if command_mode else ("adopt_observed_on" if adopt else "command_off_to_on")
            route_ready = (route_valid(proof, device_id="1002851416", channel=1, now=now)
                and (not adopt or (proof.get("command_route") or {}).get("reported_output_state") == "ON")) if command_mode else False
            if (body.get("operation") != expected_operation
                    or not ((route_ready and (adopt or _command_borehole_off(proof, now=now)))
                        if command_mode else observed_state(proof, now=now))
                    or proof.get("execution_id") != execution_id
                    or claimed is None or assessed is None or observed is None
                    or not assessed <= observed <= claimed
                    or not timedelta(0) <= now-assessed <= timedelta(seconds=CYCLE_WORK_SECONDS)
                    or not timedelta(0) <= now-claimed <= timedelta(seconds=30)
                    or body.get("primary_stop_deadline") is not None
                    or body.get("native_fail_stop_deadline") is not None
                    or (not adopt and not _current_borehole_conditions_match(cursor, body, now))):
                return {"success":False,"created":False,"status":"borehole_current_observation_unproven"}
            if adopt:
                current = _latest_borehole_conditions(cursor)
                stamp = _time(current.get("assessed_at"))
                if (current.get("event_id") != (body.get("condition_evidence") or {}).get("event_id")
                        or stamp is None or not timedelta(0) <= now-stamp <= timedelta(seconds=CYCLE_WORK_SECONDS)
                        or type(current.get("stop_required")) is not bool):
                    return {"success":False,"created":False,"status":"borehole_current_conditions_unproven"}
                # The existing instruction writer holds this same output lock.
                # New OFF/isolation evidence becomes a durable stop, never clearance.
                observed_facts = body.get("adoption_interlocks") or {}
                current_facts = _current_borehole_manual_interlocks(cursor, now)
                facts = {**observed_facts, **current_facts}
                # An observed unsafe fact is not erased by an unrelated or older
                # clearance. Once observed in this takeover, stopping is sticky.
                for key in ("dry_run_safe", "low_water_clear", "supply_pressure_safe"):
                    if observed_facts.get(key) is False or current_facts.get(key) is False:
                        facts[key] = False
                for key in ("manual_off_active", "manual_isolation_active", "full_tank_cutoff_fault"):
                    if observed_facts.get(key) is True or current_facts.get(key) is True:
                        facts[key] = True
                body = {key: value for key, value in body.items()
                    if key not in {"stop_requested", "stop_reason", "stop_trigger"}}
                body.update(_continuous_adoption_stop(body,
                    conditions=current, interlocks=facts, now=now))
        elif body.get("contract_version")=="rootline_borehole_runtime_eligibility.v4":
            from modules.telemetry.rootline_borehole_commissioning import _scheduled_borehole_off
            cursor.execute("select clock_timestamp()")
            now=cursor.fetchone()[0]
            claimed=_time(body.get("claimed_at")); deadline=_time(body.get("primary_stop_deadline"))
            proof = body.get("claim_provider_evidence", body.get("provider_evidence"))
            if "claim_provider_evidence" in body:
                from modules.telemetry.rootline_cycle_budget import CYCLE_WORK_SECONDS
                assessed = _time(body.get("assessed_at"))
                observed = _time(proof.get("retrieved_at") or proof.get("observed_at")) if isinstance(proof, dict) else None
                # New observations cannot revive old planning authority or move
                # either the original eligibility or the claim's startup clock.
                if (not isinstance(proof, dict) or proof.get("execution_id") != execution_id
                        or assessed is None or observed is None or claimed is None
                        or not assessed <= observed <= claimed
                        or not timedelta(0) <= now-assessed <= timedelta(seconds=CYCLE_WORK_SECONDS)):
                    return {"success":False,"created":False,"status":"borehole_current_observation_unproven"}
            if (adopt or not _scheduled_borehole_off(proof,now=now)
                    or claimed is None or not timedelta(0)<=now-claimed<=timedelta(seconds=30)
                    or deadline!=claimed+timedelta(seconds=body["requested_seconds"])
                    or body.get("native_fail_stop_deadline") is not None or deadline<=now):
                return {"success":False,"created":False,"status":"borehole_current_observation_unproven"}
        elif adopt:
            return {"success":False,"created":False,"status":"borehole_adoption_contract_required"}
        from modules.telemetry.rootline_command_acceptance import command_execution
        command_adopt = adopt and command_execution(body)
        if command_adopt and (body.get("state") != "Active" or body.get("on_attempts") != 0
                or body.get("execution_origin") != "ha_reported_external_on" or body.get("original_start_at") is not None
                or body.get("provider_start_evidence") is not None or body.get("command_on_receipt") is not None
                or body.get("command_adoption_evidence") != {key:value for key,value in (body.get("claim_provider_evidence") or {}).items() if key != "execution_id"}):
            return {"success":False,"created":False,"status":"borehole_command_adoption_invalid"}
        if adopt and not command_adopt and (body.get("state") != "Active" or body.get("on_attempts") != 0
                or body.get("execution_origin") != "observed_external_on"
                or body.get("original_start_at") is not None
                or body.get("provider_start_evidence") != (
                    {key: value for key, value in (body.get("claim_provider_evidence") or {}).items()
                     if key != "execution_id"}
                    if body.get("contract_version") == "rootline_borehole_runtime_eligibility.v5"
                    else body.get("provider_evidence"))):
            return {"success":False,"created":False,"status":"borehole_adoption_invalid"}
        active = _active_borehole(_borehole_state_rows(cursor))
        if active is not None:
            return {"success":True,"created":False,"status":"material_load_active", "execution": active}
        if adopt:
            # Observed external activity is not a manufactured ON claim/dispatch.
            # Existing active/OFF rails own v3 deadlines or v5 condition stops.
            return {**_insert_managed_event(cursor, action, body), "execution": body}
        from modules.telemetry.rootline_owner_controls import bind_owner_start
        if not bind_owner_start(cursor, "BOREHOLE-1-MINI-R4-CH1", body):
            return {"success":True,"created":False,"status":"owner_borehole_start_held"}
        cursor.execute("""insert into public.sam_live_stock_conversation_review_events
          (review_event_id,chatwoot_conversation_id,source_agent,event_source,recommended_action,review_json)
          values (%s,%s,'rootline_backend',%s,'claim_borehole_before_on',%s::jsonb)
          on conflict(review_event_id) do nothing""",(event_id,execution_id,EVENT_SOURCE,
          json.dumps({"rootline_execution":{"action":"claim_borehole_before_on",
            "event_id":event_id,**body}},sort_keys=True,separators=(",",":"),default=str)))
        return {"success":True,"created":cursor.rowcount==1,
          "status":"claimed" if cursor.rowcount==1 else "execution_replay"}


def _valid_borehole_eligibility(value):
    if not isinstance(value,dict) or value.get("eligible") is not True:
        return False
    material={key:value.get(key) for key in ("contract_version","device_key",
      "baseline_sha256","registry_generation","need_sha256","evidence_sha256",
      "requested_seconds","assessed_at","gates","blockers")}
    version=material["contract_version"]
    if version in {"rootline_borehole_runtime_eligibility.v2", "rootline_borehole_runtime_eligibility.v3"}:
        native=value.get("native_fail_stop_seconds")
        cap = 36000 if version.endswith(".v3") else 14400
        if (type(native) is not int or type(value.get("requested_seconds")) is not int
                or not 0<value["requested_seconds"]<=native<=cap):
            return False
        material["native_fail_stop_seconds"]=native
    if version == "rootline_borehole_runtime_eligibility.v3":
        from modules.telemetry.rootline_borehole_commissioning import _borehole_provider_configuration
        assessed = _time(value.get("assessed_at"))
        if assessed is None:
            return False
        proof = _borehole_provider_configuration(value.get("provider_evidence"), now=assessed)
        commissioned = value.get("commissioned_native_fail_stop_seconds")
        if (not proof or proof["native_auto_off_seconds"] != native
                or type(commissioned) is not int or not 0 < commissioned <= 14400
                or native not in {commissioned, 36000}
                or value.get("operation") != ("adopt_observed_on" if proof["output_state"] == "ON"
                    else "command_off_to_on")):
            return False
        material.update({key: value.get(key) for key in
            ("provider_evidence", "operation", "commissioned_native_fail_stop_seconds")})
    if version=="rootline_borehole_runtime_eligibility.v4":
        from modules.telemetry.rootline_borehole_commissioning import _scheduled_borehole_off
        assessed=_time(value.get("assessed_at"))
        if (value.get("stop_mode")!="scheduled" or type(value.get("requested_seconds")) is not int
                or not 0<value["requested_seconds"]<=36000 or value.get("native_fail_stop_seconds")!=0
                or value.get("device_id")!="1002851416" or value.get("channel")!=1
                or value.get("auxiliary_device_id")!="BOREHOLE-1-MINI-R4-CH1"
                or value.get("operation")!="command_off_to_on" or assessed is None
                or not _scheduled_borehole_off(value.get("provider_evidence"),now=assessed)):
            return False
        material.update({key:value.get(key) for key in ("stop_mode","native_fail_stop_seconds",
            "device_id","channel","auxiliary_device_id","provider_evidence","operation")})
    if version == "rootline_borehole_runtime_eligibility.v5":
        from modules.telemetry.rootline_borehole_conditions import continuous_borehole
        from modules.telemetry.rootline_borehole_commissioning import _continuous_borehole_off, _continuous_borehole_on
        assessed = _time(value.get("assessed_at"))
        condition = value.get("condition_evidence") or {}
        from modules.telemetry.rootline_command_acceptance import command_execution, route_valid, enabled
        command_mode = command_execution(value)
        adopting = value.get("operation") in {"adopt_observed_on", "adopt_reported_on"}
        expected = _continuous_borehole_on if adopting else _continuous_borehole_off
        route_ready = (enabled() and route_valid(value.get("provider_evidence"), device_id="1002851416", channel=1, now=assessed)
            and (not adopting or ((value.get("provider_evidence") or {}).get("command_route") or {}).get("reported_output_state") == "ON")) if command_mode and assessed is not None else False
        if (not continuous_borehole(value) or assessed is None
                or value.get("operation") not in ({"command_on", "adopt_reported_on"} if command_mode else {"command_off_to_on", "adopt_observed_on"})
                or not (route_ready if command_mode else expected(value.get("provider_evidence"), now=assessed))
                or (type(condition.get("stop_required")) is not bool if adopting
                    else condition.get("start_eligible") is not True)
                or not re.fullmatch(r"ROOTLINE-EXEC-[0-9A-F]{32}", str(condition.get("event_id") or ""))):
            return False
        material.update({key: value.get(key) for key in ("stop_mode", "native_fail_stop_seconds",
            "device_id", "channel", "auxiliary_device_id", "provider_evidence", "operation", "condition_evidence", "energy_context")})
        if command_mode:
            material["acceptance_mode"] = value["acceptance_mode"]
        if adopting:
            if not isinstance(value.get("start_gates"), dict) or not isinstance(value.get("adoption_interlocks"), dict):
                return False
            material.update(start_gates=value["start_gates"], adoption_interlocks=value["adoption_interlocks"])
    digest=hashlib.sha256(json.dumps(material,sort_keys=True,separators=(",",":"),
      default=str).encode()).hexdigest()
    required_gates={"canonical_need","commissioned_baseline","standing_authority",
      "provider_off","dry_run","low_water","supply_pressure","full_tank",
      "energy","concurrency","bounded_runtime"}
    if version == "rootline_borehole_runtime_eligibility.v5":
        required_gates = required_gates - {"bounded_runtime"} | {"condition_supervision", "weather"}
        if value.get("operation") in {"adopt_observed_on", "adopt_reported_on"}:
            required_gates = {"commissioned_baseline", "standing_authority", "concurrency",
                "condition_supervision", "provider_on", "current_conditions"}
    if version == "rootline_borehole_runtime_eligibility.v3":
        required_gates = required_gates - {"provider_off"} | {"provider_state_safe"}
    if version == "rootline_borehole_runtime_eligibility.v5" and value.get("acceptance_mode") == "command_accepted":
        required_gates = required_gates - {"provider_off", "provider_on"} | {"command_route_ready"}
    return (version in {"rootline_borehole_runtime_eligibility.v1","rootline_borehole_runtime_eligibility.v2",
            "rootline_borehole_runtime_eligibility.v3","rootline_borehole_runtime_eligibility.v4",
            "rootline_borehole_runtime_eligibility.v5"}
      and material["device_key"]=="ewelink:ewelink_owner_account:1002851416:1"
      and value.get("eligibility_sha256")==digest
      and value.get("execution_id")=="ROOTLINE-BOREHOLE-"+digest[:24].upper()
      and value.get("consumption_key")=="borehole:"+digest
      and value.get("command_authority") is False
      and isinstance(material["gates"],dict) and set(material["gates"])==required_gates
      and all(passed is True for passed in material["gates"].values())
      and material["blockers"]==[])



_UNSTARTED_RECONCILIATION = "rootline_unstarted_auxiliary_reconciliation.v1"


def _event_digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     default=str).encode()).hexdigest()


def _owner_reconciliation_reference(value):
    return (isinstance(value, dict) and value.get("source") == "owner_codex_chat"
        and isinstance(value.get("reference"), str) and bool(value["reference"].strip())
        and _sha256_text(value.get("artifact_sha256")))


def _sha256_text(value):
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def _verified_unstarted_auxiliary_reconciliation(row, history):
    """Reuse the existing owner reconciliation without refunding its reservation."""
    held = next((item for item in history if item.get("action") == "contain_auxiliary_device"
        and item.get("event_id") == row.get("containment_event_id")), None)
    return (held is not None and row.get("action") == "reconcile_unstarted_auxiliary"
        and row.get("contract_version") == _UNSTARTED_RECONCILIATION
        and row.get("resolution") == "never_dispatched_verified_off"
        and row.get("execution_id") == held.get("execution_id")
        and row.get("containment_sha256") == _event_digest(held)
        and row.get("reservation_preserved") is True and row.get("on_authority") is False
        and _owner_reconciliation_reference(row.get("owner_instruction"))
        and _sha256_text(row.get("root_review_sha256"))
        and not any(item.get("action") in {"claim_auxiliary_dispatch", "record_auxiliary_on_outcome",
            "mark_auxiliary_active"} for item in history))


def _auxiliary_containment_state(cursor, auxiliary_id):
    """Resolve exact reconciliation, abort or canonically proven mixer closure."""
    cursor.execute("""select review_json->'rootline_execution'
        from public.sam_live_stock_conversation_review_events
        where event_source=%s and review_json->'rootline_execution'->>'auxiliary_device_id'=%s
          and review_json->'rootline_execution'->>'action' in
              ('contain_auxiliary_device','reconcile_unstarted_auxiliary','record_auxiliary_startup_aborted')
        order by created_at,review_event_id""", (EVENT_SOURCE, auxiliary_id))
    pending = {}; resolved = None
    for (row,) in cursor.fetchall():
        if not isinstance(row, dict):
            return {"contained": True, "evidence": row}
        if row.get("action") == "contain_auxiliary_device":
            pending[row.get("event_id")] = row
            continue
        held = pending.get(row.get("containment_event_id"))
        if row.get("action") == "record_auxiliary_startup_aborted":
            if held is not None and _verified_auxiliary_startup_abort(
                    row, _managed_edge_rows(cursor, row.get("execution_id"))):
                del pending[row["containment_event_id"]]
                resolved = row
            continue
        if held is not None:
            history = _managed_edge_rows(cursor, held["execution_id"])
            if _verified_unstarted_auxiliary_reconciliation(row, history):
                del pending[row["containment_event_id"]]
                resolved = row
    if pending and auxiliary_id in {"FERTILIZER-MIXER-CH2", "FERTILIZER-INJECTION-CH1"}:
        from modules.telemetry.rootline_mixer_reservations import (
            closed_no_send_command_session, closed_recovered_command_session,
            closed_unknown_interrupted_session, closed_injector_interrupted_session)
        cursor.execute("select clock_timestamp()")
        now = cursor.fetchone()[0]
        histories = {}
        for identity, held in list(pending.items()):
            execution_id = held.get("execution_id")
            if not execution_id:
                continue
            if execution_id not in histories:
                rows = _managed_edge_rows(cursor, execution_id)
                closed = (closed_no_send_command_session(rows, now=now)
                    or closed_recovered_command_session(rows, now=now)
                    or closed_unknown_interrupted_session(rows, now=now)
                    if auxiliary_id == "FERTILIZER-MIXER-CH2" else
                    closed_injector_interrupted_session(rows, now=now))
                local = next((r for r in rows if r.get("terminal_contract") in {"rootline_local_mixer_no_dispatch.v1", "rootline_backend_auxiliary_no_send.v1"} and _verified_not_dispatched(r, rows)), None)
                histories[execution_id] = (rows, closed or ({"terminal":local} if local else None))
            rows, closed = histories[execution_id]
            if closed is not None and held in rows:
                del pending[identity]
                resolved = closed["terminal"]
    if pending:
        return {"contained": True, "evidence": list(pending.values())[-1]}
    return {"contained": False, **({"resolution_evidence": resolved} if resolved else {})}


def _reconcile_unstarted_auxiliary(body):
    """Owner-operated, append-only reconciliation; never grants an ON or refunds time."""
    from datetime import datetime, timedelta, timezone
    from modules.telemetry.rootline_device_registry import get_device_contract
    from modules.oom_sakkie.bounded_postgres_read import connect_bounded_rootline_postgres
    fields = {"execution_id", "auxiliary_device_id", "claim_event_id", "claim_sha256",
        "containment_event_id", "containment_sha256", "shutdown_evidence",
        "owner_instruction", "root_review_sha256"}
    if (set(body) != fields or not str(body.get("execution_id") or "")
            or body.get("auxiliary_device_id") not in {"FERTILIZER-MIXER-CH2", "FERTILIZER-INJECTION-CH1"}
            or not all(_sha256_text(body.get(key)) for key in
                       ("claim_sha256", "containment_sha256", "root_review_sha256"))
            or not _owner_reconciliation_reference(body.get("owner_instruction"))):
        return {"success": False, "created": False, "status": "reconciliation_binding_invalid"}
    with connect_bounded_rootline_postgres(database_url=os.environ.get("DATABASE_URL"),
                                          read_only=False) as connection:
        with connection.cursor() as cursor:
            cursor.execute("select pg_advisory_xact_lock(%s)", (1874320911,))
            cursor.execute("select pg_advisory_xact_lock(%s)", (1874320912,))
            rows = _managed_edge_rows(cursor, body["execution_id"])
            prior = [row for row in rows if row.get("action") == "reconcile_unstarted_auxiliary"]
            if prior:
                exact = len(prior) == 1 and all(prior[0].get(k) == v for k, v in body.items())
                return {"success": exact, "created": False,
                        "status": "already_reconciled" if exact else "reconciliation_conflict"}
            claims = [row for row in rows if row.get("action") == "claim_auxiliary_before_on"]
            held = _auxiliary_containment_state(cursor, body["auxiliary_device_id"])
            containment = held.get("evidence") or {}
            contract = get_device_contract(body["auxiliary_device_id"]) or {}
            if (len(claims) != 1 or not held["contained"]
                    or claims[0].get("event_id") != body["claim_event_id"]
                    or _event_digest(claims[0]) != body["claim_sha256"]
                    or containment.get("event_id") != body["containment_event_id"]
                    or _event_digest(containment) != body["containment_sha256"]
                    or any(containment.get(k) != claims[0].get(k) for k in
                           ("execution_id", "auxiliary_device_id", "device_id", "channel"))
                    or claims[0].get("auxiliary_device_id") != body["auxiliary_device_id"]
                    or claims[0].get("state") != "claimed"
                    or type(claims[0].get("on_attempts")) is not int or claims[0]["on_attempts"] != 0
                    or any(claims[0].get(k) != contract.get(k) for k in ("device_id", "channel", "device_type"))
                    or containment.get("reason") != "restart_or_deadline_ambiguous"
                    or containment.get("shutdown_verified") is not True
                    or any(row.get("action") in {"claim_auxiliary_dispatch", "record_auxiliary_on_outcome",
                        "mark_auxiliary_active", "record_auxiliary_completed",
                        "record_auxiliary_control_pulse_stopped"} for row in rows)):
                return {"success": False, "created": False, "status": "never_dispatched_preimage_unproven"}
            now = datetime.now(timezone.utc)
            proof = body["shutdown_evidence"]
            stamp = _time(proof.get("retrieved_at")) if isinstance(proof, dict) else None
            previous_off = containment.get("shutdown_evidence") or {}
            contained_off = _time(previous_off.get("retrieved_at")) if isinstance(previous_off, dict) else None
            if (not isinstance(proof, dict) or proof.get("authoritative") is not True
                    or proof.get("state") != "OFF" or not _sha256_text(proof.get("evidence_id"))
                    or proof.get("device_id") != contract["device_id"]
                    or type(proof.get("channel")) is not int or proof["channel"] != contract["channel"]
                    or stamp is None or stamp.tzinfo is None
                    or contained_off is None or contained_off.tzinfo is None or stamp < contained_off
                    or previous_off.get("authoritative") is not True or previous_off.get("state") != "OFF"
                    or not timedelta(0) <= now-stamp <= timedelta(seconds=60)):
                return {"success": False, "created": False, "status": "current_exact_off_unproven"}
            cursor.execute("""select 1 from public.sam_live_stock_conversation_review_events candidate
                where candidate.event_source=%s
                  and candidate.review_json->'rootline_execution'->>'action'
                      in ('claim_auxiliary_before_on','mark_auxiliary_active')
                  and not exists (select 1 from public.sam_live_stock_conversation_review_events terminal
                    where terminal.event_source=%s
                      and terminal.review_json->'rootline_execution'->>'execution_id'=
                          candidate.review_json->'rootline_execution'->>'execution_id'
                      and (terminal.review_json->'rootline_execution'->>'action'
                           in ('record_auxiliary_completed','record_auxiliary_control_pulse_stopped')
                           or (terminal.review_json->'rootline_execution'->>'action'='contain_auxiliary_device'
                               and terminal.review_json->'rootline_execution'->>'shutdown_verified'='true')))
                limit 1""", (EVENT_SOURCE, EVENT_SOURCE))
            if cursor.fetchone():
                return {"success": False, "created": False, "status": "auxiliary_owner_still_active"}
            record = {**body, "contract_version": _UNSTARTED_RECONCILIATION,
                "resolution": "never_dispatched_verified_off", "on_authority": False,
                "reservation_preserved": True, "recorded_at": now.isoformat()}
            return {**_insert_managed_event(cursor, "reconcile_unstarted_auxiliary", record),
                    "status": "never_dispatched_reconciled"}

def _managed_family(*, borehole):
    return ({"claim":"claim_borehole_before_on", "dispatch":"claim_borehole_dispatch",
        "active":"mark_borehole_active", "off":"claim_borehole_off_attempt",
        "outcome":"record_borehole_on_outcome",
        "terminals":{"record_borehole_completed", "record_borehole_aborted", "contain_borehole",
            "record_execution_not_dispatched"}} if borehole else
        {"claim":"claim_auxiliary_before_on", "dispatch":"claim_auxiliary_dispatch",
        "active":"mark_auxiliary_active", "off":"claim_auxiliary_off_attempt",
        "outcome":"record_auxiliary_on_outcome",
        "terminals":{"record_auxiliary_completed", "record_auxiliary_control_pulse_stopped",
                     "contain_auxiliary_device", "record_execution_not_dispatched",
                     "record_auxiliary_startup_aborted"}})


def _managed_edge_rows(cursor, execution_id):
    cursor.execute("""select review_json->'rootline_execution'
        from public.sam_live_stock_conversation_review_events
        where event_source=%s and chatwoot_conversation_id=%s
          and review_json->'rootline_execution'->>'execution_id'=%s
        order by created_at,review_event_id""", (EVENT_SOURCE, str(execution_id), str(execution_id)))
    return [row[0] if isinstance(row[0],dict) else json.loads(row[0])
            for row in cursor.fetchall()]


def _managed_claim_matches(rows, body, family):
    claims=[row for row in rows if row.get("action")==family["claim"]]
    if len(claims)!=1:
        return False
    # Every persisted claim field remains immutable at both dispatch and activation.
    claim=claims[0]
    return all(body.get(key)==value for key,value in claim.items()
        if key not in {"action","event_id","state","on_attempts","off_attempts"})


def _managed_edge_retired(rows, family):
    return any(row.get("action") in family["terminals"] | {family["off"]}
               for row in rows)


def _insert_managed_event(cursor, action, body):
    event_id=_event_id(action,body)
    cursor.execute("""insert into public.sam_live_stock_conversation_review_events
        (review_event_id,chatwoot_conversation_id,source_agent,event_source,
         recommended_action,review_json)
        values (%s,%s,'rootline_backend',%s,%s,%s::jsonb)
        on conflict (review_event_id) do nothing""", (event_id,str(body["execution_id"]),
        EVENT_SOURCE,action,json.dumps({"rootline_execution":
            _stored_event_body(action,body,event_id)},sort_keys=True,separators=(",",":"),default=str)))
    return {"success":True,"created":cursor.rowcount==1,"event_id":event_id}


def _guarded_managed_transition(action, body):
    """OFF ownership and activation share the sender's exact existing locks."""
    from modules.oom_sakkie.bounded_postgres_read import connect_bounded_rootline_postgres
    borehole="borehole" in action;family=_managed_family(borehole=borehole)
    if not str(body.get("execution_id") or ""):
        return {"success":False,"created":False,"status":"execution_identity_missing"}
    with connect_bounded_rootline_postgres(database_url=os.environ.get("DATABASE_URL"),
                                           read_only=False, read_committed=(action == "claim_auxiliary_off_attempt" or body.get("injector_timing_contract") is not None or borehole and (body.get("contract_version") == "rootline_borehole_runtime_eligibility.v5" or isinstance(body.get("stop_trigger"), dict)))) as connection:
        with connection.cursor() as cursor:
            cursor.execute("select pg_advisory_xact_lock(%s)",(1874320911,))
            cursor.execute("select pg_advisory_xact_lock(%s)",(1874320912,))
            rows=_managed_edge_rows(cursor,body["execution_id"])
            if (not borehole and body.get("manual_off_active") is not True
                    and body.get("manual_isolation_active") is not True
                    and any(_verified_not_dispatched(row, rows) for row in rows)):
                return {"success":False,"created":False,"status":"auxiliary_execution_retired"}
            if not borehole and action == family["off"] and _auxiliary_startup_off_fenced(rows):
                return {"success": False, "created": False, "status": "startup_recovery_off_fenced"}
            if not borehole and action == family["off"] and body.get("startup_recovery") is not None:
                binding = body["startup_recovery"]
                if not isinstance(binding, dict):
                    return {"success": False, "created": False, "status": "startup_recovery_binding_invalid"}
                rows, current, failure = _auxiliary_command_recovery_current(cursor, binding, expected=binding)
                if failure or isinstance(current, dict):
                    return {"success": False, "created": False, "status": "startup_recovery_preimage_changed"}
                if _auxiliary_command_off_row(rows, current[0]) is not None:
                    return {"success": False, "created": False, "status": "startup_recovery_off_already_accepted"}
                slots = {row["attempt"] for row in rows if row.get("action") == "claim_auxiliary_off_attempt"}
                outcomes = {row["attempt"] for row in rows if row.get("action") == "record_auxiliary_off_outcome"}
                if slots - outcomes:
                    return {"success": False, "created": False, "status": "startup_recovery_off_outcome_pending"}
            from modules.telemetry.rootline_command_acceptance import terminal_matches_rows
            if not borehole and action == family["off"] and any(
                    row.get("action") in {"record_auxiliary_completed", "record_auxiliary_control_pulse_stopped"}
                    and terminal_matches_rows(row, rows) for row in rows):
                return {"success": False, "created": False, "status": "auxiliary_execution_retired"}
            if not borehole and any(row.get("action") == "record_auxiliary_startup_aborted" for row in rows):
                return {"success": False, "created": False, "status": "auxiliary_execution_retired"}
            if borehole and action in {family["off"], "record_borehole_completed"}:
                if _borehole_terminal_proven(rows):
                    if action == "record_borehole_completed":
                        event_id = _event_id(action, body)
                        exact = _stored_event_body(action, body, event_id)
                        if any(row == exact and _verified_borehole_completion(row) for row in rows):
                            return {"success":True,"created":False,"event_id":event_id}
                    return {"success":False,"created":False,"status":"borehole_execution_retired"}
            if borehole and action in {family["off"], "record_borehole_completed"}:
                first_trigger = next((row for row in rows if row.get("action") == family["off"]
                    and isinstance(row.get("stop_trigger"), dict)), None)
                if first_trigger is not None and any(body.get(key) != first_trigger.get(key)
                        for key in ("stop_reason", "stop_trigger")):
                    return {"success":False,"created":False,"status":"borehole_stop_trigger_changed"}
            from modules.telemetry.rootline_command_acceptance import command_execution, terminal_matches_rows, accepted
            if command_execution(body) and action in {"record_auxiliary_completed", "record_auxiliary_control_pulse_stopped", "record_borehole_completed"}:
                if not terminal_matches_rows(body, rows):
                    return {"success": False, "created": False, "status": "command_terminal_receipt_unproven"}
            if command_execution(body) and action == family["active"]:
                receipt = body.get("command_on_receipt")
                if not accepted(receipt, body, "ON") or not any(row.get("action") == family["outcome"]
                        and row.get("on_outcome") == receipt for row in rows):
                    return {"success": False, "created": False, "status": "command_activation_receipt_unproven"}
            if action==family["active"]:
                if (not _managed_claim_matches(rows,body,family)
                        or _managed_edge_retired(rows,family)
                        or not any(row.get("action")==family["dispatch"] for row in rows)
                        or body.get("state")!="Active" or body.get("on_attempts")!=1):
                    return {"success":False,"created":False,"status":"managed_start_ownership_retired"}
            elif action==family["off"]:
                # The loader also supports legacy Active rows whose original
                # claim is unavailable. Preserve their safety OFF, never ON.
                from modules.telemetry.rootline_device_registry import get_device_contract
                def exact_active(row):
                    if row.get("action")!=family["active"] or row.get("state")!="Active":
                        return False
                    if borehole:
                        return row.get("device_key")=="ewelink:ewelink_owner_account:1002851416:1"
                    identity=row.get("auxiliary_device_id")
                    contract=get_device_contract(identity) or {}
                    return (identity in {"FERTILIZER-MIXER-CH2","FERTILIZER-INJECTION-CH1"}
                        and all(row.get(key)==contract.get(key)
                            for key in ("device_id","channel","device_type")))
                if (not any(row.get("action")==family["claim"] or exact_active(row) for row in rows)
                        or type(body.get("attempt")) is not int or not 1<=body["attempt"]<=3):
                    return {"success":False,"created":False,"status":"managed_off_claim_invalid"}
            if action == "mark_auxiliary_active" and body.get("injector_timing_contract") is not None:
                return _activate_injector_target(cursor, body, rows, family)
            return _insert_managed_event(cursor,action,body)


def _activate_injector_target(cursor, body, rows, family):
    """One derived target on the existing Active event, under both OFF locks."""
    from modules.telemetry.rootline_command_acceptance import (
        injector_target_claim, injector_target_matches_rows, build_injector_target_active,
        active_irrigation_duty)
    if (not injector_target_claim(body) or _managed_edge_retired(rows, family)
            or not _managed_claim_matches(rows, body, family)
            or any(r.get("manual_isolation_active") is True or r.get("manual_off_active") is True for r in rows)):
        return {"success": False, "created": False, "status": "injector_target_ownership_retired"}
    previous = [r for r in rows if r.get("action") == "mark_auxiliary_active"]
    if previous:
        if (len(previous) == 1 and injector_target_matches_rows(previous[0], rows)
                and previous[0].get("command_on_receipt") == body.get("command_on_receipt")
                and (body.get("injector_target") is None or body["injector_target"] == previous[0]["injector_target"])):
            return {"success": True, "created": False, "execution": previous[0]}
        return {"success": False, "created": False, "status": "injector_target_activation_conflict"}
    if body.get("injector_target") is not None:
        return {"success": False, "created": False, "status": "injector_target_must_be_canonically_derived"}
    claims = [r for r in rows if r.get("action") == "claim_auxiliary_before_on"]
    cursor.execute("select clock_timestamp()")
    now = cursor.fetchone()[0]
    parent_rows = _managed_edge_rows(cursor, body.get("zone_execution_id"))
    parent = active_irrigation_duty(parent_rows, now=now)
    if any(r.get("manual_isolation_active") is True or r.get("manual_off_active") is True for r in parent_rows):
        parent = None
    try:
        active = build_injector_target_active(claims[0], body["command_on_receipt"], parent or {}, now=now)
        # Query/lock latency cannot extend the provisional activation window.
        cursor.execute("select clock_timestamp()")
        checked = cursor.fetchone()[0]
        if not now <= checked < _time(active["primary_stop_deadline"]):
            raise ValueError("injector_target_activation_expired")
        if not injector_target_matches_rows(active, rows + [{**active, "action": "mark_auxiliary_active"}]):
            raise ValueError("injector_target_canonical_chain_unproven")
    except (ValueError, TypeError, KeyError, IndexError):
        return {"success": False, "created": False, "status": "injector_target_activation_unproven"}
    saved = _insert_managed_event(cursor, "mark_auxiliary_active", active)
    return {**saved, "execution": _stored_event_body("mark_auxiliary_active", active, saved["event_id"])}


def _dispatch_borehole_off_edge(body):
    """Consume one existing OFF slot durably, then serialize its sender with retirement."""
    from modules.oom_sakkie.bounded_postgres_read import connect_bounded_rootline_postgres
    dispatch = body.get("dispatch")
    if not callable(dispatch):
        return {"accepted_unambiguous":False, "provider_command_attempted":False,
            "status":"borehole_off_dispatch_invalid"}
    slot = {"execution_id":body.get("execution_id"), "attempt":body.get("attempt"),
        **{key: body[key] for key in ("stop_reason", "stop_trigger") if key in body}}
    claimed = _guarded_managed_transition("claim_borehole_off_attempt", slot)
    if claimed.get("created") is not True:
        return {"accepted_unambiguous":False, "provider_command_attempted":False,
            "status":"borehole_off_attempt_unavailable"}
    # A crash here consumes the slot. Neither a restart nor a duplicate sender
    # can reuse it. All provider I/O below remains inside the shared locks.
    with connect_bounded_rootline_postgres(database_url=os.environ.get("DATABASE_URL"),
                                           read_only=False) as connection:
        with connection.cursor() as cursor:
            cursor.execute("select pg_advisory_xact_lock(%s)", (1874320911,))
            cursor.execute("select pg_advisory_xact_lock(%s)", (1874320912,))
            rows = _managed_edge_rows(cursor, slot["execution_id"])
            if _borehole_terminal_proven(rows):
                return {"accepted_unambiguous":False, "provider_command_attempted":False,
                    "status":"borehole_execution_retired"}
            try:
                outcome = dispatch()
            except Exception:
                outcome = {"accepted_unambiguous":False, "status":"borehole_off_outcome_unknown"}
            if not isinstance(outcome, dict):
                outcome = {"accepted_unambiguous":False, "status":"borehole_off_outcome_unknown"}
            _insert_managed_event(cursor, "record_borehole_off_outcome", {**slot, "outcome":outcome})
            return {**outcome, "provider_command_attempted":True}


def _record_borehole_aborted(body):
    """Retire a failed startup from fresh OFF while all old ON/OFF senders are fenced."""
    from datetime import datetime, timezone
    from modules.oom_sakkie.bounded_postgres_read import connect_bounded_rootline_postgres
    read_final_off = body.pop("read_final_off", None)
    if not callable(read_final_off) or not str(body.get("execution_id") or ""):
        return {"success":False,"created":False,"status":"borehole_abort_reader_required"}
    with connect_bounded_rootline_postgres(database_url=os.environ.get("DATABASE_URL"),
                                           read_only=False) as connection:
        with connection.cursor() as cursor:
            cursor.execute("select pg_advisory_xact_lock(%s)", (1874320911,))
            cursor.execute("select pg_advisory_xact_lock(%s)", (1874320912,))
            rows = _managed_edge_rows(cursor, body["execution_id"])
            family = _managed_family(borehole=True)
            claims = [row for row in rows if row.get("action") == family["claim"]]
            if (not _managed_claim_matches(rows, body, family) or len(claims) != 1
                    or not _valid_borehole_eligibility(claims[0])):
                return {"success":False,"created":False,"status":"borehole_abort_claim_unproven"}
            previous = [row for row in rows if row.get("action") == "record_borehole_aborted"]
            if previous:
                if len(previous) == 1 and _verified_borehole_abort(previous[0], rows):
                    return {"success":True,"created":False,"status":"borehole_already_aborted",
                        "execution":previous[0]}
                return {"success":False,"created":False,"status":"borehole_abort_conflict"}
            barriers = [row for row in rows if row.get("action") == family["off"]
                and type(row.get("attempt")) is int and 1 <= row["attempt"] <= 3
                and row.get("event_id") == _event_id(family["off"], row)]
            if (not barriers or any(row.get("action") in {family["active"], "record_borehole_completed"}
                                    for row in rows)):
                return {"success":False,"created":False,"status":"borehole_abort_barrier_unproven"}
            # The barrier is durable before this read and also retires late ON.
            # Waiting OFF senders must recheck this terminal before provider I/O.
            read_started_at = datetime.now(timezone.utc).isoformat()
            try:
                final = read_final_off()
            except Exception:
                final = None
            aborted_at = datetime.now(timezone.utc).isoformat()
            final = dict(final) if isinstance(final, dict) else {}
            if final.get("execution_id", body["execution_id"]) != body["execution_id"]:
                return {"success":False,"created":False,"status":"borehole_abort_off_unproven"}
            provider = {**final, "execution_id":body["execution_id"]}
            claim = claims[0]
            aborted = {**claim, "action":"record_borehole_aborted", "state":"Aborted",
                "terminal_contract":_BOREHOLE_ABORT_CONTRACT, "reason":body.get("reason"),
                **{key: barriers[0][key] for key in ("stop_reason", "stop_trigger") if key in barriers[0]},
                # These count durable consumed attempts, not proven HTTP sends
                # or pumping. Keep the original claim and every outcome intact.
                "on_attempts":int(any(row.get("action") in {family["dispatch"], family["outcome"]}
                    for row in rows)),
                "off_attempts":len({row["attempt"] for row in barriers}),
                "abort_read_started_at":read_started_at, "aborted_at":aborted_at,
                "shutdown_verified":True, "objective_satisfied":False,
                "operational_proof":"startup_aborted_provider_off",
                "provider_final_off_evidence":provider,
                "canonical_abort_evidence":_borehole_abort_canonical(claim, barriers[0],
                    provider, read_started_at, aborted_at)}
            aborted["event_id"] = _event_id("record_borehole_aborted", aborted)
            if not _verified_borehole_abort(aborted, rows):
                return {"success":False,"created":False,"status":"borehole_abort_off_unproven",
                    "provider_final_off_evidence":final}
            result = _insert_managed_event(cursor, "record_borehole_aborted", aborted)
            return {**result, "status":"borehole_start_aborted", "execution":
                _stored_event_body("record_borehole_aborted", aborted, result["event_id"])}


def _dispatch_auxiliary_on_edge(body):
    # Retain the internal entry point for existing direct callers.
    return _dispatch_managed_on_edge(body,borehole=False)


def _dispatch_managed_on_edge(body, *, borehole, irrigation=False):
    """Commit one attempt before I/O; serialize final ON against all OFF claims.

    A crash between the two transactions consumes the attempt without sending.
    A crash/exception after sending cannot make the attempt reusable.
    """
    from datetime import datetime, timedelta, timezone
    from modules.telemetry.rootline_device_registry import get_device_contract
    from modules.telemetry.rootline_owner_controls import owner_start_allowed
    from modules.oom_sakkie.bounded_postgres_read import connect_bounded_rootline_postgres
    body=dict(body);dispatch=body.pop("dispatch",None);family=_managed_family(borehole=borehole)
    if irrigation:
        family={"claim":"claim_before_on", "dispatch":"claim_irrigation_dispatch", "active":"mark_active",
            "off":"claim_off_attempt", "outcome":"record_on_outcome",
            "terminals":{"mark_stopping","record_completed","contain_zone","record_ambiguous_shutdown","record_claim_recovery","record_execution_not_dispatched"}}
    identity=body.get("zone_id") if irrigation else "BOREHOLE-1-MINI-R4-CH1" if borehole else body.get("auxiliary_device_id")
    contract=get_device_contract(identity) or {}
    if (not callable(dispatch) or identity not in ({"BOREHOLE-1-MINI-R4-CH1"} if borehole
            else {"A12345","B12345","C12345","E12345"} if irrigation else {"FERTILIZER-MIXER-CH2","FERTILIZER-INJECTION-CH1"})
            or (borehole and body.get("device_key")!="ewelink:ewelink_owner_account:1002851416:1")
            or (not borehole and (body.get("device_id")!=contract.get("device_id")
                or body.get("channel")!=contract.get("channel")
                or (not irrigation and body.get("device_type")!=contract.get("device_type"))))) :
        return {"accepted_unambiguous":False,"provider_command_attempted":False,"status":"atomic_on_edge_invalid"}
    def permitted(rows):
        now=datetime.now(timezone.utc);claimed=_time(body.get("claimed_at"));deadline=_time(body.get("primary_stop_deadline"))
        from modules.telemetry.rootline_borehole_conditions import continuous_borehole
        continuous = borehole and continuous_borehole(body)
        deadline_valid = (body.get("primary_stop_deadline") is None and body.get("native_fail_stop_deadline") is None
            if continuous else deadline is not None and deadline.tzinfo is not None and now < deadline)
        return (claimed is not None and claimed.tzinfo is not None and deadline_valid
            and timedelta(0)<=now-claimed<=timedelta(seconds=30)
            and _managed_claim_matches(rows,body,family)
            and not _managed_edge_retired(rows,family)
            and not any(row.get("action") in {family["active"],family["outcome"]} for row in rows))
    def final_rejection(reason):
        if not borehole and not irrigation:
            # This callback has not been entered. Bind the local rejection to
            # the consumed dispatch; recovery validates the complete history.
            return {"accepted_unambiguous":False,"provider_command_attempted":False,
                "status":reason,"provider":"rootline_backend",
                "no_send_contract":"rootline_locked_auxiliary_rejection.v1"}
        return {"accepted_unambiguous":False,"provider_command_attempted":False,"status":reason}

    # Unique review_event_id is the existing database-backed at-most-once fence.
    with connect_bounded_rootline_postgres(database_url=os.environ.get("DATABASE_URL"),read_only=False,
            read_committed=True) as connection:
        with connection.cursor() as cursor:
            cursor.execute("select pg_advisory_xact_lock(%s)",(1874320911,))
            cursor.execute("select pg_advisory_xact_lock(%s)",(1874320912,))
            # Auxiliary claim already owns the pump. Reserving an attempt is
            # not ON authority: current owner/pump checks belong to the final
            # locked transaction below, immediately before the only sender.
            if (borehole or irrigation) and not owner_start_allowed(cursor, identity, execution=body):
                return {"accepted_unambiguous":False,"provider_command_attempted":False,"status":"owner_automatic_start_paused"}
            rows=_managed_edge_rows(cursor,body.get("execution_id"))
            if (not permitted(rows) or (body.get("contract_version") == "rootline_borehole_runtime_eligibility.v5"
                    and not _current_borehole_conditions_match(cursor, body, datetime.now(timezone.utc)))):
                return {"accepted_unambiguous":False,"provider_command_attempted":False,"status":"managed_start_ownership_retired"}
            if not _insert_managed_event(cursor,family["dispatch"],body)["created"]:
                return {"accepted_unambiguous":False,"status":"managed_dispatch_already_consumed"}
    with connect_bounded_rootline_postgres(database_url=os.environ.get("DATABASE_URL"),read_only=False,
            read_committed=True) as connection:
        with connection.cursor() as cursor:
            cursor.execute("select pg_advisory_xact_lock(%s)",(1874320911,))
            cursor.execute("select pg_advisory_xact_lock(%s)",(1874320912,))
            if not borehole and not irrigation and _shared_fertilizer_pump_busy(cursor, body):
                return final_rejection("shared_fertilizer_pump_busy")
            if not owner_start_allowed(cursor, identity, execution=body):
                return final_rejection("owner_automatic_start_paused")
            rows=_managed_edge_rows(cursor,body["execution_id"])
            if (not permitted(rows) or (body.get("contract_version") == "rootline_borehole_runtime_eligibility.v5"
                    and not _current_borehole_conditions_match(cursor, body, datetime.now(timezone.utc)))):
                return final_rejection("managed_start_ownership_retired")
            if not borehole and not irrigation and body["device_type"]=="fertilizer_injection_valve":
                cursor.execute("""select 1 from public.sam_live_stock_conversation_review_events claim
                    where claim.event_source=%s
                      and claim.review_json->'rootline_execution'->>'action'='claim_before_on'
                      and claim.review_json->'rootline_execution'->>'execution_id'=%s
                      and claim.review_json->'rootline_execution'->>'job_id'=%s
                      and claim.review_json->'rootline_execution'->>'job_sha256'=%s
                      and claim.review_json->'rootline_execution'->>'segment_identity'=%s
                      and claim.review_json->'rootline_execution'->>'zone_id'=%s
                      and not exists (select 1 from public.sam_live_stock_conversation_review_events stop
                        where stop.event_source=%s
                          and stop.review_json->'rootline_execution'->>'execution_id'=%s
                          and stop.review_json->'rootline_execution'->>'action' in
                            ('mark_stopping','record_completed','contain_zone',
                             'record_ambiguous_shutdown','record_claim_recovery')) limit 1""",
                    (EVENT_SOURCE,body.get("zone_execution_id"),body.get("job_id"),
                     body.get("job_sha256"),body.get("segment_identity"),body.get("zone_id"),
                     EVENT_SOURCE,body.get("zone_execution_id")))
                if not cursor.fetchone():
                    return final_rejection("parent_edge_authority_revoked")
            try:
                from modules.telemetry.rootline_command_acceptance import command_execution
                with _command_on_sender_scope(body, connection=(connection
                        if not borehole and not irrigation and body.get("device_type") == "fertilizer_injection_valve"
                        else None)) if command_execution(body) else nullcontext():
                    return dispatch()
            except Exception:
                return {"accepted_unambiguous":False,"status":"managed_sender_outcome_unknown"}


def _append_history(action, body, *, connection=None, append=True):
    from modules.telemetry.rootline_command_acceptance import job_completed
    event_type = {"mark_active": "STARTED", "contain_zone": "AMBIGUOUS",
                  "record_completed": ("COMPLETED" if body.get("objective_satisfied") is True or job_completed(body)
                                       else "PARTIAL")}.get(action)
    if not event_type:
        return False
    from datetime import datetime, timezone
    from modules.telemetry.rootline_irrigation_history import build_typed_history_event
    event_at = _time(body.get("completed_at") or body.get("claimed_at")) or datetime.now(timezone.utc)
    actual = _verified_runtime(body)
    details = {"execution_id": body.get("execution_id"),
        "operating_date": body.get("operating_date"),
        "start_evidence_id": (body.get("start_evidence") or {}).get("evidence_id") or "Unavailable",
        "maximum_runtime_minutes": body.get("planned_runtime_minutes"),
        "verified_runtime_minutes": actual,
        "shutdown_evidence_id": (body.get("shutdown_evidence") or {}).get("evidence_id") or "Unavailable",
        "shutdown_verified": body.get("shutdown_verified") is True,
        "objective_satisfied": body.get("objective_satisfied") is True,
        "job_id": body.get("job_id"),
        "job_sha256": body.get("job_sha256"),
        "job_completed": body.get("job_completed"),
        "segment_number": body.get("segment_number"),
        "cumulative_verified_runtime_seconds": body.get("cumulative_verified_runtime_seconds"),
        "evidence_cutoff": body.get("completed_at") or body.get("claimed_at"),
        "shutdown_observed_at": body.get("completed_at"),
        "provenance": "rootline_execution_coordinator",
        "classification": event_type.lower()}
    from modules.telemetry.rootline_command_acceptance import command_execution, duty_closed
    if command_execution(body):
        details.update(acceptance_mode=body["acceptance_mode"], command_duty_closed=duty_closed(body),
            command_program_completed=body.get("command_program_completed") is True,
            command_job_completed=body.get("command_job_completed") is True,
            commanded_runtime_seconds=body.get("commanded_runtime_seconds"),
            command_on_receipt=body.get("command_on_receipt"), command_off_receipt=body.get("command_off_receipt"),
            command_execution={key: body.get(key) for key in ("execution_id", "device_id", "channel", "claimed_at", "primary_stop_deadline", "acceptance_mode", "shutdown_verified", "command_duty_closed", "command_on_receipt", "command_off_receipt", "command_program_completed", "command_job_completed", "expected_segment_count", "segment_number", "planned_runtime_seconds", "governed_executable_duration_seconds", "reason", "stop_mode") },
            physical_state="Unverified")
        details["command_execution"].update(zone_id=body.get("zone_id"),
            controller_confirmation_required=body.get("controller_confirmation_required"),
            controller_confirmation=body.get("controller_confirmation"),
            controller_contradiction=body.get("controller_contradiction"))
    if body.get("stop_mode") == "scheduled":
        details["stop_mode"] = "scheduled"
    if body.get("state") == "Stopped":
        details.update(terminal_contract=body.get("terminal_contract"),
            terminal_sha256=body.get("terminal_sha256"), reason=body.get("reason"),
            remaining_seconds=body.get("remaining_seconds"),
            weather_stop_evidence=body.get("weather_stop_evidence"),
            partial_observation=body.get("partial_observation"),
            next_action_owner="ROOTLINE", next_trigger=body.get("next_trigger"))
    event_id = "ROOTLINE-HISTORY-" + hashlib.sha256(
        f"{body.get('execution_id')}:{event_type}".encode()).hexdigest()[:24].upper()
    event = build_typed_history_event(event_id=event_id,event_at=event_at,event_type=event_type,
        zone_id=str(body.get("zone_id") or ""),details=details,
        planned_minutes=body.get("planned_runtime_minutes"),actual_minutes=actual)
    try:
        from modules.oom_sakkie.bounded_postgres_read import connect_bounded_rootline_postgres
        with (nullcontext(connection) if connection is not None else
              connect_bounded_rootline_postgres(
                  database_url=os.environ.get("DATABASE_URL"), read_only=False)) as connection:
            with connection.cursor() as cursor:
                if append:
                    cursor.execute("""select public.rootline_append_typed_irrigation_event(
                        %s::text,%s::timestamptz,%s::text,%s::text,
                        %s::numeric,%s::numeric,%s::jsonb)""",
                        (event["irrigation_event_id"],event["event_at"],event["event_type"],event["zone_id"],
                         event["planned_minutes"],event["actual_minutes"],json.dumps(event["details"],
                         sort_keys=True,separators=(",",":"),default=str)))
                    row=cursor.fetchone()
                    if row and row[0]:
                        return True
                cursor.execute("""select event_at,event_type,zone_id,planned_minutes,
                    actual_minutes,details from public.irrigation_events
                    where irrigation_event_id=%s""", (event["irrigation_event_id"],))
                existing = cursor.fetchone()
                if not existing:
                    return False
                existing_details = (existing[5] if isinstance(existing[5], dict)
                                    else json.loads(existing[5]))
                return (existing[0] == _time(event["event_at"])
                        and existing[1] == event["event_type"]
                        and existing[2] == event["zone_id"]
                        and _numeric_equal(existing[3], event["planned_minutes"])
                        and _numeric_equal(existing[4], event["actual_minutes"])
                        and existing_details == event["details"])
    except Exception:
        return False


def _time(value):
    try: return __import__("datetime").datetime.fromisoformat(str(value).replace("Z","+00:00"))
    except (TypeError,ValueError): return None


def _numeric_equal(left, right):
    if left is None or right is None:
        return left is None and right is None
    try:
        from decimal import Decimal, ROUND_HALF_UP
        scale = Decimal("0.01")
        return (Decimal(str(left)).quantize(scale, rounding=ROUND_HALF_UP)
                == Decimal(str(right)).quantize(scale, rounding=ROUND_HALF_UP))
    except (TypeError, ValueError):
        return False


def _verified_runtime(body):
    evidence = body.get("objective_evidence")
    if not isinstance(evidence, dict):
        return None
    value = evidence.get("verified_runtime_minutes")
    try:
        runtime = float(value)
        maximum = float(body.get("planned_runtime_minutes") or 0)
    except (TypeError, ValueError):
        return None
    return runtime if 0 <= runtime <= maximum else None


# First-use A commissioning is an operator operation, never a watering job.
# The existing review table and irrigation lock own its durable sender fence.
_A_COMMISSIONING_SOURCE = "oom_sakkie_rootline_operational_intake"
_A_COMMISSIONING_VERSION = "rootline_a_commissioning_state.v1"
_A_COMMISSIONING_ACTIONS = frozenset({"load_a_commissioning_operation",
    "claim_a_commissioning_before_on", "dispatch_a_commissioning_on_edge",
    "claim_a_commissioning_off_attempt", "finish_a_commissioning",
    "revoke_a_commissioning", "observe_a_commissioning"})
_A_COMMISSIONING_SENDER = ContextVar("rootline_a_commissioning_sender", default=None)
_A_COMMISSIONING_OBSERVER = ContextVar("rootline_a_commissioning_observer", default=None)
_A_NO_SEND_REASONS = frozenset({"transport_not_configured", "provider_capacity_not_available",
    "a_commissioning_sender_refused", "provider_command_deadline_reached",
    "a_commissioning_binding_changed", "a_commissioning_configuration_read_failed"})
_A_COMMISSIONING_SOURCE_PATHS = (
    "modules/telemetry/rootline_ifttt_transport.py",
    "modules/telemetry/rootline_irrigation_execution_store.py",
    "modules/telemetry/rootline_ewelink_request_budget.py",
    "modules/telemetry/rootline_ewelink_readback.py",
    "modules/telemetry/rootline_device_registry.py",
    "modules/telemetry/rootline_ewelink_commissioned_baseline.py",
)


def _a_need(condition, reason):
    if not condition:
        raise ValueError("a_commissioning_" + reason)


def _a_time(value):
    parsed = _time(value)
    _a_need(parsed is not None and parsed.tzinfo is not None
        and parsed.utcoffset() is not None, "aware_time_required")
    return parsed.astimezone(timezone.utc)


def _a_hex(value, length=64):
    return isinstance(value, str) and re.fullmatch("[a-f0-9]{%d}" % length, value) is not None


def _a_operation(value):
    _a_need(_a_hex(value, 32), "operation_identity_invalid")
    return value


def _a_id(operation, phase):
    return "ROOTLINE-OP-" + _a_operation(operation) + "-" + phase


def _a_rows(connection, operation):
    with connection.cursor() as cursor:
        cursor.execute("""select review_json->'rootline_operational_intake'
            from public.sam_live_stock_conversation_review_events
            where event_source=%s
              and review_json->'rootline_operational_intake'->>'operation_id'=%s
            order by created_at,review_event_id""", (_A_COMMISSIONING_SOURCE, operation))
        rows = [row[0] for row in cursor.fetchall()]
    _a_need(all(isinstance(row, dict) for row in rows), "canonical_rows_invalid")
    return rows


def _a_phase(rows, operation, phase):
    matching = [row for row in rows if row.get("event_id") == _a_id(operation, phase)]
    _a_need(len(matching) <= 1, "duplicate_canonical_phase")
    return matching[0] if matching else None


def is_a_commissioning_duty(value):
    """Exact operator-claim family, never an ordinary execution or bypass flag."""
    operation = value.get("operation_id")
    return (_a_hex(operation, 32) and value.get("version") == _A_COMMISSIONING_VERSION
        and value.get("purpose") == "operator_commissioning" and value.get("phase") == "A-CLAIM"
        and value.get("execution_id") == _a_id(operation, "A-EXECUTION")
        and value.get("device_id") == "100204e9bc" and value.get("channel") == 4
        and value.get("zone_id") == "A12345")


def _a_observation_valid(row, claim, *, target_state):
    from modules.telemetry.rootline_ifttt_transport import (
        a_commissioning_final_off_verified, a_commissioning_start_verified)
    validate = a_commissioning_start_verified if target_state == "ON" else a_commissioning_final_off_verified
    return (_a_time(claim["claimed_at"]) <= _a_time(row.get("database_read_started_at"))
        <= _a_time(row.get("database_read_completed_at")) <= _a_time(row.get("recorded_at"))
        and _a_time(row.get("read_started_at")) <= _a_time(row.get("read_completed_at"))
        and validate(row.get("observation"), now=_a_time(row.get("read_completed_at")),
            after=_a_time(row.get("read_started_at"))))


def _a_projection(rows, operation):
    claim = _a_phase(rows, operation, "A-CLAIM")
    if claim is None:
        _a_need(not any(row.get("version") == _A_COMMISSIONING_VERSION for row in rows),
            "orphan_canonical_phase")
        return {"operation_id": operation, "operation_claim": None,
            "on_spent": False, "off_attempts": 0, "retired": False, "unresolved": False,
            "startup_state": "unclaimed", "delivered_start": None, "known_no_send": None}
    _a_need(is_a_commissioning_duty(claim)
        and type(claim.get("channel")) is int, "canonical_claim_invalid")
    digest = _event_digest(claim)
    phases = [row for row in rows if row.get("version") == _A_COMMISSIONING_VERSION
        and row.get("event_id") != claim["event_id"]]
    allowed = {"A-ON", "A-OFF-1", "A-OFF-2", "A-OFF-3", "A-REVOKED", "A-RETIRED",
        "A-NO-SEND", "A-STARTED"}
    _a_need(all(row.get("phase") in allowed
        and row.get("event_id") == _a_id(operation, row["phase"])
        and row.get("claim_sha256") == digest for row in phases), "canonical_phase_changed")
    on = _a_phase(rows, operation, "A-ON")
    stopped = _a_phase(rows, operation, "A-REVOKED")
    no_send = _a_phase(rows, operation, "A-NO-SEND")
    start = _a_phase(rows, operation, "A-STARTED")
    if no_send is not None:
        attempt = _a_phase(rows, operation, "ATTEMPT") or {}
        grant = (attempt.get("details") or {}).get("a_commissioning_grant") or {}
        expected_source = ((grant.get("runtime") or {}).get("source_pins") or {}).get(
            "modules/telemetry/rootline_ifttt_transport.py")
        _a_need(on is not None and start is None
            and no_send.get("on_slot_sha256") == _event_digest(on)
            and no_send.get("reason") in _A_NO_SEND_REASONS
            and no_send.get("provider_command_attempted") is False
            and no_send.get("provenance") == "installed_a_sender_pre_command_refusal.v1"
            and _a_hex(expected_source) and no_send.get("transport_source_sha256") == expected_source
            and _a_time(on["recorded_at"]) <= _a_time(no_send["recorded_at"]),
            "no_send_provenance_invalid")
    if start is not None:
        _a_need(on is not None and no_send is None
            and start.get("on_slot_sha256") == _event_digest(on)
            and _a_time(on["recorded_at"]) <= _a_time(start.get("database_read_started_at"))
            and _a_observation_valid(start, claim, target_state="ON")
            and start.get("within_startup_window") is (
                _a_time(start["database_read_completed_at"]) <= _a_time(claim["startup_verification_deadline"])),
            "delivered_start_invalid")
    startup = "delivered_start" if start else "source_proven_no_send" if no_send else "outstanding" if on else "never_sent"
    retired = _a_phase(rows, operation, "A-RETIRED")
    if retired is not None:
        _a_need(stopped is not None and startup != "outstanding"
            and retired.get("safe_branch") == startup
            and retired.get("shutdown_verified") is True
            and retired.get("reserve_release_verified") is True
            and retired.get("watering_credit_created") is False
            and _a_time(stopped["recorded_at"]) <= _a_time(retired.get("database_read_started_at"))
            and retired.get("final_off_evidence") == retired.get("observation")
            and _a_observation_valid(retired, claim, target_state="OFF"), "retirement_invalid")
        if start:
            _a_need(retired.get("delivered_start_sha256") == _event_digest(start)
                and _a_time(start["recorded_at"]) <= _a_time(retired["database_read_started_at"])
                and _a_time(start["read_completed_at"]) <= _a_time(retired["read_started_at"]),
                "retirement_precedes_delivered_start")
        elif no_send:
            _a_need(retired.get("known_no_send_sha256") == _event_digest(no_send)
                and _a_time(no_send["recorded_at"]) <= _a_time(retired["database_read_started_at"]),
                "retirement_precedes_no_send")
    return {"operation_id": operation, "operation_claim": claim, "on_spent": on is not None,
        "off_attempts": sum(_a_phase(rows, operation, "A-OFF-" + str(n)) is not None for n in (1, 2, 3)),
        "revoked": stopped is not None, "retired": retired is not None, "unresolved": retired is None,
        "startup_state": startup, "delivered_start": start, "known_no_send": no_send,
        "watering_credit_created": False, "native_auto_off_proven": False}


def _a_commissioning_unresolved(connection):
    # No age, expiry, helper completion or ordinary history can release this fence.
    # Retain each A operation's original ATTEMPT grant as well as its A phases:
    # the unchanged reducer needs that source provenance to verify no-send.
    # Keep malformed A anchors too, even when their operation identity is absent.
    with connection.cursor() as cursor:
        cursor.execute("""with journal as (
            select review_json->'rootline_operational_intake' as body,
                created_at,review_event_id,
                (review_json->'rootline_operational_intake'->>'version'=%s
                 or review_json->'rootline_operational_intake'->>'phase' like 'A-%%') as a_state
            from public.sam_live_stock_conversation_review_events
            where event_source=%s)
            select body from journal where a_state
                or body->>'operation_id' in (
                    select body->>'operation_id' from journal where a_state)
            order by created_at,review_event_id""", (_A_COMMISSIONING_VERSION, _A_COMMISSIONING_SOURCE))
        rows = [row[0] for row in cursor.fetchall()]
    try:
        _a_need(all(isinstance(row, dict) and _a_hex(row.get("operation_id"), 32)
            for row in rows), "fence_rows_invalid")
        for operation in {row["operation_id"] for row in rows}:
            if _a_projection([row for row in rows if row["operation_id"] == operation], operation)["unresolved"]:
                return True
    except (ValueError, TypeError, KeyError):
        return True
    return False


def _a_normal_irrigation_unresolved(connection):
    with connection.cursor() as cursor:
        cursor.execute("""select review_json->'rootline_execution'
            from public.sam_live_stock_conversation_review_events where event_source=%s
            order by created_at,review_event_id""", (EVENT_SOURCE,))
        rows = [row[0] for row in cursor.fetchall()]
    if any(not isinstance(row, dict) or not isinstance(row.get("action"), str) for row in rows):
        return True
    terminal = {row.get("execution_id") for row in rows
        if _terminal_closes_active(row) or _verified_not_dispatched(row, rows)}
    return any(row.get("action") in {"claim_before_on", "mark_active", "mark_stopping"}
        and row.get("execution_id") not in terminal for row in rows)


def _a_write(connection, operation, phase, material):
    from modules.sales.sam_live_stock_launch_control import (
        build_sam_live_stock_review_event, record_sam_live_stock_review_event)
    now = connection.execute("select clock_timestamp()").fetchone()[0]
    body = {**material, "event_id": _a_id(operation, phase),
        "mission_id": "RMQ-20260813-04", "operation_id": operation,
        "mode": "A_CH4", "version": _A_COMMISSIONING_VERSION,
        "purpose": "operator_commissioning", "phase": phase,
        "recorded_at": now.isoformat(), "watering_credit_created": False}
    event = build_sam_live_stock_review_event({"conversation_id": body["mission_id"]}, {}, {},
        {"score": 0, "safe_to_send": False, "recommended_action": "rootline_operational_intake"},
        event_source=_A_COMMISSIONING_SOURCE)
    event.update(review_event_id=body["event_id"], chatwoot_conversation_id=body["mission_id"],
        review_json={"rootline_operational_intake": body}, decision_json={}, facts_json={},
        customer_message_excerpt="", sam_reply_excerpt="")
    result, status = record_sam_live_stock_review_event(event,
        connect_factory=lambda: nullcontext(connection), created_at=now)
    _a_need(status < 400 and result.get("success") is True
        and result.get("created") is True, "phase_write_unproven")
    _a_need(_a_phase(_a_rows(connection, operation), operation, phase) == body,
        "phase_readback_mismatch")
    return body


def _a_grant(rows, operation, grant_digest, now):
    attempt = _a_phase(rows, operation, "ATTEMPT")
    command = _a_phase(rows, operation, "COMMAND")
    _a_need(isinstance(attempt, dict) and isinstance(command, dict), "root_journal_required")
    grant = (attempt.get("details") or {}).get("a_commissioning_grant")
    _a_need(isinstance(grant, dict) and _a_hex(grant_digest)
        and _event_digest(grant) == grant_digest, "canonical_grant_changed")
    exact = {"contract_version": "rootline_a_operator_grant.v1", "mission_id": "RMQ-20260813-04",
        "operation_id": operation, "zone_id": "A12345", "device_id": "100204e9bc", "channel": 4,
        "provider_account_binding": "ewelink_owner_account", "on_event": "irrigation_1_ch4_on",
        "off_event": "irrigation_1_ch4_off", "native_fail_stop_seconds": 3599,
        "max_on_attempts": 1, "max_off_attempts": 3, "ordinary_a_enabled": False,
        "standing_authority": False, "automatic_on_retry": False}
    _a_need(all(type(grant.get(key)) is type(value) and grant[key] == value
        for key, value in exact.items()), "grant_scope_invalid")
    owner = grant.get("owner_instruction")
    _a_need(isinstance(owner, dict) and owner.get("source") == "owner_codex_chat"
        and isinstance(owner.get("reference"), str) and bool(owner["reference"].strip())
        and _a_hex(owner.get("artifact_sha256")) and _a_hex(grant.get("root_review_sha256")),
        "owner_review_required")
    start, expiry, recovery = (_a_time(grant.get(key))
        for key in ("not_before", "on_expires_at", "recovery_deadline"))
    _a_need(start <= now < expiry <= recovery and recovery > start
        and recovery - start <= timedelta(hours=2)
        and _a_time(grant.get("owner_instruction_received_at")) <= start,
        "grant_window_closed")
    _a_need(type(grant.get("maximum_runtime_seconds")) is int
        and 1 <= grant["maximum_runtime_seconds"] <= 3599, "runtime_limit_invalid")
    _a_need(grant.get("observation_mode") in {"control_pulse", "native_timeout"}
        and type(grant.get("startup_verification_seconds")) is int
        and 1 <= grant["startup_verification_seconds"] <= 30
        and type(grant.get("observation_read_margin_seconds")) is int
        and 1 <= grant["observation_read_margin_seconds"] <= 60
        and expiry < _a_time(grant.get("observation_deadline")) < recovery,
        "observation_window_invalid")
    if grant["observation_mode"] == "native_timeout":
        _a_need(grant["maximum_runtime_seconds"] == 3599, "native_setting_changed")
    _a_need(type(grant.get("configuration_generation")) is int
        and grant["configuration_generation"] >= 1
        and _a_hex(grant.get("configuration_baseline_sha256"))
        and _a_hex(grant.get("configuration_sha256"))
        and _a_hex(grant.get("provider_account_digest"))
        and isinstance(grant.get("firmware"), str) and bool(grant["firmware"]),
        "configuration_binding_invalid")
    runtime = grant.get("runtime") or {}
    _a_need(_a_hex(runtime.get("revision"), 40)
        and runtime["revision"] == os.environ.get("RENDER_GIT_COMMIT")
        and runtime.get("service_id") == os.environ.get("RENDER_SERVICE_ID")
        and bool(runtime.get("service_id"))
        and runtime.get("hostname") == socket.gethostname()
        and str(os.environ.get("ROOTLINE_A_ENABLED") or "").lower() != "true",
        "loaded_runtime_changed")
    pins = runtime.get("source_pins")
    _a_need(isinstance(pins, dict) and set(pins) == set(_A_COMMISSIONING_SOURCE_PATHS),
        "source_pins_required")
    root = Path(__file__).resolve().parents[2]
    _a_need(all(_a_hex(pin) and hashlib.sha256((root / name).read_bytes()).hexdigest() == pin
        for name, pin in pins.items()), "installed_source_changed")
    for row, phase in ((attempt, "ATTEMPT"), (command, "COMMAND")):
        _a_need(row.get("version") == "rootline_owner_operator_commissioning.v1"
            and row.get("mode") == "A_CH4" and row.get("mission_id") == grant["mission_id"]
            and row.get("source") == "owner_codex_operator"
            and row.get("state") == "operator_commissioning_" + phase.lower()
            and row.get("owner_instruction") == owner
            and row.get("owner_instruction_received_at") == grant["owner_instruction_received_at"]
            and row.get("source_revision") == runtime["revision"]
            and row.get("deployed_revision") == runtime["revision"]
            and row.get("root_review_sha256") == grant["root_review_sha256"]
            and start <= _a_time(row.get("recorded_at")) <= now, "root_journal_binding_changed")
    _a_need((command.get("details") or {}).get("a_commissioning_grant_sha256") == grant_digest,
        "command_grant_changed")
    _a_need(not any(_a_phase(rows, operation, phase) is not None
        for phase in ("REVOKED", "RECOVERY", "CONTAINED", "COMPLETED", "A-REVOKED",
                      "A-OFF-1", "A-OFF-2", "A-OFF-3", "A-RETIRED")), "on_grant_stopped")
    return grant, command


def _a_claim_matches(state, supplied):
    _a_need(isinstance(supplied, dict) and state["operation_claim"] == supplied,
        "canonical_claim_changed")
    _a_need(not state["retired"], "operation_retired")
    return state["operation_claim"]


def _a_on_permitted(connection, rows, claim, configuration):
    from modules.telemetry.rootline_ifttt_transport import validate_a_commissioning_configuration
    now = connection.execute("select clock_timestamp()").fetchone()[0]
    grant, _ = _a_grant(rows, claim["operation_id"], claim["grant_sha256"], now)
    _a_need(timedelta(0) <= now - _a_time(claim["claimed_at"]) <= timedelta(seconds=30)
        and now < _a_time(claim["primary_stop_deadline"]), "on_edge_expired")
    validate_a_commissioning_configuration(configuration, grant=grant, now=now,
        after=_a_time(claim["claimed_at"]))
    _a_need(not _a_normal_irrigation_unresolved(connection), "normal_irrigation_unresolved")
    return grant


def authorize_a_commissioning_sender(operation_claim, state, idempotency_key, configuration=None):
    """Private locked capability; a dict, boolean or replayed claim cannot send."""
    context = _A_COMMISSIONING_SENDER.get()
    _a_need(isinstance(context, _ACommissioningSender) and not context.used
        and context.state == state and context.claim == operation_claim
        and idempotency_key == context.key, "locked_sender_required")
    connection, claim = context.connection, context.claim
    operation = claim["operation_id"]
    rows = _a_rows(connection, operation)
    projection = _a_projection(rows, operation)
    _a_claim_matches(projection, claim)
    _a_need(_a_phase(rows, operation, context.phase) == context.slot, "consumed_slot_changed")
    if state == "ON":
        grant = _a_on_permitted(connection, rows, claim, configuration)
        deadline = min(_a_time(grant["on_expires_at"]),
            _a_time(claim["claimed_at"]) + timedelta(seconds=30),
            _a_time(claim["primary_stop_deadline"]))
        remaining = (deadline - datetime.now(timezone.utc)).total_seconds()
        _a_need(remaining > 0, "on_edge_expired")
        edge_deadline = time.monotonic() + remaining
    else:
        _a_need(state == "OFF" and context.phase in {"A-OFF-1", "A-OFF-2", "A-OFF-3"},
            "owned_off_slot_required")
        # Exact owned OFF survives expiry, revocation and unavailable A proof.
        edge_deadline = None
    context.used = True
    return edge_deadline


class _ACommissioningSender:
    def __init__(self, connection, claim, state, phase, slot):
        self.connection, self.claim, self.state = connection, claim, state
        self.phase, self.slot, self.used = phase, slot, False
        self.network_attempted, self.known_no_send = False, None
        suffix = ":ON" if state == "ON" else ":OFF:" + phase.rsplit("-", 1)[1]
        self.key = claim["execution_id"] + suffix


    def note_known_no_send(self, reason):
        _a_need(not self.network_attempted and reason in _A_NO_SEND_REASONS, "no_send_marker_invalid")
        if self.state == "ON": self.known_no_send = reason

    def note_network_attempt(self):
        _a_need(self.known_no_send is None, "no_send_marker_conflict")
        self.network_attempted = True


class _ACommissioningObserver:
    def __init__(self, claim):
        self.claim, self.read_performed = claim, False
        self.safe_to_release, self.final_evidence = False, None


def _a_read_observation(connection, claim, transport, context):
    from modules.telemetry.rootline_ewelink_request_budget import execution_duty
    database_start = connection.execute("select clock_timestamp()").fetchone()[0]
    _a_need(database_start <= _a_time(claim["recovery_deadline"]), "observation_window_closed")
    app_start = datetime.now(timezone.utc)
    with execution_duty(claim, deadline=claim["recovery_deadline"]):
        value = transport.read_a_commissioning_output(operation_claim=claim)
    app_end = datetime.now(timezone.utc)
    database_end = connection.execute("select clock_timestamp()").fetchone()[0]
    _a_need(database_end <= _a_time(claim["recovery_deadline"]), "observation_window_closed")
    _a_need(context.read_performed, "typed_observation_unproven")
    return {"observation": value, "read_started_at": app_start.isoformat(),
        "read_completed_at": app_end.isoformat(), "database_read_started_at": database_start.isoformat(),
        "database_read_completed_at": database_end.isoformat()}


def _a_commissioning_store(action, payload):
    from modules.oom_sakkie.bounded_postgres_read import (
        connect_bounded_rootline_postgres, is_database_unavailable)
    from modules.telemetry.rootline_ewelink_request_budget import execution_duty
    body = dict(payload or {})
    operation = body.get("operation_id") or (body.get("operation_claim") or {}).get("operation_id")
    observer = None
    try:
        operation = _a_operation(operation)
        def connect():
            return connect_bounded_rootline_postgres(database_url=os.environ.get("DATABASE_URL"),
                read_only=action == "load_a_commissioning_operation")
        with connect() as connection:
            if action != "load_a_commissioning_operation":
                connection.execute("select pg_advisory_xact_lock(%s)", (1874320911,))
            rows = _a_rows(connection, operation)
            state = _a_projection(rows, operation)
            if action == "load_a_commissioning_operation":
                return {"success": True, **state}
            if action == "claim_a_commissioning_before_on":
                _a_need(set(body) == {"operation_id", "grant_sha256", "configuration",
                    "provider_capacity_permit"}, "claim_shape_invalid")
                _a_need(state["operation_claim"] is None, "operation_already_claimed")
                now = connection.execute("select clock_timestamp()").fetchone()[0]
                grant, command = _a_grant(rows, operation, body["grant_sha256"], now)
                from modules.telemetry.rootline_ifttt_transport import validate_a_commissioning_configuration
                validate_a_commissioning_configuration(body["configuration"], grant=grant, now=now)
                _a_need((command.get("details") or {}).get("configuration_snapshot_sha256")
                    == _event_digest(body["configuration"]), "command_snapshot_changed")
                _a_need(not _a_commissioning_unresolved(connection)
                    and not _a_normal_irrigation_unresolved(connection), "controller_unresolved")
                _a_need(isinstance(body["provider_capacity_permit"], str)
                    and bool(body["provider_capacity_permit"]), "provider_capacity_required")
                on_admission = min(now + timedelta(seconds=30), _a_time(grant["on_expires_at"]))
                startup = on_admission + timedelta(seconds=grant["startup_verification_seconds"])
                observation = _a_time(grant["observation_deadline"])
                if grant["observation_mode"] == "native_timeout":
                    # IFTTT admission is not physical ON. This is a planned
                    # ceiling only; the helper must prove timely actual ON and
                    # derive its native interval from that first own receipt.
                    _a_need(observation >= startup + timedelta(seconds=3599),
                        "native_observation_window_too_short")
                    primary = min(observation, startup + timedelta(
                        seconds=3599 + grant["observation_read_margin_seconds"]))
                else:
                    primary = now + timedelta(seconds=grant["maximum_runtime_seconds"])
                    _a_need(primary <= observation, "pulse_observation_window_too_short")
                _a_need(primary < _a_time(grant["recovery_deadline"]), "recovery_window_too_short")
                claim = _a_write(connection, operation, "A-CLAIM", {
                    "execution_id": _a_id(operation, "A-EXECUTION"), "zone_id": "A12345",
                    "device_id": "100204e9bc", "channel": 4,
                    "grant_sha256": body["grant_sha256"],
                    "provider_capacity_permit": body["provider_capacity_permit"],
                    "claimed_at": now.isoformat(),
                    "primary_stop_deadline": primary.isoformat(),
                    "on_admission_deadline": on_admission.isoformat(),
                    "startup_verification_deadline": min(startup, primary).isoformat(),
                    "commissioning_observation_deadline": primary.isoformat(),
                    "recovery_deadline": grant["recovery_deadline"],
                    "observation_mode": grant["observation_mode"],
                    "observation_read_margin_seconds": grant["observation_read_margin_seconds"],
                    "native_fail_stop_seconds": 3599,
                    "configuration": body["configuration"]})
                return {"success": True, "created": True, "operation_claim": claim,
                    "history_event_created": False}
            claim = _a_claim_matches(state, body.get("operation_claim"))
            if action == "revoke_a_commissioning":
                _a_need(not state.get("revoked"), "already_revoked")
                row = _a_write(connection, operation, "A-REVOKED", {"claim_sha256": _event_digest(claim)})
                return {"success": True, "created": True, "revocation": row}
            transport = body.get("transport")
            from modules.telemetry.rootline_ifttt_transport import RootlineIFTTTTransport
            _a_need(type(transport) is RootlineIFTTTTransport, "installed_transport_required")
            if action in {"observe_a_commissioning", "finish_a_commissioning"}:
                _a_need(set(body) == {"operation_claim", "transport"}, "observation_shape_invalid")
                finishing = action == "finish_a_commissioning"
                if finishing and state["startup_state"] == "outstanding":
                    return {"success": False, "created": False,
                        "status": "a_commissioning_startup_outstanding", "startup_state": "outstanding",
                        "provider_read_performed": False, "unresolved": True, "reserve_released": False}
                if finishing and not state["revoked"]:
                    # The same lock fences both not-yet-consumed and delayed
                    # local senders. A committed retirement can never race ON.
                    _a_write(connection, operation, "A-REVOKED", {"claim_sha256": _event_digest(claim)})
                context = observer = _ACommissioningObserver(claim)
                token = _A_COMMISSIONING_OBSERVER.set(context)
                try:
                    material = _a_read_observation(connection, claim, transport, context)
                    current = _a_projection(_a_rows(connection, operation), operation)
                    _a_claim_matches(current, claim)
                    if not finishing:
                        from modules.telemetry.rootline_ifttt_transport import a_commissioning_start_verified
                        if (current["on_spent"] and current["known_no_send"] is None
                                and current["delivered_start"] is None
                                and a_commissioning_start_verified(material["observation"],
                                    now=_a_time(material["read_completed_at"]),
                                    after=_a_time(material["read_started_at"]))):
                            _a_write(connection, operation, "A-STARTED", {
                                **material, "claim_sha256": _event_digest(claim),
                                "on_slot_sha256": _event_digest(_a_phase(rows, operation, "A-ON")),
                                "within_startup_window": _a_time(material["database_read_completed_at"])
                                    <= _a_time(claim["startup_verification_deadline"])})
                            current = _a_projection(_a_rows(connection, operation), operation)
                        return {"success": True, "created": current["delivered_start"] != state["delivered_start"],
                            "observation": material["observation"], "delivered_start": current["delivered_start"],
                            "startup_state": current["startup_state"], "provider_read_performed": True,
                            "unresolved": True, "reserve_released": False, "history_event_created": False}
                    from modules.telemetry.rootline_ifttt_transport import a_commissioning_final_off_verified
                    _a_need(current["startup_state"] != "outstanding"
                        and a_commissioning_final_off_verified(material["observation"],
                            now=_a_time(material["read_completed_at"]),
                            after=_a_time(material["read_started_at"])), "final_off_unproven")
                    start, no_send = current["delivered_start"], current["known_no_send"]
                    if start:
                        _a_need(_a_time(start["recorded_at"]) <= _a_time(material["database_read_started_at"])
                            and _a_time(start["read_completed_at"]) <= _a_time(material["read_started_at"]),
                            "final_off_precedes_start")
                    context.safe_to_release, context.final_evidence = True, material["observation"]
                    try:
                        with execution_duty(claim, deadline=claim["recovery_deadline"]):
                            released = transport.release_a_commissioning_capacity(
                                operation_claim=claim, evidence=material["observation"])
                        _a_need(released is True, "reserve_release_unproven")
                    except Exception:
                        return {"success": False, "created": False,
                            "status": "a_commissioning_reserve_release_unresolved", "provider_read_performed": True,
                            "observation": material["observation"], "unresolved": True, "reserve_released": False}
                    row = _a_write(connection, operation, "A-RETIRED", {
                        **material, "claim_sha256": _event_digest(claim), "shutdown_verified": True,
                        "final_off_evidence": material["observation"], "safe_branch": current["startup_state"],
                        "delivered_start_sha256": _event_digest(start) if start else None,
                        "known_no_send_sha256": _event_digest(no_send) if no_send else None,
                        "reserve_release_verified": True, "on_spent": current["on_spent"],
                        "off_attempts": current["off_attempts"], "native_auto_off_proven": False})
                    _a_need(_a_projection(_a_rows(connection, operation), operation)["retired"], "retirement_readback_failed")
                    return {"success": True, "created": True, "retirement": row,
                        "provider_read_performed": True, "reserve_released": True, "history_event_created": False}
                finally:
                    _A_COMMISSIONING_OBSERVER.reset(token)
            if action == "dispatch_a_commissioning_on_edge":
                _a_need(not state["on_spent"], "on_already_consumed")
                # Grant is checked before consumption and once more at the final
                # sender edge. The fresh provider snapshot is taken in txn 2.
                now = connection.execute("select clock_timestamp()").fetchone()[0]
                _a_grant(rows, operation, claim["grant_sha256"], now)
                _a_need(timedelta(0) <= now - _a_time(claim["claimed_at"]) <= timedelta(seconds=30),
                    "on_edge_expired")
                phase, desired = "A-ON", "ON"
            else:
                _a_need(action == "claim_a_commissioning_off_attempt", "action_invalid")
                attempt = body.get("attempt")
                _a_need(type(attempt) is int and 1 <= attempt <= 3
                    and attempt == state["off_attempts"] + 1, "off_slot_exhausted_or_replayed")
                phase, desired = "A-OFF-" + str(attempt), "OFF"
            slot = _a_write(connection, operation, phase, {"claim_sha256": _event_digest(claim)})
        # The consumed slot is committed BEFORE the sender transaction. A crash
        # or rollback after network I/O cannot make it reusable.
        with connect() as connection:
            connection.execute("select pg_advisory_xact_lock(%s)", (1874320911,))
            rows = _a_rows(connection, operation)
            current = _a_projection(rows, operation)
            _a_claim_matches(current, claim)
            _a_need(_a_phase(rows, operation, phase) == slot, "consumed_slot_changed")
            context = _ACommissioningSender(connection, claim, desired, phase, slot)
            token = _A_COMMISSIONING_SENDER.set(context)
            try:
                with execution_duty(claim):
                    result = transport.set_a_commissioning_state(operation_claim=claim,
                        state=desired, idempotency_key=context.key)
            finally:
                _A_COMMISSIONING_SENDER.reset(token)
            if desired == "ON" and context.known_no_send is not None and not context.network_attempted:
                _a_write(connection, operation, "A-NO-SEND", {
                    "claim_sha256": _event_digest(claim), "on_slot_sha256": _event_digest(slot),
                    "reason": context.known_no_send, "provider_command_attempted": False,
                    "provenance": "installed_a_sender_pre_command_refusal.v1",
                    "transport_source_sha256": hashlib.sha256((Path(__file__).resolve().parents[2]
                        / "modules/telemetry/rootline_ifttt_transport.py").read_bytes()).hexdigest()})
            settled = _a_projection(_a_rows(connection, operation), operation)
            return {"success": True, "created": True, "slot": slot,
                "sender_authorized": context.used, "outcome": result,
                "startup_state": settled["startup_state"], "known_no_send": settled["known_no_send"],
                "history_event_created": False}
    except (ValueError, TypeError, KeyError) as exc:
        return {"success": False, "created": False, "status": str(exc),
            "accepted_unambiguous": False,
            "provider_read_performed": bool(observer and observer.read_performed)}
    except Exception as exc:
        if is_database_unavailable(exc):
            raise RootlineExecutionStoreUnavailable(action) from exc
        # A spent phase stays spent even if the transport or post-send read fails.
        return {"success": False, "created": False, "status": "a_commissioning_outcome_unknown",
            "accepted_unambiguous": False,
            "provider_read_performed": bool(observer and observer.read_performed)}


def _scheduled_irrigation_claim_valid(body, canonical, now):
    from modules.telemetry.rootline_execution_authority import validate_execution_eligibility
    from modules.telemetry.rootline_device_registry import get_device_contract
    artifact = {key: value for key, value in canonical.items() if key not in {"action", "event_id"}}
    if (body.get("stop_mode") != "scheduled" or artifact.get("stop_mode") != "scheduled"
            or validate_execution_eligibility(artifact, now=now) is None):
        return False
    output = get_device_contract(body.get("zone_id"))
    claimed = _time(body.get("claimed_at")); deadline = _time(body.get("primary_stop_deadline"))
    return bool(output and body.get("device_id") == output["device_id"]
        and body.get("channel") == output["channel"] and claimed is not None
        and timedelta(0) <= now-claimed <= timedelta(seconds=30)
        and body.get("planned_runtime_seconds") == artifact["maximum_duration_seconds"]
        and deadline == claimed + timedelta(seconds=artifact["maximum_duration_seconds"])
        and body.get("native_fail_stop_deadline") is None
        and body.get("segment_number") == artifact.get("current_segment")
        and all(body.get(key) == artifact.get(key) for key in (
            "execution_id", "eligibility_id", "eligibility_sha256", "consumption_key", "zone_id", "channel",
            "job_id", "job_sha256", "segment_identity", "operating_date", "expected_segment_count",
            "requested_total_duration_seconds", "requested_total_duration_minutes",
            "governed_executable_duration_seconds", "segment_requested_seconds")))


def _scheduled_auxiliary_claim_valid(body, stored, now):
    from modules.telemetry.rootline_auxiliary_management import validate_auxiliary_eligibility
    from datetime import datetime,timedelta
    artifact={k:v for k,v in stored.items() if k not in {"action","event_id"}}
    if not validate_auxiliary_eligibility(artifact,now=now) or artifact.get("stop_mode")!="scheduled":
        return False
    immutable=("execution_id","eligibility_id","eligibility_sha256","consumption_key",
        "auxiliary_device_id","device_type","device_id","channel","zone_id","job_id",
        "job_sha256","segment_identity","zone_execution_id","pulse_number","phase_number",
        "batch_generation","maximum_duration_seconds","stop_mode","acceptance_mode","mixer_session","injection_policy")
    if any(body.get(k)!=artifact.get(k) for k in immutable): return False
    try:
        claimed=datetime.fromisoformat(body["claimed_at"])
        deadline=datetime.fromisoformat(body["primary_stop_deadline"])
        return (timedelta(0)<=now-claimed<=timedelta(seconds=30)
            and deadline==claimed+timedelta(seconds=artifact["maximum_duration_seconds"]))
    except (ValueError,TypeError,KeyError): return False


_BOREHOLE_CONDITION_ACTION = "record_borehole_condition_state"


def _latest_borehole_conditions(cursor):
    cursor.execute("""select review_json->'rootline_execution'
        from public.sam_live_stock_conversation_review_events where event_source=%s
          and review_json->'rootline_execution'->>'action'=%s
        order by coalesce((review_json->'rootline_execution'->>'state_generation')::bigint,0) desc,
                 created_at desc,review_event_id desc limit 1""", (EVENT_SOURCE, _BOREHOLE_CONDITION_ACTION))
    row = cursor.fetchone()
    return dict(row[0]) if row and isinstance(row[0], dict) else {}


def _current_borehole_conditions_match(cursor, body, now):
    expected = body.get("condition_evidence") or {}
    current = _latest_borehole_conditions(cursor)
    assessed = _time(current.get("assessed_at"))
    from modules.telemetry.rootline_cycle_budget import CYCLE_WORK_SECONDS
    snapshot_valid = (current.get("event_id") == expected.get("event_id") and bool(current.get("event_id"))
        and current.get("start_eligible") is True and current.get("stop_required") is False
        and assessed is not None and timedelta(0) <= now-assessed <= timedelta(seconds=CYCLE_WORK_SECONDS))
    if not snapshot_valid:
        return False
    facts = _current_borehole_manual_interlocks(cursor, now)
    return not (facts.get("manual_off_active") is True or facts.get("manual_isolation_active") is True)


def _current_borehole_manual_interlocks(cursor, now):
    # Read through the caller's locked transaction. The intake writer uses the
    # same output lock, so an OFF/isolation committed first cannot be missed by
    # either claim or final ON admission. An already-dispatched ON remains owned.
    cursor.execute("""select review_json->'rootline_operational_intake'->'outcome'
        from public.sam_live_stock_conversation_review_events
        where event_source='oom_sakkie_rootline_operational_intake'
          and review_json->'rootline_operational_intake'->>'state'
            in ('completed','contextual_followup_completed')
          and jsonb_typeof(review_json->'rootline_operational_intake'->'outcome'->'borehole_interlocks')='object'
        order by created_at,review_event_id""")
    observations = []
    for row in cursor.fetchall():
        outcome = row[0] if isinstance(row[0], dict) else {}
        fact = outcome.get("borehole_interlocks") or {}
        observations.append({**fact, "provider_message_id": fact.get("provider_message_id") or outcome.get("provider_message_id")})
    from modules.telemetry.rootline_water_energy_plan import _project_borehole_interlocks
    return _project_borehole_interlocks(observations, now) or {}


def _assess_borehole_conditions(body):
    """One existing-store lock preserves forecast opportunity and rain holds."""
    from modules.oom_sakkie.bounded_postgres_read import connect_bounded_rootline_postgres
    from modules.telemetry.rootline_borehole_conditions import assess_weather, advance_conditions
    with connect_bounded_rootline_postgres(database_url=os.environ.get("DATABASE_URL"), read_only=False,
            read_committed=True, reuse_local_settings=True, native_begin_read_committed=True,
            local_settings_profile="borehole_conditions") as connection:
        with connection.cursor() as cursor:
            cursor.execute("select pg_advisory_xact_lock(%s)", (1874320911,))
            cursor.execute("select clock_timestamp()")
            now = cursor.fetchone()[0]
            prior = _latest_borehole_conditions(cursor)
            active = _active_borehole(_borehole_state_rows(cursor))
            weather = assess_weather(body.get("weather_snapshot"), now=now)
            state = advance_conditions(prior, weather=weather, forecast=body.get("forecast"), active=active, now=now)
            if body.get("protection_safe") is False:
                state.update(start_eligible=False, stop_required=True, reason="explicit_protection_or_manual_stop")
            elif body.get("protection_safe") is not True:
                state.update(start_eligible=False, reason="protection_observation_unavailable")
            # Transaction start timestamps can precede a lock wait. Serialize
            # state generations rather than ordering this state by created_at.
            state["state_generation"] = int(prior.get("state_generation") or 0) + 1
            state["protection_evidence"] = body.get("protection_evidence")
            state["protection_safe"] = body.get("protection_safe")
            state["execution_id"] = "ROOTLINE-BOREHOLE-CONDITIONS"
            saved = _insert_managed_event(cursor, _BOREHOLE_CONDITION_ACTION, state)
            return {**state, "event_id": saved["event_id"], "success": saved["success"]}


_AUXILIARY_STARTUP_ABORT = "rootline_auxiliary_startup_abort.v1"
_AUXILIARY_UNSTARTED_ABORT = "rootline_auxiliary_startup_abort.v2"
_AUXILIARY_COMMAND_ABORT = "rootline_auxiliary_startup_abort.v3"
_AUXILIARY_STARTUP_ABORT_ACTION = "record_auxiliary_startup_aborted"


def _auxiliary_startup_abort_preimage(rows, containment_event_id, *, command_only=False):
    """Read the complete history: absent dispatch and unknown dispatch stay distinct."""
    from modules.telemetry.rootline_device_registry import get_device_contract
    if not rows or any(not isinstance(row, dict) for row in rows):
        return None
    claims = [row for row in rows if row.get("action") == "claim_auxiliary_before_on"]
    dispatches = [row for row in rows if row.get("action") == "claim_auxiliary_dispatch"]
    holds = [row for row in rows if row.get("action") == "contain_auxiliary_device"]
    barriers = [row for row in rows if row.get("action") == "claim_auxiliary_off_attempt"]
    if len(claims) != 1 or len(dispatches) not in {0, 1} or len(holds) != 1 or not barriers:
        return None
    claim, dispatch, held = claims[0], (dispatches[0] if dispatches else None), holds[0]
    identity = claim.get("auxiliary_device_id")
    contract = get_device_contract(identity) or {}
    allowed = {"record_auxiliary_eligibility", "claim_auxiliary_before_on",
        "claim_auxiliary_dispatch", "claim_auxiliary_off_attempt", "record_auxiliary_off_outcome",
        "contain_auxiliary_device", _AUXILIARY_STARTUP_ABORT_ACTION}
    immutable = ("execution_id", "auxiliary_device_id", "device_id", "channel", "device_type",
        "claimed_at", "primary_stop_deadline", "maximum_duration_seconds", "consumption_key")
    from modules.telemetry.rootline_command_acceptance import INJECTOR_TARGET_V2, injector_target_claim, _INJECTOR_CLAIM_FIELDS
    configured = (command_only and identity == "FERTILIZER-INJECTION-CH1"
        and claim.get("injector_timing_contract") == INJECTOR_TARGET_V2
        and injector_target_claim(claim))
    if configured:
        immutable = tuple(set(immutable) | set(_INJECTOR_CLAIM_FIELDS) | {"injection_policy"})

    prior = held.get("shutdown_evidence") or {}
    if (identity not in {"FERTILIZER-MIXER-CH2", "FERTILIZER-INJECTION-CH1"}
            or any(claim.get(key) != contract.get(key) for key in ("device_id", "channel", "device_type"))
            or type(claim.get("channel")) is not int or claim.get("state") != "claimed"
            or type(claim.get("on_attempts")) is not int or claim["on_attempts"] != 0
            or claim.get("event_id") != _event_id("claim_auxiliary_before_on", claim)
            or (dispatch is not None and (
                dispatch.get("event_id") != _event_id("claim_auxiliary_dispatch", claim)
                or any(dispatch.get(key) != value for key, value in claim.items()
                       if key not in {"action", "event_id", "state", "on_attempts", "off_attempts"})))
            or held.get("event_id") != containment_event_id
            or held.get("reason") != "restart_or_deadline_ambiguous"
            or held.get("state") != "claimed_recovery_required"
            or held.get("shutdown_verified") is not True
            or any(held.get(key) != claim.get(key) for key in immutable)
            or not isinstance(prior, dict) or prior.get("authoritative") is not True
            or prior.get("state") != "OFF" or prior.get("device_id") != claim["device_id"]
            or type(prior.get("channel")) is not int or prior["channel"] != claim["channel"]
            or not _sha256_text(prior.get("evidence_id")) or _time(prior.get("retrieved_at")) is None
            or any(row.get("action") not in allowed or row.get("execution_id") != claim["execution_id"] for row in rows)
            or any(type(row.get("attempt")) is not int or not 1 <= row["attempt"] <= 3
                   or row.get("event_id") != _event_id("claim_auxiliary_off_attempt", row) for row in barriers)):
        return None
    claimed = _time(claim.get("claimed_at")); deadline = _time(claim.get("primary_stop_deadline"))
    previous_off = _time(prior["retrieved_at"])
    if (claimed is None or deadline is None or claimed.tzinfo is None or deadline.tzinfo is None
            or previous_off.tzinfo is None or previous_off < claimed
            or previous_off > datetime.now(timezone.utc)
            or type(claim.get("maximum_duration_seconds")) is not int
            or not 0 < claim["maximum_duration_seconds"] <= (600 if identity == "FERTILIZER-MIXER-CH2" or configured else 120)
            or deadline != claimed + timedelta(seconds=claim["maximum_duration_seconds"])):
        return None
    return claim, dispatch, held


def _auxiliary_abort_binding(preimage):
    claim, dispatch, held = preimage
    return {"execution_id": claim["execution_id"], "auxiliary_device_id": claim["auxiliary_device_id"],
        "device_id": claim["device_id"], "channel": claim["channel"],
        "claim_event_id": claim["event_id"], "claim_sha256": _event_digest(claim),
        **({"startup_preimage": "never_dispatched", "dispatch_count": 0} if dispatch is None else
            {"dispatch_event_id": dispatch["event_id"], "dispatch_sha256": _event_digest(dispatch)}),
        "containment_event_id": held["event_id"], "containment_sha256": _event_digest(held)}


def _auxiliary_command_abort_preimage(rows, containment_event_id):
    """The command-only exception is narrower than physical startup recovery."""
    from modules.telemetry.rootline_command_acceptance import accepted, moment, RECEIPT
    preimage = _auxiliary_startup_abort_preimage(rows, containment_event_id, command_only=True)
    if preimage is None or preimage[1] is not None:
        return None
    claim, _, held = preimage
    if any(row.get("manual_isolation_active") is True or row.get("manual_off_active") is True
            or row.get("command_on_receipt") is not None or row.get("on_outcome") is not None
            or ("on_attempts" in row and (type(row["on_attempts"]) is not int or row["on_attempts"] != 0))
            for row in rows):
        return None
    slots = [row for row in rows if row.get("action") == "claim_auxiliary_off_attempt"]
    outcomes = [row for row in rows if row.get("action") == "record_auxiliary_off_outcome"]
    attempts = {row["attempt"] for row in slots}
    if len(attempts) != len(slots) or len({row.get("event_id") for row in rows}) != len(rows):
        return None
    seen = set()
    receipts = []
    for row in outcomes:
        attempt = row.get("attempt")
        outcome = row.get("outcome")
        material = {key: value for key, value in row.items() if key not in {"action", "event_id"}}
        if (type(attempt) is not int or attempt not in attempts or attempt in seen
                or not isinstance(outcome, dict)
                or row.get("event_id") != _event_id("record_auxiliary_off_outcome", material)):
            return None
        seen.add(attempt)
        if outcome.get("provider") == "home_assistant" or outcome.get("contract_version") == RECEIPT:
            if outcome.get("accepted_unambiguous") is True:
                if (not accepted(outcome, claim, "OFF")
                        or outcome["idempotency_key"] != f"{claim['execution_id']}:OFF:{attempt}"
                        or not _time(held["shutdown_evidence"]["retrieved_at"]) <= moment(
                            outcome["command_attempted_at"]) <= moment(outcome["accepted_at"]) <= datetime.now(timezone.utc)):
                    return None
                receipts.append(row)
            elif outcome.get("accepted_unambiguous") is not False:
                return None
    if len(receipts) > 1:
        return None
    return preimage


def _auxiliary_command_off_row(rows, claim):
    from modules.telemetry.rootline_command_acceptance import accepted
    return next((row for row in rows if row.get("action") == "record_auxiliary_off_outcome"
        and accepted(row.get("outcome"), claim, "OFF")), None)


def _auxiliary_startup_off_fenced(rows, *, sender_attempt=None):
    """Also fence an older ordinary OFF worker, without requiring a new payload."""
    holds = [row for row in rows if row.get("action") == "contain_auxiliary_device"]
    if len(holds) == 1:
        preimage = _auxiliary_command_abort_preimage(rows, holds[0].get("event_id"))
        if preimage is not None and _auxiliary_command_off_row(rows, preimage[0]) is not None:
            return True
    outcomes = {row.get("attempt") for row in rows if row.get("action") == "record_auxiliary_off_outcome"}
    return any(row.get("action") == "claim_auxiliary_off_attempt"
        and isinstance(row.get("startup_recovery"), dict)
        and row.get("attempt") != sender_attempt and row.get("attempt") not in outcomes for row in rows)


def _verified_auxiliary_command_abort(item, rows):
    preimage = _auxiliary_command_abort_preimage(rows, item.get("containment_event_id"))
    if preimage is None:
        return False
    claim = preimage[0]
    binding = _auxiliary_abort_binding(preimage)
    receipt_row = _auxiliary_command_off_row(rows, claim)
    slots = [row for row in rows if row.get("action") == "claim_auxiliary_off_attempt"]
    outcomes = [row for row in rows if row.get("action") == "record_auxiliary_off_outcome"]
    finished = _time(item.get("aborted_at"))
    return (receipt_row is not None and len(slots) == len(outcomes)
        and item.get("action") == _AUXILIARY_STARTUP_ABORT_ACTION
        and item.get("event_id") == _event_id(_AUXILIARY_STARTUP_ABORT_ACTION, item)
        and item.get("state") == "Aborted" and item.get("startup_aborted_verified") is True
        and item.get("startup_unstarted_verified") is True
        and item.get("provider_on_outcome") == "Not dispatched"
        and type(item.get("on_attempts")) is int and item["on_attempts"] == 0
        and type(item.get("dispatch_count")) is int and item["dispatch_count"] == 0
        and type(item.get("off_attempts")) is int and item["off_attempts"] == len(slots)
        and "dispatch_event_id" not in item and "dispatch_sha256" not in item
        and all(item.get(key) == value for key, value in binding.items())
        and all(item.get(key) == value for key, value in claim.items()
            if key not in {"action", "event_id", "state", "on_attempts", "off_attempts"})
        and item.get("acceptance_mode") == claim.get("acceptance_mode")
        and item.get("command_on_receipt") is None and item.get("on_outcome") is None
        and item.get("command_off_receipt") == receipt_row["outcome"]
        and item.get("off_outcome_event_id") == receipt_row["event_id"]
        and item.get("off_outcome_sha256") == _event_digest(receipt_row)
        and item.get("command_duty_closed") is True and item.get("shutdown_verified") is False
        and item.get("shutdown_evidence") is None and item.get("physical_state") == "Unknown"
        and item.get("physical_delivery") == "Unknown" and item.get("physical_outcome_verified") is False
        and item.get("objective_satisfied") is False and item.get("control_completed") is False
        and item.get("command_program_completed") is False and item.get("mixing_credit") is False
        and item.get("verified_runtime_seconds") == 0 and item.get("command_accounted_mixing_seconds") == 0
        and item.get("reservation_preserved") is True and item.get("on_authority") is False
        and finished is not None and finished.tzinfo is not None
        and _time(receipt_row["outcome"]["accepted_at"]) <= finished <= datetime.now(timezone.utc))


def _verified_auxiliary_startup_abort(item, rows):
    if isinstance(item, dict) and item.get("terminal_contract") == _AUXILIARY_COMMAND_ABORT:
        return _verified_auxiliary_command_abort(item, rows)
    if (not isinstance(item, dict) or item.get("action") != _AUXILIARY_STARTUP_ABORT_ACTION
            or item.get("terminal_contract") not in (_AUXILIARY_STARTUP_ABORT, _AUXILIARY_UNSTARTED_ABORT)
            or item.get("event_id") != _event_id(_AUXILIARY_STARTUP_ABORT_ACTION, item)
            or item.get("state") != "Aborted" or item.get("startup_aborted_verified") is not True
            or item.get("reservation_preserved") is not True or item.get("on_authority") is not False
            or item.get("objective_satisfied") is not False or item.get("control_completed") is not False
            or item.get("shutdown_verified") is not True):
        return False
    preimage = _auxiliary_startup_abort_preimage(rows, item.get("containment_event_id"))
    if preimage is None:
        return False
    binding = _auxiliary_abort_binding(preimage)
    if any(item.get(key) != value for key, value in binding.items()):
        return False
    claim, dispatch, held = preimage
    if dispatch is None:
        if (item.get("terminal_contract") != _AUXILIARY_UNSTARTED_ABORT
                or item.get("startup_unstarted_verified") is not True
                or item.get("provider_on_outcome") != "Not dispatched"
                or type(item.get("on_attempts")) is not int or item["on_attempts"] != 0
                or type(item.get("dispatch_count")) is not int or item["dispatch_count"] != 0
                or "dispatch_event_id" in item or "dispatch_sha256" in item):
            return False
    elif (item.get("terminal_contract") != _AUXILIARY_STARTUP_ABORT
            or item.get("provider_on_outcome") != "Unknown"
            or any(key in item for key in ("startup_preimage", "dispatch_count", "startup_unstarted_verified"))):
        return False
    if any(item.get(key) != value for key, value in claim.items()
            if key not in {"action", "event_id", "state", "on_attempts", "off_attempts"}):
        return False
    proof = item.get("shutdown_evidence")
    if not isinstance(proof, dict):
        return False
    started, observed, finished = map(_time, (item.get("read_started_at"),
        proof.get("retrieved_at"), item.get("aborted_at")))
    prior_off = _time(held["shutdown_evidence"]["retrieved_at"])
    elapsed = item.get("read_elapsed_seconds")
    return (type(elapsed) in (int, float) and 0 <= elapsed <= 8
        and proof.get("authoritative") is True and proof.get("state") == "OFF"
        and proof.get("device_id") == claim["device_id"] and type(proof.get("channel")) is int
        and proof["channel"] == claim["channel"] and _sha256_text(proof.get("evidence_id"))
        and proof.get("execution_id", claim["execution_id"]) == claim["execution_id"]
        and all(stamp is not None and stamp.tzinfo is not None for stamp in (started, observed, finished))
        and prior_off <= started <= observed <= finished
        and finished-observed <= timedelta(seconds=60) and finished-started <= timedelta(seconds=8))


def _auxiliary_startup_terminal(rows):
    return next((row for row in rows if _verified_auxiliary_startup_abort(row, rows)), None)


def _auxiliary_abort_pending(stage, reason, *, unknown=False):
    return {"success": False, "created": False, "status": "auxiliary_startup_recovery_pending",
        "recovery_stage": stage, "recovery_reason": reason,
        "auxiliary_contained": True, **({"effects_unknown": True} if unknown else {})}


def _auxiliary_abort_current(cursor, body):
    rows = _managed_edge_rows(cursor, body["execution_id"])
    previous = [row for row in rows if row.get("action") == _AUXILIARY_STARTUP_ABORT_ACTION]
    if previous:
        terminal = _auxiliary_startup_terminal(rows)
        if (len(previous) != 1 or terminal is None
                or terminal.get("containment_event_id") != body["containment_event_id"]
                or terminal.get("auxiliary_device_id") != body["auxiliary_device_id"]):
            return None, None, _auxiliary_abort_pending("preimage", "terminal_conflict")
        return rows, terminal, None
    held = _auxiliary_containment_state(cursor, body["auxiliary_device_id"])
    evidence = held.get("evidence") or {}
    preimage = _auxiliary_startup_abort_preimage(rows, body["containment_event_id"])
    if (held.get("contained") is not True or preimage is None
            or evidence.get("event_id") != body["containment_event_id"]
            or evidence.get("execution_id") != body["execution_id"]
            or preimage[0].get("auxiliary_device_id") != body["auxiliary_device_id"]):
        return None, None, _auxiliary_abort_pending("preimage", "startup_preimage_unproven")
    return rows, preimage, None


def _recover_auxiliary_startup_containment(body):
    """Runtime-owned recovery of an unstarted or unobserved startup, never ON.

    Native metadata preparation remains outside hardware locks. The final fresh
    OFF and exact canonical terminal share both existing command locks.
    """
    from modules.oom_sakkie.bounded_postgres_read import connect_bounded_rootline_postgres
    from modules.telemetry.rootline_cycle_budget import cycle_budget, work_deadline, on_deadline
    from modules.telemetry.rootline_ewelink_request_budget import execution_duty
    required = {"execution_id", "auxiliary_device_id", "containment_event_id", "read_final_off"}
    if (not required <= set(body) or set(body) - required - {"prepare_final_off", "recover_command_off"}
            or not callable(body.get("read_final_off"))
            or body.get("auxiliary_device_id") not in {"FERTILIZER-MIXER-CH2", "FERTILIZER-INJECTION-CH1"}
            or not str(body.get("execution_id") or "") or not str(body.get("containment_event_id") or "")):
        return _auxiliary_abort_pending("preimage", "binding_invalid")
    prepare = body.get("prepare_final_off")
    parent = work_deadline() if work_deadline() is not None else on_deadline()
    stage = "preliminary_preimage"
    try:
        with cycle_budget(deadline=parent) if parent is not None else nullcontext():
            with connect_bounded_rootline_postgres(database_url=os.environ.get("DATABASE_URL"),
                    read_only=True) as connection, connection.cursor() as cursor:
                _, current, failure = _auxiliary_abort_current(cursor, body)
            if failure:
                return failure
            from modules.telemetry.rootline_command_acceptance import enabled
            if (not isinstance(current, dict) and enabled()
                    and callable(body.get("recover_command_off"))):
                return _recover_auxiliary_command_startup(body)
            if isinstance(current, dict) or not callable(prepare):
                return _recover_auxiliary_startup_locked(body)
            binding = _auxiliary_abort_binding(current)
            stage = "preparation"
            with execution_duty(current[0]), prepare(binding) as prepared:
                result = _recover_auxiliary_startup_locked(body, prepared=prepared, expected=binding)
                if result.get("success") is True and result.get("created") is True:
                    cleanup = getattr(prepared, "after_abort_commit", None)
                    try:
                        result["cleanup_status"] = (cleanup(result["execution"]) if callable(cleanup)
                            else "retained_for_reconciliation")
                    except Exception:
                        result["cleanup_status"] = "retained_for_reconciliation"
                return result
    except Exception:
        return _auxiliary_abort_pending(stage, "unavailable")


def _auxiliary_recovery_owner_active(cursor):
    cursor.execute("""select 1 from public.sam_live_stock_conversation_review_events candidate
        where candidate.event_source=%s
          and candidate.review_json->'rootline_execution'->>'action'
              in ('claim_auxiliary_before_on','mark_auxiliary_active')
          and not exists (select 1 from public.sam_live_stock_conversation_review_events terminal
            where terminal.event_source=%s
              and terminal.review_json->'rootline_execution'->>'execution_id'=
                  candidate.review_json->'rootline_execution'->>'execution_id'
              and (terminal.review_json->'rootline_execution'->>'action'
                   in ('record_auxiliary_completed','record_auxiliary_control_pulse_stopped')
                   or (terminal.review_json->'rootline_execution'->>'action'='contain_auxiliary_device'
                       and terminal.review_json->'rootline_execution'->>'shutdown_verified'='true')))
        limit 1""", (EVENT_SOURCE, EVENT_SOURCE))
    return bool(cursor.fetchone())


def _auxiliary_command_recovery_current(cursor, body, *, expected=None):
    from modules.telemetry.rootline_command_acceptance import enabled
    rows, current, failure = _auxiliary_abort_current(cursor, body)
    if failure or isinstance(current, dict):
        return rows, current, failure
    if not enabled() or _auxiliary_command_abort_preimage(rows, body["containment_event_id"]) is None:
        return None, None, _auxiliary_abort_pending("preimage", "zero_on_command_recovery_unproven")
    if expected is not None and _auxiliary_abort_binding(current) != expected:
        return None, None, _auxiliary_abort_pending("preimage", "changed_during_command_recovery")
    if _auxiliary_recovery_owner_active(cursor):
        return None, None, _auxiliary_abort_pending("preimage", "auxiliary_owner_still_active")
    return rows, current, None


def _recover_auxiliary_command_startup(body):
    """Existing bounded OFF owns its locks; retirement rereads canonical evidence."""
    from modules.oom_sakkie.bounded_postgres_read import connect_bounded_rootline_postgres
    stage = "command_preimage"
    commands = 0
    try:
        with connect_bounded_rootline_postgres(database_url=os.environ.get("DATABASE_URL"),
                read_only=True) as connection, connection.cursor() as cursor:
            rows, current, failure = _auxiliary_command_recovery_current(cursor, body)
        if failure:
            return failure
        if isinstance(current, dict):
            return _recover_auxiliary_startup_locked(body)
        binding = _auxiliary_abort_binding(current)
        if _auxiliary_command_off_row(rows, current[0]) is None:
            stage = "bounded_command_off"
            recovery = body["recover_command_off"](current[0], binding)
            if isinstance(recovery, dict):
                commands = recovery.get("commands", 0)
        stage = "command_terminal_lock"
        with connect_bounded_rootline_postgres(database_url=os.environ.get("DATABASE_URL"),
                read_only=False, read_committed=True) as connection, connection.cursor() as cursor:
            cursor.execute("select pg_advisory_xact_lock(%s)", (1874320911,))
            cursor.execute("select pg_advisory_xact_lock(%s)", (1874320912,))
            rows, current, failure = _auxiliary_command_recovery_current(cursor, body, expected=binding)
            if failure:
                return {**failure, "hardware_commands": commands}
            if isinstance(current, dict):
                return {"success": True, "created": False, "status": "auxiliary_startup_aborted_reassess",
                    "execution": current, "hardware_commands": commands,
                    "auxiliary_contained": _auxiliary_containment_state(cursor, body["auxiliary_device_id"])["contained"]}
            claim = current[0]
            receipt_row = _auxiliary_command_off_row(rows, claim)
            if receipt_row is None:
                return {**_auxiliary_abort_pending("command_proof", "canonical_ha_off_acceptance_unproven"),
                    "hardware_commands": commands}
            aborted = {**claim, **binding, "state": "Aborted", "terminal_contract": _AUXILIARY_COMMAND_ABORT,
                "startup_aborted_verified": True, "startup_unstarted_verified": True,
                "reason": "startup_never_dispatched_off_command_accepted", "provider_on_outcome": "Not dispatched",
                "on_attempts": 0, "off_attempts": len([r for r in rows if r.get("action") == "claim_auxiliary_off_attempt"]),
                "command_off_receipt": receipt_row["outcome"], "off_outcome_event_id": receipt_row["event_id"],
                "off_outcome_sha256": _event_digest(receipt_row), "command_duty_closed": True,
                "shutdown_verified": False, "shutdown_evidence": None,
                "physical_state": "Unknown", "physical_delivery": "Unknown", "physical_outcome_verified": False,
                "aborted_at": datetime.now(timezone.utc).isoformat(), "objective_satisfied": False,
                "control_completed": False, "command_program_completed": False, "mixing_credit": False,
                "verified_runtime_seconds": 0, "command_accounted_mixing_seconds": 0,
                "reservation_preserved": True, "on_authority": False}
            aborted = _stored_event_body(_AUXILIARY_STARTUP_ABORT_ACTION, aborted,
                _event_id(_AUXILIARY_STARTUP_ABORT_ACTION, aborted))
            if not _verified_auxiliary_startup_abort(aborted, rows):
                return {**_auxiliary_abort_pending("command_proof", "canonical_ha_off_acceptance_unproven"),
                    "hardware_commands": commands}
            stage = "command_terminal_insert"
            result = _insert_managed_event(cursor, _AUXILIARY_STARTUP_ABORT_ACTION, aborted)
            stored = _managed_edge_rows(cursor, body["execution_id"])
            if result.get("created") is not True or _auxiliary_startup_terminal(stored) != aborted:
                raise RuntimeError("auxiliary_command_abort_readback_conflict")
            contained = _auxiliary_containment_state(cursor, body["auxiliary_device_id"])["contained"]
            stage = "command_terminal_commit"
            return {**result, "status": "auxiliary_startup_aborted_reassess", "execution": aborted,
                "auxiliary_contained": contained, "hardware_commands": commands}
    except Exception:
        return {**_auxiliary_abort_pending(stage, "unavailable",
            unknown=stage in {"bounded_command_off", "command_terminal_commit"}), "hardware_commands": commands}


def _recover_auxiliary_startup_locked(body, *, prepared=None, expected=None):
    from modules.oom_sakkie.bounded_postgres_read import connect_bounded_rootline_postgres
    from modules.telemetry.rootline_cycle_budget import cycle_budget
    from modules.telemetry.rootline_ewelink_request_budget import execution_duty
    stage = "hardware_lock"
    try:
        with connect_bounded_rootline_postgres(database_url=os.environ.get("DATABASE_URL"),
                read_only=False, read_committed=True, reuse_local_settings=prepared is not None) as connection, connection.cursor() as cursor:
            cursor.execute("select pg_advisory_xact_lock(%s)", (1874320911,))
            cursor.execute("select pg_advisory_xact_lock(%s)", (1874320912,))
            stage = "locked_preimage"
            rows, current, failure = _auxiliary_abort_current(cursor, body)
            if failure:
                return failure
            if isinstance(current, dict):
                return {"success": True, "created": False, "status": "auxiliary_startup_aborted_reassess",
                    "execution": current, "auxiliary_contained": _auxiliary_containment_state(
                        cursor, body["auxiliary_device_id"])["contained"]}
            binding = _auxiliary_abort_binding(current)
            if expected is not None and binding != expected:
                return _auxiliary_abort_pending("preimage", "changed_during_preparation")
            # Do not interfere with another owned auxiliary, including the sibling.
            if _auxiliary_recovery_owner_active(cursor):
                return _auxiliary_abort_pending("preimage", "auxiliary_owner_still_active")
            claim = current[0]
            # Provider retrieval timestamps use the runtime clock. Bracket that
            # read with the same clock, as the existing borehole abort does;
            # database clock skew must not turn a fresh read into a stale one.
            started_monotonic = time.monotonic()
            started = datetime.now(timezone.utc)
            deadline = started + timedelta(seconds=8)
            with cycle_budget(deadline=started_monotonic+8):
                stage = "final_read"
                with execution_duty(claim, deadline=deadline):
                    proof = (prepared.read_locked(binding=binding, connection=connection, deadline=deadline)
                        if prepared is not None else body["read_final_off"]())
                stage = "final_preimage"
                rows, check, failure = _auxiliary_abort_current(cursor, body)
                if failure or isinstance(check, dict) or _auxiliary_abort_binding(check) != binding:
                    return _auxiliary_abort_pending("preimage", "changed_during_final_read")
                finished = datetime.now(timezone.utc)
                unstarted = check[1] is None
                aborted = {**claim, **binding, "state": "Aborted",
                    "terminal_contract": _AUXILIARY_UNSTARTED_ABORT if unstarted else _AUXILIARY_STARTUP_ABORT,
                    "startup_aborted_verified": True,
                    **({"startup_unstarted_verified": True} if unstarted else {}),
                    "reason": "startup_never_dispatched" if unstarted else "startup_dispatch_outcome_unknown",
                    "provider_on_outcome": "Not dispatched" if unstarted else "Unknown", "shutdown_verified": True,
                    "on_attempts": 0 if unstarted else 1, "off_attempts": len({row["attempt"] for row in rows
                        if row.get("action") == "claim_auxiliary_off_attempt"}),
                    "shutdown_evidence": proof, "read_started_at": started.isoformat(), "aborted_at": finished.isoformat(),
                    "read_elapsed_seconds": time.monotonic()-started_monotonic,
                    "objective_satisfied": False, "control_completed": False,
                    "reservation_preserved": True, "on_authority": False}
                aborted = _stored_event_body(_AUXILIARY_STARTUP_ABORT_ACTION, aborted,
                    _event_id(_AUXILIARY_STARTUP_ABORT_ACTION, aborted))
                if not _verified_auxiliary_startup_abort(aborted, rows):
                    return _auxiliary_abort_pending("final_proof", "current_exact_off_unproven")
                stage = "terminal_insert"
                result = _insert_managed_event(cursor, _AUXILIARY_STARTUP_ABORT_ACTION, aborted)
                stored = _managed_edge_rows(cursor, body["execution_id"])
                if result.get("created") is not True or _auxiliary_startup_terminal(stored) != aborted:
                    raise RuntimeError("auxiliary_abort_readback_conflict")
                contained = _auxiliary_containment_state(cursor, body["auxiliary_device_id"])["contained"]
                stage = "terminal_commit"
                return {**result, "status": "auxiliary_startup_aborted_reassess", "execution": aborted,
                    "auxiliary_contained": contained}
    except Exception:
        return _auxiliary_abort_pending(stage, "unavailable", unknown=stage == "terminal_commit")


def _dispatch_auxiliary_off_edge(body):
    """One consumed OFF slot, with its sender serialized against startup recovery."""
    from modules.oom_sakkie.bounded_postgres_read import connect_bounded_rootline_postgres
    dispatch = body.get("dispatch")
    if not callable(dispatch):
        return {"accepted_unambiguous": False, "provider_command_attempted": False,
            "status": "auxiliary_off_dispatch_invalid"}
    slot = {"execution_id": body.get("execution_id"), "attempt": body.get("attempt")}
    if body.get("startup_recovery") is not None:
        slot["startup_recovery"] = body["startup_recovery"]
    claimed = _guarded_managed_transition("claim_auxiliary_off_attempt", slot)
    if claimed.get("created") is not True:
        return {"accepted_unambiguous": False, "provider_command_attempted": False,
            "status": "auxiliary_off_attempt_unavailable"}
    with connect_bounded_rootline_postgres(database_url=os.environ.get("DATABASE_URL"),
            read_only=False, read_committed=True) as connection, connection.cursor() as cursor:
        cursor.execute("select pg_advisory_xact_lock(%s)", (1874320911,))
        cursor.execute("select pg_advisory_xact_lock(%s)", (1874320912,))
        rows = _managed_edge_rows(cursor, slot["execution_id"])
        if _auxiliary_startup_off_fenced(rows, sender_attempt=slot["attempt"]):
            outcome = {"accepted_unambiguous": False, "provider_command_attempted": False,
                "status": "startup_recovery_off_fenced"}
            _insert_managed_event(cursor, "record_auxiliary_off_outcome", {**slot, "outcome": outcome})
            return outcome
        if slot.get("startup_recovery") is not None:
            binding = slot["startup_recovery"]
            rows, current, failure = _auxiliary_command_recovery_current(cursor, binding, expected=binding)
            if failure or isinstance(current, dict) or _auxiliary_command_off_row(rows, current[0]) is not None:
                return {"accepted_unambiguous": False, "provider_command_attempted": False,
                    "status": "startup_recovery_sender_retired"}
        from modules.telemetry.rootline_command_acceptance import terminal_matches_rows
        if any(_verified_not_dispatched(row, rows) or row.get("action") == _AUXILIARY_STARTUP_ABORT_ACTION or (
                row.get("action") in {"record_auxiliary_completed", "record_auxiliary_control_pulse_stopped"}
                and terminal_matches_rows(row, rows)) for row in rows):
            return {"accepted_unambiguous": False, "provider_command_attempted": False,
                "status": "auxiliary_execution_retired"}
        dispatch_failure = None
        try:
            outcome = dispatch()
        except Exception as exc:
            dispatch_failure = exc
            outcome = {"accepted_unambiguous": False, "status": "auxiliary_off_outcome_unknown"}
        if not isinstance(outcome, dict):
            dispatch_failure = RuntimeError("auxiliary_off_outcome_unknown")
            outcome = {"accepted_unambiguous": False, "status": "auxiliary_off_outcome_unknown"}
        _insert_managed_event(cursor, "record_auxiliary_off_outcome", {**slot, "outcome": outcome})
    # Preserve the existing unknown-effects path, after the attempted outcome
    # commits. A provider exception must not become an ordinary rejected OFF
    # that the coordinator retries or subsequently calls a verified completion.
    if dispatch_failure is not None:
        raise dispatch_failure
    return {**outcome, "provider_command_attempted": True}


_COMMAND_ON_SENDER = ContextVar("rootline_command_on_sender", default=None)


def _command_on_task():
    import asyncio
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


class _CommandOnReadCapability:
    """One SELECT-only global inventory borrow inside its locked injector sender."""
    def __init__(self, context, connection):
        claim = context["claim"]
        from modules.telemetry.rootline_command_acceptance import command_execution
        if (_COMMAND_ON_SENDER.get() is not None or not command_execution(claim)
                or claim.get("device_type") != "fertilizer_injection_valve"
                or claim.get("auxiliary_device_id") != "FERTILIZER-INJECTION-CH1"
                or claim.get("device_id") != "100204d497" or claim.get("channel") != 1
                or claim.get("state") != "claimed" or claim.get("on_attempts") != 0):
            raise RootlineExecutionStoreUnavailable("injector_read_scope_identity")
        self.context, self.connection = context, connection
        self.claim_digest = _event_digest(claim)
        self.thread, self.task = threading.get_ident(), _command_on_task()
        self.active, self.entered, self.completed, self.failed = True, False, False, False
        self.context_token = None
        claimed = _time(claim.get("claimed_at"));now = datetime.now(timezone.utc)
        if claimed is None or claimed.tzinfo is None or not timedelta(0) <= now-claimed < timedelta(seconds=30):
            raise RootlineExecutionStoreUnavailable("injector_read_scope_expired")
        self.deadline = time.monotonic()+(claimed+timedelta(seconds=30)-now).total_seconds()

    def check(self):
        claimed = _time(self.context["claim"].get("claimed_at"));now = datetime.now(timezone.utc)
        if (not self.active or self.connection is None or self.failed
                or _COMMAND_ON_SENDER.get() is not self.context
                or self.context["used"] or self.claim_digest != _event_digest(self.context["claim"])
                or threading.get_ident() != self.thread or _command_on_task() is not self.task
                or time.monotonic() >= self.deadline
                or claimed is None or claimed.tzinfo is None
                or not timedelta(0) <= now-claimed < timedelta(seconds=30)):
            raise RootlineExecutionStoreUnavailable("injector_read_scope_refused")
        # A copied ContextVar value is not the context that owns this token.
        try:
            _COMMAND_ON_SENDER.reset(self.context_token)
        except (ValueError, RuntimeError) as exc:
            raise RootlineExecutionStoreUnavailable("injector_read_scope_context") from exc
        self.context_token = _COMMAND_ON_SENDER.set(self.context)

    @contextmanager
    def borrow(self):
        try:
            self.check()
            if self.entered:
                raise RootlineExecutionStoreUnavailable("injector_read_scope_already_used")
            self.entered = True
            # Borrowing never enters/exits, commits, rolls back or closes the owner.
            with nullcontext(self.connection) as connection:
                yield connection
            self.check()
            self.completed = True
        except BaseException:
            self.failed = True
            raise

    def authorize(self):
        self.check()
        if not self.completed:
            raise RootlineExecutionStoreUnavailable("injector_read_scope_incomplete")

    def invalidate(self):
        self.active = False
        self.connection = None


@contextmanager
def _command_on_sender_scope(claim, *, connection=None):
    context = {"claim": dict(claim), "used": False}
    capability = _CommandOnReadCapability(context, connection) if connection is not None else None
    if capability is not None:
        context["read_capability"] = capability
    token = _COMMAND_ON_SENDER.set(context)
    if capability is not None:
        capability.context_token = token
    try:
        yield
    finally:
        if capability is not None:
            capability.invalidate()
            token = capability.context_token
        _COMMAND_ON_SENDER.reset(token)


def authorize_command_on_sender(duty):
    """One HA sender inside the existing locked, durably consumed ON edge."""
    context = _COMMAND_ON_SENDER.get()
    if not isinstance(context, dict) or context["used"] or not all(
            duty.get(key) == value for key, value in context["claim"].items()
            if key not in {"action", "event_id"}):
        raise ValueError("home_assistant_locked_sender_required")
    capability = context.get("read_capability")
    if type(capability) is _CommandOnReadCapability:
        capability.authorize()
    context["used"] = True
