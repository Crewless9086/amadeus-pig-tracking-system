"""Canonical, channel-neutral ROOTLINE B/C lifecycle projection.

This is a read-only projection over the existing recommendation, irrigation
history and execution evidence.  It creates no action, authority or queue.
"""
from __future__ import annotations

from modules.telemetry.rootline_device_registry import IRRIGATION_ZONE_IDS

from datetime import date, datetime, timezone
from typing import Any, Mapping


STATES = ("Recommended", "Revalidating", "Eligible", "Authorized",
          "Started", "Requested", "Completed", "Held", "Failed")


def project_zone_lifecycle(*, zone_id: str, recommendation: Mapping[str, Any] | None,
                           history: Mapping[str, Any] | None = None,
                           execution: Mapping[str, Any] | None = None,
                           eligibility: Mapping[str, Any] | None = None,
                           evidence_cutoff=None, presentation_at=None,
                           operating_date=None) -> dict[str, Any]:
    recommendation = recommendation if isinstance(recommendation, Mapping) else {}
    history = history if isinstance(history, Mapping) else {}
    execution = execution if isinstance(execution, Mapping) else {}
    eligibility = eligibility if isinstance(eligibility, Mapping) else {}
    events = [row for row in history.get("events", ()) if isinstance(row, Mapping)]
    action = str(execution.get("action") or "")
    execution_state = str(execution.get("state") or "").casefold()
    decision = str(recommendation.get("status") or recommendation.get("recommendation") or "")

    revalidating = bool(history.get("incomplete_parent_job")
                        or recommendation.get("incomplete_parent_job"))
    unresolved_parent = any(value.get(key) for value in (history, recommendation)
        for key in ("contained_parent_jobs", "stale_incomplete_parent_jobs"))
    # A fulfilled objective is naturally not dispatchable. Preserve that typed
    # planner decision, but never infer fulfillment from prose or a prior run.
    completion_decision = recommendation.get("zone_decision") == "Completed"
    blocker = str(recommendation.get("eligibility_blocker") or "").strip()
    if blocker in {"execution_eligible","eligible_candidate"}:
        blocker=""
    completion_non_dispatch = completion_decision and blocker in {
        "", "planner_hold_or_no_dispatchable_zone", "zone_decision_not_run_now"}
    decisions = {str(recommendation.get(key) or "").strip().casefold()
                 for key in ("status", "recommendation", "zone_decision")}
    blocked = ((bool(blocker) and not completion_non_dispatch)
        or bool(decisions & {"hold", "needs data", "run later", "recovery required"})
        or (not completion_decision and bool(decisions & {"do not run", "not due"})))
    parent_next_action = ("ROOTLINE must reconcile the unresolved parent through the existing "
                          "governed recovery path before another run.")
    completed = _completed(events, execution,
                           allow_historical=not revalidating and not execution,
                           operating_date=operating_date)
    failed = (action in {"contain_zone", "record_ambiguous_shutdown"}
              or execution_state in {"failed", "ambiguous", "contained"})
    from modules.telemetry.rootline_irrigation_job_contract import validate_weather_stopped_execution
    weather_stopped = action == "record_completed" and validate_weather_stopped_execution(dict(execution))
    terminal = action == "record_completed" or execution_state in {"completed", "stopped"}
    closed = (terminal or action == "record_job_resolution"
              or _claim_recovery_closed(execution, zone_id=zone_id, evidence_cutoff=evidence_cutoff))
    started = not closed and (action == "mark_active"
                             or execution_state in {"active", "started", "running"})
    authorized = not closed and (action == "claim_before_on"
                                or execution_state in {"claimed", "authorized"})
    # An execution retains its original eligibility identity after recovery.
    # Only the current canonical artifact can establish current eligibility.
    eligible = not terminal and not completion_decision and eligibility.get("eligible") is True
    if failed:
        state, reason, next_action = "Failed", _reason(execution, recommendation), (
            parent_next_action if unresolved_parent else
            "ROOTLINE must reconcile and retry only the safe failed manager step.")
    elif started:
        from modules.telemetry.rootline_command_acceptance import command_execution
        state, reason, next_action = "Started", _reason(execution, recommendation), ("ON command accepted; ROOTLINE owns the scheduled OFF command. Physical state is unverified." if command_execution(dict(execution)) else "ROOTLINE must verify the scheduled shutdown and controller state.")
        from modules.telemetry.rootline_camp_confirmation import camp_command, confirmed
        if camp_command(dict(execution)):
            state = "Started" if confirmed(dict(execution)) else "Requested"
            next_action = "Controller reported ON; ROOTLINE owns the scheduled stop." if state == "Started" else "Awaiting controller confirmation; ROOTLINE owns the scheduled stop."
    elif authorized:
        state, reason, next_action = "Authorized", _reason(execution, recommendation), "ROOTLINE must continue through the existing claimed execution."
    elif unresolved_parent:
        state, reason, next_action = "Held", (
            "An unresolved contained or stale parent must be reconciled; "
            "prior shutdown or completion does not resolve its remaining objective."), parent_next_action
    elif weather_stopped:
        state, reason, next_action = "Held", _reason(execution), (
            "Controller OFF is verified; the watering objective remains incomplete. "
            "ROOTLINE will reassess current weather and need on normal automatic cycles, "
            "using only an unused original segment or the next permitted normal plan.")
    elif blocked:
        state, reason, next_action = "Held", _reason(recommendation), "ROOTLINE must reassess on the declared evidence or due-time trigger."
    elif revalidating and terminal:
        state, reason, next_action = "Revalidating", _reason(recommendation), "ROOTLINE must rebuild fresh eligibility for the remaining segment."
    elif completed:
        state, reason, next_action = "Completed", _completion_reason(completed), "Reassess at the next governed due time."
    elif eligible:
        state, reason, next_action = "Eligible", _reason(eligibility, recommendation), "ROOTLINE must claim the existing canonical execution exactly once."
    elif revalidating:
        state, reason, next_action = "Revalidating", _reason(recommendation), "ROOTLINE must rebuild fresh eligibility for the remaining segment."
    elif decision.casefold() in {"recommend", "run", "proceed", "eligible"}:
        state, reason, next_action = "Recommended", _reason(recommendation), "ROOTLINE must revalidate current safety and standing authority."
    else:
        state, reason, next_action = "Held", _reason(recommendation), "ROOTLINE must reassess on the declared evidence or due-time trigger."

    result = {"contract_version": "rootline_zone_lifecycle.v1", "zone_id": zone_id,
            "state": state, "reason": reason or "Unknown",
            "next_action_owner": "ROOTLINE", "next_action": next_action,
            "supported_states": list(STATES)}
    from modules.telemetry.rootline_command_acceptance import command_execution
    if command_execution(dict(execution)):
        result["acceptance_mode"] = "command_accepted"
        result["physical_state"] = "Unverified"
    # History owns the complete per-run projection. The selected display row
    # remains raw; it must not overwrite reconciled same-run context.
    if "execution_exceptions" in history:
        exceptions = history.get("execution_exceptions")
        exceptions = exceptions if isinstance(exceptions, (list, tuple)) else ()
        result["execution_exceptions"] = validated_shutdown_exceptions(
            {"execution_exceptions": exceptions}, zone_id=zone_id)
    else:
        result["execution_exceptions"] = project_execution_shutdown_exceptions(
            [execution], evidence_cutoff=evidence_cutoff)
    if state == "Completed" and isinstance(completed, Mapping):
        result["completion_evidence"] = {
            "zone_id": zone_id,
            "shutdown_verified": completed.get("shutdown_verified") is True,
            "objective_satisfied": completed.get("objective_satisfied") is True,
            "command_job_completed": completed.get("command_job_completed") is True,
            "physical_state": "Unverified" if completed.get("command_job_completed") is True else None,
            "qualifies_as_completed_watering": completed.get(
                "qualifies_as_completed_watering") is True,
            "shutdown_evidence": completed.get("shutdown_evidence") or
                completed.get("provider_final_off_evidence") or {},
        }
    result["plan_status"] = project_zone_plan_status(recommendation, now=presentation_at or evidence_cutoff, lifecycle=result)
    return result


def _claim_recovery_closed(execution, *, zone_id, evidence_cutoff):
    # A persisted boolean cannot discharge claimed/active shutdown follow-up.
    # Reuse the canonical identity/time proof, including malformed context and
    # cutoff checks. Late OFF and unavailable deadlines remain visible exceptions.
    if (execution.get("action") != "record_claim_recovery"
            or execution.get("shutdown_verified") is not True
            or zone_id not in set(IRRIGATION_ZONE_IDS)
            or execution.get("zone_id") != zone_id
            or not str(execution.get("execution_id") or "").strip()
            or controller_readback_time(execution, "shutdown_evidence", "OFF") is None):
        return False
    return all(row["controller_off_verified"] for row in
        project_execution_shutdown_exceptions([execution], evidence_cutoff=evidence_cutoff))


def controller_readback_time(execution, key, state):
    """Return an attributable read time, never an inferred switching time."""
    evidence = execution.get(key) if isinstance(execution, Mapping) else None
    if (not isinstance(evidence, Mapping) or evidence.get("authoritative") is not True
            or str(evidence.get("state") or "").upper() != state):
        return None
    for field in ("execution_id", "zone_id", "device_id", "channel"):
        if field in evidence and str(evidence[field]) != str(execution.get(field)):
            return None
    retrieved = _aware_timestamp(evidence.get("retrieved_at"))
    observed = _aware_timestamp(evidence.get("observed_at"))
    if "retrieved_at" in evidence and "observed_at" in evidence:
        return retrieved if retrieved is not None and retrieved == observed else None
    return retrieved if "retrieved_at" in evidence else observed


def auxiliary_shutdown_unverified(rows, *, evidence_cutoff):
    """Reconcile contained auxiliary duties from canonically ordered events.

    Physical and accepted-command closures retain their own evidence contracts.
    Compact historical readbacks remain attributed to their enclosing execution;
    they never supply a missing claim, device binding or OFF outcome.
    """
    from modules.telemetry.rootline_command_acceptance import command_execution, terminal_matches_rows
    from modules.telemetry.rootline_device_registry import get_device_contract

    cutoff = _aware_timestamp(evidence_cutoff)
    contained = [row for row in rows if isinstance(row, Mapping)
        and row.get("action") == "contain_auxiliary_device"]
    if not contained:
        return False
    if cutoff is None:
        return True
    immutable = ("execution_id", "auxiliary_device_id", "device_id", "channel", "device_type",
        "claimed_at", "primary_stop_deadline", "maximum_duration_seconds", "consumption_key",
        "job_id", "job_sha256", "segment_identity", "zone_execution_id", "acceptance_mode")
    terminal_actions = {"contain_auxiliary_device", "record_auxiliary_completed",
        "record_auxiliary_control_pulse_stopped", "record_auxiliary_startup_aborted"}
    duty_actions = terminal_actions | {"claim_auxiliary_before_on", "claim_auxiliary_dispatch",
        "record_auxiliary_on_outcome", "mark_auxiliary_active", "claim_auxiliary_off_attempt",
        "record_auxiliary_off_outcome"}
    for held in contained:
        identity = held.get("execution_id")
        if not isinstance(identity, str) or not identity.strip():
            return True
        history = [row for row in rows if isinstance(row, Mapping)
            and row.get("execution_id") == identity]
        claims = [row for row in history if row.get("action") == "claim_auxiliary_before_on"]
        if not claims:
            return True
        claim = claims[0]
        contract = get_device_contract(claim.get("auxiliary_device_id")) or {}
        if (contract.get("collection") != "irrigation_auxiliary_devices"
                or claim.get("auxiliary_device_id") not in {"FERTILIZER-MIXER-CH2", "FERTILIZER-INJECTION-CH1"}
                or type(claim.get("channel")) is not int
                or any(claim.get(key) != contract.get(key) for key in ("device_id", "channel", "device_type"))
                or not str(claim.get("consumption_key") or "").strip()
                or any(any(key in row and row[key] != claim.get(key) for key in immutable)
                    for row in history)):
            return True
        claimed = _aware_timestamp(claim.get("claimed_at"))
        if claimed is None or claimed > cutoff:
            return True
        # Only the last duty event can discharge an earlier hold. A later
        # reopened claim, ON, OFF attempt or unresolved containment stays open.
        duties = [row for row in history if row.get("action") in duty_actions]
        terminal = duties[-1]
        if terminal.get("action") not in terminal_actions:
            return True
        if terminal.get("action") == "record_auxiliary_startup_aborted":
            from modules.telemetry.rootline_irrigation_execution_store import _verified_auxiliary_startup_abort
            aborted = _aware_timestamp(terminal.get("aborted_at"))
            if (sum(row.get("action") == "record_auxiliary_startup_aborted" for row in history) != 1
                    or aborted is None or not claimed <= aborted <= cutoff
                    or not _verified_auxiliary_startup_abort(dict(terminal), history)):
                return True
            # This closes only the original startup duty. It grants no
            # mixing credit, physical-state assertion, or new ON authority.
            continue
        if command_execution(claim):
            if (terminal.get("action") == "contain_auxiliary_device"
                    or not terminal_matches_rows(dict(terminal), history)
                    or _aware_timestamp(terminal["command_off_receipt"]["accepted_at"]) > cutoff):
                return True
            continue
        if terminal.get("acceptance_mode") is not None:
            return True
        proof = terminal.get("shutdown_evidence")
        if not isinstance(proof, Mapping):
            return True
        observed = controller_readback_time(terminal, "shutdown_evidence", "OFF")
        evidence_id = proof.get("evidence_id")
        # The old compact shape omits both fields; partial binding is malformed.
        if (terminal.get("shutdown_verified") is not True or observed is None
                or not claimed <= observed <= cutoff
                or ("device_id" in proof) != ("channel" in proof)
                or ("channel" in proof and type(proof["channel"]) is not int)
                or not isinstance(evidence_id, str) or len(evidence_id) != 64
                or any(char not in "0123456789abcdef" for char in evidence_id)
                or any(terminal.get(key) != claim.get(key) for key in immutable)):
            return True
        off_rows = [row for row in history if row.get("action") == "record_auxiliary_off_outcome"]
        if not any(isinstance(row.get("outcome"), Mapping)
                and row["outcome"].get("event") == contract["off_event"]
                and row["outcome"].get("status") == "accepted"
                and row["outcome"].get("accepted_unambiguous") is True
                and type(row["outcome"].get("provider_status")) is int
                and row["outcome"]["provider_status"] == 200 for row in off_rows):
            return True
        # A digest cannot identify contradictory observations or another duty.
        for row in rows:
            other = row.get("shutdown_evidence") if isinstance(row, Mapping) else None
            if isinstance(other, Mapping) and other.get("evidence_id") == evidence_id:
                if (row.get("execution_id") != identity or other != proof
                        or row.get("shutdown_verified") is not True):
                    return True
    return False


def project_execution_shutdown_exceptions(rows, *, evidence_cutoff=None, canonical_ordered=False):
    """Preserve shutdown uncertainty for one exact run, independent of row order.

    Context can be absent on sparse later events, but conflicting original
    context is never replaced. A flag and OFF readback must share one terminal
    row; neither another execution nor merging two rows can provide that proof.
    """
    rows = [row for row in rows if isinstance(row, Mapping)]
    identities = {(str(row.get("zone_id") or "").strip(),
                   str(row.get("execution_id") or "").strip()) for row in rows}
    if len(identities) != 1:
        return []
    zone, identity = next(iter(identities))
    if zone not in set(IRRIGATION_ZONE_IDS) or not identity:
        return []
    terminal_actions = {"record_completed", "record_claim_recovery", "record_ambiguous_shutdown"}
    failed_actions = {"contain_zone", "record_ambiguous_shutdown"}
    involved = any(str(row.get("action") or "") in terminal_actions | failed_actions | {"mark_active", "claim_before_on"}
        or str(row.get("state") or "").casefold() in {
            "active", "started", "running", "completed", "failed", "ambiguous", "contained", "claimed", "claimed_recovery_required"}
        for row in rows)
    if not involved:
        return []
    from modules.telemetry.rootline_command_acceptance import command_execution, duty_closed, moment
    command_terminals = [row for row in rows if row.get("action") == "record_completed" and duty_closed(dict(row))]
    cutoff = _aware_timestamp(evidence_cutoff)
    if command_terminals and cutoff is not None:
        terminal = command_terminals[-1]
        accepted_at = moment(terminal["command_off_receipt"]["accepted_at"])
        if accepted_at <= cutoff:
            return []
    # Command-owned duties have an original primary OFF deadline and no native
    # fail-stop timer. Only exact canonical claim/ON proof can establish this
    # pre-deadline exception; legacy and unresolved histories remain below.
    from modules.telemetry.rootline_command_acceptance import active_irrigation_duty
    if cutoff is not None and active_irrigation_duty(rows, now=cutoff) is not None:
        return []
    cutoff_invalid = evidence_cutoff is not None and cutoff is None
    primary, primary_invalid = _consistent_time(rows, "primary_stop_deadline")
    native, native_invalid = _consistent_time(rows, "native_fail_stop_deadline")
    deadline = min((value for value in (primary, native) if value is not None), default=None)
    deadline_invalid = primary_invalid or native_invalid or primary is None or native is None or primary > native
    claimed, claimed_invalid = _consistent_time(rows, "claimed_at")
    starts = [controller_readback_time(row, "start_evidence", "ON")
              for row in rows if "start_evidence" in row]
    start_invalid = claimed_invalid or any(value is None for value in starts)
    starts = {value for value in starts if value is not None}
    start_invalid = start_invalid or len(starts) > 1
    lower_bound = max([value for value in (claimed, *starts) if value is not None], default=None)
    verified_times, malformed_terminal = set(), False
    verified_orders = set()
    evidence_identities = {}
    for order, row in enumerate(rows):
        if str(row.get("action") or "") not in terminal_actions:
            continue
        stopped = controller_readback_time(row, "shutdown_evidence", "OFF")
        valid = (row.get("shutdown_verified") is True and stopped is not None
            and lower_bound is not None and not start_invalid and not cutoff_invalid
            and cutoff is not None and lower_bound <= stopped <= cutoff)
        if valid:
            verified_times.add(stopped)
            verified_orders.add(order)
        # An explicitly asserted but invalid proof must not be repaired by
        # borrowing another terminal row's timestamp or boolean.
        if row.get("shutdown_verified") is True and not valid:
            malformed_terminal = True
        evidence = row.get("shutdown_evidence")
        if isinstance(evidence, Mapping) and evidence.get("evidence_id"):
            key = str(evidence["evidence_id"])
            evidence_identities.setdefault(key, set()).add((
                stopped, evidence.get("authoritative") is True,
                str(evidence.get("state") or "")))
    conflicting_proof = any(len(values) > 1 for values in evidence_identities.values())
    verified = bool(verified_times) and not malformed_terminal and not conflicting_proof
    stopped = max(verified_times, default=None)
    # A later unresolved terminal/containment cannot be hidden by earlier OFF.
    # Untimed rows need the production SELECT's canonical append ordering;
    # callers supplying an unordered history cannot infer that resolution.
    if verified:
        for order, row in enumerate(rows):
            if (str(row.get("action") or "") not in failed_actions | terminal_actions
                    or order in verified_orders):
                continue
            evidence = row.get("shutdown_evidence")
            observed = (_aware_timestamp(evidence.get("retrieved_at") or evidence.get("observed_at"))
                        if isinstance(evidence, Mapping) else None)
            if ((observed is not None and observed >= stopped)
                    or (canonical_ordered and order > max(verified_orders))
                    or (not canonical_ordered and observed is None)):
                verified = False
    def exception(kind, proof=None):
        return {"execution_id": identity, "zone_id": zone, "kind": kind,
            "stop_deadline": deadline.isoformat() if deadline else None,
            "controller_off_verified": proof is not None,
            "controller_off_at": proof.isoformat() if proof else None}
    result = []
    if deadline_invalid:
        result.append(exception("shutdown_deadline_unavailable", stopped if verified else None))
    elif not verified and (any(str(row.get("action") or "") in terminal_actions | failed_actions for row in rows)
            or (cutoff is not None and cutoff >= deadline)):
        result.append(exception("shutdown_unverified"))
    # Keep the first late attributable read even if a later event presents an
    # earlier-looking OFF. This records a discrepancy, not a watering duration.
    late = min((value for value in verified_times if deadline and value > deadline), default=None)
    if late is not None:
        result.append(exception("off_readback_after_deadline", late))
    return result


def validated_shutdown_exceptions(lifecycle, *, zone_id):
    """Stable, bounded-shape exception material for existing owner surfaces."""
    if not isinstance(lifecycle, Mapping):
        return []
    rows = lifecycle.get("execution_exceptions")
    if not isinstance(rows, (list, tuple)):
        return []
    unique = {}
    for row in rows:
        if not isinstance(row, Mapping) or row.get("zone_id") != zone_id:
            continue
        identity, kind = row.get("execution_id"), row.get("kind")
        if not isinstance(identity, str) or not identity.strip() or not isinstance(kind, str):
            continue
        if kind not in {"shutdown_unverified", "shutdown_deadline_unavailable", "off_readback_after_deadline"}:
            continue
        verified = row.get("controller_off_verified")
        if not isinstance(verified, bool):
            continue
        deadline = _aware_timestamp(row.get("stop_deadline"))
        stopped = _aware_timestamp(row.get("controller_off_at"))
        if row.get("stop_deadline") is not None and deadline is None:
            continue
        if verified != (stopped is not None):
            continue
        if not verified and row.get("controller_off_at") is not None:
            continue
        if kind == "shutdown_unverified" and (verified or deadline is None):
            continue
        if kind == "off_readback_after_deadline" and (not verified or deadline is None or stopped <= deadline):
            continue
        item = {"execution_id": identity.strip(), "zone_id": zone_id, "kind": kind,
            "stop_deadline": deadline.isoformat() if deadline else None,
            "controller_off_verified": verified,
            "controller_off_at": stopped.isoformat() if stopped else None}
        unique[tuple(str(item[key]) for key in item)] = item
    return [unique[key] for key in sorted(unique)]


def _consistent_time(rows, key):
    supplied = [_aware_timestamp(row.get(key)) for row in rows if key in row]
    values = {value for value in supplied if value is not None}
    return (next(iter(values)) if len(values) == 1 else None,
            any(value is None for value in supplied) or len(values) > 1)


def _aware_timestamp(value):
    try:
        parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc) if parsed.tzinfo is not None and parsed.utcoffset() is not None else None
    except (TypeError, ValueError, OverflowError):
        return None


def _completion_matches_day(row, operating_date):
    """A closed prior programme is history, not today's completed watering.

    Active/claimed/recovery and shutdown exceptions are deliberately not filtered
    here. A cross-midnight terminal remains attributed to its original plan day.
    Legacy callers without a selected day retain their non-daily projection.
    """
    if operating_date is None:
        return True
    try:
        selected = date.fromisoformat(operating_date).isoformat()
    except (TypeError, ValueError):
        return False
    execution = row.get("command_execution")
    values = [value.get("operating_date") for value in (row, execution)
              if isinstance(value, Mapping) and "operating_date" in value]
    return bool(values) and all(type(value) is str and value == selected for value in values)


def _completed(events, execution, *, allow_historical, operating_date=None):
    from modules.telemetry.rootline_command_acceptance import job_completed
    if (execution.get("action") == "record_completed" and _completion_matches_day(execution, operating_date)
            and job_completed(dict(execution))):
        return execution
    if allow_historical:
        command = next((row for row in reversed(events) if row.get("command_job_completed") is True
            and _completion_matches_day(row, operating_date)
            and job_completed(row.get("command_execution") or {})), None)
        if command:
            return command
    if (execution.get("action") == "record_completed"
            and _completion_matches_day(execution, operating_date)
            and execution.get("state") == "Completed"
            and execution.get("shutdown_verified") is True
            and execution.get("objective_satisfied") is True):
        return execution
    if not allow_historical:
        return None
    return next((row for row in reversed(events)
                 if row.get("qualifies_as_completed_watering") is True
                 and _completion_matches_day(row, operating_date)
                 and row.get("shutdown_verified") is True), None)


def validate_zone_lifecycle(value, *, zone_id):
    if (not isinstance(value, Mapping)
            or value.get("contract_version") != "rootline_zone_lifecycle.v1"
            or value.get("zone_id") != zone_id
            or value.get("state") not in STATES
            or value.get("next_action_owner") != "ROOTLINE"):
        return None
    return dict(value)


def _completion_reason(row):
    if row.get("command_job_completed") is True:
        return "The planned ON/OFF command programme completed. Physical switch state and water delivery are unverified."
    minutes = row.get("verified_runtime_minutes")
    return (f"Verified shutdown and {minutes} minutes of supported runtime are canonical."
            if minutes is not None else "Verified completion and shutdown are canonical.")


def _reason(*values):
    for value in values:
        if not isinstance(value, Mapping):
            continue
        for key in ("hold_reason", "eligibility_blocker", "reason", "transport_status", "status"):
            text = str(value.get(key) or "").strip()
            if text and text.casefold() not in {
                    "recommend", "run", "completed", "hold", "needs data", "do not run"}:
                return text
    return "Unknown"


def project_zone_plan_status(task, *, now, lifecycle=None, activity=None):
    """Read-only due presentation. This confers no execution eligibility."""
    import math
    task = task if isinstance(task, Mapping) else {}
    lifecycle = lifecycle if isinstance(lifecycle, Mapping) else {}
    activity = activity if isinstance(activity, Mapping) else {}
    def result(state, reason, **facts):
        return {"contract_version": "rootline_zone_plan_status.v1", "state": state,
                "reason": reason, "execution_authority": False, **facts}
    if activity.get("run_status") == "unknown" and activity.get("run_status_kind") == "stop_pending":
        return result("stop_pending", "scheduled_shutdown_unconfirmed")
    if activity and activity.get("run_status") != "pending":
        state = activity.get("run_status")
        return result(state if state in {"running", "completed", "stopped"} else "unknown",
                      activity.get("run_reason"), label=activity.get("run_status_label"))
    if activity.get("run_status_label") == "Requested":
        return result("requested", activity.get("run_reason"))
    zone = str(task.get("subject") or task.get("task_id") or lifecycle.get("zone_id") or "").removeprefix("irrigation_")
    if any(row.get("controller_off_verified") is False for row in validated_shutdown_exceptions(lifecycle, zone_id=zone)):
        return result("due_blocked", "unverified_shutdown")
    bound_lifecycle = validate_zone_lifecycle(lifecycle, zone_id=zone) or {}
    if bound_lifecycle.get("state") in {"Started", "Requested", "Authorized"}:
        return result({"Started": "running", "Requested": "requested", "Authorized": "authorized"}[lifecycle["state"]], lifecycle.get("reason"))
    if any(task.get(key) for key in ("contained_parent_jobs", "stale_incomplete_parent_jobs")) or lifecycle.get("state") == "Failed":
        return result("due_blocked", "unresolved_parent_or_execution")
    completion = bound_lifecycle.get("completion_evidence")
    if (bound_lifecycle.get("state") == "Completed" and isinstance(completion, Mapping)
            and not task.get("incomplete_parent_job")
            and (completion.get("command_job_completed") is True
                 or completion.get("shutdown_verified") is True and completion.get("objective_satisfied") is True)):
        return result("completed", "bound_programme_completion")
    if task.get("owner_skip"):
        return result("due_blocked", "owner_skipped_today")
    if task.get("live_adjustment_reason") == "owner_automatic_start_paused":
        return result("due_blocked", "owner_automatic_start_paused")
    obligation = task.get("current_weekly_obligation", task.get("weekly_obligation"))
    if not isinstance(obligation, Mapping):
        return result("unknown", "weekly_obligation_unavailable")
    at = _aware_timestamp(obligation.get("ledger_complete_through"))
    current = _aware_timestamp(now)
    if (obligation.get("status") != "available" or at is None or current is None
            or not 0 <= (current-at).total_seconds() <= 900):
        return result("unknown", "weekly_obligation_not_current")
    need_based = obligation.get("mode") == "need_based"
    if need_based:
        # This canonical A/E contract has no weekly target/counts. Its zero
        # remaining-weekly field is a schema placeholder, never target completion.
        debt = obligation.get("delivery_debt_days")
        if (zone not in {"A12345", "E12345"}
                or obligation.get("coverage_scope") != "current_commissioning_epoch"
                or obligation.get("target_days_per_week") is not None
                or type(debt) is not int or debt not in {0, 1}
                or type(obligation.get("remaining_weekly_obligation_days")) is not int
                or obligation["remaining_weekly_obligation_days"] != 0):
            return result("unknown", "need_based_obligation_invalid")
        facts = {"obligation_mode": "need_based"}
    else:
        if obligation.get("mode") is not None:
            return result("unknown", "obligation_mode_unavailable")
        from zoneinfo import ZoneInfo
        from datetime import timedelta
        local_day = current.astimezone(ZoneInfo("Africa/Johannesburg")).date()
        if obligation.get("week_start") != (local_day-timedelta(days=local_day.weekday())).isoformat():
            return result("unknown", "weekly_obligation_wrong_week")
        keys = ("delivery_debt_days", "remaining_weekly_obligation_days", "completed_days", "expected_days_by_now")
        if any(type(obligation.get(k)) is not int or not math.isfinite(obligation[k]) or obligation[k] < 0 for k in keys):
            return result("unknown", "weekly_obligation_invalid")
        debt, remaining, completed, expected = (obligation[k] for k in keys)
        if debt != max(0, expected-completed) or debt > remaining:
            return result("unknown", "weekly_obligation_conflicting")
        facts = {"remaining_weekly_days": remaining}
    original = task.get("weekly_obligation")
    if "current_weekly_obligation" in task and isinstance(original, Mapping) and any(
            original.get(key) != obligation.get(key) for key in ("status", "mode", "coverage_scope",
                "target_days_per_week", "delivery_debt_days", "remaining_weekly_obligation_days", "week_start")):
        return result("unknown", "execution_obligation_differs_from_current_evidence", **facts)
    # Whole-day accounting cannot erase a remaining partial parent.
    if task.get("incomplete_parent_job"):
        return result("due_blocked", "remaining_parent_requires_fresh_checks", **facts)
    if not need_based and remaining == 0:
        return result("target_met", "weekly_target_met", **facts)
    if not need_based and debt == 0:
        return result("not_due_today", "no_delivery_debt_today", **facts)
    blocker = task.get("eligibility_blocker")
    if blocker and blocker not in {"execution_eligible", "eligible_candidate", "zone_decision_not_run_now"}:
        return result("due_blocked", blocker, **facts)
    decision = task.get("zone_decision") or task.get("recommendation") or task.get("status")
    reason = task.get("live_adjustment_reason") or task.get("reason")
    # The need-based reducer also emits debt0 for unknown current need. Without
    # typed no-need proof, keep the existing hold/unknown rather than inventing
    # an agronomic satisfied state or a weekly target.
    if need_based and (decision == "Needs Data" or debt == 0 and decision != "Hold"):
        return result("unknown", "current_need_not_established", **facts)
    start = _aware_timestamp(task.get("planned_start_at"))
    if decision == "Run later" and reason == "saved_serial_slot_not_yet_due" and start and start > current:
        return result("scheduled_later", reason, start_at=start.isoformat(), **facts)
    if decision != "Run now":
        return result("due_blocked", reason or "current_conditions_not_ready", **facts)
    return result("due_now_pending_final_checks", "fresh_execution_checks_required", **facts)


def zone_plan_status_text(status, *, language="en"):
    af = str(language).casefold().startswith("af")
    state = (status or {}).get("state")
    labels = {
        "target_met": ("Weekly target met", "Weekteiken bereik"),
        "not_due_today": ("Not due today", "Nie vandag verskuldig nie"),
        "scheduled_later": ("Scheduled later, subject to fresh checks", "Later beplan, onderhewig aan nuwe kontroles"),
        "due_blocked": ("Waiting on current conditions", "Wag op huidige toestande"),
        "due_now_pending_final_checks": ("Due; awaiting final checks", "Verskuldig; wag op finale kontroles"),
        "unknown": ("Current plan status unavailable", "Huidige planstatus onbekend"),
        "running": ("Programme running", "Program loop"),
        "requested": ("Requested; awaiting controller", "Aangevra; wag vir beheerder"),
        "authorized": ("Claimed; awaiting controller", "Opgeeis; wag vir beheerder"),
        "completed": ("Programme completed", "Program voltooi"),
        "stopped": ("Stopped; completion unproven", "Gestop; voltooiing onbevestig"),
        "stop_pending": ("Stop pending; shutdown unconfirmed", "Stop hangende; afskakeling onbevestig"),
    }
    text = labels.get(state, labels["unknown"])[int(af)]
    if state == "due_blocked":
        reasons = {
            "owner_skipped_today": ("skipped today", "vandag oorgeslaan"),
            "owner_automatic_start_paused": ("automatic starts paused", "outomatiese begin onderbreek"),
            "unverified_shutdown": ("shutdown unverified", "afskakeling onbevestig"),
            "unresolved_parent_or_execution": ("previous run needs reconciliation", "vorige lopie moet nagegaan word"),
            "remaining_parent_requires_fresh_checks": ("remaining segment needs checks", "oorblywende segment benodig kontroles"),
            "current_local_weather_release_unproven": ("current weather release unproven", "huidige weervrystelling onbevestig"),
        }
        detail = reasons.get(status.get("reason"))
        if detail: text += ": " + detail[int(af)]
        elif status.get("reason"): text += ": " + str(status["reason"]).replace("_", " ")
    if state == "not_due_today":
        days = status['remaining_weekly_days']
        unit = ("dag" if days == 1 else "dae") if af else ("day" if days == 1 else "days")
        text += (f"; {days:g} {unit} oor hierdie week" if af else f"; {days:g} {unit} remaining this week")
    return text
